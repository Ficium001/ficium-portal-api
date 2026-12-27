"""A request in another currency than its market's (db/138), on a real Postgres. Same setup as test_bid_rules_db.py."""

# ruff: noqa: E501, F811  (SQL reads better on one line; w is the fixture)
from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from tests.test_bid_rules_db import DSN, World, w  # noqa: F401

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")


def arrive(w: World, **over: Any) -> str:
    rid = str(uuid.uuid4())
    for code in ("USD", "GBP"):
        w.q("INSERT INTO catalog.currency (code, name, symbol) VALUES (%s,%s,'$') ON CONFLICT DO NOTHING", code, code)
    w.q("INSERT INTO catalog.country (code, name, currency, iso3) VALUES ('GB','United Kingdom','GBP','GBR') ON CONFLICT DO NOTHING")
    data = {"request_id": rid, "anon_borrower_id": str(uuid.uuid4()), "product_type": "mortgage", "amount": 10000,
            "currency": "USD", "term_months": 240, "phase1": {}, "created_at": "2026-12-27T05:00:00Z", **over}
    w.q("SELECT integration.apply_request_published(%s::jsonb)", json.dumps({"id": "evt_1", "sequence": 1, "data": data}))
    w.q("SELECT integration.apply_request_live(%s)", rid)
    return rid


@pytest.fixture
def usd(w: World) -> World:
    w.request = arrive(w, home_currency="MUR", home_rate=46.2, anon_borrower_id=w.consumer)
    w.raw("UPDATE marketplace.request SET bid_window_closes_at = now() + interval '5 days' WHERE id = %s", w.request)
    return w


@pytest.mark.parametrize("currency, rate", [("USD", 46.2), ("GBP", 61.5)])
def test_the_market_is_the_clients_not_the_currencys(w: World, currency: str, rate: float) -> None:
    rid = arrive(w, currency=currency, home_currency="MUR", home_rate=rate)
    row = w.q("SELECT country, currency, amount, home_rate FROM marketplace.request WHERE id = %s", rid)
    assert (row[0], row[1], float(row[2]), float(row[3])) == ("MU", currency, 10000, rate)


def test_rupees_need_nothing_new(w: World) -> None:
    row = w.q("SELECT country, currency, home_rate FROM marketplace.request WHERE id = %s", arrive(w, currency="MUR"))
    assert (row[0], row[1], float(row[2])) == ("MU", "MUR", 1)


def test_without_a_rate_it_does_not_get_in(w: World) -> None:
    w.refused(lambda: arrive(w, home_currency="MUR"), "No rate from USD to MUR")


def test_limits_compare_in_the_banks_currency(usd: World) -> None:
    w = usd
    # USD 10,000 is Rs 462,000: over 400,000, under 500,000.
    w.q("UPDATE institution.product_config SET max_amount = 400000 WHERE institution_id = %s", w.bank)
    p = w.payload(amount_offered=10000)
    assert "above your maximum" in w.q("SELECT marketplace.bid_problem(%s,'submit',%s::jsonb,NULL)", w.bank, json.dumps(p))
    w.q("UPDATE institution.product_config SET max_amount = 500000 WHERE institution_id = %s", w.bank)
    assert w.q("SELECT marketplace.bid_problem(%s,'submit',%s::jsonb,NULL)", w.bank, json.dumps(p)) is None
    bid = w.place(amount_offered=10000)
    assert w.q("SELECT (integration.build_bid_payload(%s)) ->> 'currency'", bid) == "USD"
    # The last word is the table's own guard, whoever writes to it.
    w.q("UPDATE institution.product_config SET max_amount = 400000 WHERE institution_id = %s", w.bank)
    w.refused(lambda: w.q("UPDATE marketplace.bid SET amount_offered = 10001, version = version + 1 WHERE id = %s", bid), "BID_OUTSIDE_PRODUCT_LIMITS")


def test_a_fee_with_a_minimum_is_charged_in_its_own_currency(usd: World) -> None:
    w = usd
    w.accept(w.place(amount_offered=10000))
    deal = w.q("SELECT id FROM marketplace.loan_pipeline WHERE request_id = %s", w.request)
    w.raw("UPDATE marketplace.loan_pipeline SET status = 'completed', completed_at = now() WHERE id = %s", deal)
    w.raw("""INSERT INTO billing.commission_rule (institution_id, rate, min_fee, effective_from, reason, command_id, set_by, approved_by)
             VALUES (%s, 0.01, 1000, '2026-01-01', 'A test rule with a minimum', gen_random_uuid(), gen_random_uuid(), gen_random_uuid())""", w.bank)
    w.q("""SELECT marketplace.record_loan_booking(%s, %s, 'L-1', (now() at time zone 'Indian/Mauritius')::date, 10000,
             NULL, NULL, 'portal', NULL, NULL)""", deal, w.bank)
    row = w.q("SELECT currency, deal_amount, commission_amt FROM billing.commission_event WHERE pipeline_id = %s", deal)
    assert (row[0], float(row[1]), float(row[2])) == ("MUR", 462000, 4620)  # not USD 100, below the minimum


def test_market_averages_leave_other_currencies_out(usd: World) -> None:
    usd.place(amount_offered=10000)
    assert usd.q("SELECT integration.build_market_intelligence() -> 'rates'") == []


def test_autobid_leaves_it_to_a_person(usd: World) -> None:
    from app.core.autobid_engine import _ELIGIBLE_SQL
    assert "r.home_rate = 1" in _ELIGIBLE_SQL
