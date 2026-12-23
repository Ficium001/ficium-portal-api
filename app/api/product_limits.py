# =============================================================================
# ficium-portal-api — Product limits (Products page)
#
#   GET /institution/product-limits               limits for every licensed product
#   PUT /institution/product-limits/{product_id}  ask for new rate / amount / term / repayment limits
#                                                 (admin; four-eyes, db/104; they bind
#                                                 every bid, db/103)
#
# Lives on institution.product_config, the same row that licenses the
# institution to bid on the product (core/bidding.py's gate). Ficium sets
# licensing (enabled); the institution sets its own limits within the
# platform's caps (catalog.product.min_amount / max_amount).
#
# Until Oct 2026 the Products page wrote straight to the Portal DB through
# the Supabase client, to a table name that no longer existed
# (institution_product_config, renamed product_config), with no session
# (portal users sign in with ficium-auth), ignored the error and showed
# "Saved". No limit was ever stored.
#
# Rates are fractions (0.085 = 8.5 % a year), as the page already sent them.
# =============================================================================
from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core import four_eyes
from ..core.db import service_session
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, tenant_conn

router = APIRouter(prefix="/institution/product-limits", tags=["products"])


class ProductLimitsInput(BaseModel):
    min_rate:        Decimal | None = Field(default=None, ge=0, le=1)
    max_rate:        Decimal | None = Field(default=None, ge=0, le=1)
    min_amount:      Decimal | None = Field(default=None, gt=0, max_digits=18, decimal_places=2)
    max_amount:      Decimal | None = Field(default=None, gt=0, max_digits=18, decimal_places=2)
    min_term_months: int | None = Field(default=None, ge=1, le=600)
    max_term_months: int | None = Field(default=None, ge=1, le=600)
    # Share of a client's income all repayments may take (db/123). Suggests a counter-offer.
    max_repayment_share: Decimal | None = Field(default=None, gt=0, le=1, decimal_places=4)

    @model_validator(mode="after")
    def _ordered(self) -> ProductLimitsInput:
        for lo, hi, label in (("min_rate", "max_rate", "rate"),
                              ("min_amount", "max_amount", "amount"),
                              ("min_term_months", "max_term_months", "term")):
            a, b = getattr(self, lo), getattr(self, hi)
            if a is not None and b is not None and a > b:
                raise ValueError(f"The minimum {label} can't be above the maximum.")
        return self


_COLS = ("product_id, enabled, min_rate, max_rate, min_amount, max_amount, "
         "min_term_months, max_term_months, max_repayment_share, updated_at")


def _iid(claims: dict[str, Any]) -> str:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    return str(iid)


@router.get("")
def list_limits(claims: dict = Depends(current_claims)) -> list[dict]:
    iid = _iid(claims)
    with service_session() as conn:
        # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
        rows = conn.execute(text(f"""
            SELECT {_COLS} FROM institution.product_config
             WHERE institution_id = CAST(:iid AS uuid)
        """), {"iid": iid}).mappings().all()
    return [dict(r) for r in rows]


def _pct(v: Decimal | None) -> str:
    return f"{float(v) * 100:.2f} %" if v is not None else "any"


def _range(lo: Any, hi: Any, fmt: Any) -> str:
    if lo is None and hi is None:
        return "no limit"
    return f"{fmt(lo) if lo is not None else 'any'} - {fmt(hi) if hi is not None else 'any'}"


def _mur(v: Any) -> str:
    return f"MUR {float(v):,.0f}"


def _share(v: Decimal | None) -> str:
    return f"at most {float(v) * 100:g} % of income" if v is not None else "no limit"


def _months(v: Any) -> str:
    return f"{int(v)} months"


@router.put("/{product_id}")
def set_limits(
    product_id: str,
    body: ProductLimitsInput = Body(...),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """Ask for new limits. They bind every bid (db/103), so a change goes through
    four-eyes (db/104 product.limits_update) unless the bank has switched it off."""
    iid = _iid(claims)
    if claims.get("user_role", "") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Requires institution admin.")

    with service_session() as svc:
        cap = svc.execute(text("""
            SELECT pc.id, pc.enabled, p.label, p.min_amount AS cap_min, p.max_amount AS cap_max,
                   pc.min_rate, pc.max_rate, pc.min_amount, pc.max_amount,
                   pc.min_term_months, pc.max_term_months, pc.max_repayment_share
              FROM institution.product_config pc
              JOIN catalog.product p ON p.id = pc.product_id
             WHERE pc.institution_id = CAST(:iid AS uuid) AND pc.product_id = CAST(:pid AS uuid)
        """), {"iid": iid, "pid": product_id}).mappings().first()
    if cap is None or not cap["enabled"]:
        raise HTTPException(status_code=409,
            detail="Your institution isn't licensed for this product. Ask Ficium to enable it.")
    for v in (body.min_amount, body.max_amount):
        if v is None:
            continue
        if cap["cap_min"] is not None and v < cap["cap_min"]:
            raise HTTPException(status_code=422,
                detail=f"Amounts can't be below the platform minimum of {cap['cap_min']:,.0f}.")
        if cap["cap_max"] is not None and v > cap["cap_max"]:
            raise HTTPException(status_code=422,
                detail=f"Amounts can't be above the platform maximum of {cap['cap_max']:,.0f}.")

    limits = {"product_id": product_id, **body.model_dump()}
    if "max_repayment_share" not in body.model_fields_set:   # a portal build that doesn't know it yet
        del limits["max_repayment_share"]
    # Top-level text is what the approval screen lists; the values to apply are under "limits".
    payload = {
        "limits": limits,
        "product": cap["label"],
        "rate": f"{_range(body.min_rate, body.max_rate, _pct)} "
                f"(was {_range(cap['min_rate'], cap['max_rate'], _pct)})",
        "amount": f"{_range(body.min_amount, body.max_amount, _mur)} "
                  f"(was {_range(cap['min_amount'], cap['max_amount'], _mur)})",
        "term": f"{_range(body.min_term_months, body.max_term_months, _months)} "
                f"(was {_range(cap['min_term_months'], cap['max_term_months'], _months)})",
    }
    if "max_repayment_share" in limits:
        payload["repayments"] = f"{_share(body.max_repayment_share)} (was {_share(cap['max_repayment_share'])})"
    asked = four_eyes.submit(conn, "product.limits_update", "product", product_id, payload)
    conn.commit()
    return {"pending": not asked.executed, "status": asked.status, "action_id": asked.action_id}
