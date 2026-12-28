# ruff: noqa: E501 — sentences
"""What the proposal report says, for a deal in every state (app/core/deal_report.py). No database."""
from __future__ import annotations

import io
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from pypdf import PdfReader

from app.core.deal_report import Record, build, listed, money, percent, standing, term
from app.core.deal_report_pdf import render

NOW = datetime(2026, 12, 24, 9, 12)
LABELS = ["Client documents", "Credit decision", "Agreement signed", "Funds released"]
IDS = [uuid.uuid4() for _ in LABELS]
DEFS = [uuid.uuid4() for _ in LABELS]


def _stage(n: int, status: str = "pending", **more: Any) -> dict[str, Any]:
    return {"id": IDS[n], "stage_def_id": DEFS[n], "position": n, "status": status, "label": LABELS[n], "notes": None,
            "rejection_reason": None, "approval_route": n == 1, "decision_source": "external" if n == 1 else None,
            "sla_hours": 72, "started_at": None, "submitted_at": None, "completed_at": None, "due_at": None,
            "approval_instance_id": None, "submitted_by": None, "approved_by": None, "owner": None,
            "department": None, "left_out": False, "clock_stopped": False, **more}


def _document(name: str, n: int, status: str = "required", by: str = "borrower", **more: Any) -> dict[str, Any]:
    return {"id": uuid.uuid4(), "name": name, "provided_by": by, "mandatory": True, "stage_def_id": DEFS[n], "position": 1,
            "credit_decision_id": None, "status": status, "review_note": None, "uploaded_via": "borrower",
            "uploaded_at": NOW, "reviewed_at": NOW, "reviewed_by": "Sha", **more}


def _task(who: str, **more: Any) -> dict[str, Any]:
    return {"id": uuid.uuid4(), "what": "Call the client", "assignee_name": who, "asked_by_name": "Nam", "status": "open",
            "due_on": date(2026, 12, 28), "late": False, "about_label": None, "answer": None, "stage_id": None,
            "document_id": None, **more}


def _record(at: int = 0, stage: dict[str, Any] | None = None, **more: Any) -> Record:
    """A deal at one of its four stages, the ones before it done."""
    stages = [_stage(n, "completed", started_at=NOW - timedelta(days=9), completed_at=NOW - timedelta(days=5))
              for n in range(at)]
    stages.append(_stage(at, **{"status": "active", "started_at": NOW - timedelta(days=3), **(stage or {})}))
    stages += [_stage(n) for n in range(at + 1, len(LABELS))]
    deal = {"id": uuid.uuid4(), "status": "active", "deal_amount": 800000, "deal_rate": 0.0875, "deal_term_months": 60,
            "current_stage_id": IDS[at], "closed_reason": None, "reference": "1A2B3C4D", "started_at": NOW - timedelta(days=9),
            "completed_at": None, "closed_at": None, "now": NOW, "bank": "Test Bank", "timezone": "Indian/Mauritius",
            "product": "Personal Loan", "pricing": "instalment_loan", "client": "Zoë <Śliwa> & Co", "currency": "MUR", "home_currency": "MUR", "home_rate": 1,
            "asked_amount": 800000, "asked_term": 60, "params": {}, "facts": {}, "risk_tier": None, "risk_score": None,
            "rate_type": "fixed", "quote": {}, "counter_reason": None, "booked_on": None, "core_reference": None,
            "disbursed_amount": None, "disbursed_on": None, "closed_on": None, **more.pop("deal", {})}
    return Record(deal=deal, stages=stages, documents=more.pop("documents", []), **more)


def _text(r: Record) -> str:
    pages = PdfReader(io.BytesIO(render(build(r, "Nam")))).pages
    return " ".join(" ".join(p.extract_text().split()) for p in pages)


# ── Where it stands ──────────────────────────────────────────────────────────

def test_waiting_for_the_client() -> None:
    s = standing(_record(documents=[_document("Payslips", 0), _document("Address", 0, "rejected"), _document("Identity", 0, "verified"),
                                    _document("Photo", 0, mandatory=False), _document("Agreement", 2, by="bank")]))
    assert s.headline == "Client documents: under way since 21 Dec, 1 of 3 documents checked."
    assert s.holding == ["Payslips: not received yet.", "Address: rejected, a new one is needed."]
    assert (s.tone, s.waiting_for, s.then) == ("going", "the client", "Credit decision")
    assert (s.number, s.of, s.stage, s.since, s.due) == (1, 4, "Client documents", date(2026, 12, 21), None)


def test_a_paper_to_check_is_not_the_clients_move() -> None:
    s = standing(_record(documents=[_document("Payslips", 0, "received"), _document("Address", 0)]))
    assert s.waiting_for is None and s.holding[0] == "Payslips: received, a second person has to check it."
    assert standing(_record(documents=[_document("Valuation", 0, by="third_party")])).waiting_for == "a third party"


def test_the_person_a_task_names_comes_first() -> None:
    paper = _document("Payslips", 0)
    record = _record(documents=[paper], tasks=[
        _task("Sha", stage_id=IDS[0]), _task("Kis", document_id=paper["id"]), _task("Kis", stage_id=IDS[0]),
        _task("Bo", stage_id=IDS[2]), _task("Cy"), _task("Di", stage_id=IDS[0], status="done")])
    assert standing(record).waiting_for == "the client, and Kis and Sha"


def test_late_or_due() -> None:
    late = standing(_record(stage={"due_at": NOW - timedelta(minutes=1)}))
    assert late.tone == "late" and late.headline.endswith("Nothing is missing, so it can be finished now. It was due on 24 Dec.")
    ahead = standing(_record(stage={"due_at": datetime(2027, 1, 4, 9)}))
    assert ahead.tone == "going" and ahead.headline.endswith("Due on 4 Jan 2027.") and ahead.due == date(2027, 1, 4)


def test_waiting_for_the_credit_decision() -> None:
    assert standing(_record(1)).headline == "Credit decision: waiting since 21 Dec for the decision of your credit system."
    inside = {"decision_source": "internal"}
    assert standing(_record(1, inside)).headline == "Credit decision: under way since 21 Dec. It can be sent for credit approval now."
    sent = {**inside, "status": "awaiting_approval", "submitted_at": NOW - timedelta(days=1), "submitted_by": "Nam",
            "approval_instance_id": uuid.uuid4()}
    s = standing(_record(1, sent, approver="the Credit committee"))
    assert s.headline == "Credit decision: waiting for the Credit committee since 23 Dec." and s.tone == "waiting"
    assert standing(_record(1, sent)).waiting_for == "the credit approvers"
    back = standing(_record(1, {"rejection_reason": "Accounts are missing"}))
    assert back.holding == ["Referred back by credit: Accounts are missing."]


def test_waiting_for_the_second_person_and_the_signature() -> None:
    s = standing(_record(2, {"status": "awaiting_approval", "submitted_at": NOW, "submitted_by": "Nam"},
                         envelopes=[{"title": "Agreement", "status": "sent", "sent_at": NOW, "completed_at": None, "waiting_for": ["Zoë"]},
                                    {"title": "Old one", "status": "voided", "sent_at": NOW, "completed_at": None, "waiting_for": ["Zoë"]}]))
    assert s.headline == "Agreement signed: waiting for a second person (not Nam) since 24 Dec."
    assert s.holding == ["Agreement: sent for signature on 24 Dec, waiting for Zoë."]
    # Given to somebody: their name, but never the one who sent it.
    given = _record(2, {"status": "awaiting_approval", "submitted_at": NOW, "submitted_by": "Nam"},
                    tasks=[_task("Nam", stage_id=IDS[2]), _task("Sha", stage_id=IDS[2])])
    assert standing(given).waiting_for == "Sha"


@pytest.mark.parametrize(("deal", "tone", "says"), [
    ({"status": "declined", "closed_at": NOW, "closed_reason": "Income not confirmed"}, "stopped",
     "Declined on 24 Dec, at Funds released. Reason: Income not confirmed."),
    ({"status": "withdrawn", "closed_at": NOW}, "stopped", "Withdrawn by the client on 24 Dec, at Funds released."),
    ({"status": "completed", "completed_at": NOW}, "waiting", "Every stage was done by 24 Dec. The booking still has to be recorded."),
    ({"status": "completed", "completed_at": NOW, "booked_on": date(2026, 12, 23), "core_reference": "CBS-9"}, "done",
     "Booked on 23 Dec, reference CBS-9."),
    ({"status": "completed", "booked_on": date(2026, 1, 5), "core_reference": "CBS-9", "closed_on": date(2026, 12, 1)}, "done",
     "Booked on 5 Jan, reference CBS-9. The account was closed on 1 Dec."),
])
def test_a_deal_that_is_over(deal: dict[str, Any], tone: str, says: str) -> None:
    s = standing(_record(3, deal=deal, tasks=[_task("Sha")]))
    assert (s.headline, s.tone, s.due, s.holding, s.then) == (says, tone, None, [], None)
    assert s.waiting_for == ("Sha" if tone == "waiting" else None)       # somebody has the booking to record


def test_a_long_list_is_cut() -> None:
    s = standing(_record(documents=[_document(f"Paper {n}", 0) for n in range(11)]))
    assert len(s.holding) == 9 and s.holding[-1] == "And 3 more documents."


# ── The words and figures ────────────────────────────────────────────────────

def test_figures() -> None:
    assert money(4200000, "MUR") == "MUR 4,200,000" and money("25168.138", "MUR") == "MUR 25,168.14"
    assert percent(0.0875) == "8.75%" and percent("0.1") == "10%" and percent(0) == "0%"
    assert [term(m) for m in (1, 12, 24, 30, 300)] == ["1 month", "12 months", "2 years", "30 months", "25 years"]
    assert listed(["A"]) == "A" and listed(["A", "B", "C"]) == "A, B and C" and listed([]) == ""


def test_the_whole_report() -> None:
    decision = uuid.uuid4()
    r = _record(3, deal={
        "asked_amount": 1000000, "counter_reason": "This is the most we can lend", "risk_tier": "B", "risk_score": "71.00",
        "params": {"max_rate": 9, "loan_purpose": "home_improvement", "ltv_pct": 78},
        "facts": {"gross_monthly_income": 60000, "existing_monthly_repayment": 5000, "kyc_verified": False, "years_employed": 3,
                  "employment_status": "self_employed"},
        "quote": {"pricing": "instalment_loan", "monthly_repayment": 16509.79, "monthly_fees": 150, "apr": 0.0931,
                  "fees": [{"label": "Set-up", "when": "upfront", "amount": 5000}, {"label": "Account", "when": "monthly", "amount": 150}]}},
        documents=[_document("Spouse's guarantee", 3, credit_decision_id=decision, position=1),
                   _document("Identity", 0, "verified"), _document("Payslips", 0, "waived", review_note="Accounts instead")],
        decisions=[{"id": decision, "outcome": "approved_with_conditions", "conditions": ["Spouse's guarantee"], "reason": None,
                    "external_reference": "CR-7", "source": "portal", "decided_at": NOW, "superseded": False, "recorded_by": "Sha"}],
        tasks=[_task("Kis", answer="He is away", status="done"), _task("Sha", late=True, about_label="Funds released")])
    said = _text(r)
    for words in (
        "Test Bank", "Zoë <Śliwa> & Co", "Personal Loan, ref 1A2B3C4D, started 15 Dec 2026",                         # its letters, its brackets
        "Funds released: under way since 21 Dec, 0 of 1 document checked.", "4 of 4", "Still needed", "Spouse's guarantee: not received yet.",
        "Less than the client asked for. The client was told: “This is the most we can lend.”",
        "MUR 1,000,000 MUR 800,000", "At most 9% 8.75% fixed", "MUR 16,509.79", "Set-up MUR 5,000 Account MUR 150 a month", "9.31%",
        "Risk tier B", "71 out of 100", "Self employed, 3 years", "36% of income", "78%", "Identity checked by Ficium No",
        "Approved with conditions Spouse's guarantee (still open) Sha Reference CR-7", "Condition of the approval",
        "Checked 24 Dec by Sha", "Waived by Sha Accounts instead", "He is away", "About: Funds released", "Late",
        "For staff of Test Bank only. Made from the live record on 24 Dec 2026 at 09:12 (Mauritius time) for Nam.", "Page 1 of 2",
    ):
        assert words in said, f"{words!r} not in {said}"


def test_figures_that_are_not_figures_are_shown_as_they_are() -> None:
    said = _text(_record(deal={
        "params": {"max_rate": "any", "ltv_pct": "about 80"}, "risk_score": "n/a",
        "facts": {"gross_monthly_income": "45,000", "years_employed": "5+", "employment_status": "employed"},
        "quote": {"pricing": "instalment_loan"}}))
    for words in ("Risk score n/a", "Work Employed", "Monthly income 45,000", "Loan to value about 80"):
        assert words in said, f"{words!r} not in {said}"
    assert "of income" not in said and "At most" not in said


def test_many_reports_at_once() -> None:
    """The typeface is shared by every report being made: none may end up in another's letters."""
    names = [f"Client {chr(65 + n)} Ńandü {n}" for n in range(24)]
    switch = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # threads change places all the time, so a clash shows every run
    try:
        with ThreadPoolExecutor(8) as pool:
            said = list(pool.map(lambda name: _text(_record(deal={"client": name})), names))
    finally:
        sys.setswitchinterval(switch)
    assert all(name in text for name, text in zip(names, said, strict=True))


def test_a_savings_deal_has_no_credit_pages() -> None:
    said = _text(_record(0, deal={"pricing": "pays_customer", "product": "Fixed Deposit", "params": {"max_rate": 9}}))
    assert "Rate paid to the client" in said and "At most" not in said
    assert "Credit decision Date" not in said and "The client" not in said.replace("The client was", "")


def test_the_file_name_and_the_bar() -> None:
    r = build(_record(1), "Nam")
    assert r.file_name == "Proposal 1A2B3C4D 2026-12-24.pdf" and r.done == [True, None, False, False]
    assert build(_record(1, deal={"status": "declined", "closed_at": NOW}), "Nam").done == [True, False, False, False]


def test_a_deal_in_another_currency_holds_income_in_the_banks_own() -> None:
    facts = {"gross_monthly_income": 200000, "existing_monthly_repayment": 10000, "income_currency": "EUR"}
    deal = {"currency": "EUR", "home_currency": "MUR", "home_rate": 50, "deal_amount": 100000, "asked_amount": 100000, "deal_rate": 0.05,
            "deal_term_months": 240, "facts": facts, "quote": {"pricing": "instalment_loan"}}
    said = _text(_record(deal=deal))
    assert "MUR 200,000" in said and "EUR 200,000" not in said
    assert "22% of income" in said   # EUR 660 is Rs 33,000 a month, on top of the 10,000
    assert "EUR, as this deal" in said
    said = _text(_record(deal={**deal, "currency": "MUR", "home_rate": 1}))
    assert "repayments move with the exchange rate" in said
