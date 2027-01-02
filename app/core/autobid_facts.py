"""The anonymous request object banks see: one shape for rules, the bank's own
decision engine, and the bank API (GET /v1/requests).

Built only from what the borrower released at Phase 1 (marketplace.request and its
allowlisted metadata, db/021 + ingest_request). Never included: the contract
borrower id (consumer_id / consumer_ref, stable across a borrower's requests, so
it would let a bank link them), the employer, or anything identifying.

Values arrive loosely typed (the borrower app stores every answer as text), so
numbers and booleans are coerced here, once. A value that cannot be read is left
out, and a rule condition on it is then UNKNOWN (never matches; see
autobid_rules.evaluate).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from .autobid_rules import FIELDS, INTEREST_PAYMENTS, RISK_TIERS, TIER_LETTERS
from .departments import for_bank

# Columns of the projection; the SQL below and build_facts() must agree.
REQUEST_SQL = """
    SELECT r.id,
           coalesce(r.params ->> 'app_product_type',
                    integration.app_type_for_product(p.code)) AS product_type,
           r.amount, r.term_months, r.currency, r.status,
           r.bid_window_closes_at, r.created_at, r.updated_at, r.allocation_mode,
           r.ficium_risk_tier, r.ficium_score, r.params, r.metadata, r.product_id, p.pricing,
           r.test_for
      FROM marketplace.request r
      JOIN catalog.product p ON p.id = r.product_id
"""


def _num(v: Any) -> float | int | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, Decimal):
        f = float(v)
        return int(f) if f.is_integer() else f
    if isinstance(v, str):
        s = v.strip().replace(",", "")
        if s.endswith("%"):
            s = s[:-1]
        try:
            f = float(s)
        except ValueError:
            return None
        return int(f) if f.is_integer() else f
    return None


def _bool(v: Any) -> bool | None:
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "yes", "1"):
            return True
        if s in ("false", "no", "0"):
            return False
    return None


def _str(v: Any) -> str | None:
    if isinstance(v, str) and v.strip():
        return v.strip()[:80]
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v)
    return None


def _interest_payment(meta: dict[str, Any]) -> str | None:
    """The client's answer ("Half-yearly") as rules name it. Words we don't know are left out."""
    said = _str((meta.get("investment_product_answers") or {}).get("interest_payment")) or ""
    key = said.lower().replace("-", "_").replace(" ", "_")
    return key if key in INTEREST_PAYMENTS else None


def build_facts(row: dict[str, Any]) -> dict[str, Any]:
    """Request row (REQUEST_SQL) -> flat facts keyed by the rule vocabulary.

    A row that went through departments.for_bank carries this bank's `client_tier`: a bank that
    sorts clients itself reads its own tier, and none when the client fits none."""
    # With others asking too, what this bank reads of them all goes over the first person's own
    # (db/148).
    meta = {**(row.get("metadata") or {}), **(row.get("joint_facts") or {})}
    params = row.get("params") or {}
    own = row.get("client_tier")
    own = own if own and own["source"] == "bank" else None
    raw: dict[str, Any] = {
        "product": row.get("product_type"),
        "department": (row.get("department") or {}).get("key"),
        "amount": row.get("amount"),
        "term_months": row.get("term_months"),
        "currency": row.get("currency"),
        "risk_tier": own["code"] if own else meta.get("risk_tier") or row.get("ficium_risk_tier"),
        "ficium_score": row.get("ficium_score")
        if row.get("ficium_score") is not None
        else meta.get("risk_score"),
        "collateral_type": params.get("collateral_type"),
        "ltv_pct": params.get("ltv_pct"),
        "net_worth": row.get("net_worth"),
        "interest_payment": _interest_payment(meta),
    }
    for key in FIELDS:
        if key not in raw:
            raw[key] = meta.get(key)

    facts: dict[str, Any] = {}
    for key, kind in FIELDS.items():
        v = raw.get(key)
        if kind == "num":
            out: Any = _num(v)
            if key == "term_months" and out is not None:
                out = int(out)
        elif kind == "bool":
            out = _bool(v)
        elif kind == "tier":
            s = _str(v)
            out = s.upper() if s and s.upper() in (TIER_LETTERS if own else RISK_TIERS) else None
        else:
            out = _str(v)
        if out is not None:
            facts[key] = out
    if band := _str(meta.get("net_worth_band")):
        facts["net_worth_band"] = band
    return facts


PROFILE = (
    "kyc_verified", "age", "employment_status", "employment_type", "years_employed",
    "gross_monthly_income", "income_currency", "income_amount", "income_basis",
    "has_existing_loans", "existing_monthly_repayment", "existing_loan_balance", "risk_tier")


def people(meta: dict[str, Any]) -> list[dict[str, Any]]:
    """Everyone on a joint request, the one who asked first: each with their own figures and no
    name. Empty when one person asks."""
    others = meta.get("co_applicants") or []
    if not others:
        return []
    return [{"role": "first", **{k: meta[k] for k in PROFILE if meta.get(k) is not None}}] + [
        {"role": c.get("role"),
         **{k: v for k, v in (c.get("profile") or {}).items() if k in PROFILE}} for c in others]


def request_object(row: dict[str, Any]) -> dict[str, Any]:
    """The JSON a bank receives for one request (decision engine and /v1/requests)."""
    closes = row.get("bid_window_closes_at")
    created = row.get("created_at")
    tier = row.get("client_tier")
    went_to = row.get("department")
    department = {k: went_to[k] for k in ("key", "name", "owner")} if went_to else None
    return {
        "request_id": str(row["id"]),
        "product_type": row.get("product_type"),
        "status": "open" if row.get("status") == "bidding" else row.get("status"),
        "bid_window_closes_at": closes.isoformat() if closes else None,
        "created_at": created.isoformat() if created else None,
        "allocation_mode": row.get("allocation_mode"),
        "test": row.get("test_for") is not None,
        "client_tier": {k: tier[k] for k in ("source", "code", "name")} if tier else None,
        "department": department,
        "section": department,      # its name until db/150: kept for systems that read it already
        # The range only: the number rules are tested on means nothing outside them.
        "facts": {k: v for k, v in build_facts(row).items() if k != "net_worth"},
        "people": people(row.get("metadata") or {}),
    }


def recent_requests(conn: Session, days: int, limit: int) -> list[str]:
    """The newest requests the signed-in person can see (row-level security decides). Their
    figures are then read on a service session, since a tenant one
    can't use the integration schema."""
    return [str(r[0]) for r in conn.execute(text("""
        SELECT r.id FROM marketplace.request r
         WHERE r.created_at > now() - make_interval(days => :d)
         ORDER BY r.created_at DESC LIMIT :n
    """), {"d": days, "n": limit}).fetchall()]


def load_request(
    conn: Session, request_id: str, institution_id: str | None = None,
) -> dict[str, Any] | None:
    """The request, and with a bank given, that bank's tier for the client."""
    row = (
        # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
        conn.execute(text(REQUEST_SQL + " WHERE r.id = CAST(:rid AS uuid)"), {"rid": request_id})
        .mappings()
        .first()
    )
    if row is None:
        return None
    return for_bank(conn, institution_id, [row])[0] if institution_id else dict(row)
