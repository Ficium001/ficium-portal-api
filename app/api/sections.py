# =============================================================================
# ficium-portal-api — Sections (db/141, add-on SECTIONS)
#
#   Setting up (administrators; the change is approved by a second person)
#   GET  /institution/sections               the set-up, a change that waits, choices
#   POST /institution/sections/preview       where recent requests would go
#   PUT  /institution/sections               ask to change it (policy null: one shared list)
#   GET  /institution/sections/history       every approved version
#
#   Every day (whoever sees the request)
#   GET  /institution/sections/mine          my sections, and who is away
#   PUT  /institution/sections/away          away until a day, or back
#   GET  /institution/sections/requests/{id} who has it, its history, who could have it
#   POST /institution/sections/requests/{id} take, give, put back, move
#   GET  /institution/sections/results       how each section and person does
#
# Setting up needs the add-on. The day-to-day part does not: if the add-on ends, what a
# section already has stays with it.
# =============================================================================
from __future__ import annotations

import json
from collections import Counter
from datetime import date
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core import four_eyes
from ..core.autobid_facts import recent_requests
from ..core.db import service_session
from ..core.net_worth import net_worth_limits, with_limits
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..core.sections import sections_named
from ..deps import current_claims, require_module, tenant_conn

router = APIRouter(prefix="/institution/sections", tags=["sections"])

DAYS = 90
CATEGORY = "sections.policy_set"
_ADD_ON = [Depends(require_module("inst:sections"))]


class Policy(BaseModel):
    """The shape only. institution.section_policy_problem (db/141) checks what is in it."""
    model_config = ConfigDict(extra="forbid")

    sections: list[dict[str, Any]] = Field(..., min_length=1, max_length=20)
    rules: list[dict[str, Any]] = Field(..., max_length=60)
    default: str
    others: str = "all"
    admins: bool = True
    pass_on: str = "heads"
    deals: str = "all"
    hours: dict[str, Any] | None = None


class PreviewBody(BaseModel):
    policy: Policy


class ChangeBody(BaseModel):
    # None: one shared list again.
    policy: Policy | None
    reason: str | None = Field(default=None, max_length=500)


class StepBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    what: Literal["take", "give", "put_back", "move"]
    member_id: UUID | None = None
    section: str | None = Field(default=None, max_length=30)
    reason: str | None = Field(default=None, max_length=300)


class AwayBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # None: me.
    member_id: UUID | None = None
    away: bool
    until: date | None = None
    # Hand my waiting requests to a colleague now.
    pass_on: bool = False


def _iid(claims: dict[str, Any]) -> str:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    return str(iid)


def _is_admin(claims: dict[str, Any]) -> bool:
    return claims.get("user_role", "") in INSTITUTION_ADMIN_ROLES


def _admin(claims: dict[str, Any]) -> None:
    if not _is_admin(claims):
        raise HTTPException(status_code=403, detail="Only an administrator can change sections.")


def _clean(policy: Policy) -> dict[str, Any]:
    doc = policy.model_dump()
    for s in doc["sections"]:
        if isinstance(s.get("name"), str):
            s["name"] = " ".join(s["name"].split())
    return doc


def _check(svc: Session, iid: str, doc: dict[str, Any]) -> None:
    problem = svc.execute(text("SELECT institution.section_policy_problem(CAST(:iid AS uuid), CAST(:p AS jsonb))"),
                          {"iid": iid, "p": json.dumps(doc)}).scalar()
    if problem:
        raise HTTPException(status_code=422, detail=problem)


def _live(svc: Session, iid: str) -> dict[str, Any] | None:
    row = svc.execute(text("""
        SELECT p.version_no, p.policy, p.live_from, k.full_name AS approved_by
          FROM institution.section_policy p LEFT JOIN governance.action a ON a.id = p.via_action_id
          LEFT JOIN institution.member k ON k.id = coalesce(a.checker_id, a.maker_id)
         WHERE p.institution_id = CAST(:iid AS uuid) AND p.is_live
    """), {"iid": iid}).mappings().first()
    return dict(row) if row else None


def _pending(svc: Session, iid: str) -> dict[str, Any] | None:
    row = svc.execute(text("""
        SELECT a.id AS action_id, a.payload ->> 'effect' AS effect, a.payload ->> 'reason' AS reason,
               a.created_at, a.expires_at, m.full_name AS maker_name
          FROM governance.action a LEFT JOIN institution.member m ON m.id = a.maker_id
         WHERE a.institution_id = CAST(:iid AS uuid) AND a.category = :c AND a.status = 'pending' AND a.expires_at > now()
         ORDER BY a.created_at DESC LIMIT 1
    """), {"iid": iid, "c": CATEGORY}).mappings().first()
    return dict(row) if row else None


def _people(svc: Session, iid: str) -> list[dict[str, Any]]:
    """Everyone active at the bank. prices: they can be given requests to answer."""
    return [dict(r) for r in svc.execute(text("""
        SELECT m.id::text AS id, coalesce(m.full_name, m.email) AS name, m.email, coalesce(cg.label, sg.label) AS team,
               (m.is_primary_admin OR coalesce(sg.slug, '') = 'institution_admin') AS is_admin,
               coalesce(m.member_role, '') <> 'viewer' AND (m.is_primary_admin OR coalesce(sg.slug, '') = 'institution_admin'
                 OR coalesce(cg.module_permissions, sg.module_permissions, '{}') && ARRAY['inst:marketplace', '*']) AS prices
          FROM institution.member m LEFT JOIN institution."group" cg ON cg.id = m.custom_group_id
          LEFT JOIN institution.system_group sg ON sg.id = m.group_id
         WHERE m.institution_id = CAST(:iid AS uuid) AND m.active AND m.deactivated_at IS NULL
         ORDER BY 2
    """), {"iid": iid}).mappings().all()]


def readers(svc: Session, iid: str) -> list[dict[str, Any]]:
    """The bank's rules that name a section: automatic offers and credit approval."""
    out: dict[str, dict[str, Any]] = {}
    for r in svc.execute(text("""
        SELECT r.id, r.name, v.predicate, (r.live_version_id = v.id AND NOT r.paused) AS live
          FROM autobid.rule r JOIN autobid.rule_version v ON v.id IN (r.live_version_id, r.current_version_id)
         WHERE r.institution_id = CAST(:iid AS uuid) AND r.status <> 'retired' ORDER BY r.priority, r.name
    """), {"iid": iid}).mappings():
        if named := sections_named(r["predicate"]):
            seen = out.setdefault(str(r["id"]), {"kind": "automatic_offer", "name": r["name"], "live": False, "sections": set()})
            seen["sections"] |= named
            seen["live"] = seen["live"] or bool(r["live"])
    for r in svc.execute(text("""
        SELECT r.id, r.priority, t.name, r.conditions -> 'sections' AS sections
          FROM institution.doa_rule r JOIN institution.approval_template t ON t.id = r.template_id
         WHERE r.institution_id = CAST(:iid AS uuid) AND r.status = 'active' AND jsonb_typeof(r.conditions -> 'sections') = 'array'
         ORDER BY r.priority
    """), {"iid": iid}).mappings():
        if r["sections"]:
            out[str(r["id"])] = {"kind": "approval", "name": f"#{r['priority']} {r['name']}", "live": True, "sections": set(r["sections"])}
    return [{**v, "sections": sorted(v["sections"])} for v in out.values()]


def starter(people: list[dict[str, Any]], me: str, fields: list[dict[str, Any]], limits: list[int]) -> dict[str, Any]:
    """Four usual sections to start from. The person setting up heads each until they choose others."""
    sold = next(f["options"] for f in fields if f["field"] == "product")
    business = [p for p in ("business_loan", "sme_loan") if p in sold]
    prices = [p["id"] for p in people if p["prices"] and not p["is_admin"]]

    def section(key: str, name: str, **over: Any) -> dict[str, Any]:
        return {"key": key, "name": name, "people": [], "heads": [me], "give": "open", "see": "section", "offer": "anyone",
                "auto": True, "tell": "owner", "late": None, **over}

    private = section("private", "Private banking", give="head", see="own", offer="owner", auto=False, tell="heads",
                      late={"hours": 4, "then": None})
    return {
        "sections": [
            section("retail", "Retail", people=prices, give="turn" if prices else "open", late={"hours": 8, "then": None}),
            section("sme", "SME", late={"hours": 8, "then": None}),
            section("corporate", "Corporate", give="head", auto=False, tell="heads", late={"hours": 8, "then": None}),
            private,
        ],
        "rules": [
            *([{"section": "corporate", "when": [{"field": "product", "op": "in", "value": business},
                                                 {"field": "amount", "op": "gte", "value": 10_000_000}]},
               {"section": "sme", "when": [{"field": "product", "op": "in", "value": business}]}] if business else []),
            {"section": "private", "when": [{"field": "net_worth", "op": "gte", "value": next((x for x in limits if x >= 10_000_000), limits[-1])}]},
        ],
        "default": "retail", "others": "all", "admins": True, "pass_on": "heads", "deals": "all",
        "hours": {"days": [1, 2, 3, 4, 5], "from": "08:30", "to": "16:30", "closed": []},
    }


def preview(svc: Session, iid: str, doc: dict[str, Any], ids: list[str]) -> dict[str, Any]:
    """Where recent requests would go. `ids` are the ones the signed-in person can see. Nothing changes."""
    rows = svc.execute(text("""
        SELECT r.id, p.label AS product_label, r.amount, r.currency, r.created_at, q.section_name AS was,
               institution.route_request(CAST(:doc AS jsonb), institution.routing_facts(CAST(:iid AS uuid), r.id)) AS now
          FROM unnest(CAST(:ids AS uuid[])) WITH ORDINALITY x(id, n)
          JOIN marketplace.request r ON r.id = x.id JOIN catalog.product p ON p.id = r.product_id
          LEFT JOIN marketplace.request_section q ON q.request_id = r.id AND q.institution_id = CAST(:iid AS uuid)
         ORDER BY x.n
    """), {"iid": iid, "doc": json.dumps(doc), "ids": ids}).mappings().all() if ids else []
    names = {s["key"]: s["name"] for s in doc["sections"]}
    count = Counter(r["now"]["section"] for r in rows)
    by_rule = Counter(r["now"]["rule"] for r in rows)
    shown: Counter[str] = Counter()
    sample = []
    for r in rows:
        shown[r["now"]["section"]] += 1
        if shown[r["now"]["section"]] <= 4:
            sample.append({"request_id": str(r["id"]), "product_label": r["product_label"], "amount": r["amount"], "currency": r["currency"],
                           "was": r["was"], "section": names[r["now"]["section"]], "rule": r["now"]["rule"], "met": r["now"]["met"]})
    inside = {m for s in doc["sections"] for m in s["people"] + s["heads"]}
    return {
        "days": DAYS, "requests_checked": len(rows),
        "sections": [{"key": k, "name": n, "count": count.get(k, 0)} for k, n in names.items()],
        "rules": [by_rule.get(i + 1, 0) for i in range(len(doc["rules"]))],
        "sample": sample[:30],
        # They price offers today, and would be in no section.
        "left_out": [p["name"] for p in _people(svc, iid) if p["prices"] and not p["is_admin"] and p["id"] not in inside],
    }


def _effect(seen: dict[str, Any], doc: dict[str, Any], rules: list[dict[str, Any]]) -> str:
    """What the approver reads: where requests go, who is left out, which rules stop working."""
    out = []
    if seen["requests_checked"]:
        out.append(f"Of {seen['requests_checked']} requests in the last {seen['days']} days: "
                   + ", ".join(f"{s['name']} {s['count']}" for s in seen["sections"]) + ".")
    if seen["left_out"]:
        sees = {"all": "still see every request", "default": "see the default section only", "none": "see no request"}[doc["others"]]
        some = ", ".join(seen["left_out"][:10]) + (f" and {len(seen['left_out']) - 10} more" if len(seen["left_out"]) > 10 else "")
        out.append(f"In no section, so they {sees}: {some}.")
    keys = {s["key"] for s in doc["sections"]}
    out += [f"{r['name']} names a section that will no longer exist." for r in rules if set(r["sections"]) - keys]
    return " ".join(out)


# ── Setting up ───────────────────────────────────────────────────────────────


@router.get("", dependencies=_ADD_ON)
def get_sections(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    iid = _iid(claims)
    _admin(claims)
    with service_session() as svc:
        live = _live(svc, iid)
        people = _people(svc, iid)
        me = str(claims.get("member_id"))
        fields = svc.execute(text("SELECT institution.routing_fields(CAST(:iid AS uuid))"), {"iid": iid}).scalar() or []
        limits = net_worth_limits(svc, iid)
        return {
            "live": live if live and live["policy"] else None,
            "ever_set": live is not None,
            "pending": _pending(svc, iid),
            "fields": with_limits(fields, limits),
            "people": people,
            "starter": starter(people, me, fields, limits),
            "used_by": readers(svc, iid),
        }


@router.get("/history", dependencies=_ADD_ON)
def sections_history(claims: dict[str, Any] = Depends(current_claims)) -> list[dict[str, Any]]:
    iid = _iid(claims)
    _admin(claims)
    with service_session() as svc:
        rows = svc.execute(text("""
            SELECT p.version_no, p.is_live, p.live_from, p.live_until, p.policy IS NULL AS shared_list, a.change -> 'rows' AS changes,
                   m.full_name AS asked_by, k.full_name AS approved_by
              FROM institution.section_policy p LEFT JOIN governance.action a ON a.id = p.via_action_id
              LEFT JOIN institution.member m ON m.id = a.maker_id LEFT JOIN institution.member k ON k.id = a.checker_id
             WHERE p.institution_id = CAST(:iid AS uuid) ORDER BY p.version_no DESC LIMIT 100
        """), {"iid": iid}).mappings().all()
    return [dict(r) for r in rows]


@router.post("/preview", dependencies=_ADD_ON)
def preview_sections(
    body: Annotated[PreviewBody, Body()],
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    iid = _iid(claims)
    _admin(claims)
    doc = _clean(body.policy)
    ids = recent_requests(conn, DAYS, 500)
    with service_session() as svc:
        _check(svc, iid, doc)
        return preview(svc, iid, doc, ids)


@router.put("", dependencies=_ADD_ON)
def set_sections(
    body: Annotated[ChangeBody, Body()],
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    iid = _iid(claims)
    _admin(claims)
    doc = _clean(body.policy) if body.policy else None
    ids = recent_requests(conn, DAYS, 500)
    with service_session() as svc:
        live = _live(svc, iid) or {"version_no": 0, "policy": None}
        if _pending(svc, iid):
            raise HTTPException(status_code=409, detail="A change to your sections already waits for approval.")
        if doc == live["policy"]:
            raise HTTPException(status_code=409, detail="Nothing changed." if doc else "You already use one shared list.")
        rules = readers(svc, iid)
        if doc:
            _check(svc, iid, doc)
            effect = _effect(preview(svc, iid, doc, ids), doc, rules)
        else:
            effect = "Everyone who works on requests sees all of them, private clients included."
    reason = (body.reason or "").strip()
    payload = {"policy": doc, "based_on": live["version_no"], **({"effect": effect} if effect else {}), **({"reason": reason} if reason else {})}
    asked = four_eyes.submit(conn, CATEGORY, "sections", None, payload)
    conn.commit()
    return {"pending": not asked.executed, "status": asked.status, "action_id": asked.action_id}


# ── Every day ────────────────────────────────────────────────────────────────


def _refusal(exc: DBAPIError) -> HTTPException:
    said = str(getattr(exc, "orig", exc)).split("\n")[0]
    if "SECTION_NOT_FOUND" in said:
        return HTTPException(status_code=404, detail="Request not found.")
    if "SECTION_REFUSED: " in said:
        return HTTPException(status_code=409, detail=said.split("SECTION_REFUSED: ", 1)[1])
    raise exc


_AWAY = "(a.member_id IS NOT NULL AND (a.until IS NULL OR a.until >= (now() AT TIME ZONE i.timezone)::date))"


def _staff(svc: Session, iid: str, section: dict[str, Any], request_id: str | None = None) -> list[dict[str, Any]]:
    """The people of a section: how many requests wait for each, who is away, and who can take this one."""
    # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL; values are bound)
    rows = svc.execute(text(f"""
        SELECT m.id::text AS id, coalesce(m.full_name, m.email) AS name, {_AWAY} AS away, a.until,
               (SELECT count(*) FROM marketplace.request_section q JOIN marketplace.request r ON r.id = q.request_id
                 WHERE q.owner_id = m.id AND q.offered_at IS NULL AND q.declined_at IS NULL AND r.status = 'bidding'
                   AND r.bid_window_closes_at > now()) AS waiting,
               CASE WHEN CAST(:rid AS uuid) IS NOT NULL THEN institution.can_look_after(m.id, CAST(:rid AS uuid)) END AS can
          FROM institution.member m JOIN institution.institution i ON i.id = m.institution_id
          LEFT JOIN institution.member_away a ON a.member_id = m.id
         WHERE m.institution_id = CAST(:iid AS uuid) AND m.id::text = ANY (:ids) AND m.active AND m.deactivated_at IS NULL
         ORDER BY 2
    """), {"iid": iid, "rid": request_id, "ids": [*section["people"], *section["heads"]]}).mappings().all()
    return [{**r, "head": r["id"] in section["heads"]} for r in rows]


@router.get("/mine")
def my_sections(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    """on: this bank uses sections. Heads and administrators also see the people of their sections."""
    iid, me = _iid(claims), str(claims.get("member_id"))
    with service_session() as svc:
        policy = svc.execute(text("SELECT institution.live_section_policy(CAST(:iid AS uuid))"), {"iid": iid}).scalar()
        if not policy:
            return {"on": False, "sections": [], "me": None}
        out = []
        for s in policy["sections"]:
            head = me in s["heads"] or (_is_admin(claims) and policy["admins"])
            member = me in s["people"] or me in s["heads"]
            if member or head:
                out.append({"key": s["key"], "name": s["name"], "member": member, "head": head, "give": s["give"],
                            "people": _staff(svc, iid, s) if head else []})
        # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL; values are bound)
        mine = svc.execute(text(f"""
            SELECT {_AWAY} AS away, a.until FROM institution.member m JOIN institution.institution i ON i.id = m.institution_id
              LEFT JOIN institution.member_away a ON a.member_id = m.id WHERE m.id::text = :me
        """), {"me": me}).mappings().first()
    return {"on": True, "sections": out, "me": dict(mine) if mine and any(s["member"] for s in out) else None}


@router.put("/away")
def set_away(
    body: Annotated[AwayBody, Body()],
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    _iid(claims)
    try:
        moved = conn.execute(text("SELECT institution.set_member_away(CAST(:m AS uuid), :away, :until, :pass_on)"),
                             {"m": str(body.member_id or claims.get("member_id")), "away": body.away, "until": body.until, "pass_on": body.pass_on}).scalar()
        conn.commit()
    except DBAPIError as exc:
        conn.rollback()
        raise _refusal(exc) from exc
    return {"ok": True, "passed_on": moved or 0}


@router.get("/requests/{request_id}")
def request_in_section(
    request_id: UUID,
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    iid, rid = _iid(claims), str(request_id)
    if not conn.execute(text("SELECT institution.sees_request(CAST(:r AS uuid))"), {"r": rid}).scalar():
        raise HTTPException(status_code=404, detail="Request not found.")
    with service_session() as svc:
        now = svc.execute(text("SELECT institution.request_section(CAST(:i AS uuid), CAST(:m AS uuid), CAST(:r AS uuid))"),
                          {"i": iid, "m": claims.get("member_id"), "r": rid}).scalar()
        if now is None:
            return {"section": None, "people": [], "sections": [], "history": []}
        policy: dict[str, Any] = svc.execute(text("SELECT institution.live_section_policy(CAST(:i AS uuid))"), {"i": iid}).scalar() or {}
        here = next((s for s in policy["sections"] if s["key"] == now["key"]), None)
        events = svc.execute(text("""
            SELECT e.what, e.section_name, coalesce(o.full_name, o.email) AS owner, coalesce(b.full_name, b.email) AS by, e.reason, e.at
              FROM marketplace.request_section_event e LEFT JOIN institution.member o ON o.id = e.owner_id
              LEFT JOIN institution.member b ON b.id = e.by_member
             WHERE e.request_id = CAST(:r AS uuid) AND e.institution_id = CAST(:i AS uuid) ORDER BY e.id
        """), {"r": rid, "i": iid}).mappings().all()
        return {
            "section": now,
            "people": _staff(svc, iid, here, rid) if here and now["can_give"] else [],
            "sections": [{"key": s["key"], "name": s["name"]} for s in policy["sections"] if s["key"] != now["key"]] if now["can_move"] else [],
            "history": [dict(e) for e in events],
        }


@router.post("/requests/{request_id}")
def step_request(
    request_id: UUID,
    body: Annotated[StepBody, Body()],
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    """Takes effect at once. After it, the person may no longer see the request."""
    _iid(claims)
    try:
        conn.execute(text("SELECT institution.section_act(CAST(:r AS uuid), :w, CAST(:m AS uuid), :s, :why)"),
                     {"r": str(request_id), "w": body.what, "m": str(body.member_id) if body.member_id else None, "s": body.section, "why": body.reason})
        conn.commit()
    except DBAPIError as exc:
        conn.rollback()
        raise _refusal(exc) from exc
    return {"ok": True}


_RESULT = """
           count(*) AS received, count(q.offered_at) AS offered, count(q.declined_at) AS declined, count(*) FILTER (WHERE w.won) AS won,
           count(*) FILTER (WHERE q.late_told_at IS NOT NULL) AS late,
           count(*) FILTER (WHERE q.offered_at IS NULL AND q.declined_at IS NULL AND r.status = 'bidding' AND r.bid_window_closes_at > now()) AS waiting,
           round((percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM q.offered_at - q.placed_at)) / 3600)::numeric, 1) AS hours_to_offer
      FROM marketplace.request_section q JOIN marketplace.request r ON r.id = q.request_id
      CROSS JOIN LATERAL (SELECT EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = q.request_id
                                            AND b.institution_id = q.institution_id AND b.status = 'accepted') AS won) w
"""


@router.get("/results")
def section_results(
    days: int = Query(default=30, ge=1, le=365),
    claims: dict[str, Any] = Depends(current_claims),
) -> dict[str, Any]:
    """For heads (their sections) and administrators who see every section."""
    iid, me = _iid(claims), str(claims.get("member_id"))
    with service_session() as svc:
        policy = svc.execute(text("SELECT institution.live_section_policy(CAST(:i AS uuid))"), {"i": iid}).scalar()
        if not policy:
            return {"days": days, "sections": []}
        every = _is_admin(claims) and policy["admins"]
        keys = [s["key"] for s in policy["sections"] if every or me in s["heads"]]
        if not keys:
            raise HTTPException(status_code=403, detail="Only heads of section and administrators see this.")
        of = {"i": iid, "k": keys, "d": days}
        where = " WHERE q.institution_id = CAST(:i AS uuid) AND q.section_key = ANY (:k) AND q.placed_at > now() - make_interval(days => :d) "
        # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL; values are bound)
        sections = svc.execute(text("SELECT q.section_key AS key, " + _RESULT + where + "GROUP BY 1"), of).mappings().all()
        # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL; values are bound)
        people = svc.execute(text("SELECT q.section_key AS key, coalesce(m.full_name, m.email) AS name, " + _RESULT
                                  + " LEFT JOIN institution.member m ON m.id = q.owner_id" + where + "GROUP BY 1, 2 ORDER BY 2 NULLS LAST"), of).mappings().all()
    by_key = {r["key"]: dict(r) for r in sections}
    empty = {"received": 0, "offered": 0, "declined": 0, "won": 0, "late": 0, "waiting": 0, "hours_to_offer": None}
    return {"days": days, "sections": [
        {**empty, **by_key.get(s["key"], {}), "key": s["key"], "name": s["name"], "people": [dict(p) for p in people if p["key"] == s["key"]]}
        for s in policy["sections"] if s["key"] in keys]}
