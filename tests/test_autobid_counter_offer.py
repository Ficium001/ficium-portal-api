# ruff: noqa: E501, F811 — SQL and the shared fixtures
"""Autobid offers the most a client qualifies for, and judges the debt ratio with the interest in it."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from app.core import autobid_engine as eng
from app.core.autobid_rules import (
    RuleValidationError,
    facts_at_price,
    price_explained,
    validate_action,
)
from app.core.counter_offer import BankLimits, repayment_share
from tests.test_bid_flow_db import Flow, _ws, f  # noqa: F401
from tests.test_bid_rules_db import DSN

ACTION: dict[str, Any] = {"rate_pct": 8.75, "rate_type": "fixed", "amount": {"mode": "qualified"},
                          "term": {"mode": "requested"}, "rate_valid_days": 14}
FACTS: dict[str, Any] = {"amount": 1_000_000, "term_months": 120, "gross_monthly_income": 30_000,
                         "existing_monthly_repayment": 5_000, "risk_tier": "B", "dsr_post_pct": 44.4}
BANK = BankLimits(max_share=0.4, instalments=True)


def _ratio(amount: float, rate_pct: float, facts: dict[str, Any] = FACTS) -> float:
    r = repayment_share(amount=amount, rate=rate_pct / 100, term=facts["term_months"], monthly_fees=0, facts=facts)
    assert r is not None
    return r


def test_offers_the_most_that_fits_and_says_why() -> None:
    validate_action(ACTION)
    p = price_explained(ACTION, FACTS, None, BANK)
    assert p.bid and p.bid.amount < 1_000_000 and _ratio(p.bid.amount, 8.75) <= 0.4 < _ratio(p.bid.amount + 1_000, 8.75)
    assert p.bid.counter_reason and "income" in p.bid.counter_reason
    assert "counter_reason" not in p.bid.suggested()       # not in the contract with a bank's engine
    full = price_explained(ACTION, {**FACTS, "amount": 200_000}, None, BANK).bid
    assert full and full.amount == 200_000 and full.counter_reason is None


@pytest.mark.parametrize(("facts", "limits", "why"), [
    ({**FACTS, "gross_monthly_income": None}, BANK, "income isn't known"),
    (FACTS, BankLimits(instalments=True), "no repayment limit"),
    (FACTS, None, "instalments"),
    ({**FACTS, "existing_monthly_repayment": 12_000}, BANK, "no amount fits"),
    (FACTS, BankLimits(min_amount=900_000, max_share=0.4, instalments=True), "no amount fits"),
])
def test_never_falls_back_to_the_full_amount(facts: dict[str, Any], limits: Any, why: str) -> None:
    p = price_explained(ACTION, facts, None, limits)
    assert p.bid is None and p.declined and why in (p.reason or "")


def test_the_amount_fits_at_the_rate_of_its_own_band() -> None:
    # Smaller loans cost more here, so the amount that fits at the big loan's rate may not fit at its own.
    grid = {**ACTION, "grid": {"amount_bands": [0, 700_000], "term_bands": [0], "rates": {"ANY": [[18.0], [6.0]]}}}
    grid.pop("rate_pct")
    p = price_explained(grid, FACTS, None, BANK)
    assert p.bid and p.bid.rate_pct == 18.0 and _ratio(p.bid.amount, 18.0) <= 0.4


def test_the_banks_maximum_applies_too() -> None:
    p = price_explained(ACTION, FACTS, None, BankLimits(max_amount=300_000, max_share=0.4, instalments=True))
    assert p.bid and p.bid.amount == 300_000 and "product" in (p.bid.counter_reason or "")


def test_the_ratio_a_rule_reads_includes_interest() -> None:
    ask = {**ACTION, "amount": {"mode": "requested"}}
    # What came with the request: (5,000 + 1,000,000 / 120) / 30,000 = 44.4 %.
    assert facts_at_price(ask, FACTS, None, BANK)["dsr_post_pct"] == 58.4
    assert facts_at_price(ACTION, FACTS, None, BANK)["dsr_post_pct"] <= 40       # at the amount it offers
    assert facts_at_price(ask, FACTS, None, None) == FACTS
    assert facts_at_price(ask, {"amount": 1, "term_months": 1}, None, BANK) == {"amount": 1, "term_months": 1}


def test_unknown_amount_mode_is_still_refused() -> None:
    with pytest.raises(RuleValidationError):
        validate_action({**ACTION, "amount": {"mode": "affordable"}})


# ── against a real database ──────────────────────────────────────────────────

@pytest.fixture
def run(f: Flow, monkeypatch: pytest.MonkeyPatch) -> Any:
    from app.api import bids

    monkeypatch.setattr(eng, "service_session", bids.service_session)
    w = f.w
    w.q("UPDATE institution.product_config SET max_repayment_share = 0.4 WHERE institution_id = %s", w.bank)
    w.q("UPDATE marketplace.request SET term_months = 120, metadata = metadata || %s::jsonb WHERE id = %s",
        json.dumps({"gross_monthly_income": 30_000, "existing_monthly_repayment": 5_000, "dsr_post_pct": 44.4}), w.request)

    def go(action: dict[str, Any], most: int) -> eng.Outcome:
        w.q("UPDATE autobid.rule SET status = 'retired' WHERE institution_id = %s", w.bank)
        rule = w.q("INSERT INTO autobid.rule (institution_id, name, status, created_by) VALUES (%s, %s, 'active', %s) RETURNING id", w.bank, f"At most {most}", w.maker)
        predicate = {"all": [{"field": "currency", "op": "eq", "value": "MUR"}, {"field": "dsr_post_pct", "op": "lte", "value": most}]}
        version = w.q("INSERT INTO autobid.rule_version (rule_id, institution_id, version_no, predicate, action, guardrails, submitted_by, approved_by, approved_at) "
                      "VALUES (%s, %s, 1, %s, %s, %s, %s, %s, now()) RETURNING id", rule, w.bank, json.dumps(predicate), json.dumps(action),
                      json.dumps({"max_bids_per_day": 10, "max_amount_per_day": 1e9}), w.maker, w.checker)
        w.q("UPDATE autobid.rule SET current_version_id = %s, live_version_id = %s WHERE id = %s", version, version, rule)
        with eng.service_session() as s:
            req = eng.load_request(s, w.request)
        assert req
        cfg = {"institution_id": w.bank, "decision_mode": "rules", "approval_mode": "queue_for_approval", "version": 1,
               "max_bids_per_day": 10, "max_amount_per_day": 1e9, "changed_by": None}
        return eng.decide_for_bank(cfg, req, datetime.now(UTC))

    return go


@pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
def test_from_the_rule_to_the_person_who_approves(run: Any, f: Flow) -> None:
    o = run(ACTION, 40)
    assert o.outcome == "queued_for_approval", o.detail
    fields = {c["field"]: c["after"] for c in _ws(f, f.w.checker)["awaiting"][0]["changes"]}
    assert fields["Counter-offer: client asked for"] == "MUR 1,000,000.00"
    assert "income" in fields["Why less"]
    assert fields["Amount offered"] == f"MUR {o.detail['amount']:,.2f}" and o.detail["amount"] < 1_000_000


@pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
def test_a_full_offer_over_the_rules_ratio_is_not_made(run: Any) -> None:
    # 44.4 % came with the request, but 58.4 % once the rule's interest is counted.
    ask = {**ACTION, "amount": {"mode": "requested"}}
    assert run(ask, 50).outcome == "no_match"
    assert run(ask, 60).outcome == "queued_for_approval"
