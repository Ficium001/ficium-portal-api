# ruff: noqa: E501, F811 — SQL and the shared fixtures
"""A bank's system reads long lists without missing anything, and may send any change twice."""
from __future__ import annotations

import uuid
from datetime import date
from typing import Any

import pytest

from tests.test_api_read_deals_db import _accept
from tests.test_bank_api_story_db import bank  # noqa: F401
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import d  # noqa: F401
from tests.test_test_requests_db import kit  # noqa: F401

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
TODAY = date.today().isoformat()


def _sql(d: Flow, sql: str, *a: Any) -> Any:
    d.w.q("RESET ROLE")
    return d.w.q(sql, *a)


def _ask(d: Flow, minutes_ago: int, *, changed: int | None = None) -> str:
    """One more open request, as old as said. Several may have the very same moment."""
    d.w.q("RESET ROLE")
    d.w.q("SET LOCAL session_replication_role = replica")
    rid = str(uuid.uuid4())
    d.w.q("""INSERT INTO marketplace.request (id, consumer_id, product_id, country, currency, amount, term_months, params, status,
                  bid_window_opens_at, bid_window_closes_at, idempotency_key, source, created_at, updated_at)
             SELECT %s, gen_random_uuid(), product_id, country, currency, amount, term_months, params, status, bid_window_opens_at,
                  bid_window_closes_at, %s, source, now() - make_interval(mins => %s), now() - make_interval(mins => %s)
               FROM marketplace.request WHERE id = %s""", rid, rid, minutes_ago, minutes_ago if changed is None else changed, d.w.request)
    d.w.q("SET LOCAL session_replication_role = origin")
    return rid


def _pages(bank: Any, path: str, what: str, between: Any = lambda: None) -> list[str]:
    seen: list[str] = []
    cursor, key = "", {"requests": "request_id", "bids": "id", "deals": "loan_id"}[what]
    while True:
        page = bank("GET", f"{path}{'&' if '?' in path else '?'}limit=2{cursor}")
        assert len(page[what]) <= 2
        seen += [x[key] for x in page[what]]
        if page["next_cursor"] is None:
            return seen
        cursor = f"&cursor={page['next_cursor']}"
        between()


def test_every_request_is_read_once_whatever_happens_meanwhile(d: Flow, bank: Any) -> None:
    there = [_ask(d, m) for m in (10, 10, 10, 20, 30, 40)] + [d.w.request]
    assert sorted(_pages(bank, "/requests", "requests")) == sorted(map(str, there))
    # A new one arrives and one that was read closes, between every two pages.
    gone = iter([there[0], there[1], there[2], there[3]])

    def meanwhile() -> None:
        _ask(d, 0)
        _sql(d, "UPDATE marketplace.request SET status = 'closed' WHERE id = %s", next(gone))

    before = _pages(bank, "/requests", "requests")
    read = _pages(bank, "/requests", "requests", meanwhile)
    assert len(read) == len(set(read)), "nothing twice"
    assert {there[4], there[5]} <= set(read), "nothing missed that was there all along"
    assert before[0] == str(d.w.request)


def test_what_changed_since_oldest_first(d: Flow, bank: Any) -> None:
    old, first, second = _ask(d, 900), _ask(d, 800, changed=30), _ask(d, 700, changed=20)
    since = _sql(d, "SELECT to_char(now() AT TIME ZONE 'UTC' - interval '60 minutes', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"')")
    read = _pages(bank, f"/requests?updated_since={since}", "requests")
    assert read[:2] == [first, second] and old not in read
    page = bank("GET", f"/requests?updated_since={since}&limit=1")
    assert page["total"] == len(read) and page["requests"][0]["updated_at"] > since
    # A page's cursor belongs to its own list.
    for wrong in (f"/requests?cursor={page['next_cursor']}", "/requests?cursor=nonsense", f"/bids?updated_since={since}&cursor=%00"):
        assert bank("GET", wrong, 422)["fields"][0]["field"] == "cursor"
    assert bank("GET", "/requests?updated_since=2027-01-05T00:00:00", 422)["fields"][0]["field"] == "updated_since", "which time zone?"


def _deal(d: Flow, bank: Any) -> str:
    bid = str(d.w.place())
    _accept(d, bid)
    loan = str(d.w.q("SELECT id FROM marketplace.loan_pipeline WHERE bid_id = %s", bid))
    bank("GET", f"/pipeline/{loan}")        # puts its documents on the list
    return loan


@pytest.mark.parametrize("table", ["loan_pipeline", "pipeline_stage_instance", "deal_document"])
def test_a_deal_has_changed_when_anything_about_it_did(d: Flow, bank: Any, table: str) -> None:
    loan = _deal(d, bank)
    d.w.q("RESET ROLE")
    d.w.q("SET LOCAL session_replication_role = replica")
    for t in ("loan_pipeline", "pipeline_stage_instance", "deal_document"):
        d.w.q(f"UPDATE marketplace.{t} SET updated_at = now() - interval '9 days'")
    d.w.q("SET LOCAL session_replication_role = origin")
    since = _sql(d, "SELECT to_char(now() AT TIME ZONE 'UTC' - interval '1 day', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"')")
    assert bank("GET", f"/pipeline?updated_since={since}") == {"total": 0, "limit": 20, "next_cursor": None, "deals": []}
    # Nobody writes the time by hand: the database does.
    column = {"loan_pipeline": "closed_reason", "pipeline_stage_instance": "notes", "deal_document": "review_note"}[table]
    if not d.w.q("SELECT 1 FROM information_schema.columns WHERE table_schema = 'marketplace' AND table_name = %s AND column_name = %s", table, column):
        column = "status"
    d.w.q(f"UPDATE marketplace.{table} SET {column} = {column}")
    said = bank("GET", f"/pipeline?updated_since={since}")
    assert [x["loan_id"] for x in said["deals"]] == [loan] and said["total"] == 1
    assert said["deals"][0]["updated_at"] == bank("GET", f"/pipeline/{loan}")["updated_at"] > since


def test_every_change_can_be_sent_twice(d: Flow, bank: Any) -> None:
    loan = _deal(d, bank)

    def twice(method: str, path: str, status: int, body: dict[str, Any]) -> Any:
        first = bank(method, path, status, json=body)
        events = _sql(d, "SELECT count(*) FROM institution.webhook_delivery"), _sql(d, "SELECT count(*) FROM audit.event")
        assert bank(method, path, status, json=body) == first
        assert (_sql(d, "SELECT count(*) FROM institution.webhook_delivery"), _sql(d, "SELECT count(*) FROM audit.event")) == events
        return first

    while (deal := bank("GET", f"/pipeline/{loan}"))["status"] == "active":
        _sql(d, "UPDATE marketplace.deal_document SET status = 'verified'")
        stage = next(s for s in deal["stages"] if s["stage_id"] == deal["stage_id"])
        if stage["credit_decision"]:
            path = f"/pipeline/{loan}/credit-decision"
            twice("POST", path, 201, {"outcome": "referred_back", "external_reference": "CR-1", "reason": "One payslip missing"})
            twice("POST", path, 201, {"outcome": "approved_with_conditions", "external_reference": "CR-1", "conditions": ["Proof of income"]})
            bank("POST", path, 409, json={"outcome": "approved", "external_reference": "CR-2"})
            bank("PUT", f"/pipeline/{loan}/stages/{stage['stage_id']}/advance", 409, json={})    # only a decision does that
        else:
            twice("PUT", f"/pipeline/{loan}/stages/{stage['stage_id']}/advance", 200, {"note": "Checked"})

    booking = {"core_reference": "LN-1", "booked_on": TODAY, "disbursed_amount": 250000, "disbursed_on": TODAY, "notes": "By hand"}
    twice("POST", f"/pipeline/{loan}/booking", 201, booking)
    assert "Correct it" in bank("POST", f"/pipeline/{loan}/booking", 409, json={**booking, "disbursed_amount": 200000})["detail"]
    better = {**booking, "core_reference": "LN-2"}
    assert twice("PUT", f"/pipeline/{loan}/booking", 200, better)["corrected_count"] == 1
    bank("POST", f"/pipeline/{loan}/booking", 409, json=booking)      # a late copy of the first must not pass for done
    twice("POST", f"/pipeline/{loan}/booking/closure", 200, {"closed_on": TODAY, "reason": "Client repaid early"})
    bank("POST", f"/pipeline/{loan}/booking/closure", 409, json={"closed_on": TODAY, "reason": "Another reason"})


def test_a_stage_that_waits_for_a_colleague_can_be_sent_twice(d: Flow, bank: Any) -> None:
    loan = _deal(d, bank)
    _sql(d, "UPDATE institution.pipeline_stage_def SET requires_maker_checker = true")
    d.w.q("UPDATE marketplace.deal_document SET status = 'verified'")
    path = f"/pipeline/{loan}/stages/{bank('GET', f'/pipeline/{loan}')['stage_id']}/advance"
    first = bank("PUT", path, json={})
    assert first["status"] == "awaiting_approval" and first["next_stage_id"] is None
    assert bank("PUT", path, json={}) == first
    # A deal that ended is not done, whatever its stages say.
    _sql(d, "UPDATE marketplace.loan_pipeline SET status = 'withdrawn'")
    assert bank("PUT", path, 409, json={})["error"] == "conflict"


def test_a_test_request_can_be_sent_twice(d: Flow, kit: Any) -> None:
    ask, head = {"product_type": "mortgage"}, {"Idempotency-Key": "ci-run-0001"}
    made = kit("POST", "/test-requests", 201, json=ask, headers=head)
    assert kit("POST", "/test-requests", 201, json=ask, headers=head)["request_id"] == made["request_id"]
    assert kit("POST", "/test-requests", 409, json={**ask, "profile": "weak"}, headers=head)["error"] == "conflict"
    assert kit("POST", "/test-requests", 201, json=ask)["request_id"] != made["request_id"]
    offer = {"request_id": made["request_id"], "rate": 0.0875, "rate_type": "fixed",
             "amount_offered": made["facts"]["amount"], "term_months": made["facts"]["term_months"]}
    kit("POST", "/bids", 201, json=offer)
    path = f"/test-requests/{made['request_id']}/answer"
    first = kit("POST", path, json={"answer": "accept"})
    assert first["loan_id"] and kit("POST", path, json={"answer": "accept"}) == first
    kit("POST", path, 409, json={"answer": "reject"})
