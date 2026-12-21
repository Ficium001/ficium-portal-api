# =============================================================================
# ficium-portal-api — Reference rates (Setup › Products)
#
#   GET /institution/reference-rates                  the bank's current rates
#   GET /institution/reference-rates/{code}/history   every approved change
#   PUT /institution/reference-rates/{code}           ask to add or change one
#                                                     (admin; four-eyes, db/108)
#
# A reference rate is the base an autobid rule can price from ("KEY_RATE + 1.75").
# One approved change reprices every rule that uses it, so a change is a policy
# change: it goes through governance.submit like product limits do, and the
# request lists, for the checker, every active rule it would push outside the
# bank's product limits.
#
# Rates are % a year here (4.5 = 4.5 %), as autobid rules write them.
# =============================================================================
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Path
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core.autobid_engine import reference_rates
from ..core.autobid_rules import REFERENCE_CODE, action_rates_pct, rule_products
from ..core.db import service_session
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, tenant_conn

router = APIRouter(prefix="/institution/reference-rates", tags=["products"])

_CODE = Path(..., min_length=2, max_length=24, pattern=f"^{REFERENCE_CODE.pattern}$")


class ReferenceRateInput(BaseModel):
    label: str = Field(..., min_length=2, max_length=80)
    rate_pct: Decimal = Field(..., ge=0, le=100, max_digits=7, decimal_places=4)
    is_active: bool = True


def _iid(claims: dict[str, Any]) -> str:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    return str(iid)


@router.get("")
async def list_reference_rates(claims: dict = Depends(current_claims)) -> list[dict]:
    iid = _iid(claims)
    with service_session() as conn:
        rows = conn.execute(text("""
            SELECT r.code, r.label, r.rate_pct, r.is_active, r.effective_from, r.updated_at,
                   (SELECT count(*) FROM autobid.rule ar
                      JOIN autobid.rule_version v ON v.id = ar.current_version_id
                     WHERE ar.institution_id = r.institution_id
                       AND ar.status IN ('active', 'paused', 'pending_approval', 'draft')
                       AND v.action -> 'reference' ->> 'code' = r.code) AS rules_using
              FROM institution.reference_rate r
             WHERE r.institution_id = CAST(:iid AS uuid)
             ORDER BY r.code
        """), {"iid": iid}).mappings().all()
    return [dict(r) for r in rows]


@router.get("/{code}/history")
async def reference_rate_history(
    code: str = _CODE, claims: dict = Depends(current_claims)
) -> list[dict]:
    iid = _iid(claims)
    with service_session() as conn:
        rows = conn.execute(text("""
            SELECT h.code, h.label, h.rate_pct, h.is_active, h.effective_from, h.via_action_id
              FROM institution.reference_rate_history h
             WHERE h.institution_id = CAST(:iid AS uuid) AND h.code = :code
             ORDER BY h.effective_from DESC, h.id DESC
             LIMIT 200
        """), {"iid": iid, "code": code}).mappings().all()
    return [dict(r) for r in rows]


def rules_pushed_outside_limits(
    conn: Session, institution_id: str, code: str, new_rate: float | None
) -> list[str]:
    """Live rules on this reference that the new value would take outside the bank's
    product limits (or leave unpriceable, when the rate is switched off)."""
    rules = conn.execute(text("""
        SELECT ar.name, v.predicate, v.action
          FROM autobid.rule ar
          JOIN autobid.rule_version v ON v.id = ar.current_version_id
         WHERE ar.institution_id = CAST(:iid AS uuid)
           AND ar.status IN ('active', 'paused')
           AND v.action -> 'reference' ->> 'code' = :code
         ORDER BY ar.priority, ar.name
    """), {"iid": institution_id, "code": code}).mappings().all()
    if not rules:
        return []
    refs = reference_rates(conn, institution_id)
    if new_rate is None:
        refs.pop(code, None)
    else:
        refs[code] = new_rate
    out: list[str] = []
    for r in rules:
        rates = action_rates_pct(r["action"], refs)
        if not rates:
            out.append(f"{r['name']}: can't price without {code}")
            continue
        problem = None
        for product in sorted(rule_products(r["predicate"])):
            pid = conn.execute(text("SELECT catalog.product_id_for_app_type(:t)"),
                               {"t": product}).scalar()
            if pid is None:
                continue
            for rate in rates:
                problem = conn.execute(
                    text("SELECT marketplace.bid_limit_problem("
                         "CAST(:iid AS uuid), CAST(:pid AS uuid), :rate, NULL, NULL)"),
                    {"iid": institution_id, "pid": str(pid), "rate": rate / 100},
                ).scalar()
                if problem:
                    break
            if problem:
                break
        if problem:
            out.append(f"{r['name']}: {problem}")
    return out


@router.put("/{code}")
async def set_reference_rate(
    code: str = _CODE,
    body: ReferenceRateInput = Body(...),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """Ask to add or change a reference rate. Every autobid rule priced from it moves
    with it, so the change goes through four-eyes (db/108) unless the bank switched
    that off in Setup › Controls."""
    iid = _iid(claims)
    if claims.get("user_role", "") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Requires institution admin.")

    with service_session() as svc:
        cur = svc.execute(text("""
            SELECT id, label, rate_pct, is_active FROM institution.reference_rate
             WHERE institution_id = CAST(:iid AS uuid) AND code = :code
        """), {"iid": iid, "code": code}).mappings().first()
        impact = rules_pushed_outside_limits(
            svc, iid, code, float(body.rate_pct) if body.is_active else None)

    def show(rate: Any, active: Any) -> str:
        return f"{float(rate):g} %" + ("" if active else " (switched off)")

    was = show(cur["rate_pct"], cur["is_active"]) if cur else "new"
    # Top-level text is what the approval screen lists; the values to apply sit under
    # "reference_rate" (governance.execute, db/108).
    payload = {
        "reference_rate": {"code": code, "label": body.label.strip(),
                           "rate_pct": str(body.rate_pct), "is_active": body.is_active},
        "reference": f"{code} · {body.label.strip()}",
        "rate": f"{show(body.rate_pct, body.is_active)} (was {was})",
        "impact": ("Pushes outside your product limits: " + "; ".join(impact)) if impact
                  else "No active autobid rule goes outside your product limits.",
    }
    row = conn.execute(
        text("""
            SELECT a.id, a.status, a.control
              FROM governance.action a
             WHERE a.id = institution.submit_for_approval(
                     'product.reference_rate_set', 'reference_rate', CAST(:rid AS uuid),
                     CAST(:p AS jsonb))
        """),
        {"rid": str(cur["id"]) if cur else None, "p": json.dumps(payload, default=str)},
    ).fetchone()
    conn.commit()
    if row is None:
        raise HTTPException(status_code=500, detail="Submission returned no action.")
    executed = row.control == "single" and row.status == "approved"
    return {
        "pending": not executed,
        "status": "executed" if executed else "pending_approval",
        "action_id": str(row.id),
        "impact": impact,
    }
