# ruff: noqa: E501, F811 — SQL reads better on one line; `o` is the shared fixture
"""The proposal report from a real deal: what it reads, who may read it, and what it leaves out."""
from __future__ import annotations

import io
from typing import Any

import pytest
from pypdf import PdfReader

from app.api import deal_report
from tests.test_bid_flow_db import Flow, _terms, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import _win, d  # noqa: F401
from tests.test_origination_controls_db import (  # noqa: F401
    CREDIT,
    DEALS,
    _access,
    _chain,
    _decide,
    _ok,
    _refused,
    _rule,
    _stage,
    _to,
    o,
)

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")


@pytest.fixture
def r(o: Flow, monkeypatch: pytest.MonkeyPatch) -> Flow:
    from app.api import bids

    monkeypatch.setattr(deal_report, "service_session", bids.service_session)
    for who, name in ((o.w.maker, "Nam"), (o.w.checker, "Sha")):
        o.w.q("UPDATE institution.member SET full_name = %s WHERE id = %s", name, who)
    return o


def _standing(r: Flow, pid: str, who: str | None = None) -> dict[str, Any]:
    return _ok(r.as_(who or r.w.maker).http.get(f"/pipelines/{pid}/standing"))


def _pdf(r: Flow, pid: str, who: str) -> str:
    got = r.as_(who).http.get(f"/pipelines/{pid}/report.pdf")
    assert got.status_code == 200, got.text
    assert got.headers["content-type"] == "application/pdf" and got.headers["cache-control"] == "no-store"
    assert got.headers["content-disposition"].startswith('attachment; filename="Proposal ')
    return " ".join(" ".join(p.extract_text().split()) for p in PdfReader(io.BytesIO(got.content)).pages)


def test_a_deal_from_its_first_stage_to_its_booking(r: Flow) -> None:
    w, pid = r.w, _win(r)
    s = _standing(r, pid)
    assert s["headline"].startswith("Client documents: under way since ") and "0 of 6 documents checked." in s["headline"]
    assert (s["number"], s["of"], s["waiting_for"], s["then"]) == (1, 6, "the client", "Valuation and title search")
    assert s["holding"][0] == "Identity document: not received yet."
    assert s["due"] is None and "The deadline has stopped until the client answers." in s["headline"], "only the client can go on"
    _to(r, pid, "board_approval")
    assert "for the decision of your credit system." in _standing(r, pid)["headline"]
    _decide(r, pid, "referred_back", reason="Accounts missing")
    assert _standing(r, pid)["holding"] == ["Referred back by credit: Accounts missing."]
    _decide(r, pid, "approved_with_conditions", conditions=["Pay in the salary", "Life cover assigned"])
    stage = _to(r, pid, "disbursement")
    assert _standing(r, pid)["holding"] == [f"{c}: not received yet." for c in ("Pay in the salary", "Life cover assigned")]
    w.q("UPDATE marketplace.deal_document SET status = 'verified' WHERE pipeline_id = %s AND status <> 'verified'", pid)
    go = f"/pipelines/{pid}/stages/{stage['id']}/"
    _ok(r.as_(w.maker).http.post(go + "advance", json={}))
    s = _standing(r, pid)
    assert s["waiting_for"] == "a second person (not Nam)" and s["tone"] == "waiting" and s["then"] is None
    _ok(r.as_(w.checker).http.post(go + "approve", json={}))
    assert _standing(r, pid)["headline"].endswith("The booking still has to be recorded.")
    said = _pdf(r, pid, w.maker)
    for words in ("Test Bank", "Home Loan, ref ", "Stage 6 of 6", "Pay in the salary (settled)", "Referred back", "Reference CR-7",
                  "Done by Nam", "Sent by Nam, approved by Sha", " for Nam."):
        assert words in said, f"{words!r} not in {said}"
    assert w.q("SELECT count(*) FROM audit.event WHERE action = 'deal.report_made' AND resource_id = %s", pid) == 1


def test_a_document_taken_out_of_the_workflow_does_not_leave_the_deal_stuck(r: Flow) -> None:
    """It held the stage and was on no list, so nobody could see why, or waive it."""
    w, pid = r.w, _win(r)
    stage = _stage(r, pid)
    docs = {x["name"]: x for x in _ok(r.as_(w.maker).http.get(f"/pipelines/{pid}/documents"))}
    gone = docs["Title deed or sale agreement"]
    w.q("UPDATE institution.doc_requirement SET is_active = false WHERE id = %s", gone["requirement_id"])
    w.q("UPDATE marketplace.deal_document SET status = 'verified' WHERE pipeline_id = %s AND id <> %s", pid, gone["id"])
    go = f"/pipelines/{pid}/stages/{stage['id']}/advance"
    _refused(r.http.post(go, json={}), 409, "1 required document for this stage")
    assert _standing(r, pid)["holding"] == ["Title deed or sale agreement: not received yet."]
    [left] = [x for x in _ok(r.http.get(f"/pipelines/{pid}/documents")) if x["status"] == "required"]
    assert left["id"] == gone["id"] and not left["still_asked"]
    _ok(r.http.post(f"/pipelines/{pid}/documents/{gone['id']}/waive", json={"note": "We no longer ask for it"}))
    assert _ok(r.http.post(go, json={}))["status"] == "advanced"


def test_a_counter_offer_says_what_the_client_was_told(r: Flow) -> None:
    w = r.w
    w.four_eyes("bid.submit", False)
    _ok(r.as_(w.maker).http.post("/marketplace/bids", json=_terms(r, amount_offered=700_000, counter_reason="It is the most we can lend")))
    bid = w.q("SELECT id FROM marketplace.bid WHERE request_id = %s", w.request)
    w.accept(bid)
    said = _pdf(r, str(w.q("SELECT id FROM marketplace.loan_pipeline WHERE bid_id = %s", bid)), w.maker)
    assert "The client was told: “It is the most we can lend.” Asked Offered Amount MUR 1,000,000 MUR 700,000" in said


def test_the_people_deciding_the_credit_can_read_it_without_deals(r: Flow) -> None:
    w = r.w
    w.q("UPDATE institution.pipeline_stage_def SET decision_source = 'internal'")
    _rule(r, 1, "{}", _chain(r, "Credit"))
    pid = _win(r)
    stage = _to(r, pid, "board_approval")
    _access(r, checker=[], outsider=[])
    w.role(w.outsider, "checks")                                          # a checker, but of another department
    no = "You need access to Deals"
    for path in ("standing", "report.pdf"):                              # nothing to decide yet
        _refused(r.as_(w.checker).http.get(f"/pipelines/{pid}/{path}"), 403, no)
    _ok(r.as_(w.maker).http.post(f"/pipelines/{pid}/stages/{stage['id']}/advance", json={}))
    said = _standing(r, pid, w.checker)
    assert "waiting for a checker of Checker since" in said["headline"]
    assert "Home Loan" in _pdf(r, pid, w.checker)
    _refused(r.http.get(f"/pipelines/{pid}"), 403, no)                    # the deal page itself stays closed
    _refused(r.as_(w.outsider).http.get(f"/pipelines/{pid}/report.pdf"), 403, no)
    _access(r, outsider=[CREDIT])                                         # looks after who approves credit
    _standing(r, pid, w.outsider)


def test_it_leaves_out_who_to_call_and_how_people_voted(r: Flow) -> None:
    w, pid = r.w, _win(r)
    w.q("UPDATE marketplace.bid_acceptance SET full_name = 'Zoë Client', email = 'zoe@home.test', phone = '5712 0000', "
        "address = '1 Royal Road', date_of_birth = '1990-02-03', document_number = 'Z0302901234567'")
    said = _pdf(r, pid, w.maker)
    assert "Zoë Client" in said
    for private in ("zoe@home.test", "5712", "Royal Road", "1990", "Z0302"):
        assert private not in said


def test_dates_are_the_banks_own(r: Flow) -> None:
    w, pid = r.w, _win(r)
    w.q("UPDATE marketplace.pipeline_stage_instance SET started_at = '2026-03-01 22:30+00', sla_due_at = '2026-03-01 23:00+00' "
        "WHERE pipeline_id = %s AND status = 'active'", pid)
    assert "2 Mar" in _standing(r, pid)["headline"]                       # half past two in Mauritius
    w.q("UPDATE institution.institution SET timezone = 'America/New_York' WHERE id = %s", w.bank)
    s = _standing(r, pid)
    assert "since 1 Mar" in s["headline"] and s["due"] == "2026-03-01" and s["tone"] == "late"


def test_another_bank_and_a_deal_that_does_not_exist(r: Flow) -> None:
    w, pid = r.w, _win(r)
    w.q("SET LOCAL session_replication_role = replica")
    other = w.q("INSERT INTO institution.institution (name, legal_name, institution_type, country, approved, timezone) "
                "VALUES ('Other', 'Other', 'commercial_bank', 'MUS', true, 'Indian/Mauritius') RETURNING id::text")
    w.q("SET LOCAL session_replication_role = origin")
    w.q("DELETE FROM institution.department_member WHERE member_id = %s", w.outsider)
    w.q("UPDATE institution.member SET institution_id = %s WHERE id = %s", other, w.outsider)
    w.q("""WITH d AS (UPDATE institution.department SET institution_id = %s WHERE institution_id = %s AND key = %s RETURNING id, institution_id)
           INSERT INTO institution.department_member (department_id, institution_id, member_id, role) SELECT id, institution_id, %s, 'works' FROM d""",
        other, w.bank, w.key[w.outsider], w.outsider)
    for keys, status, words in (([DEALS], 404, "Deal not found"), ([CREDIT], 403, "You need access to Deals")):
        _access(r, outsider=keys)
        for path in ("standing", "report.pdf"):
            _refused(r.as_(w.outsider).http.get(f"/pipelines/{pid}/{path}"), status, words)
    assert r.as_(w.maker).http.get("/pipelines/not-an-id/standing").status_code == 422
