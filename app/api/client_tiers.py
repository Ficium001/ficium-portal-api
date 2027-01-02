# =============================================================================
# ficium-portal-api — Client tiers (Setup › Client tiers, db/140)
#
#   GET  /institution/client-tiers           the bank's tiers, a change that waits,
#                                            what it can sort by, a starting point
#   POST /institution/client-tiers/preview   where recent clients would land
#   PUT  /institution/client-tiers           ask to change them (admin; four-eyes)
#   GET  /institution/client-tiers/history   every approved version
#
# A bank names its tiers and says who belongs in each. One approved change moves
# automatic offers, credit approvals, reports and the bank API together, so the
# request tells the approver what it does: where recent clients would land, and
# which rules read the tiers.
# =============================================================================
from __future__ import annotations

import json
from collections import Counter
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core import four_eyes
from ..core.autobid_facts import recent_requests
from ..core.client_tiers import CREDIT_PRODUCTS, bank_tiers, starter, tiers_named
from ..core.db import service_session
from ..core.departments import that_take_requests
from ..core.net_worth import net_worth_limits, unknown_net_worth, with_limits
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, tenant_conn

router = APIRouter(prefix="/institution/client-tiers", tags=["products"])

DAYS = 90
CATEGORY = "product.client_tiers_set"


class Policy(BaseModel):
    """The shape only. institution.client_tiers_problem (db/140) checks what is in it."""
    model_config = ConfigDict(extra="forbid")

    tiers: list[dict[str, Any]] = Field(..., min_length=1, max_length=6)
    criteria: list[dict[str, Any]] = Field(..., min_length=1, max_length=7)


class PreviewBody(BaseModel):
    policy: Policy


class ChangeBody(BaseModel):
    # None: go back to Ficium's tier.
    policy: Policy | None
    reason: str | None = Field(default=None, max_length=500)


def _iid(claims: dict[str, Any]) -> str:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    return str(iid)


def _clean(policy: Policy) -> dict[str, Any]:
    doc = policy.model_dump()
    for t in doc["tiers"]:
        if isinstance(t.get("name"), str):
            t["name"] = " ".join(t["name"].split())
    return doc


def _check(svc: Session, iid: str, doc: dict[str, Any]) -> None:
    problem = svc.execute(text("SELECT institution.client_tiers_problem(CAST(:p AS jsonb))"),
                          {"p": json.dumps(doc)}).scalar() or unknown_net_worth(svc, iid, doc)
    if problem:
        raise HTTPException(status_code=422, detail=problem)


def _pending(svc: Session, iid: str) -> dict[str, Any] | None:
    row = svc.execute(text("""
        SELECT a.id AS action_id, a.payload -> 'policy' AS policy, a.payload ->> 'effect' AS effect,
               a.payload ->> 'reason' AS reason, a.created_at, a.expires_at, m.full_name AS maker_name
          FROM governance.action a LEFT JOIN institution.member m ON m.id = a.maker_id
         WHERE a.institution_id = CAST(:iid AS uuid) AND a.category = :c AND a.status = 'pending' AND a.expires_at > now()
         ORDER BY a.created_at DESC LIMIT 1
    """), {"iid": iid, "c": CATEGORY}).mappings().first()
    return dict(row) if row else None


def readers(svc: Session, iid: str) -> list[dict[str, Any]]:
    """The bank's rules that name a tier: automatic offers in use or being written, and approval rules."""
    offers = svc.execute(text("""
        SELECT r.id, r.name, v.predicate, v.action,
               (r.live_version_id = v.id AND NOT r.paused) AS live
          FROM autobid.rule r JOIN autobid.rule_version v ON v.id IN (r.live_version_id, r.current_version_id)
         WHERE r.institution_id = CAST(:iid AS uuid) AND r.status <> 'retired'
         ORDER BY r.priority, r.name, live DESC NULLS LAST
    """), {"iid": iid}).mappings().all()
    out: dict[str, dict[str, Any]] = {}
    for r in offers:
        if named := tiers_named(r["predicate"], r["action"]):
            seen = out.setdefault(str(r["id"]), {"kind": "automatic_offer", "name": r["name"], "live": bool(r["live"]), "tiers": set()})
            seen["tiers"] |= named
    approvals = svc.execute(text("""
        SELECT r.id, r.priority, t.name, r.conditions -> 'risk_tiers' AS tiers
          FROM institution.doa_rule r JOIN institution.approval_template t ON t.id = r.template_id
         WHERE r.institution_id = CAST(:iid AS uuid) AND r.status = 'active'
           AND jsonb_typeof(r.conditions -> 'risk_tiers') = 'array' AND r.conditions -> 'risk_tiers' <> '[]'
         ORDER BY r.priority
    """), {"iid": iid}).mappings().all()
    for r in approvals:
        out[str(r["id"])] = {"kind": "approval", "name": f"#{r['priority']} {r['name']}", "live": True, "tiers": set(r["tiers"])}
    # Which department a request goes to can depend on the tier too (db/150).
    rules = svc.execute(text("SELECT institution.work_rules(CAST(:iid AS uuid)) -> 'requests' -> 'rules'"), {"iid": iid}).scalar() or []
    names = that_take_requests(svc, iid) if rules else {}
    for i, rule in enumerate(rules, 1):
        if named := {t for c in rule["when"] if c["field"] == "tier" for t in c["value"]}:
            out[f"rule{i}"] = {"kind": "routing", "name": f"#{i} to {names.get(rule['department'], rule['department'])}", "live": True, "tiers": named}
    return [{**v, "tiers": sorted(v["tiers"])} for v in out.values()]


def preview(svc: Session, iid: str, doc: dict[str, Any], ids: list[str]) -> dict[str, Any]:
    """Where recent clients would land. `ids` are the requests the signed-in person can see, so only
    those are counted. Nothing is changed."""
    products = sorted({p for g in doc["criteria"] for p in g["products"]})
    rows = svc.execute(text("""
        SELECT r.id, coalesce(r.params ->> 'app_product_type', integration.app_type_for_product(p.code)) AS product,
               p.label AS product_label, r.amount, r.currency, r.term_months, r.created_at,
               institution.client_tier(CAST(:iid AS uuid), r.id) AS was,
               institution.classify_client(CAST(:doc AS jsonb),
                 coalesce(r.params ->> 'app_product_type', integration.app_type_for_product(p.code)),
                 institution.request_facts(CAST(:iid AS uuid), r.id)) AS now
          FROM unnest(CAST(:ids AS uuid[])) WITH ORDINALITY x(id, n)
          JOIN marketplace.request r ON r.id = x.id JOIN catalog.product p ON p.id = r.product_id
         WHERE coalesce(r.params ->> 'app_product_type', integration.app_type_for_product(p.code)) = ANY (CAST(:products AS text[]))
         ORDER BY x.n
    """), {"iid": iid, "doc": json.dumps(doc), "ids": ids, "products": products}).mappings().all() if ids else []
    count = Counter(r["now"]["code"] for r in rows)
    # One of each tier first, so a short list still shows who lands where.
    seen: Counter[Any] = Counter()
    ranked = []
    for r in rows:
        ranked.append((seen[r["now"]["code"]], r))
        seen[r["now"]["code"]] += 1
    sample = [r for n, r in sorted(ranked, key=lambda x: x[0]) if n < 5][:20]
    return {
        "days": DAYS,
        "requests_checked": len(rows),
        "tiers": [{**t, "count": count.get(t["code"], 0)} for t in doc["tiers"]],
        "unclassified": count.get(None, 0),
        "sample": [{
            "request_id": str(r["id"]), "product": r["product"], "product_label": r["product_label"], "amount": r["amount"],
            "currency": r["currency"], "term_months": r["term_months"], "created_at": r["created_at"],
            "was": {k: r["was"][k] for k in ("source", "code", "name")}, "now": r["now"],
        } for r in sample],
    }


def _effect(seen: dict[str, Any] | None, rules: list[dict[str, Any]], codes: list[str]) -> str:
    """What the approver reads: where clients land, and which rules change meaning."""
    out = []
    if seen and seen["requests_checked"]:
        lands = [f"{t['name']} {t['count']}" for t in seen["tiers"]] + [f"in no tier {seen['unclassified']}"]
        out.append(f"Of {seen['requests_checked']} requests in the last {seen['days']} days: {', '.join(lands)}.")
    elif seen:
        out.append(f"No request for these products in the last {seen['days']} days to try it on.")
    for kind, said in (("automatic_offer", "Automatic offer rules that name tiers and will read these"),
                       ("approval", "Credit approval rules that name tiers and will read these"),
                       ("routing", "Section rules that name tiers and will read these")):
        if names := [r["name"] for r in rules if r["kind"] == kind]:
            out.append(f"{said}: {', '.join(names)}.")
    for r in rules:
        if gone := sorted(set(r["tiers"]) - set(codes)):
            out.append(f"{r['name']} names tier {' and '.join(gone)}, which will no longer exist.")
    return " ".join(out)


@router.get("")
def get_client_tiers(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    iid = _iid(claims)
    with service_session() as svc:
        now = bank_tiers(svc, iid)
        sold = [r[0] for r in svc.execute(text("""
            SELECT DISTINCT integration.app_type_for_product(p.code) FROM institution.product_config pc
              JOIN catalog.product p ON p.id = pc.product_id
             WHERE pc.institution_id = CAST(:iid AS uuid) AND pc.enabled
        """), {"iid": iid}).fetchall()]
        live = svc.execute(text("""
            SELECT t.version_no, t.policy, t.live_from, k.full_name AS approved_by
              FROM institution.client_tiers t LEFT JOIN governance.action a ON a.id = t.via_action_id
              LEFT JOIN institution.member k ON k.id = coalesce(a.checker_id, a.maker_id)
             WHERE t.institution_id = CAST(:iid AS uuid) AND t.is_live
        """), {"iid": iid}).mappings().first()
        fields = svc.execute(text("SELECT institution.client_tier_fields()")).scalar() or []
        return {
            "live": dict(live) if live and now.policy else None,
            "ever_set": now.version_no is not None,
            "pending": _pending(svc, iid),
            "can_change": claims.get("user_role", "") in INSTITUTION_ADMIN_ROLES,
            "fields": with_limits(fields, net_worth_limits(svc, iid)),
            "products": [p for p in CREDIT_PRODUCTS if p in sold],
            "starter": starter(sold),
            "used_by": readers(svc, iid),
        }


@router.get("/history")
def client_tiers_history(claims: dict[str, Any] = Depends(current_claims)) -> list[dict[str, Any]]:
    iid = _iid(claims)
    with service_session() as svc:
        rows = svc.execute(text("""
            SELECT t.version_no, t.policy, t.is_live, t.live_from, t.live_until, a.payload ->> 'reason' AS reason,
                   m.full_name AS asked_by, k.full_name AS approved_by
              FROM institution.client_tiers t LEFT JOIN governance.action a ON a.id = t.via_action_id
              LEFT JOIN institution.member m ON m.id = a.maker_id LEFT JOIN institution.member k ON k.id = a.checker_id
             WHERE t.institution_id = CAST(:iid AS uuid) ORDER BY t.version_no DESC LIMIT 100
        """), {"iid": iid}).mappings().all()
    return [dict(r) for r in rows]


@router.post("/preview")
def preview_client_tiers(
    body: Annotated[PreviewBody, Body()],
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    iid = _iid(claims)
    doc = _clean(body.policy)
    seen = recent_requests(conn, DAYS, 1000)
    with service_session() as svc:
        _check(svc, iid, doc)
        return {**preview(svc, iid, doc, seen), "used_by": readers(svc, iid)}


@router.put("")
def set_client_tiers(
    body: Annotated[ChangeBody, Body()],
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    """Ask to change the bank's tiers. Offers already made keep the tier they were made under."""
    iid = _iid(claims)
    if claims.get("user_role", "") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Only an administrator can change client tiers.")
    doc = _clean(body.policy) if body.policy else None
    seen = recent_requests(conn, DAYS, 1000)
    with service_session() as svc:
        now = bank_tiers(svc, iid)
        if _pending(svc, iid):
            raise HTTPException(status_code=409, detail="A change to your tiers already waits for approval.")
        if doc == now.policy:
            raise HTTPException(status_code=409, detail="Nothing changed." if doc else "You already use Ficium's tier.")
        if doc:
            _check(svc, iid, doc)
        rules = readers(svc, iid)
        codes = [t["code"] for t in doc["tiers"]] if doc else list("ABCD")
        effect = _effect(preview(svc, iid, doc, seen) if doc else None, rules, codes)
    payload = {"policy": doc, "based_on": now.version_no or 0,
               **({"effect": effect} if effect else {}),
               **({"reason": body.reason.strip()} if body.reason and body.reason.strip() else {})}
    asked = four_eyes.submit(conn, CATEGORY, "client_tiers", None, payload)
    conn.commit()
    return {"pending": not asked.executed, "status": asked.status, "action_id": asked.action_id}
