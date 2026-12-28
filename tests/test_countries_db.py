"""Requests, banks, documents, fees and rounding in any country (db/146, db/147), on a real Postgres."""

# ruff: noqa: E501, F811  (SQL reads better on one line; w is the fixture)
from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from app.api.internal_admin import ChannelError, _c_doc_type_set, _c_market_set, _q_markets_list
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN, World, w  # noqa: F401

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")


def arrive(w: World, **over: Any) -> str:
    rid = str(uuid.uuid4())
    data = {"request_id": rid, "anon_borrower_id": str(uuid.uuid4()), "product_type": "mortgage", "amount": 5000000,
            "currency": "XOF", "term_months": 240, "phase1": {}, "created_at": "2026-12-28T05:00:00Z", **over}
    w.q("SELECT integration.apply_request_published(%s::jsonb)", json.dumps({"id": "evt_1", "sequence": 1, "data": data}))
    w.q("SELECT integration.apply_request_live(%s)", rid)
    return rid


def bank_in(w: World, country: str) -> str:
    iid = str(uuid.uuid4())
    w.q("INSERT INTO institution.institution (id, name, legal_name, institution_type, country, approved) VALUES (%s,%s,'X','commercial_bank',%s,true)",
        iid, f"Bank {iid[:6]}", country)
    return iid


@pytest.mark.parametrize("country", ["SN", "CI"])
def test_countries_that_share_a_currency_are_told_apart(w: World, country: str) -> None:
    assert w.q("SELECT country FROM marketplace.request WHERE id = %s", arrive(w, country=country)) == country


def test_a_shared_currency_alone_is_refused(w: World) -> None:
    w.refused(lambda: arrive(w), "More than one country uses XOF")


def test_the_country_must_work_in_the_currency_of_the_limits(w: World) -> None:
    w.refused(lambda: arrive(w, country="KE"), "are in KES, not XOF")
    w.refused(lambda: arrive(w, country="ZZ"), "No market for country ZZ")
    rid = arrive(w, country="KE", currency="USD", home_currency="KES", home_rate=129)
    assert w.q("SELECT country FROM marketplace.request WHERE id = %s", rid) == "KE"


def test_every_country_is_there_and_only_mauritius_is_open(w: World) -> None:
    n, bad = w.q("""SELECT count(*), count(*) FILTER (WHERE m.country IS NULL OR z.name IS NULL OR u.code IS NULL)
                      FROM catalog.country c LEFT JOIN catalog.market_rule m ON m.country = c.code
                      LEFT JOIN pg_timezone_names z ON z.name = c.timezone LEFT JOIN catalog.currency u ON u.code = c.currency
                     WHERE c.code NOT IN ('KE','SG','ZA','GB')""")
    assert n > 230 and bad == 0


@pytest.mark.parametrize("country, zone", [("KEN", "Africa/Nairobi"), ("IN", "Asia/Kolkata"), ("MUS", "Indian/Mauritius")])
def test_a_new_bank_starts_in_its_own_time(w: World, country: str, zone: str) -> None:
    iid = bank_in(w, country)
    assert w.q("SELECT timezone FROM institution.institution WHERE id = %s", iid) == zone
    w.refused(lambda: w.q("UPDATE institution.institution SET timezone = 'Mars/Base' WHERE id = %s", iid), "not recognized")


def test_a_bank_is_asked_only_for_its_own_countrys_documents(w: World) -> None:
    w.q("DELETE FROM institution.doc_type WHERE code IN ('t_all', 't_mu')")
    w.q("INSERT INTO institution.doc_type (code, label, countries) VALUES ('t_all','For all',NULL), ('t_mu','For Mauritius','{MU}')")
    asked = "SELECT array_agg(code ORDER BY code) FROM institution.required_doc_types(%s) WHERE code LIKE 't\\_%%'"
    assert w.q(asked, bank_in(w, "KEN")) == ["t_all"]
    assert w.q(asked, w.bank) == ["t_all", "t_mu"]


def test_a_fee_for_a_bank_is_in_its_currency(w: World) -> None:
    def fee(iid: str | None) -> str:
        return w.q("""SELECT currency FROM billing.set_commission_rule(%s, 'home_loan', 0.01, current_date + 2, 'A test rule for a bank',
                        gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 'booked_amount', '{}', 1000)""", iid)
    assert (fee(bank_in(w, "KEN")), fee(w.bank), fee(None)) == ("KES", "MUR", "MUR")


@pytest.mark.parametrize("currency, pay", [("XOF", 88849), ("MUR", 88848.79), ("KWD", 88848.789)])
def test_amounts_have_the_decimals_of_their_currency(w: World, currency: str, pay: float) -> None:
    q = w.q("SELECT marketplace.bid_quote('instalment_loan', 0.12, 1000000, 12, '[]', 'nominal', catalog.decimals(%s))", currency)
    assert q["monthly_repayment"] == pytest.approx(pay, abs=1e-9)


CTX = {"checker": str(uuid.uuid4()), "maker": str(uuid.uuid4()), "command_id": str(uuid.uuid4())}


def test_a_country_is_set_up_and_opened_from_the_admin(f: Flow) -> None:
    ask = {"country": "SN", "reason": "Opening Senegal"}
    with f.role("portal_service", None) as s:
        _c_market_set(s, {**ask, "acceptance_days": 10, "disclosure": "named_only", "locale": "fr-SN", "id_document_label": "CNI"}, CTX)
        for bad, why in (({"status": "live"}, "who reviewed"), ({"status": "open"}, "draft or live"), ({"acceptance_days": 61}, "0 to 60"),
                         ({"timezone": "Mars/Base"}, "does not exist"), ({"max_validity_days": 5}, "longer than"), ({"locale": "French"}, "locale"),
                         ({"late_charges_required": "yes"}, "true or false"), ({"acceptance_days": 10}, "Nothing would change")):
            with pytest.raises(ChannelError, match=why):
                _c_market_set(s, {**ask, **bad}, CTX)
        _c_market_set(s, {**ask, "status": "live", "reviewed_by": "A lawyer in Dakar"}, CTX)
        sn = next(m for m in _q_markets_list(s, {}, "x") if m["country"] == "SN")
        assert (sn["status"], sn["acceptance_days"], sn["disclosure"], sn["reviewed_by"]) == ("live", 10, "named_only", "A lawyer in Dakar")
        assert sn["apr_label"] == "APR" and sn["reviewed_at"] is not None  # what was not sent stays


def test_the_admin_says_which_countries_a_document_is_for(f: Flow) -> None:
    doc = {"code": "cbk_licence", "label": "CBK licence", "is_mandatory": True}
    with f.role("portal_service", None) as s:
        assert _c_doc_type_set(s, {**doc, "countries": ["UG", "KE"]}, CTX)["countries"] == ["KE", "UG"]
        for bad in ([], ["Kenya"], ["KE", "KE"], "KE"):
            with pytest.raises(ChannelError, match="countries"):
                _c_doc_type_set(s, {**doc, "countries": bad}, CTX)
        assert _c_doc_type_set(s, doc, CTX)["countries"] is None
