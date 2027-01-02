# =============================================================================
# ficium-portal-api — Departments (db/150): one list for people, what they open and who does what
#
#   Setting up (whoever manages people; every change is approved by a second person)
#   GET  /institution/departments               the list, its people, what is wrong, changes that wait
#   POST /institution/departments/check         what a change would do, before it is sent
#   PUT  /institution/departments               ask to change departments, all in one request (administrators)
#   GET  /institution/departments/history       what was changed, by whom, approved by whom
#
#   Every day (whoever is in one)
#   GET  /institution/departments/mine          my departments, their people for those who lead them, who is away
#   GET  /institution/departments/results       how each department and person does
#   PUT  /institution/departments/away          away until a day, or back
#   GET  /institution/departments/requests/{id} who has a request, its history, who could have it
#   POST /institution/departments/requests/{id} take, give, put back, move
#
# One person's departments and what they have open: members.py. Where new requests go: work.py. The steps of
# a deal: pipeline.py. Departments, their people and their access are in every package; sharing work out is the
# add-on ("inst:departments", Work sharing). If it ends, what people already have stays with them.
# =============================================================================
# ruff: noqa: E501  (SQL reads better on one line)
from __future__ import annotations

import json
from datetime import date
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core import four_eyes
from ..core.db import service_session
from ..core.departments import refusal
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, require_permission, tenant_conn

router = APIRouter(prefix="/institution/departments", tags=["departments"])

CATEGORY = "departments.change"
_TEAM = [Depends(require_permission("inst:team"))]


class Person(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    role: Literal["works", "checks", "head", "looks"]


class Then(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hours: int
    to: str


class Late(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hours: int
    then: Then | None = None


class Department(BaseModel):
    """The shape only. institution.change_departments (db/150) checks what is in it."""
    model_config = ConfigDict(extra="forbid")

    key: str
    name: str
    about: str = ""
    opens: list[str] = Field(max_length=40)
    products: list[UUID] | None = None       # None: every product
    people: list[Person] = Field(max_length=500)
    give: str = "open"
    see: str = "bank"
    offer: str = "anyone"
    tell: str = "owner"
    auto: bool = True
    late: Late | None = None


class Remove(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    to: str | None = None                    # where its open work goes


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")

    save: list[Department] = Field(default=[], max_length=40)
    remove: list[Remove] = Field(default=[], max_length=40)
    reason: str | None = Field(default=None, max_length=500)

    def payload(self) -> dict[str, Any]:
        doc = self.model_dump(mode="json")
        for d in doc["save"]:
            d["name"] = " ".join(d["name"].split())
            d["products"] = d["products"] or None
        reason = (doc.pop("reason") or "").strip()
        return {**doc, **({"reason": reason} if reason else {})}


class AwayBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    member_id: UUID | None = None            # None: me
    away: bool
    until: date | None = None
    pass_on: bool = False                    # what waits for them goes to others now


class RequestStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    what: Literal["take", "give", "put_back", "move"]
    member_id: UUID | None = None
    department: str | None = Field(default=None, max_length=40)
    reason: str | None = Field(default=None, max_length=300)


def bank(claims: dict[str, Any]) -> str:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    return str(iid)


def is_admin(claims: dict[str, Any]) -> bool:
    return claims.get("user_role", "") in INSTITUTION_ADMIN_ROLES


def admin_only(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    if not is_admin(claims):
        raise HTTPException(status_code=403, detail="Only an administrator can change departments and where work goes.")
    return claims


def pending(svc: Session, iid: str, category: str) -> dict[str, Any] | None:
    """The change of this kind that waits for a second person."""
    row = svc.execute(text("""
        SELECT a.id AS action_id, a.payload ->> 'effect' AS effect, a.payload ->> 'reason' AS reason, a.created_at, a.expires_at, m.full_name AS maker_name
          FROM governance.action a LEFT JOIN institution.member m ON m.id = a.maker_id
         WHERE a.institution_id = CAST(:iid AS uuid) AND a.category = :c AND a.status = 'pending' AND a.expires_at > now()
         ORDER BY a.created_at DESC LIMIT 1
    """), {"iid": iid, "c": category}).mappings().first()
    return dict(row) if row else None


def history_of(svc: Session, iid: str, categories: list[str]) -> list[dict[str, Any]]:
    """What was approved, newest first."""
    return [dict(r) for r in svc.execute(text("""
        SELECT a.id::text AS id, a.category, a.resource_label AS label, a.executed_at AS at, a.change -> 'rows' AS changes, m.full_name AS asked_by, k.full_name AS approved_by
          FROM governance.action a LEFT JOIN institution.member m ON m.id = a.maker_id LEFT JOIN institution.member k ON k.id = a.checker_id
         WHERE a.institution_id = CAST(:iid AS uuid) AND a.category = ANY (:c) AND a.execution_status = 'executed'
         ORDER BY a.executed_at DESC LIMIT 100
    """), {"iid": iid, "c": categories}).mappings()]


def shares_work(svc: Session, iid: str) -> bool:
    return bool(svc.execute(text("SELECT institution.shares_work(CAST(:iid AS uuid))"), {"iid": iid}).scalar())


# ── Setting up ───────────────────────────────────────────────────────────────


@router.get("", dependencies=_TEAM)
def list_departments(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    iid = bank(claims)
    with service_session() as svc:
        # What names a department, so that a screen can say why one can't just go.
        uses = svc.execute(text("""
            SELECT k AS key, 'step' AS kind, t.name || ': ' || s.label AS what FROM institution.pipeline_stage_def s JOIN institution.pipeline_template t ON t.id = s.template_id, unnest(institution.departments_named(s)) k
             WHERE s.institution_id = CAST(:iid AS uuid) AND s.is_active
            UNION SELECT r ->> 'department', 'requests', 'New requests' FROM jsonb_array_elements(nullif(institution.work_rules(CAST(:iid AS uuid)) -> 'requests', 'null') -> 'rules') r
            UNION SELECT institution.work_rules(CAST(:iid AS uuid)) -> 'requests' ->> 'default', 'requests', 'New requests'
            UNION SELECT sd.department_key, 'credit', t.name || ': ' || sd.name FROM institution.approval_stage_def sd JOIN institution.approval_template t ON t.id = sd.template_id
             WHERE t.institution_id = CAST(:iid AS uuid) AND t.status IN ('active', 'pending_activation')
            ORDER BY 3
        """), {"iid": iid}).mappings().all()
        docs = svc.execute(text("""
            SELECT institution.department_doc(d.institution_id, d.key) AS doc,
                   (SELECT count(*) FROM marketplace.request_section q JOIN marketplace.request r ON r.id = q.request_id
                     WHERE q.institution_id = d.institution_id AND q.section_key = d.key AND q.offered_at IS NULL AND q.declined_at IS NULL AND r.status = 'bidding' AND r.bid_window_closes_at > now())::int AS requests,
                   (SELECT count(*) FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id AND l.status = 'active'
                     WHERE l.institution_id = d.institution_id AND s.department_key = d.key AND s.status IN ('active', 'awaiting_approval'))::int AS steps
              FROM institution.department d WHERE d.institution_id = CAST(:iid AS uuid) AND d.removed_at IS NULL ORDER BY d.name
        """), {"iid": iid}).mappings().all()
        return {
            "departments": [{**r["doc"], "requests": r["requests"], "steps": r["steps"],
                             "used_by": [{"kind": u["kind"], "what": u["what"]} for u in uses if u["key"] == r["doc"]["key"]]} for r in docs],
            "shares_work": shares_work(svc, iid), "sends_requests": any(u["kind"] == "requests" and u["key"] for u in uses),
            # Who is in no department the list of people shows, by name.
            "problems": list(svc.execute(text("SELECT p FROM institution.department_problems(CAST(:iid AS uuid)) p WHERE p NOT LIKE '% is in no department, so they open nothing. Give them one.'"), {"iid": iid}).scalars()),
            "pending": pending(svc, iid, CATEGORY),
            # Keys that are never used again: rules and past cases name them.
            "gone": list(svc.execute(text("SELECT key FROM institution.department WHERE institution_id = CAST(:iid AS uuid) AND removed_at IS NOT NULL ORDER BY key"), {"iid": iid}).scalars()),
            "products": [dict(p) for p in svc.execute(text("""
                SELECT p.id::text AS id, p.label FROM institution.product_config c JOIN catalog.product p ON p.id = c.product_id AND p.active
                  JOIN catalog.product_family f ON f.id = p.family_id WHERE c.institution_id = CAST(:iid AS uuid) AND c.enabled ORDER BY f.sort_order, p.sort_order
            """), {"iid": iid}).mappings()],
        }


@router.post("/check", dependencies=[Depends(admin_only)])
def check_change(body: Annotated[Change, Body()], claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    """Nothing is changed. problem: why it can't be done. effect: who would open what."""
    with service_session() as svc:
        try:
            tried = svc.execute(text("SELECT governance.checked_access_change(CAST(:iid AS uuid), true, :c, CAST(:p AS jsonb)) -> 'effect'"),
                                {"iid": bank(claims), "c": CATEGORY, "p": json.dumps(body.payload())}).scalar()
        except DBAPIError as exc:
            svc.rollback()
            return {"problem": refusal(exc).detail, "effect": []}
        svc.rollback()
    return {"problem": None, "effect": tried or []}


@router.put("", dependencies=[Depends(admin_only)])
def change_departments(
    body: Annotated[Change, Body()],
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    bank(claims)
    try:
        asked = four_eyes.submit(conn, CATEGORY, "departments", None, body.payload())
        conn.commit()
    except DBAPIError as exc:
        conn.rollback()
        raise refusal(exc) from exc
    return {"pending": not asked.executed, "status": asked.status, "action_id": asked.action_id}


@router.get("/history", dependencies=_TEAM)
def departments_history(claims: dict[str, Any] = Depends(current_claims)) -> list[dict[str, Any]]:
    with service_session() as svc:
        return history_of(svc, bank(claims), [CATEGORY, "user.departments", "user.create", "user.deactivate", "user.reactivate"])


# ── Every day ────────────────────────────────────────────────────────────────


@router.get("/mine")
def my_departments(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    """Mine, and for an administrator every one. Whoever leads one also sees its people and what each has."""
    iid, me = bank(claims), str(claims.get("member_id"))
    with service_session() as svc:
        rows = svc.execute(text("""
            SELECT d.id, d.key, d.name, d.give, dm.role, coalesce(dm.role IN ('head', 'checks'), false) OR :admin AS leads,
                   'inst:marketplace' = ANY (d.opens) AS offers, 'inst:pipeline' = ANY (d.opens) AS deals
              FROM institution.department d LEFT JOIN institution.department_member dm ON dm.department_id = d.id AND dm.member_id = CAST(:me AS uuid)
             WHERE d.institution_id = CAST(:iid AS uuid) AND d.removed_at IS NULL AND (dm.member_id IS NOT NULL OR :admin) ORDER BY dm.role IS NULL, d.name
        """), {"iid": iid, "me": me, "admin": is_admin(claims)}).mappings().all()
        people = svc.execute(text("""
            SELECT dm.department_id, m.id::text AS id, coalesce(nullif(btrim(m.full_name), ''), m.email) AS name, dm.role, institution.is_away(m.id) AS away, a.until,
                   (SELECT count(*) FROM marketplace.request_section q JOIN marketplace.request r ON r.id = q.request_id
                     WHERE q.owner_id = m.id AND q.section_key = d.key AND q.offered_at IS NULL AND q.declined_at IS NULL AND r.status = 'bidding' AND r.bid_window_closes_at > now())::int AS requests,
                   s.steps, s.late
              FROM institution.department_member dm JOIN institution.department d ON d.id = dm.department_id JOIN institution.member m ON m.id = dm.member_id AND m.active AND m.deactivated_at IS NULL
              LEFT JOIN institution.member_away a ON a.member_id = m.id
              CROSS JOIN LATERAL (SELECT count(*)::int AS steps, count(*) FILTER (WHERE marketplace.due_now(x.sla_due_at, x.client_since, x.client_paused, l.institution_id) < now())::int AS late
                                    FROM marketplace.pipeline_stage_instance x JOIN marketplace.loan_pipeline l ON l.id = x.pipeline_id AND l.status = 'active'
                                   WHERE x.owner_id = m.id AND x.department_key = d.key AND x.status = 'active') s
             WHERE dm.department_id = ANY (:ids) ORDER BY 3
        """), {"ids": [r["id"] for r in rows if r["leads"]]}).mappings().all()
        away = svc.execute(text("SELECT institution.is_away(CAST(:me AS uuid)) AS away, (SELECT until FROM institution.member_away WHERE member_id = CAST(:me AS uuid)) AS until"),
                           {"me": claims.get("member_id")}).mappings().one()
        rules = svc.execute(text("SELECT institution.work_rules(CAST(:iid AS uuid))"), {"iid": iid}).scalar() or {}
    return {
        "shared": bool(rules.get("requests")), "holders": bool(rules.get("holders")),
        "departments": [{**{k: r[k] for k in ("key", "name", "give", "role", "leads", "offers", "deals")},
                         "people": [{k: v for k, v in p.items() if k != "department_id"} for p in people if p["department_id"] == r["id"]]} for r in rows],
        "me": dict(away) if any(r["role"] for r in rows) else None,
    }


_REQUESTS = """
           count(*)::int AS received, count(q.offered_at)::int AS offered, count(q.declined_at)::int AS declined, count(*) FILTER (WHERE w.won)::int AS won, count(*) FILTER (WHERE q.late_told_at IS NOT NULL)::int AS late,
           count(*) FILTER (WHERE q.offered_at IS NULL AND q.declined_at IS NULL AND r.status = 'bidding' AND r.bid_window_closes_at > now())::int AS waiting,
           round((percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM q.offered_at - q.placed_at)) / 3600)::numeric, 1) AS hours_to_offer
      FROM marketplace.request_section q JOIN marketplace.request r ON r.id = q.request_id LEFT JOIN institution.member m ON m.id = q.owner_id
      CROSS JOIN LATERAL (SELECT EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = q.request_id AND b.institution_id = q.institution_id AND b.status = 'accepted') AS won) w
     WHERE q.institution_id = CAST(:iid AS uuid) AND q.section_key = ANY (:k) AND q.placed_at > now() - make_interval(days => :d)
"""
_STEPS = """
           count(*)::int AS started, count(*) FILTER (WHERE s.status = 'completed')::int AS done, count(*) FILTER (WHERE s.status IN ('active', 'awaiting_approval'))::int AS open,
           count(*) FILTER (WHERE coalesce(s.completed_at, now()) > marketplace.due_now(s.sla_due_at, s.client_since, s.client_paused, l.institution_id))::int AS late,
           count(*) FILTER (WHERE EXISTS (SELECT 1 FROM marketplace.step_event e WHERE e.stage_id = s.id AND e.what IN ('refused', 'reopened')))::int AS sent_back,
           round((percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM greatest(institution.work_between(l.institution_id, s.started_at, s.completed_at) - s.client_time, '0'))) FILTER (WHERE s.status = 'completed') / 3600)::numeric, 1) AS hours,
           round((avg(extract(epoch FROM s.client_time + coalesce(institution.work_between(l.institution_id, s.client_since, now()), '0'))) / 3600)::numeric, 1) AS client_hours
      FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id LEFT JOIN institution.member m ON m.id = s.owner_id
     WHERE l.institution_id = CAST(:iid AS uuid) AND s.department_key = ANY (:k) AND s.started_at > now() - make_interval(days => :d)
       AND (s.status = 'completed' OR (s.status IN ('active', 'awaiting_approval') AND l.status = 'active'))
"""


@router.get("/results")
def department_results(
    days: int = Query(default=30, ge=1, le=365),
    claims: dict[str, Any] = Depends(current_claims),
) -> dict[str, Any]:
    """Requests received and steps started in that time. For those who lead a department, and administrators."""
    iid = bank(claims)
    with service_session() as svc:
        mine = svc.execute(text("""
            SELECT d.key, d.name FROM institution.department d WHERE d.institution_id = CAST(:iid AS uuid) AND d.removed_at IS NULL
               AND (:admin OR institution.role_in(CAST(:me AS uuid), d.institution_id, d.key) IN ('head', 'checks')) ORDER BY d.name
        """), {"iid": iid, "me": claims.get("member_id"), "admin": is_admin(claims)}).mappings().all()
        if not mine:
            raise HTTPException(status_code=403, detail="Only whoever leads a department, and administrators, see this.")
        of = {"iid": iid, "k": [d["key"] for d in mine], "d": days}

        def read(what: str, key: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL; values are bound)
            total = {r["key"]: dict(r) for r in svc.execute(text(f"SELECT {key} AS key, " + what + " GROUP BY 1"), of).mappings()}
            # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL; values are bound)
            each = [dict(r) for r in svc.execute(text(f"SELECT {key} AS key, coalesce(nullif(btrim(m.full_name), ''), m.email) AS name, " + what + " GROUP BY 1, 2 ORDER BY 2 NULLS LAST"), of).mappings()]
            return total, each

        requests, steps = read(_REQUESTS, "q.section_key"), read(_STEPS, "s.department_key")
    return {"days": days, "departments": [
        {"key": d["key"], "name": d["name"],
         "requests": {**requests[0][d["key"]], "people": [p for p in requests[1] if p["key"] == d["key"]]} if d["key"] in requests[0] else None,
         "steps": {**steps[0][d["key"]], "people": [p for p in steps[1] if p["key"] == d["key"]]} if d["key"] in steps[0] else None}
        for d in mine]}


def _refusal(exc: DBAPIError) -> HTTPException:
    said = str(getattr(exc, "orig", exc)).split("\n")[0]
    if "SECTION_NOT_FOUND" in said:
        return HTTPException(status_code=404, detail="Request not found.")
    if "SECTION_REFUSED: " in said:
        return HTTPException(status_code=409, detail=said.split("SECTION_REFUSED: ", 1)[1])
    raise exc


@router.put("/away")
def set_away(
    body: Annotated[AwayBody, Body()],
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    bank(claims)
    try:
        moved = conn.execute(text("SELECT institution.set_member_away(CAST(:m AS uuid), :away, :until, :pass_on)"),
                             {"m": str(body.member_id or claims.get("member_id")), "away": body.away, "until": body.until, "pass_on": body.pass_on}).scalar()
        conn.commit()
    except DBAPIError as exc:
        conn.rollback()
        if "SECTION_NOT_FOUND" in str(exc):
            raise HTTPException(status_code=404, detail="This person is in no department.") from exc
        raise _refusal(exc) from exc
    return {"ok": True, "passed_on": moved or 0}


@router.get("/requests/{request_id}")
def request_in_department(
    request_id: UUID,
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    iid, rid = bank(claims), str(request_id)
    if not conn.execute(text("SELECT institution.sees_request(CAST(:r AS uuid))"), {"r": rid}).scalar():
        raise HTTPException(status_code=404, detail="Request not found.")
    with service_session() as svc:
        now = svc.execute(text("SELECT institution.request_section(CAST(:i AS uuid), CAST(:m AS uuid), CAST(:r AS uuid))"),
                          {"i": iid, "m": claims.get("member_id"), "r": rid}).scalar()
        if now is None:
            return {"department": None, "people": [], "departments": [], "history": []}
        people = svc.execute(text("""
            SELECT m.id::text AS id, coalesce(nullif(btrim(m.full_name), ''), m.email) AS name, dm.role, institution.is_away(m.id) AS away, a.until, institution.can_look_after(m.id, CAST(:r AS uuid)) AS can,
                   (SELECT count(*) FROM marketplace.request_section q JOIN marketplace.request r ON r.id = q.request_id
                     WHERE q.owner_id = m.id AND q.offered_at IS NULL AND q.declined_at IS NULL AND r.status = 'bidding' AND r.bid_window_closes_at > now())::int AS waiting
              FROM institution.department d JOIN institution.department_member dm ON dm.department_id = d.id AND dm.role <> 'looks'
              JOIN institution.member m ON m.id = dm.member_id AND m.active AND m.deactivated_at IS NULL LEFT JOIN institution.member_away a ON a.member_id = m.id
             WHERE d.institution_id = CAST(:i AS uuid) AND d.key = :k ORDER BY 2
        """), {"r": rid, "i": iid, "k": now["key"]}).mappings().all() if now["can_give"] else []
        others = svc.execute(text("""
            SELECT key, name FROM institution.department WHERE institution_id = CAST(:i AS uuid) AND removed_at IS NULL AND key <> :k AND 'inst:marketplace' = ANY (opens) ORDER BY name
        """), {"i": iid, "k": now["key"]}).mappings().all() if now["can_move"] else []
        events = svc.execute(text("""
            SELECT e.what, e.section_name AS department, coalesce(o.full_name, o.email) AS owner, coalesce(b.full_name, b.email) AS by, e.reason, e.at
              FROM marketplace.request_section_event e LEFT JOIN institution.member o ON o.id = e.owner_id
              LEFT JOIN institution.member b ON b.id = e.by_member
             WHERE e.request_id = CAST(:r AS uuid) AND e.institution_id = CAST(:i AS uuid) ORDER BY e.id
        """), {"r": rid, "i": iid}).mappings().all()
    return {"department": now, "people": [dict(p) for p in people], "departments": [dict(d) for d in others], "history": [dict(e) for e in events]}


@router.post("/requests/{request_id}")
def step_request(
    request_id: UUID,
    body: Annotated[RequestStep, Body()],
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    """Takes effect at once. After it, the person may no longer see the request."""
    bank(claims)
    try:
        conn.execute(text("SELECT institution.section_act(CAST(:r AS uuid), :w, CAST(:m AS uuid), :d, :why)"),
                     {"r": str(request_id), "w": body.what, "m": str(body.member_id) if body.member_id else None, "d": body.department, "why": body.reason})
        conn.commit()
    except DBAPIError as exc:
        conn.rollback()
        raise _refusal(exc) from exc
    return {"ok": True}
