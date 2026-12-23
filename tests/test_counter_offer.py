"""How much a client qualifies for (app/core/counter_offer.py)."""

from __future__ import annotations

from typing import Any

import pytest

from app.core.counter_offer import Eligible, eligible


def _of(**over: Any) -> Eligible | None:
    return eligible(**{
        "asked": 1_000_000, "rate": 0.0875, "term": 120, "monthly_fees": 0,
        "facts": {"gross_monthly_income": 30_000, "existing_monthly_repayment": 5_000},
        "min_amount": None, "max_amount": None, "max_share": 0.4, "instalments": True, **over})


def _repayment(amount: float, rate: float, term: int) -> float:
    i = rate / 12
    return amount * i / (1 - (1 + i) ** -term) if i else amount / term


def test_income_allows_less_than_asked() -> None:
    e = _of()
    assert e and e.limited_by == "income" and e.amount and e.amount < 1_000_000
    # At the amount suggested the share holds; one step up it would not.
    assert (5_000 + _repayment(e.amount, 0.0875, 120)) / 30_000 <= 0.4
    assert (5_000 + _repayment(e.amount + 1_000, 0.0875, 120)) / 30_000 > 0.4
    asked = (5_000 + _repayment(1_000_000, 0.0875, 120)) / 30_000
    assert e.asked_share == pytest.approx(asked, abs=1e-4)


def test_nothing_to_say_when_the_amount_fits_or_cannot_be_judged() -> None:
    assert _of(asked=500_000) is None
    assert _of(facts={}) is None
    assert _of(facts={"gross_monthly_income": 0}) is None
    assert _of(max_share=None) is None
    assert _of(instalments=False) is None          # a card or a deposit has no fixed repayment


def test_the_banks_own_maximum_counts_and_the_lower_one_wins() -> None:
    e = _of(max_amount=300_000)
    assert e == Eligible(amount=300_000, limited_by="product", share=None, asked_share=None)
    e = _of(max_amount=900_000)
    assert e and e.limited_by == "income"


def test_no_amount_fits() -> None:
    full = {"gross_monthly_income": 30_000, "existing_monthly_repayment": 12_000}
    e = _of(facts=full)
    assert e and e.amount is None and e.limited_by == "income"
    e = _of(min_amount=900_000)
    assert e and e.amount is None


def test_fees_no_interest_and_the_ratio_when_the_amount_is_not_known() -> None:
    a, b = _of(rate=0), _of(rate=0, monthly_fees=1_000)
    assert a and b and a.amount == 840_000 and b.amount == 720_000
    c = _of(asked=2_000_000, rate=0, facts={"gross_monthly_income": "30000", "dsr_current_pct": 10})
    assert c and c.amount == 1_080_000
