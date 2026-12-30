# ruff: noqa: E501, F811 — SQL and the shared fixtures
"""A bank tries its set-up on a request no client made: all of it works, and nobody else hears of it."""
from __future__ import annotations

import json
import uuid
from datetime import date
from typing import Any

import pytest

from app.api import test_requests as portal
from app.api.v1 import marketplace as v1
from app.api.v1 import testing
from app.core import autobid_engine as eng
from app.core import live, test_requests
from app.core.config import settings
from app.core.integration_access import integration_admin
from tests.test_bank_api_story_db import bank  # noqa: F401
from tests.test_bid_flow_db import Flow, _ws, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import d  # noqa: F401

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")


@pytest.fixture
def kit(d: Flow, bank: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from app.api import bids

    monkeypatch.setattr(settings, "test_requests", True)
    for m in (portal, testing, live, eng, v1):
        monkeypatch.setattr(m, "_svc" if m in (testing, v1) else "service_session", bids.service_session)
    return bank


def _all(d: Flow, sql: str, *a: Any) -> list[Any]:
    d.w.q("RESET ROLE")
    d.w.q("SET CONSTRAINTS ALL IMMEDIATE")      # what would happen at the commit
    d.w.cur.execute(sql, a)
    return list(d.w.cur.fetchall())


def _offer(request: dict[str, Any]) -> dict[str, Any]:
    return {"request_id": request["request_id"], "rate": 0.0875, "rate_type": "fixed",
            "amount_offered": request["facts"]["amount"], "term_months": request["facts"]["term_months"]}


def test_from_a_test_request_to_a_booked_loan(d: Flow, kit: Any) -> None:
    before = _all(d, "SELECT count(*) FROM integration.outbox")
    made = kit("POST", "/test-requests", 201, json={"product_type": "mortgage", "profile": "strong"})
    assert made["test"] is True and made["facts"]["risk_tier"] == "A" and made["facts"]["amount"] == 3_000_000
    assert made["facts"]["dsr_post_pct"] == 25 and made["facts"]["gross_monthly_income"] > 100_000
    listed = {r["request_id"]: r["test"] for r in kit("GET", "/requests")["requests"]}
    assert listed == {made["request_id"]: True, str(d.w.request): False}

    no_offer = kit("POST", f"/test-requests/{made['request_id']}/answer", 409, json={"answer": "accept"})
    assert "no offer to answer yet" in no_offer["detail"]
    bid = kit("POST", "/bids", 201, json=_offer(made))["id"]
    done = kit("POST", f"/test-requests/{made['request_id']}/answer", json={"answer": "accept"})
    assert done["bid_id"] == bid
    client = kit("GET", f"/bids/{bid}/client")
    assert client["full_name"].startswith("Test Client") and client["email"].endswith("@example.com")

    loan = done["loan_id"]
    while (deal := kit("GET", f"/pipeline/{loan}"))["status"] == "active":
        d.w.q("UPDATE marketplace.deal_document SET status = 'verified'")
        stage = next(s for s in deal["stages"] if s["stage_id"] == deal["stage_id"])
        if stage["credit_decision"]:
            kit("POST", f"/pipeline/{loan}/credit-decision", 201, json={"outcome": "approved", "external_reference": "CR-1"})
        else:
            kit("PUT", f"/pipeline/{loan}/stages/{stage['stage_id']}/advance", json={})
    assert deal["test"] is True
    today = date.today().isoformat()
    kit("POST", f"/pipeline/{loan}/booking", 201, json={"core_reference": "LN-T1", "booked_on": today, "disbursed_amount": 3_000_000})
    kit("POST", f"/pipeline/{loan}/booking/closure", json={"closed_on": today, "reason": "Test over"})

    # The bank heard everything, the client's side nothing, and Ficium charges nothing.
    events = {e: p for e, p in _all(d, "SELECT event_type, payload FROM institution.webhook_delivery")}
    assert {"request.new", "bid.accepted", "identity.revealed", "deal.booked"} <= set(events) and events["request.new"]["test"] is True
    assert _all(d, "SELECT count(*) FROM integration.outbox") == before
    assert _all(d, "SELECT error FROM integration.emit_error") == []
    assert _all(d, "SELECT count(*) FROM billing.commission_event") == [(0,)]
    audited = [a for (a,) in _all(d, "SELECT action FROM audit.event WHERE action LIKE 'test_request.%%' ORDER BY occurred_at, action")]
    assert sorted(audited) == ["test_request.accept", "test_request.created"]


def test_a_real_request_still_reaches_the_client_and_is_charged(d: Flow, kit: Any) -> None:
    """The same path without the mark, so the test above proves something."""
    d.w.place()
    assert _all(d, "SELECT count(*) FROM integration.outbox WHERE type = 'bid.placed'") == [(1,)]
    assert _all(d, "SELECT marketplace.is_test(%s)", d.w.request) == [(False,)]


def test_no_other_bank_sees_it_or_can_bid(d: Flow, kit: Any) -> None:
    w = d.w
    made = kit("POST", "/test-requests", 201, json={"product_type": "mortgage"})["request_id"]
    # The same request, made for another bank.
    w.q("RESET ROLE")
    other = w.q("INSERT INTO institution.institution (name, legal_name, institution_type, country) SELECT 'Other bank', 'Other bank Ltd', institution_type, country FROM institution.institution WHERE id = %s RETURNING id", w.bank)
    refs = _all(d, "SELECT consumer_ref FROM marketplace.request WHERE id = %s", made)
    assert refs[0][0].startswith("TEST-")
    assert made in {r["request_id"] for r in _ws(d, w.maker)["to_price"]}
    w.q("RESET ROLE")
    w.q("UPDATE marketplace.request SET test_for = %s WHERE id = %s", other, made)
    assert made not in {r["request_id"] for r in _ws(d, w.maker)["to_price"]}
    assert made not in {r["request_id"] for r in kit("GET", "/requests")["requests"]}
    refused = kit("POST", "/bids", 409, json={"request_id": made, "rate": 0.09, "rate_type": "fixed", "amount_offered": 100000, "term_months": 60})
    assert "not found" in json.dumps(refused)
    kit("POST", f"/test-requests/{made}/answer", 404, json={"answer": "cancel"})
    # Nor can anybody "answer" a real client's request.
    kit("POST", f"/test-requests/{w.request}/answer", 404, json={"answer": "accept"})


def test_the_other_answers(d: Flow, kit: Any) -> None:
    for how, reason in (("reject", "another_offer"), ("cancel", "client_cancelled")):
        made = kit("POST", "/test-requests", 201, json={"product_type": "mortgage", "profile": "weak", "amount": 200000, "term_months": 120})
        assert made["facts"]["risk_tier"] == "D" and made["facts"]["amount"] == 200000
        bid = kit("POST", "/bids", 201, json=_offer(made))["id"]
        assert kit("POST", f"/test-requests/{made['request_id']}/answer", json={"answer": how})["loan_id"] is None
        assert next(b for b in kit("GET", "/bids")["bids"] if b["id"] == bid)["closed_reason"] == reason
        again = kit("POST", f"/test-requests/{made['request_id']}/answer", 409, json={"answer": "accept"})
        assert "Make a new one" in again["detail"]
    sent = [p["reason"] for (p,) in _all(d, "SELECT payload FROM institution.webhook_delivery WHERE event_type = 'bid.rejected'")]
    assert sorted(sent) == ["another_offer", "client_cancelled"]


def test_what_is_refused(d: Flow, kit: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "does not have this product" in kit("POST", "/test-requests", 409, json={"product_type": "leasing"})["detail"]
    kit("POST", "/test-requests", 422, json={"product_type": "mortgage", "amount": -1})
    d.w.q("INSERT INTO marketplace.request (consumer_id, product_id, amount, term_months, status, idempotency_key, source, test_for) "
          "SELECT gen_random_uuid(), product_id, 1, 1, 'bidding', gen_random_uuid()::text, 'test', %s FROM marketplace.request, generate_series(1, 50) WHERE id = %s", d.w.bank, d.w.request)
    assert "50 test requests are open" in kit("POST", "/test-requests", 409, json={"product_type": "mortgage"})["detail"]
    monkeypatch.setattr(settings, "test_requests", False)
    assert "not available" in kit("POST", "/test-requests", 404, json={"product_type": "mortgage"})["detail"]
    kit("POST", f"/test-requests/{uuid.uuid4()}/answer", 404, json={"answer": "accept"})


def _autobid(d: Flow, monkeypatch: pytest.MonkeyPatch, predicate: dict[str, Any], action: dict[str, Any]) -> None:
    """The bank bids by one approved rule, at once."""
    w = d.w
    monkeypatch.setattr(settings, "autobid_engine_enabled", True)
    monkeypatch.setattr(eng, "_can_bid", lambda *_: (True, []))         # the bank's papers are not the point here
    w.q("INSERT INTO entitlements.module (module_code, name, billing_model) VALUES ('AUTOBID', 'Autobid', 'flat') ON CONFLICT DO NOTHING")
    w.q("INSERT INTO entitlements.institution_entitlement (institution_id, module_code, valid_from) VALUES (%s, 'AUTOBID', now() - interval '1 day')", w.bank)
    w.q("INSERT INTO autobid.institution_config (institution_id, enabled, decision_mode, approval_mode, max_bids_per_day, max_amount_per_day, changed_by) "
        "VALUES (%s, true, 'rules', 'pre_approved', 50, 1e9, %s)", w.bank, w.maker)
    rule = w.q("INSERT INTO autobid.rule (institution_id, name, status, created_by) VALUES (%s, 'Good clients', 'active', %s) RETURNING id", w.bank, w.maker)
    version = w.q("INSERT INTO autobid.rule_version (rule_id, institution_id, version_no, predicate, action, guardrails, submitted_by, approved_by, approved_at) "
                  "VALUES (%s, %s, 1, %s, %s, %s, %s, %s, now()) RETURNING id", rule, w.bank,
                  json.dumps(predicate),
                  json.dumps({"rate_type": "fixed", "amount": {"mode": "requested"}, "term": {"mode": "requested"}, "rate_valid_days": 14, **action}),
                  json.dumps({"max_bids_per_day": 10, "max_amount_per_day": 1e9}), w.maker, w.checker)
    w.q("UPDATE autobid.rule SET current_version_id = %s, live_version_id = %s WHERE id = %s", version, version, rule)


def test_autobid_bids_on_it_and_is_not_billed(d: Flow, kit: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _autobid(d, monkeypatch, {"field": "risk_tier", "op": "in", "value": ["A", "B"]}, {"rate_pct": 8.75})
    ids = {p: kit("POST", "/test-requests", 201, json={"product_type": "mortgage", "profile": p})["request_id"] for p in ("strong", "weak")}
    ran = dict(_all(d, "SELECT loan_request_id::text, outcome FROM autobid.execution"))
    assert ran[ids["strong"]] == "bid_placed" and ran[ids["weak"]] != "bid_placed"
    assert _all(d, "SELECT count(*) FROM entitlements.usage_event WHERE module_code = 'AUTOBID'") == [(0,)]
    assert kit("POST", f"/test-requests/{ids['strong']}/answer", json={"answer": "accept"})["loan_id"]


def test_a_deposit_is_priced_by_when_its_interest_is_paid(d: Flow, kit: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _autobid(d, monkeypatch, {"field": "product", "op": "eq", "value": "fixed_deposit"},
             {"rate_pct": 4, "interest_adjust": {"quarterly": -0.4, "at_maturity": 0}})
    d.w.q("INSERT INTO catalog.product (family_id, code, label, pricing) SELECT family_id, 'deposit', 'Deposit', 'pays_customer' FROM catalog.product LIMIT 1 ON CONFLICT DO NOTHING")
    d.w.q("INSERT INTO institution.product_config (institution_id, product_id, enabled) VALUES (%s, catalog.product_id_for_app_type('fixed_deposit'), true)", d.w.bank)
    ids = {p: kit("POST", "/test-requests", 201, json={"product_type": "fixed_deposit", "term_months": 24, "interest_payment": p})["request_id"]
           for p in ("quarterly", "at_maturity", "half_yearly")}
    rates = dict(_all(d, "SELECT request_id::text, rate::float FROM marketplace.bid"))
    assert rates.get(ids["quarterly"]) == 0.036
    assert rates.get(ids["at_maturity"]) == 0.04
    assert ids["half_yearly"] not in rates
    seen = {r["request_id"]: r["facts"].get("interest_payment") for r in kit("GET", "/requests")["requests"]}
    assert all(seen.get(i) == p for p, i in ids.items() if i in seen) and "half_yearly" in seen.values()


def test_it_is_in_no_market_figure_and_raises_no_alarm(d: Flow, kit: Any) -> None:
    figures = "SELECT integration.build_market_intelligence() - 'as_of'"
    before = _all(d, figures)
    made = kit("POST", "/test-requests", 201, json={"product_type": "mortgage"})
    kit("POST", "/bids", 201, json=_offer(made))
    kit("POST", f"/test-requests/{made['request_id']}/answer", json={"answer": "accept"})
    assert _all(d, figures) == before
    # The nightly check compares these with the client app, where a test is not.
    assert _all(d, "SELECT id FROM ops.check_request WHERE id = %s", made["request_id"]) == []
    assert _all(d, "SELECT count(*) FROM ops.check_request WHERE id = %s", d.w.request) == [(1,)]


def test_the_screen_of_the_administrators(d: Flow, kit: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.main import app

    d.as_(d.w.maker)
    assert d.http.get("/test-requests").status_code in (401, 403), "administrators only"
    app.dependency_overrides[integration_admin] = lambda: None
    page = d.http.get("/test-requests").json()
    assert page["available"] and page["requests"] == [] and "mortgage" in {p["product_type"] for p in page["products"]}
    made = d.http.post("/test-requests", json={"product_type": "mortgage"})
    assert made.status_code == 201, made.text
    [row] = d.http.get("/test-requests").json()["requests"]
    assert row["id"] == made.json()["id"] and row["status"] == "bidding" and row["bid_id"] is None and row["bid_waiting"] is False
    assert d.http.post(f"/test-requests/{row['id']}/answer", json={"answer": "cancel"}).status_code == 200
    assert d.http.get("/test-requests").json()["requests"][0]["status"] == "cancelled"
    monkeypatch.setattr(settings, "test_requests", False)
    assert d.http.get("/test-requests").json() == {"available": False, "products": [], "requests": []}


@pytest.mark.parametrize("profile", ["strong", "average", "weak"])
@pytest.mark.parametrize(("amount", "term"), [(1, 1), (250_000, 60), (1e10, 480)])
def test_the_figures_add_up(profile: str, amount: float, term: int) -> None:
    facts = test_requests.facts_for(profile, amount, term, True)
    assert facts["gross_monthly_income"] > 0 and facts["dsr_current_pct"] < facts["dsr_post_pct"]
    assert "risk_appetite" in test_requests.facts_for(profile, amount, term, False)
