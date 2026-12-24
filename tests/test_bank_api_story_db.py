# ruff: noqa: E501, F811 — SQL and the shared fixtures
"""One deal from the request to the closed account, worked only through /v1, on a real database.

FastAPI builds every answer from its model (api/v1/schemas.py) and gives a 500 when the data does
not fit, so this is the proof that the documented answers are the real ones."""
from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app import deps
from app.api.v1 import deals
from app.core.acceptance_effects import after_acceptance
from app.core.scopes import SCOPES
from app.core.webhook_events import CATALOG
from app.main import app
from tests.test_api_read_deals_db import CLIENT, _accept
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN, _key
from tests.test_deals_db import _license, d  # noqa: F401

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
TODAY = date.today().isoformat()


@pytest.fixture
def bank(d: Flow, monkeypatch: pytest.MonkeyPatch) -> Any:
    from app.api import bids

    w = d.w
    monkeypatch.setattr(deals, "_svc", bids.service_session)
    _license(d)
    w.q("INSERT INTO billing.commission_rule (institution_id, rate, effective_from, reason, command_id, set_by, approved_by) "
        "VALUES (%s, 0.005, current_date - 1, 'Story test rate', gen_random_uuid(), gen_random_uuid(), gen_random_uuid())", w.bank)
    w.q("INSERT INTO institution.webhook (institution_id, label, endpoint_url, event_types, signing_secret, mc_status, active) "
        "VALUES (%s, 'LOS', 'https://los.test/x', (SELECT jsonb_agg(x) FROM unnest(%s::text[]) x), 'enc:v1:test', 'approved', true)",
        w.bank, [e.key for e in CATALOG])
    w.q("INSERT INTO governance.four_eyes_catalog (category, label, screen, maker_module) VALUES ('bid.improve','Improve','Bids','inst:marketplace') ON CONFLICT DO NOTHING")
    w.four_eyes("bid.submit", False)
    w.four_eyes("bid.improve", False)
    w.q("UPDATE institution.pipeline_stage_def SET requires_maker_checker = false")
    key = {"institution_id": str(w.bank), "scopes": [s.key for s in SCOPES], "key_id": str(_key(w)), "auth_method": "api_key"}

    async def who() -> dict[str, Any]:
        return key

    app.dependency_overrides[deps.api_key_claims] = who

    def call(method: str, path: str, status: int = 200, **sent: Any) -> Any:
        r = d.http.request(method, f"/v1{path}", **sent)
        assert r.status_code == status, f"{method} {path}: {r.status_code} {r.text}"
        return r.json()

    return call


def test_a_deal_from_request_to_closed_account(d: Flow, bank: Any) -> None:
    w = d.w
    [asked] = bank("GET", "/requests")["requests"]
    assert asked["request_id"] == str(w.request) and asked["already_bid"] is False
    assert "risk_tier" not in asked["facts"], "a fact we do not have is left out, not null"

    offer = {"request_id": asked["request_id"], "rate": 0.0875, "rate_type": "fixed", "amount_offered": 250000, "term_months": 240,
             "conditions": "Subject to income verification.",
             "fee_structure": {"fees": [{"label": "Processing fee", "type": "percent", "value": 1, "when": "upfront"}]}}
    bid = bank("POST", "/bids", 201, json=offer, headers={"Idempotency-Key": "los-2027-000123"})["id"]
    assert bank("POST", "/bids", 201, json=offer, headers={"Idempotency-Key": "los-2027-000123"})["id"] == bid
    bank("POST", f"/bids/{bid}/improve", 201, json={"rate": 0.085})
    [mine] = bank("GET", "/bids?status=submitted")["bids"]
    # Numbers, not text, and the words as they were sent.
    assert (mine["rate"], mine["amount_offered"], mine["version"]) == (0.085, 250000, 2)
    assert mine["conditions"] == offer["conditions"] and mine["fee_structure"]["quote"]["apr"] > 0.085
    assert mine["submitted_at"].endswith("Z")

    _accept(d, bid)
    loan = w.q("SELECT id::text FROM marketplace.loan_pipeline WHERE bid_id = %s", bid)
    with d.role("portal_service", None) as s:
        after_acceptance(s, {"institution_id": str(w.bank), "pipeline_id": loan, "amount_offered": 250000, "rate": 0.085, "term_months": 240}, str(w.request), bid)
        s.commit()
    client = bank("GET", f"/bids/{bid}/client")
    assert {k: client[k] for k in CLIENT} == CLIENT and client["loan_id"] == loan

    needs = bank("GET", f"/pipeline/{loan}/booking/requirements")
    assert needs == {"loan_id": loan, "requires": {"monthly_amount": False, "term_months": False}}
    while (deal := bank("GET", f"/pipeline/{loan}"))["status"] == "active":
        w.q("UPDATE marketplace.deal_document SET status = 'verified'")
        stage = next(s for s in deal["stages"] if s["stage_id"] == deal["stage_id"])
        if stage["credit_decision"]:
            said = bank("POST", f"/pipeline/{loan}/credit-decision", 201, json={
                "outcome": "approved_with_conditions", "external_reference": "CR-2027-0042", "conditions": ["Proof of income"]})
            assert said["loan_id"] == loan and said["decided_at"].endswith("Z")
        else:
            said = bank("PUT", f"/pipeline/{loan}/stages/{stage['stage_id']}/advance", json={"note": "Checked"})
            assert said["status"] == "completed"
    assert said["pipeline_completed"] is True

    booking = {"core_reference": "LN-000817", "booked_on": TODAY, "disbursed_amount": 250000}
    assert bank("POST", f"/pipeline/{loan}/booking", 201, json=booking)["disbursed_amount"] == 250000
    assert bank("PUT", f"/pipeline/{loan}/booking", json={**booking, "core_reference": "LN-000818"})["corrected_count"] == 1
    ended = bank("POST", f"/pipeline/{loan}/booking/closure", json={"closed_on": TODAY, "reason": "Client repaid early"})
    assert ended["closed_on"] == TODAY and "api_key_id" not in ended, "only what is documented leaves"

    deal = bank("GET", f"/pipeline/{loan}")
    assert deal["booking"]["core_reference"] == "LN-000818" and deal["credit_decisions"][0]["conditions"] == ["Proof of income"]
    assert bank("GET", "/pipeline?status=completed")["deals"][0]["core_reference"] == "LN-000818"
    totals = bank("GET", "/analytics/summary?days=30")
    assert totals["bids"]["avg_rate"] == 0.085 and totals["pipelines"]["avg_completion_days"] == 0

    # Every event it caused carries the fields the reference promises.
    w.q("RESET ROLE")
    w.cur.execute("SELECT event_type, payload FROM institution.webhook_delivery")
    sent = {event: payload for event, payload in w.cur.fetchall()}
    assert set(sent) >= {"bid.accepted", "identity.revealed", "pipeline.stage_changed", "deal.credit_decided",
                         "deal.booked", "deal.booking_corrected", "deal.booking_closed"}
    for event in CATALOG:
        assert set(event.fields) <= set(sent.get(event.key, event.fields)), event.key
