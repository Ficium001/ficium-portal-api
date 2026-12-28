"""Several people ask together (db/148): what arrives, what the bank's rules read, who signs, on a real Postgres."""

# ruff: noqa: E501, F811  (SQL reads better on one line; the fixtures)
from __future__ import annotations

import asyncio
import json
import re
import uuid
from typing import Any

import pytest
from ficium_contract import ContractError, validate_acceptance_request, validate_event

from app.api import esign, joint_requests
from app.api.acceptance import _decide
from app.core.autobid_facts import build_facts, load_request, request_object
from app.core.deal_report import _client as client_section
from tests.test_bank_answers_db import Accepted, a  # noqa: F401
from tests.test_bank_api_story_db import bank  # noqa: F401
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN, World, w  # noqa: F401
from tests.test_deals_db import d  # noqa: F401
from tests.test_test_requests_db import _offer, kit  # noqa: F401

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")

PARTNER = {"role": "co_applicant", "liability_type": "joint_and_several", "profile": {
    "kyc_verified": True, "age": 34, "employment_status": "employed", "gross_monthly_income": 65000, "income_basis": "told",
    "has_existing_loans": True, "existing_monthly_repayment": 3000}}
JOINT = {"gross_monthly_income": 150000, "existing_monthly_repayment": 15000, "dsr_current_pct": 10.0, "dsr_post_pct": 35.1, "net_worth": 3_100_000}
DEV = {"role": "co_applicant", "released_identity": {"full_name": "Dev Test", "email": "dev@test.mu", "document_number": "D1"}}


def arrive(w: World, rid: str | None = None, seq: int = 1, **over: Any) -> str:
    rid = rid or str(uuid.uuid4())
    data = {"request_id": rid, "anon_borrower_id": str(uuid.uuid4()), "product_type": "mortgage", "amount": 6_000_000, "currency": "MUR", "term_months": 240,
            "phase1": {"kyc_verified": True, "age": 36, "gross_monthly_income": 85000, "existing_monthly_repayment": 12000, "has_existing_loans": False,
                       "dsr_current_pct": 14.1, "dsr_post_pct": 61.9, "net_worth": 400_000}, "created_at": "2026-12-28T05:00:00Z", **over}
    envelope = {"id": f"evt_01J9TEST{seq:07d}", "type": "request.published", "version": 1, "source": "borrower", "occurred_at": "2026-12-28T05:00:00Z",
                "aggregate_id": rid, "sequence": seq, "data": data}
    validate_event(envelope)
    w.q("SELECT integration.apply_request_published(%s::jsonb)", json.dumps(envelope))
    w.q("SELECT integration.apply_request_live(%s)", rid)
    return rid


def facts(w: World, rid: str) -> dict[str, Any]:
    return w.q("SELECT institution.routing_facts(%s, %s)", w.bank, rid)


def choose(w: World, figures: str) -> None:
    w.q("UPDATE institution.institution SET joint_figures = %s WHERE id = %s", figures, w.bank)


def test_the_bank_reads_everyone_together_or_the_first_person(w: World) -> None:
    rid = arrive(w, co_applicants=[PARTNER], joint=JOINT)
    f = facts(w, rid)
    assert (f["joint"], f["gross_monthly_income"], f["dsr_post_pct"], f["existing_monthly_repayment"], f["has_existing_loans"]) == (True, 150000, 35.1, 15000, True)
    assert f["net_worth_band"] == w.q("SELECT institution.net_worth_facts(%s, %s) ->> 'net_worth_band'", w.bank, rid) == "1M-5M"
    choose(w, "first")
    f = facts(w, rid)
    assert (f["joint"], f["gross_monthly_income"], f["dsr_post_pct"], f["has_existing_loans"], f["net_worth_band"]) == (True, 85000, 61.9, False, "< 500k")


def test_one_person_is_read_as_before(w: World) -> None:
    f = facts(w, arrive(w))
    assert (f["joint"], f["gross_monthly_income"], f["net_worth_band"]) == (False, 85000, "< 500k")


def test_a_guarantor_adds_no_income(w: World) -> None:
    f = facts(w, arrive(w, co_applicants=[{**PARTNER, "role": "guarantor", "liability_type": "guarantor"}]))
    assert (f["joint"], f["gross_monthly_income"], f["has_existing_loans"]) == (True, 85000, False)


def test_the_exact_net_worth_is_nowhere_a_bank_can_look(w: World) -> None:
    rid = arrive(w, co_applicants=[PARTNER], joint=JOINT)
    assert not re.search("3100000|net_worth", json.dumps(w.q("SELECT metadata FROM marketplace.request WHERE id = %s", rid)))


def test_a_partner_who_joins_later_changes_the_request(w: World) -> None:
    rid = arrive(w)
    arrive(w, rid, 2, co_applicants=[PARTNER], joint=JOINT)
    assert facts(w, rid)["gross_monthly_income"] == 150000


def test_automatic_offers_and_the_banks_own_system_read_the_same(f: Flow) -> None:
    rid = arrive(f.w, co_applicants=[PARTNER], joint=JOINT)
    with f.role("portal_service", None) as s:
        row = load_request(s, rid, f.w.bank)
        assert row is not None
        got, sent = build_facts(row), request_object(row)
    assert (got["joint"], got["gross_monthly_income"], got["dsr_post_pct"], got["has_existing_loans"]) == (True, 150000, 35.1, True)
    assert [(p["role"], p["gross_monthly_income"]) for p in sent["people"]] == [("first", 85000), ("co_applicant", 65000)]
    assert "3100000" not in json.dumps(sent, default=str)


def test_whose_figures_count_takes_two_people(f: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api import bids
    monkeypatch.setattr(joint_requests, "service_session", bids.service_session)
    w = f.w
    w.q("RESET ROLE")
    assert w.q("SELECT default_on FROM governance.four_eyes_catalog WHERE category = 'product.joint_set'") is True
    change = w.q("SELECT governance.describe_change('product.joint_set', %s, %s)", w.bank, json.dumps({"figures": "first"}))
    assert json.dumps(change).count("first person") == 1
    w.refused(lambda: w.q("UPDATE institution.institution SET joint_figures = 'mine' WHERE id = %s", w.bank), "joint_figures")


def test_a_rule_can_ask_for_two_people(w: World) -> None:
    assert "joint" in w.q("SELECT array_agg(x ->> 'field') FROM jsonb_array_elements(institution.routing_fields(%s)) x", w.bank)
    assert w.q("SELECT institution.condition_problem(institution.step_fields(%s), %s)", w.bank, json.dumps({"field": "joint", "op": "eq", "value": True})) is None


@pytest.fixture
def joint(a: Accepted) -> Accepted:
    """The deal of the shared fixture, as two people's."""
    a.w.q("RESET ROLE")
    a.w.q("UPDATE marketplace.bid_acceptance SET co_applicants = %s WHERE bid_id = %s RETURNING 1",
          json.dumps([{"role": "co_applicant", **DEV["released_identity"]}]), a.bid)
    return a


def test_the_acceptance_brings_both_and_a_no_erases_both(f: Flow) -> None:
    w = f.w
    bid = str(w.place())
    w.q("RESET ROLE")
    w.q("INSERT INTO integration.request_shadow (request_id, anon_borrower_id, product_type, amount, currency, phase1, created_at, last_event_id, last_sequence) "
        "SELECT id, consumer_id, 'mortgage', amount, 'MUR', '{}', now(), 'e', 1 FROM marketplace.request WHERE id = %s ON CONFLICT (request_id) DO UPDATE SET anon_borrower_id = EXCLUDED.anon_borrower_id RETURNING 1", w.request)
    body = {"bid_id": bid, "request_id": w.request, "anon_borrower_id": w.consumer, "consent_ref": "consent_x",
            "released_identity": {"full_name": "Asha Test", "email": "asha@test.mu"}, "co_applicants": [DEV]}
    validate_acceptance_request(body)
    with pytest.raises(ContractError):
        validate_acceptance_request({**body, "co_applicants": [{"role": "co_applicant", "released_identity": {"full_name": "Dev", "employer": "X"}}]})
    with f.role("portal_service", None) as s:
        status, _, _ = _decide(s, body)
        s.commit()
    assert status == 200
    held = "SELECT jsonb_build_array(full_name, co_applicants, marketplace.client_names(full_name, co_applicants)) FROM marketplace.bid_acceptance WHERE bid_id = %s"
    w.q("RESET ROLE")
    assert w.q(held, bid) == ["Asha Test", [{"role": "co_applicant", **DEV["released_identity"]}], "Asha Test and Dev Test"]
    assert w.q("SELECT marketplace.settle_acceptance(%s, 'declined', 'other', NULL)", bid) is True
    assert w.q(held, bid) == [None, None, None]


def test_names_read_as_a_sentence(w: World) -> None:
    def names(*others: str) -> str:
        return w.q("SELECT marketplace.client_names('Asha', %s)", json.dumps([{"full_name": n} for n in others]))
    assert (names(), names("Dev"), names("Dev", "Ravi")) == ("Asha", "Asha and Dev", "Asha, Dev and Ravi")


def test_everyone_signs_in_any_order_and_the_bank_last(joint: Accepted, monkeypatch: pytest.MonkeyPatch) -> None:
    w, mail = joint.w, []

    async def send(to: str, subject: str, html: str) -> None:
        mail.append((to, html))

    async def file(path: str) -> bytes:
        return b"pdf"
    monkeypatch.setattr(esign, "run_async", lambda fn, *args: asyncio.run(fn(*args)))
    monkeypatch.setattr(esign, "_send_email", send)
    monkeypatch.setattr(esign, "_storage_download", file)
    monkeypatch.setattr(esign, "_document_path_allowed", lambda *_: True)
    monkeypatch.setattr(esign, "_require_module", lambda *_: None)
    deal, member = joint.deal("id"), w.maker
    w.q("INSERT INTO marketplace.credit_decision (pipeline_id, stage_instance_id, institution_id, outcome, source, external_reference, decided_at) SELECT id, current_stage_id, institution_id, 'approved', 'api', 'CR-1', now() FROM marketplace.loan_pipeline WHERE id = %s RETURNING 1", deal)
    with joint.f.role("portal_service", None) as s:
        env = esign.create_envelope({"entity_type": "offer_letter", "entity_id": deal, "title": "Letter", "document_path": "x", "borrower_name": "A B", "borrower_email": "a@b.test",
                                     "countersigner_name": "Officer", "countersigner_email": "o@bank.test", "countersigner_ref": member},
                                    s, {"institution_id": w.bank, "sub": w.q("SELECT auth_user_id FROM institution.member WHERE id = %s", member), "user_role": "admin"})["envelope_id"]
    assert [m[0] for m in mail] == ["a@b.test", "dev@test.mu", "o@bank.test"] and len({re.search("/sign/([^']+)", m[1])[1] for m in mail}) == 3  # type: ignore[index]
    w.q("RESET ROLE")
    order = w.q("SELECT array_agg(display_name || ':' || party ORDER BY sign_order) FROM institution.esign_signer WHERE envelope_id = %s", env)
    assert order == ["A B:borrower", "Dev Test:borrower", "Officer:institution"]
    w.q("UPDATE institution.esign_signer SET otp_verified_at = now() WHERE envelope_id = %s RETURNING 1", env)

    def sign(n: int) -> str:
        return w.q("SELECT institution.esign_sign(id, '10.0.0.1', 'x') FROM institution.esign_signer WHERE envelope_id = %s AND sign_order = %s", env, n)
    w.refused(lambda: sign(3), "ESIGN_OUT_OF_ORDER")
    assert sign(2) == "partially_signed"
    w.refused(lambda: sign(3), "ESIGN_OUT_OF_ORDER")
    assert (sign(1), sign(3)) == ("partially_signed", "completed")


def test_a_test_request_for_two_goes_all_the_way(d: Flow, kit: Any) -> None:
    made = kit("POST", "/test-requests", 201, json={"product_type": "mortgage", "joint": True})
    rid = made["request_id"]
    asked = next(r for r in kit("GET", "/requests")["requests"] if r["request_id"] == rid)
    assert asked["facts"]["joint"] is True and [p["role"] for p in asked["people"]] == ["first", "co_applicant"]
    assert sum(p["gross_monthly_income"] for p in asked["people"]) == asked["facts"]["gross_monthly_income"]
    bid = kit("POST", "/bids", 201, json=_offer(asked))["id"]
    kit("POST", f"/test-requests/{rid}/answer", json={"answer": "accept"})
    client = kit("GET", f"/bids/{bid}/client")
    assert client["full_name"].startswith("Test Client") and [c["full_name"][:12] for c in client["co_applicants"]] == ["Test Partner"]
    assert len(client["people"]) == 2
    alone = kit("POST", "/test-requests", 201, json={"product_type": "mortgage"})["request_id"]
    one = next(r for r in kit("GET", "/requests")["requests"] if r["request_id"] == alone)
    assert one["people"] == [] and one["facts"]["joint"] is False


def test_the_deal_record_names_the_second_income() -> None:
    row = {"facts": {"gross_monthly_income": 150000, "co_applicants": [PARTNER]}, "joint": {"gross_monthly_income": 150000}, "params": {}, "risk_tier": None,
           "tier_source": None, "tier_detail": None, "risk_score": None, "home_currency": "MUR", "currency": "MUR", "home_rate": 1, "quote": None}
    try:
        said = dict(client_section(row).facts or [])
    except KeyError as e:
        pytest.fail(f"the record needs {e}")
    assert said["Monthly income, together"].endswith("150,000") and "65,000 a month" in said["Person 2 on this request"]
