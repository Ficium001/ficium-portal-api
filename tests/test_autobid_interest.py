# ruff: noqa: E501
"""Deposits: a rate for each way interest can be paid. DB-free, the functions the engine runs."""

from __future__ import annotations

from typing import Any

import pytest

from app.core.autobid_facts import build_facts
from app.core.autobid_rules import (
    RuleValidationError,
    action_values_pct,
    matches,
    price_explained,
    validate_rule,
)

DEPOSIT: dict[str, Any] = {"field": "product", "op": "eq", "value": "fixed_deposit"}
ACTION: dict[str, Any] = {
    "rate_pct": 4.0, "interest_adjust": {"quarterly": -0.4, "yearly": -0.1, "at_maturity": 0},
    "rate_type": "fixed", "amount": {"mode": "requested"}, "term": {"mode": "requested"}, "rate_valid_days": 14}
FACTS: dict[str, Any] = {"product": "fixed_deposit", "amount": 500_000, "term_months": 36}


def _rate(action: dict[str, Any], paid: str | None, refs: dict[str, float] | None = None) -> float | None:
    bid = price_explained(action, {**FACTS, **({"interest_payment": paid} if paid else {})}, refs).bid
    return bid and bid.rate_pct


def test_each_way_has_its_rate() -> None:
    validate_rule(DEPOSIT, ACTION)
    assert [_rate(ACTION, p) for p in ("quarterly", "yearly", "at_maturity")] == [3.6, 3.9, 4.0]


def test_it_moves_a_grid_and_a_margin_too() -> None:
    grid = {k: v for k, v in ACTION.items() if k != "rate_pct"} | {
        "grid": {"amount_bands": [0], "term_bands": [0, 24], "rates": {"ANY": [[3.0, 5.0]]}}}
    validate_rule(DEPOSIT, grid)
    assert _rate(grid, "quarterly") == 4.6
    over = {**ACTION, "reference": {"code": "KEY_RATE"}, "rate_pct": -0.5}
    validate_rule(DEPOSIT, over)
    bid = price_explained(over, {**FACTS, "interest_payment": "quarterly"}, {"KEY_RATE": 4.5}).bid
    assert bid and bid.rate_pct == 3.6
    assert bid.reference_rate == {"code": "KEY_RATE", "margin_pct": -0.9}   # the two add up to the rate


def test_never_a_guessed_rate() -> None:
    left_out = price_explained(ACTION, {**FACTS, "interest_payment": "half_yearly"})
    assert left_out.bid is None and left_out.declined and "half yearly" in (left_out.reason or "")
    unsaid = price_explained(ACTION, FACTS)
    assert unsaid.bid is None and not unsaid.declined
    # A rule that says nothing about it bids as before.
    assert _rate({k: v for k, v in ACTION.items() if k != "interest_adjust"}, None) == 4.0


def test_limits_are_checked_on_what_would_be_offered() -> None:
    assert sorted(action_values_pct(ACTION)) == [3.6, 3.9, 4.0]


@pytest.mark.parametrize("over", [
    {"interest_adjust": {}}, {"interest_adjust": {"weekly": 0}}, {"interest_adjust": {"yearly": "low"}},
    {"interest_adjust": {"yearly": 60}}, {"interest_adjust": {"yearly": -4}}, {"interest_adjust": {"yearly": True}}])
def test_what_is_refused(over: dict[str, Any]) -> None:
    with pytest.raises(RuleValidationError):
        validate_rule(DEPOSIT, {**ACTION, **over})


def test_only_for_deposits() -> None:
    with pytest.raises(RuleValidationError, match="deposits alone"):
        validate_rule({"field": "product", "op": "in", "value": ["fixed_deposit", "savings_plan"]}, ACTION)


@pytest.mark.parametrize(("said", "fact"), [
    ("Quarterly", "quarterly"), ("Half-yearly", "half_yearly"), ("Yearly", "yearly"), ("At maturity", "at_maturity"),
    ("Whenever", None), (None, None), (3, None)])
def test_reads_the_answer_as_the_client_gave_it(said: Any, fact: str | None) -> None:
    row = {"product_type": "fixed_deposit", "metadata": {"investment_product_answers": {"interest_payment": said}}}
    assert build_facts(row).get("interest_payment") == fact


def test_a_condition_can_use_it() -> None:
    paid = {"field": "interest_payment", "op": "in", "value": ["quarterly", "yearly"]}
    validate_rule({"all": [DEPOSIT, paid]}, ACTION)
    assert matches(paid, {"interest_payment": "yearly"})
    assert not matches(paid, {})
    with pytest.raises(RuleValidationError):
        validate_rule({"all": [DEPOSIT, {**paid, "value": ["Quarterly"]}]}, ACTION)
