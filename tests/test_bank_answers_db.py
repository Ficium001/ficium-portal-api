# ruff: noqa: E501, F811 — SQL reads better on one line; `f` is the shared fixture
"""After a client accepts: the bank's yes or no, the offers on hold, and what the client says (db/133)."""
from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import ficium_contract as fc
import pytest

from app.api.acceptance import _contract_response
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN, _key

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")


class Accepted:
    """The bank's offer accepted, a rival's still live."""

    def __init__(self, f: Flow) -> None:
        self.f, self.w = f, f.w
        w = f.w
        self.bid = str(w.place())
        w.q("RESET ROLE")
        self.rival_bank, self.rival = str(uuid.uuid4()), str(uuid.uuid4())
        w.raw("INSERT INTO institution.institution (id, name, legal_name, institution_type, country, approved, timezone) VALUES (%s,'Rival','Rival','commercial_bank','MUS',true,'Indian/Mauritius')", self.rival_bank)
        w.q("SELECT institution.ensure_workflow(%s,%s)", self.rival_bank, w.product)
        w.raw("""INSERT INTO marketplace.bid (id, request_id, institution_id, rate, rate_type, amount_offered, term_months, status, submitted_via)
                 VALUES (%s,%s,%s,0.09,'fixed',1000000,240,'submitted','portal')""", self.rival, w.request, self.rival_bank)
        self.result = w.accept(self.bid)

    def row(self) -> dict[str, Any]:
        return self.w.q("SELECT to_jsonb(a) FROM marketplace.bid_acceptance a WHERE bid_id = %s", self.bid)

    def status(self, bid: str) -> str:
        return self.w.q("SELECT status || coalesce(' ' || closed_reason, '') FROM marketplace.bid WHERE id = %s", bid)

    def request(self) -> str:
        return self.w.q("SELECT status FROM marketplace.request WHERE id = %s", self.w.request)

    def deal(self, what: str = "status") -> str:
        return self.w.q(f"SELECT {what} FROM marketplace.loan_pipeline WHERE bid_id = %s", self.bid)

    def events(self) -> list[dict[str, Any]]:
        got = self.w.q("SELECT coalesce(jsonb_agg(envelope ORDER BY sequence), '[]') FROM integration.outbox WHERE type = 'acceptance.answered' AND aggregate_id = %s", self.bid)
        for e in got:
            fc.validate_event(e)
        return got

    def answer(self, **body: Any) -> Any:
        return self.f.as_(self.w.maker).http.post(f"/marketplace/bids/{self.bid}/answer", json=body)

    def client(self, outcome: str, amount: float | None = None) -> str:
        return self.w.q("SELECT marketplace.client_update(%s,%s,%s,%s,now())", self.bid, self.w.request, outcome, amount)

    def notices(self) -> list[str]:
        return self.w.q("SELECT coalesce(array_agg(title ORDER BY created_at, title), '{}') FROM public.portal_notifications WHERE institution_id = %s AND kind IN ('answer_due','client_update')", self.w.bank)


@pytest.fixture
def a(f: Flow) -> Accepted:
    return Accepted(f)


def test_the_app_is_told_the_deal_and_when_the_bank_must_answer(a: Accepted) -> None:
    out = _contract_response({"bid_id": a.bid, "request_id": a.w.request}, a.result)
    fc.validate_acceptance_response(json.loads(json.dumps(out, default=str)))
    assert out["pipeline_id"] == a.deal("id::text") and out["answer_due_at"]


def test_the_other_offer_waits_until_the_bank_says_yes(a: Accepted) -> None:
    assert (a.request(), a.status(a.rival)) == ("accepted", "submitted")
    r = a.answer(answer="confirmed")
    assert r.status_code == 200, r.text
    assert (a.request(), a.status(a.bid), a.status(a.rival)) == ("accepted", "accepted", "rejected another_offer")
    assert a.deal() == "active", "a yes by hand leaves the deal to be worked"
    assert a.row()["full_name"] == "A B", "it goes on with this client"
    assert [e["data"]["answer"] for e in a.events()] == ["confirmed"]
    assert a.answer(answer="confirmed").status_code == 200, "said twice"
    assert len(a.events()) == 1
    assert a.answer(answer="declined", reason="other").status_code == 409


def test_no_opens_the_request_again_and_erases_the_client(a: Accepted) -> None:
    before = a.f.as_(a.w.maker).http.get(f"/marketplace/bids/{a.bid}").json()
    assert (before["client_name"], before["can"]["answer"]) == ("A B", True)
    assert a.answer(answer="declined").status_code == 422, "the client is always told why"
    r = a.answer(answer="declined", reason="repayments_too_high")
    assert r.status_code == 200 and r.json()["reason_text"] == "Repayments too high for the income"
    assert (a.request(), a.status(a.bid), a.status(a.rival)) == ("bidding", "rejected bank_declined", "submitted")
    assert a.deal() == "declined", "its deal ends with it"
    row = a.row()
    assert {row[k] for k in ("full_name", "email", "phone", "address", "date_of_birth", "document_number")} == {None}
    assert a.events()[0]["data"]["reason"] == "repayments_too_high"
    assert a.f.http.get(f"/marketplace/bids/{a.bid}/reveal").status_code in (404, 405)
    after = a.f.http.get(f"/marketplace/bids/{a.bid}").json()
    assert after["client_name"] is None and after["can"]["answer"] is False
    assert after["timeline"][-1]["text"] == "Your bank said no"
    # The client takes the other one: a second acceptance on the same request.
    assert a.w.accept(a.rival)["institution_id"] == a.rival_bank


def test_after_bidding_closed_a_no_does_not_open_bidding(a: Accepted) -> None:
    a.w.raw("UPDATE marketplace.request SET bid_window_opens_at = now() - interval '3 days', bid_window_closes_at = now() - interval '1 hour' WHERE id = %s", a.w.request)
    a.answer(answer="declined", reason="other")
    assert a.request() == "closed"


@pytest.mark.parametrize(("outcome", "title"), [("withdrawn", "The client changed their mind"), ("not_signed", "The client did not sign")])
def test_the_client_can_leave_before_and_after_a_yes(a: Accepted, outcome: str, title: str) -> None:
    if outcome == "not_signed":
        a.answer(answer="confirmed")
    assert a.client(outcome) == "stored"
    assert a.status(a.bid) == "rejected client_withdrew" and a.request() == "bidding"
    assert a.deal() == "withdrawn"
    assert a.row()["full_name"] is None and a.notices() == [title]
    assert "withdrawn" not in [e["data"]["answer"] for e in a.events()], "the client knows already"
    assert a.client(outcome) == "already_released"


def test_what_the_client_says_about_the_money(a: Accepted) -> None:
    a.answer(answer="confirmed")
    assert a.client("money_not_yet") == "stored"
    assert a.client("money_different", 280000) == "stored"
    assert a.client("money_arrived") == "stored"
    assert a.notices() == ["Your client received a different amount", "Your client says the money hasn't arrived"]   # one moment, so by title
    assert a.row()["money"] == "arrived"


def test_one_reminder_and_one_late_notice(a: Accepted) -> None:
    w = a.w
    assert w.q("SELECT marketplace.remind_answers()") == 0, "five working days away"
    w.raw("UPDATE marketplace.bid_acceptance SET answer_due_at = now() + interval '3 hours' WHERE bid_id = %s", a.bid)
    assert [w.q("SELECT marketplace.remind_answers()") for _ in range(2)] == [1, 0]
    w.raw("UPDATE marketplace.bid_acceptance SET answer_due_at = now() - interval '1 second' WHERE bid_id = %s", a.bid)
    assert [w.q("SELECT marketplace.remind_answers()") for _ in range(2)] == [1, 0]
    assert a.notices() == ["Answer your client by tomorrow", "Your answer to a client is late"]


def test_working_days_skip_the_weekend_and_ficium_sets_how_many(f: Flow) -> None:
    w = f.w
    due = w.q("SELECT marketplace.answer_due('2027-01-04T06:12:00Z', 5)")
    assert due.astimezone(UTC) == datetime(2027, 1, 11, 19, 59, 59, tzinfo=UTC)
    w.raw("UPDATE institution.institution SET answer_days = 1 WHERE id = %s", w.bank)
    a = Accepted(f)
    assert w.q("SELECT answer_due_at = marketplace.answer_due(now(), 1) FROM marketplace.bid_acceptance WHERE bid_id = %s", a.bid)


def test_only_the_right_people_of_the_right_bank_answer(a: Accepted) -> None:
    other = a.f.as_(a.w.outsider).http.post(f"/marketplace/bids/{a.bid}/answer", json={"answer": "confirmed"})
    assert other.status_code == 403
    assert a.f.as_(a.w.maker).http.post(f"/marketplace/bids/{a.rival}/answer", json={"answer": "confirmed"}).status_code == 404
    a.w.refused(lambda: a.w.q("SET LOCAL ROLE authenticated; SELECT marketplace.answer_acceptance(%s,%s,'confirmed',NULL,NULL)", a.bid, a.w.bank), "permission denied")


def test_the_banks_own_system_answers(a: Accepted) -> None:
    key = _key(a.w)
    r = a.f.as_key(key).http.post(f"/v1/bids/{a.bid}/answer", json={"answer": "declined", "reason": "client_unreachable"})
    assert r.status_code == 200, r.text
    assert r.json()["answer"] == "declined" and a.status(a.bid) == "rejected bank_declined"


def test_a_test_request_tells_no_client(a: Accepted) -> None:
    a.w.raw("UPDATE marketplace.request SET source = 'test', test_for = %s WHERE id = %s", a.w.bank, a.w.request)
    assert a.answer(answer="confirmed").status_code == 200
    assert a.events() == []
