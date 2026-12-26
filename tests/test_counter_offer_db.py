# ruff: noqa: E501, F811 — SQL and the shared fixtures
"""A counter-offer from the first price to the client (db/123), against a real database."""

from __future__ import annotations

import json

import pytest

from app.api import product_limits
from tests.test_bid_flow_db import Flow, _terms, _ws
from tests.test_bid_rules_db import DSN
from tests.test_origination_controls_db import _admins, _ok, d, f, o  # noqa: F401

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")

WHY = "This is the most we can lend on your income."


def _client(f: Flow, income: float, repays: float) -> None:
    f.w.q("UPDATE marketplace.request SET metadata = metadata || %s::jsonb WHERE id = %s",
          json.dumps({"gross_monthly_income": income, "existing_monthly_repayment": repays}), f.w.request)


def _share(f: Flow, share: float | None) -> None:
    f.w.q("UPDATE institution.product_config SET max_repayment_share = %s WHERE institution_id = %s", share, f.w.bank)


def test_the_bank_sees_what_the_client_qualifies_for(f: Flow) -> None:
    f.as_(f.w.maker)
    _client(f, 25_000, 4_000)
    q = f.http.post("/marketplace/quote", json=_terms(f)).json()
    assert q["eligible"] is None                    # no limit set, nothing to judge by
    _share(f, 0.4)
    q = f.http.post("/marketplace/quote", json=_terms(f)).json()
    e = q["eligible"]
    assert q["problem"] is None                     # a suggestion, never a refusal
    assert e["limited_by"] == "income" and e["share"] == 0.4 and e["asked_share"] > 0.4
    # The database's own repayment for that amount stays inside the bank's limit.
    lower = f.http.post("/marketplace/quote", json=_terms(f, amount_offered=e["amount"])).json()
    assert (4_000 + lower["terms"]["quote"]["monthly_total"]) / 25_000 <= 0.4
    share = (4_000 + lower["terms"]["quote"]["monthly_total"]) / 25_000
    assert lower["repayment_share"] == pytest.approx(share, abs=1e-4)
    assert q["repayment_share"] == e["asked_share"]
    assert any("counter-offer" in x for x in lower["warnings"])
    said = f.http.post("/marketplace/quote", json=_terms(f, amount_offered=e["amount"], counter_reason=WHY)).json()
    assert not any("counter-offer" in x for x in said["warnings"])


def test_the_second_person_and_the_client_read_the_reason(d: Flow) -> None:
    f, w = d, d.w
    sent = f.as_(w.maker).http.post("/marketplace/bids", json=_terms(f, amount_offered=700_000, counter_reason=f"  {WHY} "))
    assert sent.status_code == 200, sent.text
    fields = {c["field"]: c["after"] for c in _ws(f, w.maker)["awaiting"][0]["changes"]}
    assert fields["Counter-offer: client asked for"] == "MUR 1,000,000.00"
    assert fields["Why less"] == WHY and fields["Amount offered"] == "MUR 700,000.00"
    assert fields["Conditions"] == "Life cover needed"
    ok = f.as_(w.checker).http.post(f"/approvals/{sent.json()['action_id']}/approve", json={})
    assert ok.status_code == 200, ok.text

    bid = _ws(f, w.maker)["live"][0]
    assert bid["counter_reason"] == WHY and bid["conditions_text"] == "Life cover needed"
    told = w.q("SELECT integration.build_bid_payload(%s)", bid["id"])
    assert told["conditions"] == {"notes": "Life cover needed", "counter_reason": WHY}
    w.accept(bid["id"])
    deal = w.q("SELECT deal_amount FROM marketplace.loan_pipeline WHERE bid_id = %s", bid["id"])
    assert deal == 700_000


def test_an_offer_for_the_full_amount_reads_as_before(f: Flow) -> None:
    f.as_(f.w.maker).http.post("/marketplace/bids", json=_terms(f))
    fields = {c["field"] for c in _ws(f, f.w.maker)["awaiting"][0]["changes"]}
    assert not fields & {"Counter-offer: client asked for", "Why less"}


def test_two_administrators_set_the_limit(o: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api import bids

    monkeypatch.setattr(product_limits, "service_session", bids.service_session)
    w = o.w
    _admins(o, "maker", "checker")
    path = f"/institution/product-limits/{w.product}"

    def stored() -> float | None:
        o.as_(w.maker)
        row = next(r for r in _ok(o.http.get("/institution/product-limits")) if r["product_id"] == str(w.product))
        return float(row["max_repayment_share"]) if row["max_repayment_share"] is not None else None

    def change(body: dict[str, float | None]) -> dict[str, str]:
        asked = _ok(o.as_(w.maker).http.put(path, json=body))
        assert asked["status"] == "pending_approval"
        rows = w.q("SELECT change -> 'rows' FROM governance.action WHERE id = %s", asked["action_id"])
        _ok(o.as_(w.checker).http.post(f"/approvals/{asked['action_id']}/approve", json={}))
        return {r["field"]: r["after"] for r in rows}

    assert change({"max_repayment_share": 0.4})["Repayments"] == "at most 40 % of income (was no limit)"
    assert stored() == 0.4
    assert "Repayments" not in change({"max_amount": 900_000})     # an older portal build
    assert stored() == 0.4
    change({"max_repayment_share": None})
    assert stored() is None
    assert o.as_(w.maker).http.put(path, json={"max_repayment_share": 1.5}).status_code == 422
