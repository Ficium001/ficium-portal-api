"""Starter autobid rules: a ready-to-edit rate grid built from the bank's OWN
product limits (Setup › Products), so a new bank can start bidding on day one.

Nothing here is a market rate and nothing is saved: the portal opens the result
in the rule builder as a draft, the bank edits it, and a second person approves
it like any other rule. If the bank has no rate limits for the product there is
nothing to build from, and the caller says so.

Shape of the grid (see autobid_rules: action.grid):
  credit products     rows per risk tier A-D, the best tier at the bottom of the
                      bank's range and the weakest at the top; larger amounts a
                      little cheaper, longer terms a little dearer
  deposits/investing  one ANY row (the tier is not used); larger amounts and
                      longer terms earn a little more
Every value stays inside the bank's [min_rate, max_rate].
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .autobid_rules import ANY_TIER, RISK_TIERS

CREDIT_PRODUCTS = frozenset({
    "personal_loan", "mortgage", "sme_loan", "business_loan",
    "leasing", "overdraft", "credit_card",
})

STEP_PCT = 0.25      # nudge per band, percentage points
DEFAULT_GUARDRAILS = {"max_bids_per_day": 20, "max_amount_per_day": 10_000_000}


class TemplateError(ValueError):
    """The bank's limits don't give enough to build a starter rule."""


def _nice(v: float) -> float:
    """Round an amount band to two significant figures (437,500 -> 440,000)."""
    if v <= 0:
        return 0.0
    mag = 10 ** (len(str(int(v))) - 2)
    return float(round(v / mag) * mag)


def _amount_bands(min_amount: float | None, max_amount: float | None) -> list[float]:
    if not max_amount:
        return [0.0]
    lo = float(min_amount or 0)
    span = float(max_amount) - lo
    if span <= 0:
        return [0.0]
    cuts = sorted({_nice(lo + span / 3), _nice(lo + 2 * span / 3)} - {0.0})
    return [0.0, *cuts]


def _term_bands(max_term: int | None) -> list[float]:
    if not max_term or max_term < 24:
        return [0.0]
    step = max(12, round(max_term / 3 / 12) * 12)
    cuts = [float(step), float(2 * step)]
    return [0.0, *[c for c in cuts if c < max_term]]


def _clamp(v: float, lo: float, hi: float) -> float:
    return round(min(hi, max(lo, v)) * 20) / 20   # nearest 0.05


def starter_rule(
    product: str, limits: dict[str, Any], tiers: Sequence[str] = RISK_TIERS,
) -> dict[str, Any]:
    """A draft rule (name, predicate, action, guardrails) for one product.

    limits: the product_config row, rates as fractions (0.085 = 8.5 %)."""
    if limits.get("min_rate") is None or limits.get("max_rate") is None:
        raise TemplateError("Set the rate limits for this product first (Setup › Products).")
    lo = float(limits["min_rate"]) * 100
    hi = float(limits["max_rate"]) * 100
    if hi <= 0 or lo > hi:
        raise TemplateError("This product's rate limits aren't usable.")
    lo = max(lo, 0.05)

    a_bands = _amount_bands(limits.get("min_amount"), limits.get("max_amount"))
    t_bands = _term_bands(limits.get("max_term_months"))
    credit = product in CREDIT_PRODUCTS

    def row(base: float) -> list[list[float | None]]:
        # Amount: credit gets cheaper as it grows, savings pay more. Term: longer
        # costs the borrower more, and pays the saver more, so both go up.
        amount_step = -STEP_PCT if credit else STEP_PCT
        return [
            [_clamp(base + amount_step * ai + STEP_PCT * ti, lo, hi)
             for ti in range(len(t_bands))]
            for ai in range(len(a_bands))
        ]

    if credit:
        n = max(len(tiers) - 1, 1)
        rates = {t: row(lo + (hi - lo) * i / n) for i, t in enumerate(tiers)}
    else:
        rates = {ANY_TIER: row((lo + hi) / 2)}

    term: dict[str, Any] = {"mode": "requested"}
    return {
        "name": f"Starter grid — {product.replace('_', ' ')}",
        "description": "Built from your product limits. Review every rate before you submit it.",
        "priority": 100,
        "predicate": {"field": "product", "op": "eq", "value": product},
        "action": {
            "grid": {"amount_bands": a_bands, "term_bands": t_bands, "rates": rates},
            "rate_type": "fixed",
            "amount": {"mode": "requested"},
            "term": term,
            "rate_valid_days": 14,
        },
        "guardrails": dict(DEFAULT_GUARDRAILS),
    }
