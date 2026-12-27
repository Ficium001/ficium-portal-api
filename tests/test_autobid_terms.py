# ruff: noqa: E501, F811 — SQL and the shared fixtures
"""An automatic offer says everything a person's offer does: fees, late payment, the reference rate.

Until now it carried none of them, so a bank that charges fees showed its clients an APR that was
too low, and a country that asks for late charges would have refused every one of them.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from app.api import autobid as autobid_api
from app.core import autobid_engine as eng
from app.core.autobid_decision import EngineAnswer
from app.core.autobid_rules import (
    RuleValidationError,
    facts_at_price,
    price_explained,
    validate_action,
)
from app.core.counter_offer import BankLimits
from tests.test_bid_flow_db import Flow, _ws, f  # noqa: F401
from tests.test_bid_rules_db import DSN

FEES = [{"label": "Processing fee", "type": "percent", "value": 1, "when": "upfront"},
        {"label": "Account fee", "type": "fixed", "value": 200, "when": "monthly"}]
ACTION: dict[str, Any] = {"rate_pct": 8.75, "rate_type": "fixed", "amount": {"mode": "requested"},
                          "term": {"mode": "requested"}, "rate_valid_days": 14, "fees": FEES,
                          "late_charges": "2% a year on the late amount"}
FACTS: dict[str, Any] = {"amount": 1_000_000, "term_months": 240, "gross_monthly_income": 40_000, "risk_tier": "B"}
BANK = BankLimits(max_share=0.4, instalments=True)


# ── the rule ─────────────────────────────────────────────────────────────────

def test_a_rule_states_its_fees() -> None:
    validate_action(ACTION)
    bid = price_explained(ACTION, FACTS).bid
    assert bid and bid.fee_structure() == {
        "fees": [{**x, "value": float(x["value"])} for x in FEES], "late_charges": "2% a year on the late amount"}
    assert bid.suggested()["fees"] == bid.fees          # a bank's own engine reads them too


def test_the_reference_travels_with_the_margin_that_was_used() -> None:
    action = {**ACTION, "reference": {"code": "PLR"}, "rate_pct": 1.5, "rate_by_tier": {"B": 2.25}}
    bid = price_explained(action, FACTS, {"PLR": 6.5}).bid
    assert bid and bid.rate_pct == 8.75 and bid.fee_structure()["reference"] == {"code": "PLR", "margin_pct": 2.25}


@pytest.mark.parametrize(("over", "why"), [
    ({"fees": [{"label": "Processing", "type": "percent", "value": 1, "when": "monthly"}]}, "once, upfront"),
    ({"fees": [{"label": "Processing", "type": "percent", "value": 101}]}, "at most 100"),
    ({"fees": [{"label": "Processing", "type": "fixed", "value": 0}]}, "above 0"),
    ({"fees": [{"label": " ", "type": "fixed", "value": 1}]}, "label"),
    ({"fees": [{"label": "x", "type": "fixed", "value": 1, "vat": 15}]}, "each needs"),
    ({"fees": FEES * 7}, "at most 12"),
    ({"fees": "none"}, "list"),
    ({"late_charges": " "}, "late_charges"),
    ({"late_charges": "x" * 501}, "500"),
])
def test_a_rule_with_unclear_fees_is_refused(over: dict[str, Any], why: str) -> None:
    with pytest.raises(RuleValidationError, match=why):
        validate_action({**ACTION, **over})


def test_monthly_fees_count_against_income() -> None:
    free = {**ACTION, "fees": []}
    assert facts_at_price(ACTION, FACTS, None, BANK)["dsr_post_pct"] == facts_at_price(free, FACTS, None, BANK)["dsr_post_pct"] + 0.5
    most = {"amount": {"mode": "qualified"}}
    tight = {**FACTS, "gross_monthly_income": 20_000}
    with_fees, without = (price_explained({**a, **most}, tight, None, BANK).bid for a in (ACTION, free))
    assert with_fees and without and with_fees.amount < without.amount


def test_fees_as_large_as_the_loan_are_not_an_offer() -> None:
    p = price_explained({**ACTION, "fees": [{"label": "Setup", "type": "fixed", "value": 5000}]}, {**FACTS, "amount": 5000})
    assert p.bid is None and "as large as the amount" in (p.reason or "")


# ── against a real database ──────────────────────────────────────────────────

@pytest.fixture
def run(f: Flow, monkeypatch: pytest.MonkeyPatch) -> Any:
    from app.api import bids

    monkeypatch.setattr(eng, "service_session", bids.service_session)
    w = f.w

    def go(action: dict[str, Any], **cfg: Any) -> eng.Outcome:
        rule = w.q("INSERT INTO autobid.rule (institution_id, name, status, created_by) VALUES (%s, 'Home loans', 'active', %s) RETURNING id", w.bank, w.maker)
        version = w.q("INSERT INTO autobid.rule_version (rule_id, institution_id, version_no, predicate, action, guardrails, submitted_by, approved_by, approved_at) "
                      "VALUES (%s, %s, 1, %s, %s, %s, %s, %s, now()) RETURNING id", rule, w.bank,
                      json.dumps({"field": "amount", "op": "gte", "value": 1}), json.dumps(action),
                      json.dumps({"max_bids_per_day": 10, "max_amount_per_day": 1e9}), w.maker, w.checker)
        w.q("UPDATE autobid.rule SET current_version_id = %s, live_version_id = %s WHERE id = %s", version, version, rule)
        with eng.service_session() as s:
            req = eng.load_request(s, w.request)
        assert req
        return eng.decide_for_bank(
            {"institution_id": w.bank, "decision_mode": "rules", "approval_mode": "pre_approved", "version": 1,
             "max_bids_per_day": 10, "max_amount_per_day": 1e9, "changed_by": w.maker, "engine_url": "https://e.example",
             "engine_signing_secret": "", "engine_timeout_ms": 1000, "engine_failure_mode": "skip", **cfg},
            req, datetime.now(UTC))

    return go


def _offer(f: Flow) -> dict[str, Any]:
    f.w.q("RESET ROLE")
    return f.w.q("SELECT fee_structure FROM marketplace.bid WHERE request_id = %s", f.w.request)


needs_db = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")


@needs_db
def test_the_client_reads_an_apr_with_the_fees_in_it(run: Any, f: Flow) -> None:
    o = run(ACTION)
    assert o.outcome == "bid_placed", o.detail
    stored = _offer(f)
    assert [x["label"] for x in stored["fees"]] == ["Processing fee", "Account fee"]
    assert stored["late_charges"] == "2% a year on the late amount"
    assert stored["quote"]["upfront_fees"] == 10_000 and stored["quote"]["monthly_fees"] == 200
    assert stored["quote"]["apr"] > 0.0875        # it was 8.75 %, the bare rate
    assert o.detail["fee_structure"]["fees"][0]["value"] == 1


@needs_db
def test_the_approver_sees_the_fees_and_they_reach_the_client(run: Any, f: Flow) -> None:
    o = run(ACTION, approval_mode="queue_for_approval")
    assert o.outcome == "queued_for_approval", o.detail
    [waiting] = _ws(f, f.w.checker)["awaiting"]
    assert "Processing fee" in str(waiting["changes"]) and "Account fee" in str(waiting["changes"])
    r = f.as_(f.w.checker).http.post(f"/approvals/{o.detail['action_id']}/approve", json={})
    assert r.status_code == 200, r.text
    assert _offer(f)["quote"]["apr"] > 0.0875


@needs_db
def test_the_offer_names_the_reference_rate(run: Any, f: Flow) -> None:
    f.w.q("INSERT INTO institution.reference_rate (institution_id, code, label, rate_pct) VALUES (%s, 'PLR', 'Prime lending rate', 6.5)", f.w.bank)
    o = run({**ACTION, "reference": {"code": "PLR"}, "rate_pct": 2.25})
    assert o.outcome == "bid_placed", o.detail
    ref = _offer(f)["reference"]
    assert (ref["code"], ref["rate_pct"], ref["margin_pct"]) == ("PLR", 6.5, 2.25)


@needs_db
def test_a_banks_own_engine_states_them_too(run: Any, f: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[Any] = []

    def ask(*a: Any, **_: Any) -> EngineAnswer:
        asked.append(a[5])
        return EngineAnswer("bid", rate_pct=9.0, rate_type="fixed", amount=900_000.0, term_months=240, rate_valid_days=14,
                            fees=[{"label": "Legal fee", "type": "fixed", "value": 15000.0, "when": "upfront"}],
                            late_charges="1% a month")

    monkeypatch.setattr(eng.autobid_decision, "ask", ask)
    o = run(ACTION, decision_mode="rules_then_external")
    assert o.outcome == "bid_placed", o.detail
    assert [x["label"] for x in asked[0]["suggested_bid"]["fees"]] == ["Processing fee", "Account fee"]
    stored = _offer(f)
    # The engine's answer is the offer: the rule's own fees are not added to it.
    assert [x["label"] for x in stored["fees"]] == ["Legal fee"] and stored["late_charges"] == "1% a month"
    assert stored["quote"]["apr"] > 0.09


@needs_db
def test_a_country_that_asks_for_more_says_so_in_words(run: Any, f: Flow) -> None:
    f.w.q("UPDATE catalog.market_rule SET late_charges_required = true WHERE country = 'MU'")
    bare = {k: v for k, v in ACTION.items() if k != "late_charges"}
    o = run(bare)
    assert o.outcome == "error" and o.detail["reason"] == "In this market an offer must state what late payment costs."


@needs_db
def test_saving_a_rule_checks_what_the_country_asks_for(f: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    from app.api import bids

    monkeypatch.setattr(autobid_api, "service_session", bids.service_session)
    loan = {"field": "product", "op": "eq", "value": "mortgage"}
    bare = {k: v for k, v in ACTION.items() if k != "late_charges"}
    autobid_api._check_product_limits(f.w.bank, loan, bare)
    f.w.q("UPDATE catalog.market_rule SET late_charges_required = true, reference_required = true WHERE country = 'MU'")
    for action, why in ((bare, "late payment"), (ACTION, "reference rate")):
        with pytest.raises(HTTPException) as e:
            autobid_api._check_product_limits(f.w.bank, loan, action)
        assert why in str(e.value.detail)


@needs_db
def test_the_preview_shows_what_the_client_would_see(f: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api import bids
    from app.core.autobid_facts import REQUEST_SQL

    body = autobid_api.PreviewRequest(predicate={"field": "amount", "op": "gte", "value": 1}, action=ACTION)

    def preview() -> dict[str, Any]:
        with bids.service_session() as svc:
            rows = svc.execute(autobid_api.text(REQUEST_SQL + " WHERE r.id = CAST(:r AS uuid)"), {"r": f.w.request}).mappings().all()
            return autobid_api._preview(svc, f.w.bank, body, autobid_api.add_tiers(svc, f.w.bank, rows), {}, {})

    out = preview()
    assert out["would_bid"] == 1 and out["sample"][0]["quote"]["apr"] > 0.0875 and out["sample"][0]["reason"] is None
    f.w.q("UPDATE catalog.market_rule SET reference_required = true WHERE country = 'MU'")
    out = preview()
    assert out["sample"][0]["bid"] is None and "reference rate" in out["sample"][0]["reason"]
