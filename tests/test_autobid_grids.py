"""Autobid Phase 1: rate grids, reference + margin pricing, starter templates.

DB-free: the same pure functions the engine and the API run."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.core.autobid_rules import (
    ANY_TIER,
    RuleValidationError,
    action_rates_pct,
    action_values_pct,
    band_index,
    price,
    price_explained,
    validate_action,
)
from app.core.autobid_templates import TemplateError, starter_rule

GRID_ACTION: dict[str, Any] = {
    "grid": {
        "amount_bands": [0, 500_000, 2_000_000],
        "term_bands": [0, 60],
        "rates": {
            "A": [[9.5, 9.9], [9.2, 9.6], [8.9, None]],
            "B": [[11.5, 11.9], [11.2, 11.6], [10.9, 11.3]],
        },
    },
    "rate_type": "fixed",
    "amount": {"mode": "requested"},
    "term": {"mode": "requested"},
    "rate_valid_days": 14,
}


def facts(**kw: Any) -> dict[str, Any]:
    return {"product": "personal_loan", "amount": 300_000, "term_months": 36,
            "risk_tier": "A", **kw}


# --- validation ---------------------------------------------------------------


def test_grid_action_is_valid_without_rate_pct() -> None:
    validate_action(GRID_ACTION)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda a: a["grid"].update(amount_bands=[100, 500_000, 2_000_000]),   # must start at 0
        lambda a: a["grid"].update(term_bands=[0, 60, 60]),                    # not rising
        lambda a: a["grid"].update(term_bands=[0, 500]),                       # past 480 months
        lambda a: a["grid"]["rates"].update(E=[[1, 1], [1, 1], [1, 1]]),       # unknown tier
        lambda a: a["grid"]["rates"]["A"].pop(),                               # missing row
        lambda a: a["grid"]["rates"]["A"][0].append(9.0),                      # extra column
        lambda a: a["grid"]["rates"]["B"][0].__setitem__(0, 0),                # 0 % rate
        lambda a: a["grid"]["rates"]["B"][0].__setitem__(0, "9"),              # text
        lambda a: a.update(rate_by_tier={"A": 9}),                             # both
        lambda a: a["grid"].update(extra=1),                                   # unknown key
        lambda a: a["grid"]["rates"].update(ANY=[[1, 1], [1, 1], [1, 1]]),     # ANY + tiers
        lambda a: a["grid"].update(amount_bands=list(range(0, 9))),            # 9 bands
    ],
)
def test_bad_grids_rejected(mutate: Any) -> None:
    a = copy.deepcopy(GRID_ACTION)
    mutate(a)
    with pytest.raises(RuleValidationError):
        validate_action(a)


def test_grid_that_never_bids_rejected() -> None:
    a = copy.deepcopy(GRID_ACTION)
    a["grid"]["rates"] = {"A": [[None, None], [None, None], [None, None]]}
    with pytest.raises(RuleValidationError, match="never bid"):
        validate_action(a)


def test_reference_margins_validated() -> None:
    a = {**copy.deepcopy(GRID_ACTION), "reference": {"code": "KEY_RATE"}}
    a["grid"]["rates"]["A"][0][0] = -1.5          # a negative margin is fine
    validate_action(a)
    a["grid"]["rates"]["A"][0][0] = 60            # past +50 pp is not
    with pytest.raises(RuleValidationError, match="margin"):
        validate_action(a)
    for bad in ({"code": "key rate"}, {"code": "K"}, {"code": "KEY", "x": 1}, "KEY_RATE"):
        with pytest.raises(RuleValidationError, match="reference"):
            validate_action({**GRID_ACTION, "reference": bad})


def test_plain_rate_still_required_without_grid() -> None:
    a = {k: v for k, v in GRID_ACTION.items() if k != "grid"}
    with pytest.raises(RuleValidationError, match="rate_pct"):
        validate_action(a)


# --- pricing --------------------------------------------------------------------


def test_band_index_uses_lower_bounds() -> None:
    bands = [0, 500_000, 2_000_000]
    assert band_index(bands, 0) == 0
    assert band_index(bands, 499_999) == 0
    assert band_index(bands, 500_000) == 1
    assert band_index(bands, 9_000_000) == 2


def test_grid_picks_the_cell() -> None:
    assert price(GRID_ACTION, facts()).rate_pct == 9.5                          # A, small, short
    assert price(GRID_ACTION, facts(term_months=84)).rate_pct == 9.9            # long term
    assert price(GRID_ACTION, facts(amount=800_000, risk_tier="B")).rate_pct == 11.2
    p = price_explained(GRID_ACTION, facts(amount=800_000, risk_tier="B"))
    assert p.trace["amount_band"] == "500,000-2,000,000 MUR"
    assert p.trace["term_band"] == "0-60 months"


def test_grid_band_follows_the_offer_not_the_ask() -> None:
    a = copy.deepcopy(GRID_ACTION)
    a["amount"] = {"mode": "pct_of_requested", "value": 50}
    # asked 800k (band 2), offering 400k (band 1)
    assert price(a, facts(amount=800_000)).rate_pct == 9.5


def test_empty_cell_and_missing_tier_decline() -> None:
    p = price_explained(GRID_ACTION, facts(amount=3_000_000, term_months=84))
    assert p.bid is None and p.declined is True
    p = price_explained(GRID_ACTION, facts(risk_tier="C"))
    assert p.bid is None and p.declined is True and "tier C" in (p.reason or "")
    # no tier at all is not the bank's choice: it can't be priced
    f = facts()
    del f["risk_tier"]
    p = price_explained(GRID_ACTION, f)
    assert p.bid is None and p.declined is False


def test_any_row_ignores_tier() -> None:
    a = copy.deepcopy(GRID_ACTION)
    a["grid"]["rates"] = {ANY_TIER: [[3.0, 3.5], [3.2, 3.7], [3.4, 3.9]]}
    validate_action(a)
    f = facts(product="fixed_deposit", amount=1_000_000)
    del f["risk_tier"]
    assert price(a, f).rate_pct == 3.2


def test_reference_plus_margin() -> None:
    a = {**copy.deepcopy(GRID_ACTION), "reference": {"code": "PLR"}}
    a["grid"]["rates"]["A"][0][0] = 1.75
    p = price_explained(a, facts(), {"PLR": 6.5})
    assert p.bid is not None and p.bid.rate_pct == 8.25
    assert p.trace["reference_rate_pct"] == 6.5 and p.trace["margin_pct"] == 1.75
    # the reference moves: same rule, new price, nothing re-approved
    assert price(a, facts(), {"PLR": 7.0}).rate_pct == 8.75


def test_reference_missing_or_negative_result_cannot_price() -> None:
    a = {**copy.deepcopy(GRID_ACTION), "reference": {"code": "PLR"}}
    p = price_explained(a, facts(), {})
    assert p.bid is None and p.declined is False and "PLR" in (p.reason or "")
    a["grid"]["rates"]["A"][0][0] = -8
    assert price(a, facts(), {"PLR": 6.5}) is None


def test_flat_rule_unchanged_and_traced() -> None:
    a = {"rate_pct": 11.9, "rate_by_tier": {"A": 9.9}, "rate_type": "fixed",
         "amount": {"mode": "requested"}, "term": {"mode": "requested"}, "rate_valid_days": 14}
    assert price(a, facts()).rate_pct == 9.9
    assert price(a, facts(risk_tier="B")).rate_pct == 11.9
    assert price_explained(a, facts(risk_tier="B")).trace["source"] == "base"


def test_rates_for_limit_checks() -> None:
    vals = action_values_pct(GRID_ACTION)
    assert min(vals) == 8.9 and max(vals) == 11.9 and len(vals) == 11
    a = {**copy.deepcopy(GRID_ACTION), "reference": {"code": "PLR"}}
    assert action_rates_pct(a, {}) == []
    assert max(action_rates_pct(a, {"PLR": 1.0})) == 12.9


# --- starter templates ------------------------------------------------------------

LIMITS = {"min_rate": 0.08, "max_rate": 0.14, "min_amount": 50_000, "max_amount": 2_000_000,
          "min_term_months": 6, "max_term_months": 84}


def test_starter_credit_grid_is_valid_and_inside_limits() -> None:
    t = starter_rule("personal_loan", LIMITS)
    validate_action(t["action"])
    g = t["action"]["grid"]
    assert set(g["rates"]) == {"A", "B", "C", "D"}
    assert g["amount_bands"][0] == 0 and g["term_bands"][0] == 0
    vals = action_values_pct(t["action"])
    assert min(vals) >= 8.0 and max(vals) <= 14.0
    # best tier is cheapest, weakest dearest
    assert g["rates"]["A"][0][0] < g["rates"]["D"][0][0]
    assert t["predicate"] == {"field": "product", "op": "eq", "value": "personal_loan"}


def test_starter_deposit_grid_uses_any_row_and_pays_more_for_more() -> None:
    t = starter_rule("fixed_deposit", {"min_rate": 0.02, "max_rate": 0.05,
                                       "min_amount": 10_000, "max_amount": 5_000_000,
                                       "max_term_months": 60})
    validate_action(t["action"])
    rows = t["action"]["grid"]["rates"][ANY_TIER]
    assert rows[-1][0] >= rows[0][0]


def test_starter_without_limits_refuses() -> None:
    with pytest.raises(TemplateError):
        starter_rule("personal_loan", {"min_rate": None, "max_rate": 0.1})


def test_starter_without_amount_or_term_limits_is_one_cell() -> None:
    t = starter_rule("personal_loan", {"min_rate": 0.08, "max_rate": 0.12})
    validate_action(t["action"])
    assert t["action"]["grid"]["amount_bands"] == [0.0]
    assert t["action"]["grid"]["term_bands"] == [0.0]
