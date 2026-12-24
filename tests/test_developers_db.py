"""The Developers area on a real database (db/127): the log, what it adds up to, the alert, the events."""
# ruff: noqa: E501
from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

from app.api import internal_admin
from app.api.v1.operations import OPERATIONS
from app.core import bank_alerts, call_log, call_report, failure_alert
from app.core.db import service_session, tenant_session
from app.core.webhook_events import CATALOG
from tests.test_api_keys_db import _live_key
from tests.test_webhooks_db import _add, _event, _send_due, there  # noqa: F401

DEAL = "77aa4c10-2b9d-4e8f-b1c3-5d6e7f809a1b"


@pytest.fixture()
def quiet(bank: Any, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """No calls, no alert, no notifications. Returns the emails that get sent."""
    for table in ("institution.api_call", "institution.api_usage", "institution.api_alert", "public.portal_notifications"):
        bank.q(f"DELETE FROM {table}")
    failure_alert._with_failures.clear()
    mails: list[tuple[str, str]] = []

    async def mail(to: str, subject: str, html: str) -> None:
        mails.append((to, html))

    monkeypatch.setattr(bank_alerts, "send_email", mail)
    return mails


def _logged(bank: Any, key: dict[str, Any], n: int, error: str | None = None, ago: str = "1 minute", *, ms: int = 40,
            operation: str | None = "list_bids", path: str = "/v1/bids", institution: str | None = None) -> None:
    """Calls as the log writes them, at a time of our choosing."""
    bank.q("""INSERT INTO institution.api_call (institution_id, api_key_id, at, request_id, operation, method, path, status, duration_ms, error)
              SELECT %s, %s, now() - %s::interval, md5(random()::text), %s, 'GET', %s, %s, %s, %s FROM generate_series(1, %s)""",
           institution or bank.a, key["id"], ago, operation, path, 403 if error else 200, ms, error, n)
    if error:
        failure_alert.seen(institution or bank.a, error)


def _get(api: Any, path: str, who: str = "ann", **params: Any) -> Any:
    r = api(who).get(path, params=params)
    assert r.status_code == 200, r.text
    return r.json()


# ── The log ──────────────────────────────────────────────────────────────────

def test_a_call_is_named_explained_and_linked_to_the_reference(bank: Any, api: Any, quiet: Any) -> None:
    key = _live_key(api)
    system = api(key=key["raw_key"])
    system.get("/v1/bids")
    system.get(f"/v1/pipeline/{DEAL}")
    system.get("/v1/bidz")
    call_log.flush()
    unknown, deal, bids = _get(api, "/api-keys/calls")["calls"]
    assert (bids["title"], bids["operation"], bids["docs"], bids["fix"]) == ("List your bids", "list_bids", "/v1/docs/list-bids", None)
    assert (deal["title"], deal["error"]) == ("Read a deal", "missing_scope")
    assert deal["means"] == "The key does not have this permission." and "Create a key" in deal["fix"]
    assert (unknown["title"], unknown["operation"], unknown["docs"]) == ("Unknown address", None, "/v1/docs")
    for call in (bids, deal):
        assert api().get(call["docs"]).status_code == 200


def test_every_call_of_the_reference_is_named() -> None:
    assert len(OPERATIONS) == 16 and OPERATIONS["submit_bid"].title == "Place a bid"
    assert (OPERATIONS["submit_bid"].method, OPERATIONS["submit_bid"].path) == ("POST", "/v1/bids")


def test_the_log_is_searched_by_what_a_developer_has(bank: Any, api: Any, quiet: Any) -> None:
    key, other = _live_key(api), _live_key(api, label="Core banking")
    _logged(bank, key, 2)
    _logged(bank, key, 1, "missing_scope", operation="read_deal", path=f"/v1/pipeline/{DEAL}")
    _logged(bank, other, 1, "conflict", operation="record_pipeline_booking", path=f"/v1/pipeline/{DEAL}/booking")
    _logged(bank, key, 1, operation="read_client", path=f"/v1/bids/{DEAL}/client")
    _logged(bank, key, 1, "unknown_address", operation=None, path="/v1/bidz", ago="3 hours")

    def found(**by: Any) -> int:
        return len(_get(api, "/api-keys/calls", **by)["calls"])

    assert found() == 6
    assert found(q=DEAL) == found(q=DEAL.upper()) == 3              # the deal, its booking, and a bid of that id
    assert found(q=f"/v1/pipeline/{DEAL}") == 2 and found(q="/v1/pipe%") == 0
    assert found(operation="read_deal") == 1 and found(operation="unknown") == 1
    assert found(error="conflict") == 1 and found(result="failed") == 3 and found(key_id=other["id"]) == 1
    hour_ago = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    assert found(since=hour_ago) == 5 and found(until=hour_ago) == 1


# ── What it adds up to ───────────────────────────────────────────────────────

def test_the_database_keeps_the_totals(bank: Any, api: Any, quiet: Any) -> None:
    key = _live_key(api)
    _logged(bank, key, 3, ms=50)
    _logged(bank, key, 1, ms=51)
    _logged(bank, key, 2, "missing_scope", ms=6000)
    _logged(bank, key, 1, "unknown_address", operation=None)
    with service_session() as s:
        rows = {(r.operation, r.error): r for r in s.execute(text("SELECT * FROM institution.api_usage")).all()}
        spread = {k: [getattr(r, f"lat_b{i}") for i in range(8)] for k, r in rows.items()}
    assert spread == {("list_bids", ""): [3, 1, 0, 0, 0, 0, 0, 0], ("list_bids", "missing_scope"): [0, 0, 0, 0, 0, 0, 0, 2],
                      ("", "unknown_address"): [1, 0, 0, 0, 0, 0, 0, 0]}
    assert {k: r.calls for k, r in rows.items()} == {("list_bids", ""): 4, ("list_bids", "missing_scope"): 2, ("", "unknown_address"): 1}


def test_two_writers_at_once_lose_nothing_and_never_wait_for_each_other(bank: Any, api: Any, quiet: Any) -> None:
    keys = [_live_key(api) for _ in range(3)]
    rows = [(k["id"], o, e) for k in keys for o in ("list_bids", "read_deal", "submit_bid") for e in (None, "conflict")]

    def write(n: int) -> None:                                       # each second one in the opposite order
        batch = json.dumps([{"k": k, "o": o, "e": e} for k, o, e in (rows if n % 2 else rows[::-1])])
        with service_session() as s:
            s.execute(text("""INSERT INTO institution.api_call (institution_id, api_key_id, at, request_id, operation, method, path, status, duration_ms, error)
                              SELECT CAST(:i AS uuid), x.k, now(), 'r', x.o, 'GET', '/v1/x', 200, 1, x.e
                                FROM jsonb_to_recordset(CAST(:rows AS jsonb)) x(k uuid, o text, e text)"""), {"i": bank.a, "rows": batch})

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(write, range(40)))
    assert bank.q("SELECT sum(calls) FROM institution.api_usage") == 40 * len(rows)
    assert bank.q("SELECT count(*) FROM institution.api_usage") in (len(rows), 2 * len(rows))       # the hour may turn


def test_the_overview(bank: Any, api: Any, quiet: Any) -> None:
    key, core = _live_key(api), _live_key(api, label="Core banking")
    _logged(bank, key, 6)
    _logged(bank, key, 3, "missing_scope", operation="read_deal")
    _logged(bank, core, 1, "conflict", ago="2 days", ms=700)
    day = _get(api, "/api-keys/usage")
    assert (day["calls"], day["failed"], day["bar_hours"], len(day["bars"])) == (9, 3, 1, 24)
    assert sum(b["calls"] for b in day["bars"]) == 9 and sum(b["failed"] for b in day["bars"]) == 3
    assert [(e["error"], e["calls"], e["means"]) for e in day["errors"]] == [("missing_scope", 3, "The key does not have this permission.")]
    assert [(o["title"], o["calls"], o["failed"]) for o in day["operations"]] == [("List your bids", 6, 0), ("Read a deal", 3, 3)]
    assert [(k["label"], k["calls"]) for k in day["keys"]] == [("Loan system", 9)] and day["p95_ms"] == 50
    assert day["alert"] == {"enabled": True, "percent": 25, "failing_since": None} and day["time_zone"] == "Indian/Mauritius"
    for period, bars in (("week", 28), ("month", 30)):
        longer = _get(api, "/api-keys/usage", period=period)
        assert (longer["calls"], len(longer["bars"])) == (10, bars) and len(longer["keys"]) == 2
        assert sum(b["calls"] for b in longer["bars"]) == 10
    # Each bank sees its own, and only its administrators do.
    assert _get(api, "/api-keys/usage", "zoe")["calls"] == 0
    assert api("sam").get("/api-keys/usage").status_code == 403


def test_bars_follow_the_banks_own_day() -> None:
    now = datetime(2027, 3, 30, 21, 40, tzinfo=UTC)
    mauritius, paris = ZoneInfo("Indian/Mauritius"), ZoneInfo("Europe/Paris")
    days = call_report.bars("month", mauritius, now)
    assert days[-1] == datetime(2027, 3, 30, 20, tzinfo=UTC) and len(days) == 30        # 31 March, midnight there
    week = [d.astimezone(paris).hour for d in call_report.bars("week", paris, now)]
    assert set(week) == {0, 6, 12, 18}                                                  # across the change of the clock
    hours = call_report.bars("day", paris, now)
    assert hours[-1] == now.replace(minute=0) and hours[1] - hours[0] == timedelta(hours=1)


# ── The alert ────────────────────────────────────────────────────────────────

def _notified(bank: Any) -> int:
    return bank.q("SELECT count(*) FROM public.portal_notifications WHERE metadata ? 'api_alert'")


def test_the_administrators_are_told_once_and_told_when_it_is_over(bank: Any, api: Any, quiet: Any) -> None:
    key = _live_key(api)
    _logged(bank, key, 100, ago="30 minutes")
    _logged(bank, key, 20)
    _logged(bank, key, 9, "missing_scope")
    assert failure_alert.check() == []                              # 31 % just now, but only nine
    _logged(bank, key, 1, "missing_scope")
    with ThreadPoolExecutor(6) as replicas:                         # every replica saw a failed call
        def look(_: int) -> Any:
            failure_alert.seen(bank.a, "missing_scope")
            return failure_alert.check()
        told = [a for alerts in replicas.map(look, range(6)) for a in alerts]
    [alert] = told
    assert sorted(alert.emails) == ["ann@bank.test", "bob@bank.test"]
    assert alert.body.startswith("10 of 30 calls failed in the last 10 minutes. Most of them: missing_scope.")
    assert _notified(bank) == 1 and _get(api, "/api-keys/usage")["alert"]["failing_since"]

    _logged(bank, key, 5, "missing_scope")
    assert failure_alert.check() == [] and _notified(bank) == 1     # still failing: nothing new
    _logged(bank, key, 60)
    assert failure_alert.check() == [] and _notified(bank) == 1     # 16 %: below the limit, not below half of it
    _logged(bank, key, 60)
    assert failure_alert.check() == [] and _notified(bank) == 2     # over: in the portal, without an email
    assert _get(api, "/api-keys/usage")["alert"]["failing_since"] is None
    assert failure_alert.check() == [] and _notified(bank) == 2


def test_a_bank_that_calls_seldom_is_told_too(bank: Any, api: Any, quiet: Any) -> None:
    key = _live_key(api)
    _logged(bank, key, 4, "invalid_input", ago="40 minutes")
    assert failure_alert.check() == []
    _logged(bank, key, 1, "invalid_input")
    [alert] = failure_alert.check()
    assert alert.body.startswith("5 of 5 calls failed in the last hour.")
    # Nobody calls any more: it ends without claiming that it works.
    bank.q("UPDATE institution.api_call SET at = now() - interval '2 hours'")
    assert failure_alert.check() == [] and _notified(bank) == 1
    assert bank.q("SELECT failing_since IS NULL FROM institution.api_alert")


def test_answers_about_the_banks_own_data_are_no_alarm(bank: Any, api: Any, quiet: Any) -> None:
    key = _live_key(api)
    _logged(bank, key, 30, "not_found")
    _logged(bank, key, 30, "conflict")
    assert not failure_alert._with_failures and failure_alert.check() == []
    _logged(bank, key, 10, "rate_limited")                          # 14 % of all
    assert failure_alert.check() == []


def test_the_bank_chooses_the_share_or_switches_it_off(bank: Any, api: Any, quiet: Any) -> None:
    key = _live_key(api)
    before = bank.audit("api_alert.changed")
    assert api("sam").put("/api-keys/alert", json={"enabled": False, "percent": 25}).status_code == 403
    assert api("ann").put("/api-keys/alert", json={"enabled": True, "percent": 4}).status_code == 422
    assert api("ann").put("/api-keys/alert", json={"enabled": True, "percent": 60}).json() == {"enabled": True, "percent": 60, "failing_since": None}
    _logged(bank, key, 10)
    _logged(bank, key, 10, "missing_scope")
    assert failure_alert.check() == []
    api("bob").put("/api-keys/alert", json={"enabled": True, "percent": 50})
    failure_alert.seen(bank.a, "missing_scope")
    assert len(failure_alert.check()) == 1
    off = api("bob").put("/api-keys/alert", json={"enabled": False, "percent": 50}).json()
    assert off == {"enabled": False, "percent": 50, "failing_since": None}
    failure_alert.seen(bank.a, "missing_scope")
    assert failure_alert.check() == []
    api("bob").put("/api-keys/alert", json={"enabled": False, "percent": 50})       # nothing changed: nothing recorded
    assert bank.audit("api_alert.changed") == before + 3
    # The other bank has its own.
    assert _get(api, "/api-keys/usage", "zoe")["alert"]["enabled"] is True
    with pytest.raises(Exception, match="permission denied"), tenant_session(
            {"sub": bank.uid["ann"], "institution_id": bank.a, "role": "authenticated"}) as s:
        s.execute(text("UPDATE institution.api_alert SET enabled = true"))


def test_the_emails_go_out_with_the_worker(bank: Any, api: Any, quiet: Any) -> None:
    key = _live_key(api)
    _logged(bank, key, 10, "api_key_revoked")
    asyncio.run(failure_alert.watch())
    assert sorted(to for to, _ in quiet) == ["ann@bank.test", "bob@bank.test"] and "10 of 10 calls failed" in quiet[0][1]


def test_totals_are_forgotten_after_400_days(bank: Any, api: Any, quiet: Any) -> None:
    key = _live_key(api)
    _logged(bank, key, 1)
    _logged(bank, key, 1, ago="401 days")
    call_log.prune()
    assert bank.q("SELECT sum(calls) FROM institution.api_usage") == 1


# ── Events ───────────────────────────────────────────────────────────────────

def test_every_event_with_what_was_sent(bank: Any, api: Any, there: Any) -> None:  # noqa: F811
    one, two = _add(api, "/one", ["bid.accepted", "deal.booked"]), _add(api, "/two")
    there.answers["/two"] = 500
    _event(bank.a, "bid.accepted", loan_id=DEAL, deal_amount=250000)
    _event(bank.a, "deal.booked", loan_id=DEAL)
    _send_due()
    log = _get(api, "/webhooks/deliveries")
    assert log["next"] is None and len(log["deliveries"]) == 3
    by = {(d["endpoint"], d["event_type"]): d for d in log["deliveries"]}
    failed, sent = by["/two", "bid.accepted"], by["/one", "bid.accepted"]
    assert (failed["status"], failed["response_status"], sent["status"]) == ("retrying", 500, "delivered")
    # Exactly what the bank's server got.
    got = next(json.loads(body) for path, _, body in there.got if path == "/one" and b"bid.accepted" in body)
    assert sent["body"] == got and list(sent["body"])[:3] == ["event_id", "event_type", "occurred_at"]
    assert sent["title"] == next(e.label for e in CATALOG if e.key == "bid.accepted") and "payload" not in sent

    def found(**by: Any) -> int:
        return len(_get(api, "/webhooks/deliveries", **by)["deliveries"])

    assert found(webhook_id=one["id"]) == 2 and found(webhook_id=two["id"]) == 1
    assert found(event_type="deal.booked") == 1
    assert found(result="waiting") == 1 and found(result="delivered") == 2 and found(result="not_delivered") == 0
    assert found(q=DEAL) == 3 and found(q=sent["event_id"]) == 2                    # the same event, to both
    assert api("ann").get("/webhooks/deliveries?q=nonsense").status_code == 422
    first = _get(api, "/webhooks/deliveries", limit=2)
    rest = _get(api, "/webhooks/deliveries", limit=2, **first["next"])
    assert len({d["id"] for d in first["deliveries"] + rest["deliveries"]}) == 3 and rest["next"] is None
    assert _get(api, "/webhooks/deliveries", "zoe")["deliveries"] == [] and api("sam").get("/webhooks/deliveries").status_code == 403


# ── Ficium's staff ───────────────────────────────────────────────────────────

def _staff(op: str, **args: Any) -> Any:
    with service_session() as s:
        return internal_admin._jsonable(internal_admin.SYNC_QUERIES[op](s, args, "staff"))


def test_staff_see_each_bank_and_find_the_call_a_bank_quotes(bank: Any, api: Any, there: Any, quiet: Any) -> None:  # noqa: F811
    key = _live_key(api)
    hook = _add(api, "/in")
    bank.q("UPDATE institution.webhook SET failing_since = now() WHERE id = %s", hook["id"])
    _logged(bank, key, 5)
    _logged(bank, key, 12, "missing_scope")
    _logged(bank, key, 40, ago="2 days")
    failure_alert.check()
    [mine] = [b for b in _staff("traffic.banks") if b["institution_id"] == bank.a]
    assert (mine["calls"], mine["failed"], mine["endpoints"], mine["not_answering"]) == (17, 12, 1, 1)
    assert mine["keys"] >= 1 and mine["failing_since"] and mine["name"]

    refused = api(key=key["raw_key"]).get("/v1/analytics/summary")
    call_log.flush()
    found = _staff("traffic.calls", q=refused.json()["request_id"])
    [call] = found["calls"]
    assert (call["bank"], call["title"], call["error"], found["next"]) == (mine["name"], "Read your totals", "missing_scope", None)
    first = _staff("traffic.calls", institution_id=bank.a)
    rest = _staff("traffic.calls", institution_id=bank.a, next=first["next"])
    assert len(first["calls"]) == 50 and len({c["id"] for c in first["calls"] + rest["calls"]}) == 58 and rest["next"] is None
    assert len(_staff("traffic.calls", institution_id=bank.a, failed=True)["calls"]) == 13
    assert _staff("traffic.calls", institution_id=bank.b)["calls"] == []
    for wrong in ({}, {"q": ""}, {"institution_id": "x"}, {"institution_id": bank.a, "next": {"until": "x", "before": 1}}):
        with pytest.raises(internal_admin.ChannelError):
            _staff("traffic.calls", **wrong)
