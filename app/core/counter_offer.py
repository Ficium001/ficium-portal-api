"""The most a client qualifies for, when that is less than they asked.

Two of the bank's own limits decide (institution.product_config): the product's largest amount,
and the share of the client's income all repayments may take (db/123). It is a suggestion to the
person pricing. The income comes from the client's file at Ficium, so the bank still checks it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal

# What the client reads when Autobid offers less.
REASONS = {
    "income": "This is the most we can lend on your income and current repayments.",
    "product": "This is the most we lend for this product.",
}


@dataclass(frozen=True)
class BankLimits:
    """One bank's limits for the product asked (institution.product_config)."""

    min_amount: float | None = None
    max_amount: float | None = None
    max_share: float | None = None
    instalments: bool = False
    """The product is repaid in instalments, so a repayment can be held against income."""


@dataclass(frozen=True)
class Eligible:
    """amount None: no amount fits the bank's limits."""

    amount: float | None
    limited_by: Literal["income", "product"]
    share: float | None
    """Share of income the amount ASKED would take, at these terms."""
    asked_share: float | None


def number(v: Any) -> float | None:
    """The figure, if it is one: these come from the client's file, some as text."""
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
    known = number(facts.get("existing_monthly_repayment"))
    if known is None:
        known = (number(facts.get("dsr_current_pct")) or 0) / 100 * income
    return max(known, 0)


def repayment_share(
    *, amount: float, rate: float, term: int, monthly_fees: float, facts: dict[str, Any]
) -> float | None:
    """Share of income all repayments take with this loan, interest and monthly fees included."""
    income = number(facts.get("gross_monthly_income"))
    if not income or income <= 0 or term < 1:
        return None
    committed = _existing(facts, income) + monthly_fees
    return round((committed + amount / _factor(rate, term)) / income, 4)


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
    income = number(facts.get("gross_monthly_income"))
    affordable: float | None = None
    asked_share: float | None = None
    if instalments and max_share and income and income > 0:
        committed = _existing(facts, income) + monthly_fees
        asked_share = repayment_share(
            amount=asked, rate=rate, term=term, monthly_fees=monthly_fees, facts=facts
        )
        affordable = max(max_share * income - committed, 0) * _factor(rate, term)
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
