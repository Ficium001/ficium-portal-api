"""Client chat on a real Postgres (db/112): when a thread is open, who is waiting, who is told.

All of it is decided in the database, so it is tested there: a new cell is built from db/
once for this module (scripts/migrate.py, needs MIGRATE_TEST_PG like test_migrate.py), and
each test runs in a transaction that is rolled back.
"""

# ruff: noqa: E501  (SQL reads better on one line)
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg2
import pytest
from psycopg2.extensions import make_dsn, parse_dsn

ROOT = Path(__file__).resolve().parent.parent
ADMIN_DSN = os.environ.get("MIGRATE_TEST_PG", "")
if not ADMIN_DSN:
    if os.environ.get("CI"):
        raise RuntimeError("MIGRATE_TEST_PG is not set in CI: the chat rules would not be tested")
    pytest.skip("MIGRATE_TEST_PG not set", allow_module_level=True)


@pytest.fixture(scope="module")
def cell() -> Iterator[str]:
    name = "chat_" + uuid.uuid4().hex[:12]
    admin = psycopg2.connect(ADMIN_DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'create database "{name}"')
    dsn = make_dsn(**{**parse_dsn(ADMIN_DSN), "dbname": name})
    try:
        done = subprocess.run(
            [sys.executable, "scripts/migrate.py", "--apply", "--fresh"],
            cwd=ROOT, env={**os.environ, "PORTAL_DB_DSN": dsn}, capture_output=True, text=True, check=False,
        )
        assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
        yield dsn
    finally:
        with admin.cursor() as cur:
            cur.execute(f'drop database if exists "{name}" with (force)')
        admin.close()


class World:
    """Two banks, one open home-loan request. asha and ben work at bank A, eve at bank B."""

    def __init__(self, cur: Any) -> None:
        self.cur = cur
        ids = [str(uuid.uuid4()) for _ in range(7)]
        self.a, self.b, self.home, self.savings, self.family, self.request, self.consumer = ids
        self.sub = {n: str(uuid.uuid4()) for n in ("asha", "ben", "eve")}
        self.q("SET LOCAL TIME ZONE 'UTC'")
        with self.triggers_off():
            self.q("INSERT INTO catalog.currency (code, name, symbol) VALUES ('MUR','Rupee','Rs') ON CONFLICT DO NOTHING")
            self.q("INSERT INTO catalog.country (code, name, currency) VALUES ('MU','Mauritius','MUR') ON CONFLICT DO NOTHING")
            self.q("INSERT INTO catalog.product_family (id, code, label) VALUES (%s,'t','T')", self.family)
            for pid, code, label in ((self.home, "home_loan", "Home Loan"), (self.savings, "savings_plan", "Savings Plan")):
                self.q("INSERT INTO catalog.product (id, family_id, code, label) VALUES (%s,%s,%s,%s)", pid, self.family, code, label)
            for bank, label in ((self.a, "Bank A"), (self.b, "Bank B")):
                self.q("""INSERT INTO institution.institution (id, name, legal_name, institution_type, country, approved, timezone)
                          VALUES (%s,%s,%s,'commercial_bank','MUS',true,'Indian/Mauritius')""", bank, label, label)
            for who, bank in (("asha", self.a), ("ben", self.a), ("eve", self.b)):
                self.q("INSERT INTO institution.member (institution_id, auth_user_id, email, full_name) VALUES (%s,%s,%s,%s)",
                       bank, self.sub[who], f"{who}-{uuid.uuid4().hex[:6]}@bank.test", who.title())
            self.new_request(self.request, self.home)

    def triggers_off(self) -> Any:
        world = self

        class _Off:
            def __enter__(self) -> None:
                world.q("SET LOCAL session_replication_role = replica")

            def __exit__(self, *_: Any) -> None:
                world.q("SET LOCAL session_replication_role = origin")

        return _Off()

    def q(self, sql: str, *args: Any) -> Any:
        self.cur.execute(sql, args)
        if self.cur.description is None:
            return None
        row = self.cur.fetchone()
        return row[0] if row and len(row) == 1 else row

    def rows(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.cur.execute(sql, args)
        cols = [c.name for c in self.cur.description]
        return [dict(zip(cols, r, strict=True)) for r in self.cur.fetchall()]

    def new_request(self, rid: str, product: str, ref: str | None = "C-12345678") -> None:
        self.q("""INSERT INTO marketplace.request (id, consumer_id, consumer_ref, product_id, amount, term_months, status,
                         bid_window_opens_at, bid_window_closes_at, idempotency_key, source)
                  VALUES (%s,%s,%s,%s,1500000,240,'bidding', now() - interval '1 day', now() + interval '1 day',%s,'app')""",
               rid, self.consumer, ref, product, rid)

    def offer(self, bank: str, status: str = "submitted", request: str | None = None) -> str:
        bid = str(uuid.uuid4())
        with self.triggers_off():
            self.q("""INSERT INTO marketplace.bid (id, request_id, institution_id, rate, rate_type, amount_offered, term_months, status, submitted_via)
                      VALUES (%s,%s,%s,0.05,'fixed',1500000,240,%s,'portal')""", bid, request or self.request, bank, status)
        return bid

    def set_offer(self, bid: str, status: str) -> None:
        self.q("UPDATE marketplace.bid SET status = %s, withdraw_reason = 'x' WHERE id = %s", status, bid)

    def bank_says(self, bank: str, template: str | None = "a.rate_final", body: str = "The offered rate is final.") -> Any:
        return self.q("SELECT id FROM marketplace.send_institution_message(%s,%s,%s,%s,'{}',%s)",
                      self.request, bank, self.sub["asha"], template, body)

    def client_says(self, bank: str, message: str | None = None, request: str | None = None, at: str = "2026-12-22T10:00:00Z") -> str:
        mid = message or str(uuid.uuid4())
        self.q("SELECT integration.apply_chat_message(%s::jsonb)", json.dumps({"data": {
            "message_id": mid, "request_id": request or self.request, "institution_id": bank, "sender_side": "borrower",
            "template_code": "q.insurance", "params": {}, "body": "Is insurance required for this facility?", "sent_at": at}}))
        return mid

    def refused(self, needle: str, fn: Any, *args: Any) -> None:
        self.cur.execute("SAVEPOINT s")
        with pytest.raises(psycopg2.Error) as e:
            fn(*args)
        self.cur.execute("ROLLBACK TO SAVEPOINT s")
        assert needle in str(e.value), str(e.value)

    def state(self, bank: str) -> tuple[bool, bool, str | None]:
        return self.q("SELECT is_open, is_winner, closed_reason FROM marketplace.chat_thread_state(%s,%s)", self.request, bank)

    def waiting_since(self, bank: str) -> Any:
        return self.q("SELECT waiting_since FROM marketplace.chat_thread WHERE request_id = %s AND institution_id = %s", self.request, bank)

    def alerts(self, bank: str) -> list[dict[str, Any]]:
        return self.rows("""SELECT title, body, link, metadata, read_at FROM public.portal_notifications
                             WHERE institution_id = %s AND kind = 'client_message' ORDER BY created_at, id""", bank)

    def threads(self, who: str, waiting: bool = False) -> list[dict[str, Any]]:
        """As the portal reads them: signed in, under RLS."""
        self.cur.execute("SAVEPOINT t")
        self.q("SELECT set_config('request.jwt.claims', %s, true)", json.dumps({"sub": self.sub[who], "role": "authenticated"}))
        self.q("SET LOCAL ROLE authenticated")
        out = self.rows("SELECT * FROM marketplace.my_chat_threads(%s)", waiting)
        self.cur.execute("ROLLBACK TO SAVEPOINT t")
        return out


@pytest.fixture
def w(cell: str) -> Iterator[World]:
    conn = psycopg2.connect(cell)
    try:
        with conn.cursor() as cur:
            yield World(cur)
    finally:
        conn.rollback()
        conn.close()


# ── when a thread is open ────────────────────────────────────────────────────


def test_no_offer_no_message(w: World) -> None:
    assert w.state(w.a) == (False, False, "no_offer")
    w.refused("CHAT_NO_OFFER", w.bank_says, w.a)
    w.offer(w.a, "draft")  # the client never saw a draft
    w.refused("CHAT_NO_OFFER", w.bank_says, w.a)


def test_a_live_offer_opens_the_thread_for_set_messages_only(w: World) -> None:
    w.offer(w.a)
    assert w.state(w.a) == (True, False, None)
    assert w.bank_says(w.a)
    sent = w.q("SELECT envelope -> 'data' FROM integration.outbox WHERE type = 'chat.message' AND aggregate_id = %s", w.request)
    assert sent["body"] == "The offered rate is final." and sent["free_text_allowed"] is False
    w.refused("CHAT_FREE_TEXT_NOT_ALLOWED", w.bank_says, w.a, None, "Hello")


@pytest.mark.parametrize("ended", ["withdrawn", "expired", "rejected"])
def test_an_ended_offer_closes_the_thread(w: World, ended: str) -> None:
    w.set_offer(w.offer(w.a), ended)
    assert w.state(w.a) == (False, False, "offer_ended")
    w.refused("CHAT_OFFER_ENDED", w.bank_says, w.a)


def test_the_chosen_bank_writes_freely_and_the_other_is_told_why_not(w: World) -> None:
    w.offer(w.a, "accepted")
    w.offer(w.b, "rejected")
    assert w.state(w.a) == (True, True, None)
    assert w.bank_says(w.a, None, "Hello, when can we call you?")
    assert w.state(w.b) == (False, False, "other_accepted")
    w.refused("CHAT_CLOSED", w.bank_says, w.b)


# ── who is waiting ───────────────────────────────────────────────────────────


def test_waiting_starts_with_the_first_unanswered_message_and_ends_with_the_reply(w: World) -> None:
    w.offer(w.a)
    w.client_says(w.a, at="2026-12-22T10:00:00Z")
    w.client_says(w.a, at="2026-12-22T11:00:00Z")
    assert w.waiting_since(w.a).isoformat() == "2026-12-22T10:00:00+00:00"
    w.bank_says(w.a)
    assert w.waiting_since(w.a) is None
    w.client_says(w.a, at="2026-12-23T09:00:00Z")
    assert w.waiting_since(w.a).isoformat() == "2026-12-23T09:00:00+00:00"


def test_nobody_waits_on_an_offer_that_ended(w: World) -> None:
    bid = w.offer(w.a)
    w.client_says(w.a)
    w.set_offer(bid, "expired")
    assert w.waiting_since(w.a) is None
    w.client_says(w.a)  # sent before the client's app knew
    assert w.waiting_since(w.a) is None and w.threads("asha", waiting=True) == []
    assert [t["closed_reason"] for t in w.threads("asha")] == ["offer_ended"]


def test_the_question_still_waits_after_the_offer_is_accepted(w: World) -> None:
    bid = w.offer(w.a)
    w.client_says(w.a)
    with w.triggers_off():
        w.set_offer(bid, "accepted")
    assert [t["is_winner"] for t in w.threads("asha", waiting=True)] == [True]


# ── the bank's list ──────────────────────────────────────────────────────────


def test_a_bank_sees_its_own_threads_only(w: World) -> None:
    w.offer(w.a)
    w.offer(w.b)
    w.client_says(w.a)
    assert [t["request_id"] for t in w.threads("asha")] == [w.request]
    assert w.threads("eve") == []


def test_the_list_says_what_the_screen_needs(w: World) -> None:
    w.offer(w.a)
    w.client_says(w.a)
    t = w.threads("asha")[0]
    assert (t["client_ref"], t["client_name"], t["product_label"], t["currency"], t["last_side"], t["last_body"], t["is_open"]) == (
        "C-12345678", None, "Home Loan", "MUR", "borrower", "Is insurance required for this facility?", True)


def test_waiting_threads_come_first_longest_wait_first(w: World) -> None:
    second, third = str(uuid.uuid4()), str(uuid.uuid4())
    with w.triggers_off():
        w.new_request(second, w.savings)
        w.new_request(third, w.home)
    for r in (w.request, second, third):
        w.offer(w.a, request=r)
    w.client_says(w.a, at="2026-12-22T12:00:00Z")
    w.client_says(w.a, request=second, at="2026-12-22T09:00:00Z")
    w.client_says(w.a, request=third, at="2026-12-22T13:00:00Z")
    w.q("SELECT marketplace.send_institution_message(%s,%s,NULL,'a.rate_final','{}','The offered rate is final.')", third, w.a)
    assert [t["request_id"] for t in w.threads("asha")] == [second, w.request, third]
    assert [t["request_id"] for t in w.threads("asha", waiting=True)] == [second, w.request]


def test_product_scope_applies_to_conversations(w: World) -> None:
    w.offer(w.a)
    w.client_says(w.a)
    with w.triggers_off():
        gid = str(uuid.uuid4())
        w.q("""INSERT INTO institution."group" (id, institution_id, slug, label, module_permissions, product_scope, created_by)
               VALUES (%s,%s,%s,'Savings desk',ARRAY['inst:marketplace'],ARRAY[%s]::uuid[],
                       (SELECT id FROM institution.member WHERE auth_user_id = %s))""", gid, w.a, "g" + gid[:6], w.savings, w.sub["asha"])
        w.q("UPDATE institution.member SET custom_group_id = %s WHERE auth_user_id = %s", gid, w.sub["ben"])
    assert w.threads("ben") == [] and len(w.threads("asha")) == 1


# ── who is told ──────────────────────────────────────────────────────────────


def test_one_alert_per_thread_that_counts_up(w: World) -> None:
    w.offer(w.a)
    first = w.client_says(w.a)
    alert = w.alerts(w.a)
    assert [(n["title"], n["body"], n["link"]) for n in alert] == [
        ("New message from client C-123456", "Home Loan, MUR 1,500,000", f"/messages/{w.request}")]
    assert "insurance" not in json.dumps(alert, default=str)  # what it is about, not what it says
    w.client_says(w.a, first)  # delivered twice
    assert w.alerts(w.a)[0]["metadata"]["count"] == 1
    w.client_says(w.a)
    w.client_says(w.a)
    assert [n["title"] for n in w.alerts(w.a)] == ["3 new messages from client C-123456"]
    assert w.alerts(w.b) == []


def test_an_answer_clears_the_alert(w: World) -> None:
    w.offer(w.a)
    w.client_says(w.a)
    w.bank_says(w.a)
    assert [n["read_at"] is None for n in w.alerts(w.a)] == [False]
    w.client_says(w.a)
    assert sum(n["read_at"] is None for n in w.alerts(w.a)) == 1


def test_no_alert_when_there_is_nothing_to_answer(w: World) -> None:
    bid = w.offer(w.a)
    w.client_says(w.a)
    w.set_offer(bid, "withdrawn")
    assert [n["read_at"] is None for n in w.alerts(w.a)] == [False]
    w.client_says(w.a)  # sent before the client's app knew
    assert len(w.alerts(w.a)) == 1


def test_after_it_is_read_the_next_message_is_a_new_alert(w: World) -> None:
    w.offer(w.a)
    w.client_says(w.a)
    w.q("UPDATE public.portal_notifications SET read_at = now() WHERE institution_id = %s", w.a)
    w.client_says(w.a)
    # One transaction, one now(): the two rows share created_at, so compare without order.
    assert sorted((n["title"], n["read_at"] is None) for n in w.alerts(w.a)) == [
        ("New message from client C-123456", False), ("New message from client C-123456", True)]


def test_a_request_without_a_reference_still_alerts(w: World) -> None:
    rid = str(uuid.uuid4())
    with w.triggers_off():
        w.new_request(rid, w.home, ref=None)
    w.offer(w.a, request=rid)
    w.client_says(w.a, request=rid)
    assert [n["title"] for n in w.alerts(w.a)] == ["New message from a client"]


def test_only_client_messages_are_applied(w: World) -> None:
    w.offer(w.a)
    w.refused("borrower messages only", w.q, "SELECT integration.apply_chat_message(%s::jsonb)",
              json.dumps({"data": {"sender_side": "institution"}}))


# ── anonymity switches (db/113) ──────────────────────────────────────────────


def _placed(w: World, bank: str) -> tuple[str, str]:
    """(bid id, how it shows the bank): only the two disclosure triggers run, not the bidding rules."""
    w.q("ALTER TABLE marketplace.bid DISABLE TRIGGER USER")
    w.q("ALTER TABLE marketplace.bid ENABLE TRIGGER bid_set_disclosure")
    w.q("ALTER TABLE marketplace.bid ENABLE TRIGGER bid_set_disclosure_platform")
    bid = str(uuid.uuid4())
    return bid, w.q("""INSERT INTO marketplace.bid (id, request_id, institution_id, rate, rate_type, amount_offered, term_months, status, submitted_via)
                       VALUES (%s,%s,%s,0.05,'fixed',1500000,240,'draft','portal') RETURNING disclosure""", bid, w.request, bank)


def test_bank_anonymity_follows_the_switch_and_placed_bids_keep_their_mode(w: World) -> None:
    def new_bid_shows(bank: str) -> str:
        w.q("SAVEPOINT bid")
        mode = _placed(w, bank)[1]
        w.q("ROLLBACK TO SAVEPOINT bid")
        return mode

    w.q("UPDATE institution.institution SET bid_disclosure = 'anonymous' WHERE id = %s", w.a)
    assert (new_bid_shows(w.a), new_bid_shows(w.b)) == ("anonymous", "named")  # on: each bank's own mode
    w.q("SAVEPOINT placed")
    placed = _placed(w, w.a)[0]
    w.q("UPDATE marketplace.setting SET anonymous_bids_allowed = false")
    w.q("UPDATE marketplace.bid SET rate = 0.06 WHERE id = %s", placed)
    assert w.q("SELECT disclosure FROM marketplace.bid WHERE id = %s", placed) == "anonymous"
    w.q("ROLLBACK TO SAVEPOINT placed")

    w.q("UPDATE marketplace.setting SET anonymous_bids_allowed = false")
    assert new_bid_shows(w.a) == "named"
    w.q("UPDATE marketplace.setting SET anonymous_bids_allowed = true")
    assert new_bid_shows(w.a) == "anonymous"  # the bank's own mode was kept


def test_a_bank_cannot_touch_the_switch(w: World) -> None:
    w.q("SET LOCAL ROLE authenticated")
    assert w.q("SELECT anonymous_bids_allowed FROM marketplace.setting") is True
    w.refused("permission denied", w.q, "UPDATE marketplace.setting SET anonymous_bids_allowed = false")


def _as_bank(w: World, who: str, sql: str, *args: Any) -> Any:
    w.q("SAVEPOINT r")
    w.q("SELECT set_config('request.jwt.claims', %s, true)", json.dumps({"sub": w.sub[who], "role": "authenticated"}))
    w.q("SET LOCAL ROLE authenticated")
    out = w.rows(sql, *args)
    w.q("ROLLBACK TO SAVEPOINT r")
    return out


def _details(w: World, **items: str) -> None:
    w.q("SELECT marketplace.set_request_client(%s, %s::jsonb)", w.request, json.dumps(items))


def test_client_details_are_replaced_on_every_publish_and_shown_to_bank_users(w: World) -> None:
    read = "SELECT full_name, phone FROM marketplace.request_client WHERE request_id = %s"
    w.offer(w.a)
    w.client_says(w.a)
    assert _as_bank(w, "asha", read, w.request) == [] and w.threads("asha")[0]["client_name"] is None
    _details(w, full_name="Sam Sample", phone="+230 5000 0000")
    assert _as_bank(w, "asha", read, w.request) == [{"full_name": "Sam Sample", "phone": "+230 5000 0000"}]
    assert w.threads("asha")[0]["client_name"] == "Sam Sample"
    _details(w, phone="+230 5000 0000")  # a name is not required
    assert _as_bank(w, "asha", read, w.request) == [{"full_name": None, "phone": "+230 5000 0000"}]
    _details(w)
    assert _as_bank(w, "asha", read, w.request) == []


def test_client_details_are_read_only_for_banks_and_closed_to_ci(w: World) -> None:
    _details(w, full_name="Sam Sample")
    visible = "SELECT (SELECT count(*) FROM marketplace.request) AS r, (SELECT count(*) FROM marketplace.request_client) AS c"
    w.offer(w.a)
    # A bank that may see the request (db/111: it is open in its country, or it bid) sees the details; one in another
    # country sees neither. (Without the countries' 3-letter codes no bank here had a country, until db/147.)
    w.q("UPDATE institution.institution SET country = 'KEN' WHERE id = %s", w.b)
    assert _as_bank(w, "asha", visible) == [{"r": 1, "c": 1}]
    assert _as_bank(w, "eve", visible) == [{"r": 0, "c": 0}]
    # Bidding closed, the client still choosing: only a bank with a live offer keeps them.
    with w.triggers_off():
        w.q("UPDATE marketplace.request SET status = 'closed' WHERE id = %s", w.request)
    assert _as_bank(w, "asha", visible) == [{"r": 1, "c": 1}]
    assert _as_bank(w, "eve", visible) == [{"r": 0, "c": 0}]
    w.q("UPDATE marketplace.bid SET status = 'withdrawn', withdraw_reason = 'x' WHERE request_id = %s", w.request)
    assert _as_bank(w, "asha", visible) == [{"r": 1, "c": 0}]
    assert w.q("SELECT has_table_privilege('ci_readonly', 'marketplace.request_client', 'SELECT')") is False
    assert w.q("SELECT has_table_privilege('authenticated', 'marketplace.request_client', 'INSERT,UPDATE,DELETE')") is False


@pytest.mark.parametrize("ended", ["accepted", "cancelled", "expired", "withdrawn"])
def test_client_details_go_when_the_request_ends(w: World, ended: str) -> None:
    w.q("ALTER TABLE marketplace.request DISABLE TRIGGER USER")
    w.q("ALTER TABLE marketplace.request ENABLE TRIGGER request_drop_client")
    _details(w, full_name="Sam Sample")
    count = "SELECT count(*) FROM marketplace.request_client"
    w.q("UPDATE marketplace.request SET status = 'closed' WHERE id = %s", w.request)
    assert w.q(count) == 1
    w.q("UPDATE marketplace.request SET status = %s WHERE id = %s", ended, w.request)
    assert w.q(count) == 0
    _details(w, full_name="Sam Sample")  # published again, late
    assert w.q(count) == 0


def test_two_requests_of_one_client_cannot_be_matched(w: World) -> None:
    """A named request must not tell a bank who posted the client's anonymous ones."""
    ids = [str(uuid.uuid4()) for _ in range(2)]
    w.q("ALTER TABLE marketplace.request DISABLE TRIGGER USER")
    w.q("ALTER TABLE marketplace.request ENABLE TRIGGER request_own_reference")
    for rid in ids:
        w.new_request(rid, w.home, ref="lasting")
    refs = w.rows("SELECT id::text AS id, consumer_ref FROM marketplace.request WHERE id::text = ANY(%s)", ids)
    assert {r["id"]: r["consumer_ref"] for r in refs} == {i: i[:8] for i in ids}
    w.q("UPDATE marketplace.request SET consumer_ref = 'lasting' WHERE id = %s", ids[0])
    assert w.q("SELECT consumer_ref FROM marketplace.request WHERE id = %s", ids[0]) == ids[0][:8]
