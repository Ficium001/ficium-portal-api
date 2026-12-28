# ruff: noqa: E501  (SQL and message text)
# =============================================================================
# ficium-portal-api — Departments (db/143, add-on DEPARTMENTS): who works on the steps of a deal
#
#   Setting up (administrators; the change is approved by a second person)
#   GET  /institution/departments            the set-up, a change that waits, choices
#   PUT  /institution/departments            ask to change it (policy null: no departments)
#   GET  /institution/departments/history    every approved version
#
#   Every day
#   GET  /institution/departments/mine       my departments; heads see who has what and who is away
#   GET  /institution/departments/results    how long each department and person takes
#
# Setting up needs the DEPARTMENTS add-on. The rest does not: if it ends, what is set up goes on.
# Which department does which step is in Deal workflows (pipeline_templates.py). Taking, giving and
# sending back a step is on the deal (pipeline.py). Being away: PUT /institution/sections/away.
# =============================================================================
from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core import four_eyes
from ..core.db import service_session
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, require_module, tenant_conn

router = APIRouter(prefix="/institution/departments", tags=["departments"], dependencies=[Depends(require_module("pipeline"))])

CATEGORY = "departments.policy_set"
_ADD_ON = [Depends(require_module("inst:departments"))]


class Department(BaseModel):
    """The shape only. institution.departments_problem (db/143) checks what is in it."""
    model_config = ConfigDict(extra="forbid")

    key: str
    name: str
    people: list[str] = Field(default_factory=list, max_length=500)
    checkers: list[str] = Field(default_factory=list, max_length=500)
    heads: list[str] = Field(default_factory=list, max_length=500)
    give: str = "head"


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    departments: list[Department] = Field(..., min_length=1, max_length=30)
    reassign: Literal["heads", "checkers"] = "heads"
    see: Literal["all", "theirs"] = "all"


class ChangeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy: Policy | None
    reason: str | None = Field(default=None, max_length=500)


def _iid(claims: dict[str, Any]) -> str:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    return str(iid)


def _is_admin(claims: dict[str, Any]) -> bool:
    return claims.get("user_role", "") in INSTITUTION_ADMIN_ROLES


def _admin(claims: dict[str, Any]) -> None:
    if not _is_admin(claims):
        raise HTTPException(status_code=403, detail="Only an administrator can change departments.")


def _live(svc: Session, iid: str) -> dict[str, Any]:
    row = svc.execute(text("""
        SELECT p.version_no, p.policy, p.live_from, k.full_name AS approved_by
          FROM institution.department_policy p LEFT JOIN governance.action a ON a.id = p.via_action_id
          LEFT JOIN institution.member k ON k.id = coalesce(a.checker_id, a.maker_id)
         WHERE p.institution_id = CAST(:iid AS uuid) AND p.is_live
    """), {"iid": iid}).mappings().first()
    return dict(row) if row else {"version_no": 0, "policy": None}


def _pending(svc: Session, iid: str) -> dict[str, Any] | None:
    row = svc.execute(text("""
        SELECT a.id AS action_id, a.payload ->> 'reason' AS reason, a.created_at, a.expires_at, m.full_name AS maker_name
          FROM governance.action a LEFT JOIN institution.member m ON m.id = a.maker_id
         WHERE a.institution_id = CAST(:iid AS uuid) AND a.category = :c AND a.status = 'pending' AND a.expires_at > now()
         ORDER BY a.created_at DESC LIMIT 1
    """), {"iid": iid, "c": CATEGORY}).mappings().first()
    return dict(row) if row else None


def _people(svc: Session, iid: str) -> list[dict[str, Any]]:
    """Everyone active at the bank. works: they may work on deals."""
    return [dict(r) for r in svc.execute(text("""
        SELECT m.id::text AS id, coalesce(m.full_name, m.email) AS name, m.email, coalesce(cg.label, sg.label) AS team,
               coalesce(m.member_role, '') <> 'viewer' AND (m.is_primary_admin OR coalesce(sg.slug, '') = 'institution_admin'
                 OR coalesce(cg.module_permissions, sg.module_permissions, '{}') && ARRAY['inst:pipeline', '*']) AS works
          FROM institution.member m LEFT JOIN institution."group" cg ON cg.id = m.custom_group_id
          LEFT JOIN institution.system_group sg ON sg.id = m.group_id
         WHERE m.institution_id = CAST(:iid AS uuid) AND m.active AND m.deactivated_at IS NULL
         ORDER BY 2
    """), {"iid": iid}).mappings().all()]


def _starter(me: str) -> dict[str, Any]:
    """Five usual departments to start from. The person setting up heads each until they choose others."""
    names = {"sales": "Sales", "credit": "Credit risk", "documentation": "Documentation", "legal": "Legal", "operations": "Operations"}
    return {"departments": [{"key": k, "name": n, "people": [], "checkers": [], "heads": [me], "give": "head"} for k, n in names.items()],
            "reassign": "heads", "see": "all"}


@router.get("", dependencies=_ADD_ON)
def get_departments(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    iid = _iid(claims)
    _admin(claims)
    with service_session() as svc:
        live = _live(svc, iid)
        used = svc.execute(text("""
            SELECT s.department_key AS key, t.name AS workflow, s.label AS stage, s.requires_maker_checker AND NOT s.approval_route AS two_people
              FROM institution.pipeline_stage_def s JOIN institution.pipeline_template t ON t.id = s.template_id
             WHERE s.institution_id = CAST(:iid AS uuid) AND s.department_key IS NOT NULL AND s.is_active ORDER BY t.name, s.position
        """), {"iid": iid}).mappings().all()
        return {
            "live": live if live["policy"] else None, "pending": _pending(svc, iid), "people": _people(svc, iid),
            "starter": _starter(str(claims.get("member_id"))), "used_by": [dict(u) for u in used],
        }


@router.get("/history", dependencies=_ADD_ON)
def departments_history(claims: dict[str, Any] = Depends(current_claims)) -> list[dict[str, Any]]:
    iid = _iid(claims)
    _admin(claims)
    with service_session() as svc:
        return [dict(r) for r in svc.execute(text("""
            SELECT p.version_no, p.is_live, p.live_from, p.live_until, p.policy IS NULL AS none, a.change -> 'rows' AS changes,
                   m.full_name AS asked_by, k.full_name AS approved_by
              FROM institution.department_policy p LEFT JOIN governance.action a ON a.id = p.via_action_id
              LEFT JOIN institution.member m ON m.id = a.maker_id LEFT JOIN institution.member k ON k.id = a.checker_id
             WHERE p.institution_id = CAST(:iid AS uuid) ORDER BY p.version_no DESC LIMIT 100
        """), {"iid": iid}).mappings().all()]


@router.put("", dependencies=_ADD_ON)
def set_departments(
    body: Annotated[ChangeBody, Body()],
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    iid = _iid(claims)
    _admin(claims)
    doc = body.policy.model_dump() if body.policy else None
    for d in (doc or {}).get("departments", []):
        d["name"] = " ".join(d["name"].split())
    with service_session() as svc:
        live = _live(svc, iid)
        if _pending(svc, iid):
            raise HTTPException(status_code=409, detail="A change to your departments already waits for approval.")
        if doc == live["policy"]:
            raise HTTPException(status_code=409, detail="Nothing changed." if doc else "You have no departments.")
        problem = svc.execute(text("SELECT institution.departments_problem(CAST(:iid AS uuid), CAST(:p AS jsonb))"),
                              {"iid": iid, "p": json.dumps(doc)}).scalar()
        if problem:
            raise HTTPException(status_code=422, detail=problem)
    reason = (body.reason or "").strip()
    asked = four_eyes.submit(conn, CATEGORY, "departments", None,
                             {"policy": doc, "based_on": live["version_no"], **({"reason": reason} if reason else {})})
    conn.commit()
    return {"pending": not asked.executed, "status": asked.status, "action_id": asked.action_id}


@router.get("/mine")
def my_departments(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    """on: this bank has departments. Heads and administrators also see the people of theirs."""
    iid, me = _iid(claims), str(claims.get("member_id"))
    with service_session() as svc:
        policy = _live(svc, iid)["policy"]
        if not policy:
            return {"on": False, "departments": [], "all": [], "me": None}
        out = []
        for d in policy["departments"]:
            inside = me in d["people"] or me in d["checkers"] or me in d["heads"]
            head = me in d["heads"] or _is_admin(claims)
            if inside or head:
                people = svc.execute(text("""
                    SELECT m.id::text AS id, coalesce(m.full_name, m.email) AS name, institution.is_away(m.id) AS away, a.until,
                           count(s.id) FILTER (WHERE s.status = 'active')::int AS waiting,
                           count(s.id) FILTER (WHERE marketplace.due_now(s.sla_due_at, s.client_since, s.client_paused, l.institution_id) < now())::int AS late
                      FROM institution.member m LEFT JOIN institution.member_away a ON a.member_id = m.id
                      LEFT JOIN (marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id AND l.status = 'active')
                             ON s.owner_id = m.id AND s.department_key = :k AND s.status IN ('active', 'awaiting_approval')
                     WHERE m.institution_id = CAST(:iid AS uuid) AND m.id::text = ANY (:ids) AND m.active AND m.deactivated_at IS NULL
                     GROUP BY m.id, a.until ORDER BY 2
                """), {"iid": iid, "k": d["key"], "ids": [*d["people"], *d["checkers"], *d["heads"]]}).mappings().all() if head else []
                out.append({"key": d["key"], "name": d["name"], "member": inside, "head": head, "give": d["give"],
                            "people": [{**p, "head": p["id"] in d["heads"], "checker": p["id"] in d["checkers"]} for p in people]})
        away = svc.execute(text("SELECT institution.is_away(CAST(:me AS uuid)) AS away, (SELECT until FROM institution.member_away WHERE member_id = CAST(:me AS uuid)) AS until"),
                           {"me": me}).mappings().one()
    return {"on": True, "departments": out, "all": [{"key": d["key"], "name": d["name"]} for d in policy["departments"]],
            "me": dict(away) if any(d["member"] for d in out) else None}


_RESULT = """
           count(*)::int AS started, count(*) FILTER (WHERE s.status = 'completed')::int AS done,
           count(*) FILTER (WHERE s.status IN ('active', 'awaiting_approval'))::int AS open,
           count(*) FILTER (WHERE coalesce(s.completed_at, now()) > marketplace.due_now(s.sla_due_at, s.client_since, s.client_paused, l.institution_id))::int AS late,
           count(*) FILTER (WHERE EXISTS (SELECT 1 FROM marketplace.step_event e WHERE e.stage_id = s.id AND e.what IN ('refused', 'reopened')))::int AS sent_back,
           round((percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM greatest(institution.work_between(l.institution_id, s.started_at, s.completed_at) - s.client_time, '0'))) FILTER (WHERE s.status = 'completed') / 3600)::numeric, 1) AS hours,
           round((avg(extract(epoch FROM s.client_time + coalesce(institution.work_between(l.institution_id, s.client_since, now()), '0'))) / 3600)::numeric, 1) AS client_hours
      FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id
      LEFT JOIN institution.member m ON m.id = s.owner_id
     WHERE l.institution_id = CAST(:iid AS uuid) AND s.department_key = ANY (:k) AND s.started_at > now() - make_interval(days => :d)
       AND (s.status = 'completed' OR (s.status IN ('active', 'awaiting_approval') AND l.status = 'active'))
"""


@router.get("/results")
def department_results(
    days: int = Query(default=90, ge=1, le=365),
    claims: dict[str, Any] = Depends(current_claims),
) -> dict[str, Any]:
    """Steps started in that time. For heads (their departments) and administrators."""
    iid, me = _iid(claims), str(claims.get("member_id"))
    with service_session() as svc:
        policy = _live(svc, iid)["policy"]
        if not policy:
            return {"days": days, "departments": []}
        mine = [d for d in policy["departments"] if _is_admin(claims) or me in d["heads"]]
        if not mine:
            raise HTTPException(status_code=403, detail="Only heads of department and administrators see this.")
        of = {"iid": iid, "k": [d["key"] for d in mine], "d": days}
        # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL; values are bound)
        total = {r["key"]: dict(r) for r in svc.execute(text("SELECT s.department_key AS key, " + _RESULT + " GROUP BY 1"), of).mappings()}
        # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL; values are bound)
        people = [dict(r) for r in svc.execute(text("SELECT s.department_key AS key, coalesce(m.full_name, m.email) AS name, " + _RESULT + " GROUP BY 1, 2 ORDER BY 2 NULLS LAST"), of).mappings()]
    empty = {"started": 0, "done": 0, "open": 0, "late": 0, "sent_back": 0, "hours": None, "client_hours": None}
    return {"days": days, "departments": [{**empty, **total.get(d["key"], {}), "key": d["key"], "name": d["name"],
                                           "people": [p for p in people if p["key"] == d["key"]]} for d in mine]}
