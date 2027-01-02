# =============================================================================
# ficium-portal-api — Where new requests go (db/150, add-on "Work sharing")
#
#   GET  /institution/work           the rules, a change that waits, what a rule can be written on
#   POST /institution/work/preview   where recent requests would go
#   PUT  /institution/work           ask to change them (requests null: one shared list)
#   GET  /institution/work/history   every approved version
#
# For administrators; a second one approves. Who is in a department, and how it shares what it gets, is
# departments.py. Which department does each step of a deal is part of the workflow: pipeline_templates.py.
# If the add-on ends, what a department already has stays with it, and new requests go to the shared list.
# =============================================================================
# ruff: noqa: E501  (SQL reads better on one line)
from __future__ import annotations

import json
from collections import Counter
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core import four_eyes
from ..core.autobid_facts import recent_requests
from ..core.db import service_session
from ..core.departments import departments_named, refusal, that_take_requests
from ..core.net_worth import net_worth_limits, with_limits
from ..deps import current_claims, require_module, tenant_conn
from .departments import admin_only, bank, history_of, pending

router = APIRouter(prefix="/institution/work", tags=["departments"],
                   dependencies=[Depends(require_module("inst:departments")), Depends(admin_only)])

DAYS = 90
CATEGORY = "work.policy_set"


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    department: str
    when: list[dict[str, Any]] = Field(max_length=12)


class Requests(BaseModel):
    """The shape only. institution.work_policy_problem (db/150) checks what is in it."""
    model_config = ConfigDict(extra="forbid")

    rules: list[Rule] = Field(max_length=60)
    default: str
    hours: bool = True                 # clocks run in the bank's working hours (db/145), or day and night


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requests: Requests | None          # None: one shared list
    holders: bool = True               # who has a case may pass it on
    admins: bool = True                # administrators see every case


class PreviewBody(BaseModel):
    requests: Requests


class ChangeBody(BaseModel):
    policy: Policy
    reason: str | None = Field(default=None, max_length=500)


def _check(svc: Session, iid: str, policy: dict[str, Any]) -> None:
    problem = svc.execute(text("SELECT institution.work_policy_problem(CAST(:iid AS uuid), CAST(:p AS jsonb))"),
                          {"iid": iid, "p": json.dumps(policy)}).scalar()
    if problem:
        raise HTTPException(status_code=422, detail=problem)


def _rules(svc: Session, iid: str) -> dict[str, Any]:
    found: dict[str, Any] = svc.execute(text("SELECT institution.work_rules(CAST(:iid AS uuid))"), {"iid": iid}).scalar() or {}
    return found


def preview(svc: Session, iid: str, doc: dict[str, Any], ids: list[str]) -> dict[str, Any]:
    """Where recent requests would go. `ids` are the ones the signed-in person can see. Nothing changes."""
    names = that_take_requests(svc, iid)
    rows = svc.execute(text("""
        SELECT r.id, p.label AS product_label, r.amount, r.currency, r.created_at, q.section_name AS was,
               institution.route_request(CAST(:doc AS jsonb), institution.routing_facts(CAST(:iid AS uuid), r.id)) AS now
          FROM unnest(CAST(:ids AS uuid[])) WITH ORDINALITY x(id, n)
          JOIN marketplace.request r ON r.id = x.id JOIN catalog.product p ON p.id = r.product_id
          LEFT JOIN marketplace.request_section q ON q.request_id = r.id AND q.institution_id = CAST(:iid AS uuid)
         ORDER BY x.n
    """), {"iid": iid, "doc": json.dumps(doc), "ids": ids}).mappings().all() if ids else []
    count = Counter(r["now"]["department"] for r in rows)
    by_rule = Counter(r["now"]["rule"] for r in rows)
    shown: Counter[str] = Counter()
    sample = []
    for r in rows:
        to = r["now"]["department"]
        shown[to] += 1
        if shown[to] <= 4:
            sample.append({"request_id": str(r["id"]), "product_label": r["product_label"], "amount": r["amount"], "currency": r["currency"],
                           "was": r["was"], "department": names.get(to, to), "rule": r["now"]["rule"], "met": r["now"]["met"]})
    used = {doc["default"], *(r["department"] for r in doc["rules"])}
    return {"days": DAYS, "requests_checked": len(rows),
            "departments": [{"key": k, "name": n, "count": count.get(k, 0)} for k, n in names.items() if k in used],
            "rules": [by_rule.get(i + 1, 0) for i in range(len(doc["rules"]))], "sample": sample[:30]}


def readers(svc: Session, iid: str) -> list[dict[str, Any]]:
    """Automatic offer rules and credit approval rules written on a department."""
    out: dict[str, dict[str, Any]] = {}
    for r in svc.execute(text("""
        SELECT r.id, r.name, v.predicate, r.live_version_id = v.id AND NOT r.paused AS live
          FROM autobid.rule r JOIN autobid.rule_version v ON v.id IN (r.live_version_id, r.current_version_id)
         WHERE r.institution_id = CAST(:iid AS uuid) AND r.status <> 'retired' ORDER BY r.priority
    """), {"iid": iid}).mappings():
        if named := departments_named(r["predicate"]):
            seen = out.setdefault(str(r["id"]), {"kind": "automatic_offer", "name": r["name"], "live": False, "departments": set()})
            seen["departments"] |= named
            seen["live"] = seen["live"] or bool(r["live"])
    for r in svc.execute(text("""
        SELECT r.id, r.priority, t.name, r.conditions -> 'departments' AS departments
          FROM institution.doa_rule r JOIN institution.approval_template t ON t.id = r.template_id
         WHERE r.institution_id = CAST(:iid AS uuid) AND r.status = 'active' AND jsonb_typeof(r.conditions -> 'departments') = 'array'
         ORDER BY r.priority
    """), {"iid": iid}).mappings():
        if r["departments"]:
            out[str(r["id"])] = {"kind": "approval", "name": f"#{r['priority']} {r['name']}", "live": True, "departments": set(r["departments"])}
    return [{**v, "departments": sorted(v["departments"])} for v in out.values()]


@router.get("")
def get_work(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    iid = bank(claims)
    with service_session() as svc:
        live = svc.execute(text("""
            SELECT p.version_no, p.live_from, k.full_name AS approved_by FROM institution.work_policy p LEFT JOIN governance.action a ON a.id = p.via_action_id
              LEFT JOIN institution.member k ON k.id = coalesce(a.checker_id, a.maker_id) WHERE p.institution_id = CAST(:iid AS uuid) AND p.is_live
        """), {"iid": iid}).mappings().first()
        fields = svc.execute(text("SELECT institution.routing_fields(CAST(:iid AS uuid))"), {"iid": iid}).scalar() or []
        return {"policy": _rules(svc, iid), "live": dict(live) if live else None, "pending": pending(svc, iid, CATEGORY),
                "departments": [{"key": k, "name": n} for k, n in that_take_requests(svc, iid).items()],
                "fields": with_limits(fields, net_worth_limits(svc, iid)), "used_by": readers(svc, iid)}


@router.get("/history")
def work_history(claims: dict[str, Any] = Depends(current_claims)) -> list[dict[str, Any]]:
    with service_session() as svc:
        return history_of(svc, bank(claims), [CATEGORY])


@router.post("/preview")
def preview_work(
    body: Annotated[PreviewBody, Body()],
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    iid, doc = bank(claims), body.requests.model_dump()
    ids = recent_requests(conn, DAYS, 500)
    with service_session() as svc:
        _check(svc, iid, {"requests": doc, "holders": True, "admins": True})
        return preview(svc, iid, doc, ids)


@router.put("")
def set_work(
    body: Annotated[ChangeBody, Body()],
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    iid, policy = bank(claims), body.policy.model_dump()
    ids = recent_requests(conn, DAYS, 500)
    effect = None
    with service_session() as svc:
        if policy == _rules(svc, iid):
            raise HTTPException(status_code=409, detail="Nothing changed.")
        _check(svc, iid, policy)
        if policy["requests"]:
            seen = preview(svc, iid, policy["requests"], ids)
            if seen["requests_checked"]:
                effect = (f"Of {seen['requests_checked']} requests in the last {DAYS} days: "
                          + ", ".join(f"{d['name']} {d['count']}" for d in seen["departments"]) + ".")
    reason = (body.reason or "").strip()
    try:
        asked = four_eyes.submit(conn, CATEGORY, "work", None,
                                 {"policy": policy, **({"effect": effect} if effect else {}), **({"reason": reason} if reason else {})})
        conn.commit()
    except DBAPIError as exc:
        conn.rollback()
        raise refusal(exc) from exc
    return {"pending": not asked.executed, "status": asked.status, "action_id": asked.action_id}
