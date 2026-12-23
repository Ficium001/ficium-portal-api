"""The most a client qualifies for, when that is less than they asked.

Two of the bank's own limits decide (institution.product_config): the product's largest amount,
and the share of the client's income all repayments may take (db/123). It is a suggestion to the
person pricing. The income comes from the client's file at Ficium, so the bank still checks it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True)
class Eligible:
    """amount None: no amount fits the bank's limits."""

    amount: float | None
    limited_by: Literal["income", "product"]
    share: float | None
    """Share of income the amount ASKED would take, at these terms."""
    asked_share: float | None


def _num(v: Any) -> float | None:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _round_down(v: float) -> float:
    """Three figures: 1,234,567 becomes 1,230,000. Never up, so it stays inside the limit."""
    if v < 1:
        return 0.0
    unit = 10 ** max(int(math.log10(v)) - 2, 0)
    return float(math.floor(v / unit) * unit)


def _factor(rate: float, term: int) -> float:
    """What one unit of monthly repayment borrows."""
    i = rate / 12
    return float(term) if i == 0 else (1 - (1 + i) ** -term) / i


def _existing(facts: dict[str, Any], income: float) -> float:
    """What the client already repays each month: the amount, else the ratio Ficium worked out."""
    known = _num(facts.get("existing_monthly_repayment"))
    if known is None:
        known = (_num(facts.get("dsr_current_pct")) or 0) / 100 * income
    return max(known, 0)


def eligible(
    *,
    asked: float,
    rate: float,
    term: int,
    monthly_fees: float,
    facts: dict[str, Any],
    min_amount: float | None,
    max_amount: float | None,
    max_share: float | None,
    instalments: bool,
) -> Eligible | None:
    """None: the amount asked fits, or there is nothing to judge it by."""
    income = _num(facts.get("gross_monthly_income"))
    affordable: float | None = None
    asked_share: float | None = None
    if instalments and max_share and income and income > 0:
        factor = _factor(rate, term)
        committed = _existing(facts, income) + monthly_fees
        asked_share = round((committed + asked / factor) / income, 4)
        affordable = max(max_share * income - committed, 0) * factor
    top = min((v for v in (affordable, max_amount) if v is not None), default=None)
    if top is None or top >= asked:
        return None
    by_income = affordable is not None and (max_amount is None or affordable < max_amount)
    amount = _round_down(top) if by_income else top
    return Eligible(
        amount=amount if amount > 0 and amount >= (min_amount or 0) else None,
        limited_by="income" if by_income else "product",
        share=max_share if by_income else None,
        asked_share=asked_share if by_income else None,
    )
