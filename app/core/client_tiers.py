"""Which tier a client is in, for one bank (db/140).

A bank sorts clients by its own rules, or reads Ficium's tier until it sets some. The database works
the tier out (institution.client_tier), so every screen, automatic offer, approval and API answer
gives the same one. This module only asks it."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from .autobid_rules import ANY_TIER, RISK_TIERS, conditions_in

CREDIT_PRODUCTS = ("personal_loan", "mortgage", "leasing", "sme_loan", "business_loan",
                   "credit_card", "overdraft")
UNCLASSIFIED = "This client fits none of your tiers, so a person decides."


@dataclass(frozen=True)
class BankTiers:
    """The tiers a bank uses now. names is empty while it reads Ficium's."""
    version_no: int | None = None
    policy: dict[str, Any] | None = None
    codes: tuple[str, ...] = RISK_TIERS
    names: Mapping[str, str] | None = None


FICIUM_TIERS = BankTiers()


def bank_tiers(conn: Session, institution_id: str) -> BankTiers:
    row = conn.execute(text("""
        SELECT version_no, policy FROM institution.client_tiers
         WHERE institution_id = CAST(:iid AS uuid) AND is_live
    """), {"iid": institution_id}).mappings().first()
    if row is None or row["policy"] is None:
        return BankTiers(row["version_no"] if row else None)
    names = {t["code"]: t["name"] for t in row["policy"]["tiers"]}
    return BankTiers(row["version_no"], row["policy"], tuple(names), names)


def tiers_for(
    conn: Session, institution_id: str, request_ids: Iterable[Any],
) -> dict[str, dict[str, Any]]:
    """{request id: its tier for this bank}, on a service session."""
    ids = sorted({str(i) for i in request_ids})
    if not ids:
        return {}
    rows = conn.execute(text("""
        SELECT x.id, institution.client_tier(CAST(:iid AS uuid), x.id) AS tier
          FROM unnest(CAST(:ids AS uuid[])) AS x(id)
    """), {"iid": institution_id, "ids": ids}).fetchall()
    return {str(r[0]): r[1] for r in rows if r[1]}


def add_tiers(
    conn: Session, institution_id: str, rows: Iterable[Mapping[Any, Any]], key: str = "id",
) -> list[dict[str, Any]]:
    """The rows, each with this bank's `client_tier` (without the facts behind it)."""
    out = [dict(r) for r in rows]
    found = tiers_for(conn, institution_id, [r[key] for r in out])
    for r in out:
        t = found.get(str(r[key]))
        r["client_tier"] = {k: v for k, v in t.items() if k != "facts"} if t else None
    return out


def unclassified(tier: Mapping[str, Any] | None) -> bool:
    """The bank sorts this product itself, and the client fits none of its tiers."""
    return bool(tier and tier["source"] == "bank" and tier["covered"] and tier["code"] is None)


def tiers_named(predicate: Any, action: Any) -> set[str]:
    """Every tier an automatic offer rule names, in its conditions or its prices."""
    out: set[str] = set()
    for c in conditions_in(predicate):
        if c["field"] == "risk_tier":
            out.update(c["value"] if isinstance(c["value"], list) else [c["value"]])
    action = action or {}
    out.update(((action.get("grid") or {}).get("rates") or {}).keys())
    out.update((action.get("rate_by_tier") or {}).keys())
    return out - {ANY_TIER}


def unknown_tiers(tiers: BankTiers, named: Iterable[str]) -> str | None:
    """Why a rule can't name these tiers, or None."""
    extra = sorted(set(named) - set(tiers.codes))
    if not extra:
        return None
    return f"Your bank has no tier {' or '.join(extra)}. Its tiers are {', '.join(tiers.codes)}."


def _cond(field: str, op: str, value: Any) -> dict[str, Any]:
    return {"field": field, "op": op, "value": value}


def starter(products: Iterable[str]) -> dict[str, Any]:
    """Four tiers to start from, for the products this bank sells. It has no "everyone else" tier:
    whoever fits none is left to a person."""
    sold = [p for p in CREDIT_PRODUCTS if p in set(products)] or ["personal_loan"]
    share, years, ltv = (35, 40, 50, 60), (3, 2, 1, None), (70, 80, 90, 100)

    def rules(share_of: str, home: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for i, code in enumerate(RISK_TIERS):
            conds = [_cond("kyc_verified", "eq", True), _cond(share_of, "lte", share[i])]
            if years[i]:
                conds.append(_cond("years_employed", "gte", years[i]))
            if home:
                conds.append(_cond("ltv_pct", "lte", ltv[i]))
            if i == 0:
                conds.append(_cond("income_basis", "in", ["checked", "payslip_provided"]))
            out[code] = conds
        return out

    loans = ("personal_loan", "leasing", "sme_loan", "business_loan")
    groups = [
        ([p for p in sold if p == "mortgage"], rules("dsr_post_pct", home=True)),
        ([p for p in sold if p in loans], rules("dsr_post_pct")),
        # A card or an overdraft has no fixed instalment to add.
        ([p for p in sold if p in ("credit_card", "overdraft")], rules("dsr_current_pct")),
    ]
    names = ("Prime", "Strong", "Standard", "Watch")
    return {
        "tiers": [{"code": c, "name": n} for c, n in zip(RISK_TIERS, names, strict=True)],
        "criteria": [{"products": p, "rules": r} for p, r in groups if p],
    }
