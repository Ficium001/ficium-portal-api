# ruff: noqa: E501  (SQL and message text)
"""Tasks: ask a colleague, by name, to do something on a deal (db/124).

  GET  /tasks/people            who can be asked: whoever may work on deals, not view-only members
  GET  /pipelines/{id}/tasks    everything asked on one deal, open first
  POST /pipelines/{id}/tasks    ask up to ten people; about the deal, one stage or one document
  GET  /tasks                   what I was asked (view=mine) or what I asked others for (view=asked)
  POST /tasks/{id}/done         the person it is with, with an answer if there is one to give
  POST /tasks/{id}/pass         to somebody else: the person it is with, who asked, or an administrator
  POST /tasks/{id}/cancel       no longer needed: who asked, or an administrator

A task never holds a stage up. It closes by itself once its stage, document or deal is settled
(triggers in db/124). Telling people: core/deal_tasks.py.
"""
from __future__ import annotations

import json
from datetime import date
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core import deal_tasks as tasks
from ..core.db import service_session
from ..core.onprem import keep
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, require_module, require_permission

router = APIRouter(tags=["tasks"], dependencies=[Depends(require_module("pipeline"))])
_READS = [Depends(require_permission("inst:pipeline"))]
_WRITES = [Depends(require_permission("inst:pipeline", write=True))]


class Ask(BaseModel):
    what: str = Field(max_length=500, description="What needs doing, in the asker's words.")
    people: list[UUID] = Field(min_length=1, max_length=10, description="One task each.")
    due_on: date | None = None
    stage_id: UUID | None = None
    document_id: UUID | None = None

    @field_validator("what")
    @classmethod
    def _says_something(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Say what needs doing.")
        return v.strip()


def _me(claims: dict[str, Any]) -> tuple[str, str]:
    iid, mid = claims.get("institution_id"), claims.get("member_id")
    if not iid or not mid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    return str(iid), str(mid)


def _shown(rows: list[dict[str, Any]], claims: dict[str, Any]) -> list[dict[str, Any]]:
    """The task, and what the reader may do with it."""
    mine, admin = str(claims.get("member_id")), claims.get("user_role") in INSTITUTION_ADMIN_ROLES
    out = []
    for r in rows:
        is_mine, asked = str(r["assignee_id"]) == mine, str(r["asked_by"]) == mine
        is_open = r["status"] == "open" and claims.get("member_role") != "viewer"
        out.append({**r, "is_mine": is_mine, "asked_by_me": asked,
                    "can_finish": is_open and is_mine, "can_cancel": is_open and (asked or admin),
                    "can_pass": is_open and (is_mine or asked or admin)})
    return out


def _record(conn: Session, claims: dict[str, Any], what: str, task: dict[str, Any], **more: Any) -> None:
    conn.execute(text("""
        INSERT INTO audit.event (actor_id, actor_type, actor_email, actor_role, institution_id,
                                 action, resource_type, resource_id, resource_label, outcome, metadata)
        VALUES (CAST(:uid AS uuid), 'member', :email, :role, CAST(:iid AS uuid),
                :action, 'deal_task', :tid, :label, 'success', CAST(:meta AS jsonb))
    """), {"uid": claims["sub"], "email": claims.get("email"), "role": claims.get("user_role"),
           "iid": claims["institution_id"], "action": f"deal.task_{what}", "tid": task["id"],
           "label": tasks.deal_name(task),
           "meta": json.dumps({"pipeline_id": str(task["pipeline_id"]), "assignee_id": str(task["assignee_id"]), **more})})


_PEOPLE = f"""
    SELECT m.id, {tasks.name("m")} AS name, COALESCE(cg.label, sg.label) AS team, m.id = CAST(:me AS uuid) AS is_me
      FROM institution.member m {tasks.groups("m")}
     WHERE m.institution_id = CAST(:iid AS uuid) AND {tasks.can_act("m")}
     ORDER BY lower({tasks.name("m")}), m.id
"""


def _people(conn: Session, iid: str, me: str) -> list[dict[str, Any]]:
    # Put together from constants above; what people send travels in the parameters.
    # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
    rows = conn.execute(text(_PEOPLE), {"iid": iid, "me": me}).mappings()
    return [dict(r) for r in rows]


def _must_be_able(conn: Session, iid: str, me: str, asked: list[UUID]) -> None:
    if not set(asked) <= {p["id"] for p in _people(conn, iid, me)}:
        raise HTTPException(status_code=422, detail=(
            "One of these people can't work on deals. Pick someone from the list, or give them "
            "access to Deals under Team."))


@router.get("/tasks/people", dependencies=_READS)
def people(claims: dict = Depends(current_claims)) -> list[dict]:
    iid, me = _me(claims)
    with service_session() as conn:
        return _people(conn, iid, me)


@router.get("/pipelines/{pipeline_id}/tasks", dependencies=_READS)
def deal_tasks(pipeline_id: UUID, claims: dict = Depends(current_claims)) -> list[dict]:
    iid, _ = _me(claims)
    with service_session() as conn:
        return _shown(tasks.find(conn, iid, "t.pipeline_id = :pid", pid=pipeline_id), claims)


@router.get("/tasks", dependencies=_READS)
def my_tasks(
    view: Literal["mine", "asked"] = Query(default="mine"),
    state: Literal["open", "closed"] = Query(default="open"),
    claims: dict = Depends(current_claims),
) -> list[dict]:
    """asked: what I asked other people for. A task I gave myself is one of mine."""
    iid, me = _me(claims)
    whose = "t.assignee_id = CAST(:me AS uuid)" if view == "mine" else (
        "t.asked_by = CAST(:me AS uuid) AND t.assignee_id <> t.asked_by")
    with service_session() as conn:
        return _shown(tasks.find(
            conn, iid, f"{whose} AND (t.status = 'open') = :is_open", me=me, is_open=state == "open"), claims)


def my_open_tasks(conn: Session, claims: dict[str, Any]) -> list[dict[str, Any]]:
    """Only their ids: the badge counts them on every page (portal_badges.py)."""
    return [dict(r) for r in conn.execute(text("""
        SELECT id FROM marketplace.deal_task WHERE assignee_id = CAST(:me AS uuid) AND status = 'open'
    """), {"me": claims.get("member_id")}).mappings()]


# The stage or document first, then the deal: the order in which a stage is completed, so that a
# stage finishing at this very moment waits for us, or we for it, and no task is left on it.
_STAGE = text("""SELECT status IN ('completed', 'skipped') FROM marketplace.pipeline_stage_instance
                 WHERE id = :id AND pipeline_id = :pid FOR SHARE""")
_DOCUMENT = text("""SELECT status IN ('verified', 'waived') FROM marketplace.deal_document
                     WHERE id = :id AND pipeline_id = :pid FOR SHARE""")
_DEAL = text("""SELECT lp.status IN ('declined', 'withdrawn') AS closed, (now() AT TIME ZONE i.timezone)::date AS today
                  FROM marketplace.loan_pipeline lp JOIN institution.institution i ON i.id = lp.institution_id
                 WHERE lp.id = :pid AND lp.institution_id = CAST(:iid AS uuid) FOR SHARE OF lp""")


@router.post("/pipelines/{pipeline_id}/tasks", status_code=201, dependencies=_WRITES)
def ask(pipeline_id: UUID, later: BackgroundTasks, body: Ask = Body(...),
        claims: dict = Depends(current_claims)) -> list[dict]:
    iid, me = _me(claims)
    if body.stage_id and body.document_id:
        raise HTTPException(status_code=422, detail="A task is about a stage or a document, not both.")
    about, sql, over = (
        (body.stage_id, _STAGE, "This stage is already finished.") if body.stage_id else
        (body.document_id, _DOCUMENT, "This document is already verified or waived."))
    with service_session() as conn:
        settled = conn.execute(sql, {"id": about, "pid": pipeline_id}).scalar() if about else False
        deal = conn.execute(_DEAL, {"pid": pipeline_id, "iid": iid}).first()
        if deal is None or settled is None:
            raise HTTPException(status_code=404, detail="Deal not found.")
        if deal.closed or settled:
            raise HTTPException(status_code=409, detail="This deal is closed." if deal.closed else over)
        if body.due_on and body.due_on < deal.today:
            raise HTTPException(status_code=422, detail="Pick today or a later date.")
        asked = list(dict.fromkeys(body.people))
        _must_be_able(conn, iid, me, asked)
        what = keep.text(conn, iid, "task", body.what, deal=pipeline_id)
        ids = [conn.execute(text("""
            INSERT INTO marketplace.deal_task (institution_id, pipeline_id, stage_id, document_id, what, assignee_id, asked_by, due_on)
            VALUES (CAST(:iid AS uuid), :pid, :sid, :did, :what, :who, CAST(:me AS uuid), :due) RETURNING id
        """), {"iid": iid, "pid": pipeline_id, "sid": body.stage_id, "did": body.document_id, "what": what,
               "who": who, "me": me, "due": body.due_on}).scalar_one() for who in asked]
        made = tasks.find(conn, iid, "t.id = ANY(:ids)", ids=ids)
        for task in made:
            _record(conn, claims, "asked", task)
            if email := tasks.tell_assigned(conn, iid, task, by=me):
                later.add_task(tasks.send, email)
        conn.commit()
        return _shown(made, claims)


def _open(conn: Session, claims: dict[str, Any], task_id: UUID, may: str, refusal: str) -> dict[str, Any]:
    """The open task, locked, if the caller may do this with it."""
    iid, _ = _me(claims)
    conn.execute(text("SELECT 1 FROM marketplace.deal_task WHERE id = :id AND institution_id = CAST(:iid AS uuid) FOR UPDATE"),
                 {"id": task_id, "iid": iid})
    found = _shown(tasks.find(conn, iid, "t.id = :id", id=task_id), claims)
    if not found:
        raise HTTPException(status_code=404, detail="Task not found.")
    if found[0]["status"] != "open":
        raise HTTPException(status_code=409, detail="This task is already closed.")
    if not found[0][may]:
        raise HTTPException(status_code=403, detail=refusal)
    return found[0]


def _close(conn: Session, claims: dict[str, Any], task_id: UUID, status: str, answer: str | None) -> dict[str, Any]:
    iid, me = _me(claims)
    conn.execute(text("""
        UPDATE marketplace.deal_task SET status = :status, answer = :answer, closed_by = CAST(:me AS uuid), closed_at = now()
         WHERE id = :id
    """), {"status": status, "answer": answer, "me": me, "id": task_id})
    row = tasks.find(conn, iid, "t.id = :id", id=task_id)[0]
    _record(conn, claims, status, row)
    return row


class Done(BaseModel):
    answer: str | None = Field(default=None, max_length=1000)


@router.post("/tasks/{task_id}/done", dependencies=_WRITES)
def done(task_id: UUID, body: Done = Body(default=Done()), claims: dict = Depends(current_claims)) -> dict:
    with service_session() as conn:
        task = _open(conn, claims, task_id, "can_finish", "Only the person asked can mark this done.")
        row = _close(conn, claims, task_id, "done", keep.text(
            conn, claims["institution_id"], "task answer", (body.answer or "").strip() or None, deal=task["pipeline_id"]))
        tasks.tell_done(conn, str(claims["institution_id"]), row)
        conn.commit()
        return _shown([row], claims)[0]


@router.post("/tasks/{task_id}/cancel", dependencies=_WRITES)
def cancel(task_id: UUID, claims: dict = Depends(current_claims)) -> dict:
    with service_session() as conn:
        _open(conn, claims, task_id, "can_cancel", "Only the person who asked, or an administrator, can cancel this.")
        row = _close(conn, claims, task_id, "cancelled", None)
        conn.commit()
        return _shown([row], claims)[0]


class PassTo(BaseModel):
    to: UUID


@router.post("/tasks/{task_id}/pass", dependencies=_WRITES)
def pass_on(task_id: UUID, later: BackgroundTasks, body: PassTo = Body(...),
            claims: dict = Depends(current_claims)) -> dict:
    iid, me = _me(claims)
    with service_session() as conn:
        task = _open(conn, claims, task_id, "can_pass",
                     "Only the two people of this task, or an administrator, can pass it on.")
        if task["assignee_id"] == body.to:
            raise HTTPException(status_code=409, detail=f"It is already with {task['assignee_name']}.")
        _must_be_able(conn, iid, me, [body.to])
        conn.execute(text("UPDATE marketplace.deal_task SET assignee_id = :to WHERE id = :id"),
                     {"to": body.to, "id": task_id})
        row = tasks.find(conn, iid, "t.id = :id", id=task_id)[0]
        _record(conn, claims, "passed_on", row, was_with=str(task["assignee_id"]))
        if email := tasks.tell_assigned(conn, iid, row, by=me):
            later.add_task(tasks.send, email)
        conn.commit()
        return _shown([row], claims)[0]
