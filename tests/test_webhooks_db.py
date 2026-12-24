"""Webhooks from registration to delivery, on a real database with a real receiving server
(db/116, app/core/webhooks.py)."""
# ruff: noqa: E501
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlsplit

import pytest

from app.core import bank_alerts, sealed, webhooks
from app.core.db import service_session
from app.core.ssrf import Target
from tests.bank_cell import Receiver

URL = "https://1.1.1.1"      # public, and needs no name lookup; sends are pointed at `there`


@pytest.fixture()
def there(bank: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Receiver]:
    r = Receiver()
    monkeypatch.setattr(webhooks, "public_target", lambda url: Target(
        f"http://127.0.0.1:{r.port}{urlsplit(url).path}", urlsplit(url).netloc, urlsplit(url).netloc))
    mails: list[tuple[str, str]] = []

    async def mail(to: str, subject: str, html: str) -> None:
        mails.append((to, subject))

    monkeypatch.setattr(bank_alerts, "send_email", mail)
    r.mails = mails                                                  # type: ignore[attr-defined]
    bank.q("DELETE FROM institution.webhook")
    bank.q("DELETE FROM public.portal_notifications")
    yield r
    r.close()


def _add(api: Any, path: str, events: list[str] | None = None, maker: str = "ann", checker: str = "bob") -> dict[str, Any]:
    r = api(maker).post("/webhooks", json={"label": path, "endpoint_url": URL + path, "event_types": events or ["bid.accepted"]})
    assert r.status_code == 201, r.text
    assert api(checker).post(f"/approvals/{r.json()['action_id']}/approve", json={}).status_code == 200
    return r.json()


def _add_for_b(bank: Any, path: str) -> str:
    """Bank B has one administrator here, so its endpoint is put in place directly."""
    return bank.q("INSERT INTO institution.webhook (institution_id, label, endpoint_url, event_types, signing_secret, mc_status, active) VALUES (%s,%s,%s,'[\"bid.accepted\"]',%s,'approved',true) RETURNING id::text",
                  bank.b, path, URL + path, sealed.seal(webhooks.new_secret(), sealed.webhook_owner(bank.b)))


def _event(institution_id: str, event: str = "bid.accepted", **data: Any) -> int:
    with service_session() as s:
        return webhooks.queue_event(s, institution_id, event, data or {"bid_id": "b-1"})


def _send_due() -> int:
    """What the worker does with everything due now."""
    async def go() -> int:
        due = await asyncio.to_thread(webhooks.claim)
        async with webhooks.new_client() as client:
            await asyncio.gather(*(webhooks.deliver(client, d) for d in due))
        return len(due)
    return asyncio.run(go())


def _state(bank: Any, webhook_id: str) -> Any:
    return bank.q("SELECT active, failure_count, failing_since, paused_reason FROM institution.webhook WHERE id = %s", webhook_id)


def _genuine(secret: str, head: dict[str, str], body: bytes, *, timestamp: str | None = None) -> bool:
    """A bank's own check, written from the guide and not from our code."""
    signed = f"{head['webhook-id']}.{timestamp or head['webhook-timestamp']}.".encode() + body
    mac = hmac.new(base64.b64decode(secret[len("whsec_"):]), signed, hashlib.sha256).digest()
    return any(hmac.compare_digest(s.split(",", 1)[1], base64.b64encode(mac).decode()) for s in head["webhook-signature"].split())


def test_an_endpoint_is_live_only_after_a_second_administrator(bank: Any, api: Any, there: Receiver, capsys: Any) -> None:
    r = api("ann").post("/webhooks", json={"label": "Loan system", "endpoint_url": URL + "/in", "event_types": ["bid.accepted", "deal.booked"]})
    assert r.status_code == 201, r.text         # it used to fail for everybody, with the secret in the log
    hook = r.json()
    assert hook["status"] == "pending" and hook["signing_secret"].startswith("whsec_")
    assert _event(bank.a) == 0
    [request] = [a for a in api("bob").get("/approvals/pending").json() if a["id"] == hook["action_id"]]
    assert {c["field"]: c["after"] for c in request["change"]["rows"]} == {
        "Name": "Loan system", "Sends to": URL + "/in", "Events": "bid.accepted, deal.booked"}
    assert hook["signing_secret"] not in str(request)
    assert api("sam").post(f"/approvals/{hook['action_id']}/approve", json={}).status_code == 403
    assert api("bob").post(f"/approvals/{hook['action_id']}/approve", json={}).status_code == 200

    assert _event(bank.a, deal_amount=250000) == 1 and _event(bank.a, "deal.closed") == 0
    assert _send_due() == 1
    [(path, head, body)] = there.got
    sent = json.loads(body)
    assert path == "/in" and sent["event_type"] == "bid.accepted" and sent["deal_amount"] == 250000 and sent["occurred_at"]
    assert head["webhook-id"] == sent["event_id"] and _genuine(hook["signing_secret"], head, body)
    # The time is signed: an old message with a new time on it is not genuine.
    assert not _genuine(hook["signing_secret"], head, body, timestamp=str(int(time.time()) + 86400))

    [listed] = api("ann").get("/webhooks").json()
    assert listed["status"] == "active" and listed["last_status"] == "success" and "signing_secret" not in listed
    [log] = api("ann").get(f"/webhooks/deliveries?webhook_id={hook['id']}").json()["deliveries"]
    assert (log["status"], log["attempts"], log["response_status"], log["response_body"]) == ("delivered", 1, 200, "received")
    assert hook["signing_secret"] not in capsys.readouterr().out


def test_an_event_exists_only_if_the_change_does(bank: Any, api: Any, there: Receiver) -> None:
    _add(api, "/in")
    with pytest.raises(RuntimeError), service_session() as s:
        assert webhooks.queue_event(s, bank.a, "bid.accepted", {}) == 1
        raise RuntimeError("the change failed")
    assert _send_due() == 0


def test_a_failed_event_is_kept_and_tried_again_for_three_days(bank: Any, api: Any, there: Receiver) -> None:
    hook = _add(api, "/down")
    there.answers["/down"] = 500
    _event(bank.a)
    waits = []
    for n in range(1, webhooks.ATTEMPTS + 1):
        assert _send_due() == 1, f"attempt {n}"
        assert _send_due() == 0                                       # not again before its time
        row = bank.q("SELECT status, attempts, extract(epoch FROM next_retry_at - now()) AS wait, response_status FROM institution.webhook_delivery")
        assert row["attempts"] == n and row["response_status"] == 500
        if n < webhooks.ATTEMPTS:
            assert row["status"] == "retrying"
            waits.append(float(row["wait"]))
            bank.q("UPDATE institution.webhook_delivery SET next_retry_at = now()")
    assert row["status"] == "failed" and row["wait"] is None
    assert 2.7 < sum(waits) / 86400 < 3.6 and waits[0] < 6
    assert len({h["webhook-id"] for _, h, _ in there.got}) == 1       # one event: the bank can tell a repeat
    assert api("ann").get("/webhooks").json()[0]["failure_count"] == webhooks.ATTEMPTS == _state(bank, hook["id"])[1]


def test_the_bank_is_told_then_it_is_switched_off_and_nothing_is_lost(bank: Any, api: Any, there: Receiver) -> None:
    hook = _add(api, "/down")
    there.answers["/down"] = 503

    def fail_after(age: str) -> None:
        bank.q("UPDATE institution.webhook SET failing_since = now() - %s::interval WHERE id = %s", age, hook["id"])
        _event(bank.a)
        assert _send_due() == 1

    _event(bank.a)
    _send_due()
    assert there.mails == []                                          # type: ignore[attr-defined]
    fail_after("31 minutes")
    fail_after("2 hours")
    told = [r[0] for r in bank.rows("SELECT title FROM public.portal_notifications ORDER BY created_at")]
    assert told == ["Webhook not working: /down"]                     # once, not on every failure
    assert there.mails == [("ann@bank.test", told[0]), ("bob@bank.test", told[0])]    # type: ignore[attr-defined]
    fail_after("73 hours")
    active, _, _, reason = _state(bank, hook["id"])
    assert not active and reason == "failing"
    assert bank.audit("webhook.switched_off") == 1
    assert bank.q("SELECT body FROM public.portal_notifications WHERE title = 'Webhook switched off: /down'").startswith("It has not worked for 3 days. Last answer: HTTP 503.")

    # Paused: events still come in and wait. Fixed and switched on: they all go out.
    assert _event(bank.a) == 1 and _send_due() == 0
    [shown] = api("ann").get("/webhooks").json()
    assert shown["status"] == "paused" and shown["paused_reason"] == "failing" and shown["waiting"] == 5
    there.answers.clear()
    assert api("sam").post(f"/webhooks/{hook['id']}/resume").status_code == 403
    assert api("ann").post(f"/webhooks/{hook['id']}/resume").json()["status"] == "active"
    assert _send_due() == 5
    assert bank.q("SELECT count(*) FROM institution.webhook_delivery WHERE status = 'delivered'") == 5
    assert bank.audit("webhook.resumed") == 1


def test_when_an_endpoint_comes_back_what_waited_goes_out_at_once(bank: Any, api: Any, there: Receiver) -> None:
    hook = _add(api, "/flaky")
    there.answers["/flaky"] = 500
    _event(bank.a)
    _send_due()
    bank.q("UPDATE institution.webhook_delivery SET next_retry_at = now() + interval '20 hours'")
    bank.q("UPDATE institution.webhook SET failing_since = now() - interval '1 hour'")
    there.answers.clear()
    _event(bank.a)
    assert _send_due() == 1 and _send_due() == 1                      # the new one, then the old one
    assert _state(bank, hook["id"])[1:3] == [0, None]


def test_two_senders_never_take_the_same_event_and_a_dead_one_is_replaced(bank: Any, api: Any, there: Receiver) -> None:
    _add(api, "/in")
    for _ in range(8):
        _event(bank.a)
    first, second = webhooks.claim(), webhooks.claim()
    assert len(first) == webhooks.AT_ONCE_PER_ENDPOINT and second == []       # five at a time for one endpoint
    bank.q("UPDATE institution.webhook_delivery SET claimed_until = now() - interval '1 second' WHERE claimed_until IS NOT NULL")
    again = webhooks.claim()                                                   # `first` died
    assert {d.id for d in first} <= {d.id for d in again} or len(again) == 5
    # The dead one wakes up and reports: its word no longer counts.
    late = next(d for d in first if d.id in {a.id for a in again})
    webhooks.finish(late, webhooks.Answer(True, 200, "late", 1))
    assert bank.q("SELECT status FROM institution.webhook_delivery WHERE id = %s", late.id) != "delivered"


def test_senders_working_at_the_same_moment_share_the_queue(bank: Any, api: Any, there: Receiver) -> None:
    _add(api, "/in")
    for _ in range(8):
        _event(bank.a)
    with ThreadPoolExecutor(1) as other, service_session() as s:
        mine = {r["id"] for r in s.execute(webhooks._CLAIM, {"n": 40, "each": 5, "lease": 60}).mappings()}
        # My claim is not committed yet. The other sender neither waits for it nor takes the same.
        theirs = {d.id for d in other.submit(webhooks.claim).result(timeout=3)}
    assert len(mine) == 5 and len(theirs) == 3 and not mine & theirs


def test_a_failing_endpoint_gets_one_at_a_time(bank: Any, api: Any, there: Receiver) -> None:
    _add(api, "/down")
    bank.q("UPDATE institution.webhook SET failing_since = now()")
    for _ in range(3):
        _event(bank.a)
    assert len(webhooks.claim()) == 1 and webhooks.claim() == []


def test_one_banks_dead_endpoint_does_not_delay_another(bank: Any, api: Any, there: Receiver) -> None:
    _add(api, "/slow")
    _add_for_b(bank, "/quick")
    there.slow["/slow"] = 3
    for _ in range(4):
        _event(bank.a)
    _event(bank.b)

    async def run() -> float:
        stop = asyncio.Event()
        started = time.monotonic()
        worker = asyncio.create_task(webhooks.run_forever(stop))
        while "/quick" not in there.paths():
            await asyncio.sleep(0.02)
            assert time.monotonic() - started < 5, "bank B is still waiting"
        took = time.monotonic() - started
        stop.set()
        await worker
        return took
    assert asyncio.run(run()) < 1
    assert there.paths().count("/slow") == 4                          # finished before the worker stopped


def test_changing_an_address_waits_for_approval_and_shows_both(bank: Any, api: Any, there: Receiver) -> None:
    hook = _add(api, "/old")
    r = api("ann").put(f"/webhooks/{hook['id']}", json={"endpoint_url": URL + "/new"})
    assert r.status_code == 202, r.text
    assert r.json()["pending_change"] == [{"field": "Sends to", "before": URL + "/old", "after": URL + "/new"}]
    _event(bank.a)
    _send_due()
    assert there.paths() == ["/old"]                                  # in force until approved
    again = api("ann").put(f"/webhooks/{hook['id']}", json={"label": "x"})
    assert again.status_code == 409 and "already waiting" in again.json()["detail"]
    assert api("ann").post(f"/approvals/{r.json()['action_id']}/approve", json={}).status_code == 400
    assert api("bob").post(f"/approvals/{r.json()['action_id']}/approve", json={}).status_code == 200
    _event(bank.a)
    _send_due()
    assert there.paths() == ["/old", "/new"]
    assert api("ann").put(f"/webhooks/{hook['id']}", json={"endpoint_url": URL + "/new"}).json()["detail"] == "Nothing would change."


def test_another_bank_cannot_see_or_touch_it(bank: Any, api: Any, there: Receiver) -> None:
    hook = _add(api, "/in")
    assert api("zoe").get("/webhooks").json() == []
    assert api("zoe").get(f"/webhooks/deliveries?webhook_id={hook['id']}").json()["deliveries"] == []
    for call in (api("zoe").post(f"/webhooks/{hook['id']}/pause"), api("zoe").delete(f"/webhooks/{hook['id']}"),
                 api("zoe").put(f"/webhooks/{hook['id']}", json={"label": "mine"}), api("zoe").post(f"/webhooks/{hook['id']}/test")):
        assert call.status_code == 409
    assert _state(bank, hook["id"])[0] is True


def test_a_test_says_what_came_back_and_is_logged_every_time(bank: Any, api: Any, there: Receiver) -> None:
    hook = _add(api, "/in")
    first, second = (api("ann").post(f"/webhooks/{hook['id']}/test").json() for _ in range(2))
    assert first["delivered"] and first["status"] == 200 and first["event_id"] != second["event_id"]
    there.answers["/in"] = 401
    bad = api("ann").post(f"/webhooks/{hook['id']}/test").json()
    assert not bad["delivered"] and bad["status"] == 401 and bad["answer"] == "received"
    log = api("ann").get(f"/webhooks/deliveries?webhook_id={hook['id']}").json()
    assert [d["status"] for d in log["deliveries"]] == ["failed", "delivered", "delivered"]
    assert _state(bank, hook["id"])[1] == 0 and _send_due() == 0      # no mark against it, no retry
    waiting = api("ann").post("/webhooks", json={"label": "n", "endpoint_url": URL + "/n", "event_types": ["bid.accepted"]}).json()
    assert api("ann").post(f"/webhooks/{waiting['id']}/test").status_code == 409     # not approved: nothing leaves


def test_pause_and_delete_take_one_person_and_are_on_the_record(bank: Any, api: Any, there: Receiver) -> None:
    hook = _add(api, "/in")
    assert api("bob").post(f"/webhooks/{hook['id']}/pause").json()["paused_reason"] == "admin"
    _event(bank.a)
    assert _send_due() == 0
    r = api("ann").put(f"/webhooks/{hook['id']}", json={"label": "renamed"}).json()
    assert api("ann").delete(f"/webhooks/{hook['id']}").status_code == 204
    assert api("ann").get("/webhooks").json() == []
    assert bank.q("SELECT status FROM governance.action WHERE id = %s", r["action_id"]) == "cancelled"
    gone = bank.q("SELECT metadata FROM audit.event WHERE action = 'webhook.deleted' ORDER BY occurred_at DESC LIMIT 1")
    assert gone["endpoint_url"] == URL + "/in" and bank.audit("webhook.paused") == 1


def test_what_waits_too_long_for_a_paused_endpoint_is_given_up_openly(bank: Any, api: Any, there: Receiver) -> None:
    hook = _add(api, "/in")
    api("ann").post(f"/webhooks/{hook['id']}/pause")
    _event(bank.a)
    _event(bank.a)
    bank.q("UPDATE institution.webhook_delivery SET created_at = now() - interval '8 days' WHERE id = (SELECT id FROM institution.webhook_delivery LIMIT 1)")
    assert webhooks.tidy() == {"given_up": 1, "removed": 0}
    [note] = [r[0] for r in bank.rows("SELECT response_body FROM institution.webhook_delivery WHERE status = 'abandoned'")]
    assert note == "Not sent: the endpoint was paused for 7 days."


def test_nothing_goes_to_a_suspended_bank_and_nothing_is_lost(bank: Any, api: Any, there: Receiver) -> None:
    _add(api, "/in")
    bank.q("UPDATE institution.institution SET suspended_at = now() WHERE id = %s", bank.a)
    _event(bank.a)
    assert _send_due() == 0
    bank.q("UPDATE institution.institution SET suspended_at = NULL WHERE id = %s", bank.a)
    assert _send_due() == 1


def test_a_lost_bid_is_announced(bank: Any, api: Any, there: Receiver) -> None:
    # bid.rejected was in the catalogue and never sent.
    _add(api, "/in", ["bid.rejected"])
    bank.q("SET session_replication_role = replica")                  # only this trigger is under test
    request = bank.q("INSERT INTO marketplace.request (consumer_id, product_id, amount, term_months, status, idempotency_key) VALUES (gen_random_uuid(), %s, 250000, 60, 'bidding', gen_random_uuid()::text) RETURNING id::text", bank.product)
    bid = bank.q("INSERT INTO marketplace.bid (request_id, institution_id, rate, amount_offered, term_months) VALUES (%s,%s,0.09,250000,60) RETURNING id::text", request, bank.a)
    bank.q("SET session_replication_role = origin")
    bank.q("ALTER TABLE marketplace.bid DISABLE TRIGGER USER")
    bank.q("ALTER TABLE marketplace.bid ENABLE TRIGGER bid_closed_event")
    bank.q("UPDATE marketplace.bid SET status = 'expired', closed_reason = 'lapsed' WHERE id = %s", bid)
    bank.q("ALTER TABLE marketplace.bid ENABLE TRIGGER USER")
    assert _send_due() == 1
    sent = json.loads(there.got[0][2])
    assert (sent["event_type"], sent["bid_id"], sent["request_id"], sent["reason"]) == ("bid.rejected", bid, request, "lapsed")


def test_a_new_request_reaches_the_banks_that_can_bid_on_it(bank: Any, api: Any, there: Receiver) -> None:
    from app.api.integration import _queue_new_request

    _add(api, "/a", ["request.new"])
    _add_for_b(bank, "/b")
    bank.q("UPDATE institution.webhook SET event_types = '[\"request.new\"]'")

    def published(country: str) -> list[str]:
        bank.q("SET session_replication_role = replica")
        request = bank.q("INSERT INTO marketplace.request (consumer_id, product_id, country, currency, amount, term_months, status, idempotency_key) VALUES (gen_random_uuid(), %s, %s, 'MUR', 250000, 60, 'bidding', gen_random_uuid()::text) RETURNING id::text", bank.product, country)
        bank.q("SET session_replication_role = origin")
        there.got.clear()
        with service_session() as s:
            _queue_new_request(s, request)
        _send_due()
        assert all(json.loads(b)["request_id"] == request for _, _, b in there.got)
        return sorted(there.paths())

    assert published("MU") == ["/a", "/b"]
    assert published("IN") == [], "another market's request"
    bank.q("UPDATE institution.product_config SET enabled = false WHERE institution_id = %s", bank.b)
    assert published("MU") == ["/a"], "not licensed for the product"
    bank.q("UPDATE institution.product_config SET enabled = true WHERE institution_id = %s", bank.b)
    bank.q("UPDATE institution.institution SET suspended_at = now() WHERE id = %s", bank.b)
    assert published("MU") == ["/a"], "suspended"
    bank.q("UPDATE institution.institution SET suspended_at = NULL WHERE id = %s", bank.b)


# ── db/121: secrets, and sending again ───────────────────────────────────────

def test_a_secret_is_replaced_without_a_lost_message(bank: Any, api: Any, there: Receiver) -> None:
    hook = _add(api, "/in")
    old = hook["signing_secret"]
    r = api("ann").post(f"/webhooks/{hook['id']}/secret", json={"keep_old_days": 7})
    assert r.status_code == 200, r.text
    new = r.json()["signing_secret"]
    assert new != old and r.json()["old_secret_until"]
    _event(bank.a)
    _send_due()
    _, head, body = there.got[-1]
    assert _genuine(old, head, body) and _genuine(new, head, body)      # the bank switches when it likes

    bank.q("UPDATE institution.webhook SET previous_secret_until = now() - interval '1 second' WHERE id = %s", hook["id"])
    _event(bank.a)
    _send_due()
    _, head, body = there.got[-1]
    assert _genuine(new, head, body) and not _genuine(old, head, body)
    webhooks.tidy()
    assert bank.q("SELECT previous_secret IS NULL FROM institution.webhook WHERE id = %s", hook["id"])
    assert bank.audit("webhook.secret_replaced") == 1


def test_a_leaked_secret_stops_at_once(bank: Any, api: Any, there: Receiver) -> None:
    hook = _add(api, "/in")
    new = api("bob").post(f"/webhooks/{hook['id']}/secret", json={"keep_old_days": 0}).json()
    assert new["old_secret_until"] is None
    newer = api("ann").post(f"/webhooks/{hook['id']}/secret", json={}).json()
    assert api("ann").post(f"/webhooks/{hook['id']}/secret/end-old").json()["old_secret_until"] is None
    assert api("ann").post(f"/webhooks/{hook['id']}/secret/end-old").status_code == 409
    _event(bank.a)
    _send_due()
    _, head, body = there.got[-1]
    assert _genuine(newer["signing_secret"], head, body)
    assert not _genuine(hook["signing_secret"], head, body) and not _genuine(new["signing_secret"], head, body)


def test_no_secret_is_readable_in_the_database(bank: Any, api: Any, there: Receiver) -> None:
    hook = _add(api, "/in")
    stored = bank.q("SELECT signing_secret FROM institution.webhook WHERE id = %s", hook["id"])
    assert stored.startswith("enc:v1:") and hook["signing_secret"].removeprefix("whsec_")[:12] not in stored
    with pytest.raises(sealed.SealError):                                # another bank's row does not open it
        sealed.unseal(stored, sealed.webhook_owner(bank.b))
    with pytest.raises(Exception, match="webhook_signing_secret_sealed"):
        bank.q("UPDATE institution.webhook SET signing_secret = %s WHERE id = %s", hook["signing_secret"], hook["id"])


def test_changing_the_encryption_key_loses_nothing(bank: Any, api: Any, there: Receiver, monkeypatch: pytest.MonkeyPatch) -> None:
    hook = _add(api, "/in")
    old, new = sealed.settings.secrets_key, base64.b64encode(b"n" * 32).decode()
    monkeypatch.setattr(sealed.settings, "secrets_key", f"{new},{old}")
    assert sealed.reseal() == 1 and sealed.reseal() == 0
    monkeypatch.setattr(sealed.settings, "secrets_key", new)
    _event(bank.a)
    _send_due()
    assert _genuine(hook["signing_secret"], *there.got[-1][1:])


def test_without_an_encryption_key_nothing_is_stored_in_the_clear(api: Any, there: Receiver, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sealed.settings, "secrets_key", "")
    r = api("ann").post("/webhooks", json={"label": "x", "endpoint_url": URL + "/x", "event_types": ["bid.accepted"]})
    assert r.status_code == 503 and r.json()["error"] == "unavailable" and "signing_secret" not in r.text


def test_what_was_not_delivered_can_be_sent_again(bank: Any, api: Any, there: Receiver) -> None:
    hook = _add(api, "/in")
    for n in ("1", "2", "3"):
        _event(bank.a, bid_id=n)
    bank.q("UPDATE institution.webhook_delivery SET status = 'failed', attempts = 10, response_status = 500, next_retry_at = NULL WHERE payload ->> 'bid_id' <> '3'")
    assert _send_due() == 1
    assert api("ann").get("/webhooks").json()[0]["not_delivered"] == 2
    log = api("ann").get(f"/webhooks/deliveries?webhook_id={hook['id']}").json()["deliveries"]
    done = next(d for d in log if d["status"] == "delivered")

    assert api("ann").post(f"/webhooks/{hook['id']}/resend", json={}).json() == {"events": 2}
    assert _send_due() == 2
    assert api("ann").post(f"/webhooks/{hook['id']}/resend", json={}).status_code == 409      # nothing left
    # One that did arrive, on request: the same event id, so the bank can tell.
    assert api("bob").post(f"/webhooks/{hook['id']}/resend", json={"delivery_id": done["id"]}).status_code == 202
    assert _send_due() == 1
    ids = [h["webhook-id"] for _, h, _ in there.got]
    assert len(ids) == 4 and ids.count(done["event_id"]) == 2
    assert bank.audit("webhook.events_resent") == 2
    api("ann").post(f"/webhooks/{hook['id']}/pause")
    assert "Resume" in api("ann").post(f"/webhooks/{hook['id']}/resend", json={}).json()["detail"]


def test_only_the_banks_administrators_touch_secrets_and_events(bank: Any, api: Any, there: Receiver) -> None:
    hook = _add(api, "/in")
    for path in ("secret", "secret/end-old", "resend"):
        assert api("sam").post(f"/webhooks/{hook['id']}/{path}", json={}).status_code == 403
        assert api("zoe").post(f"/webhooks/{hook['id']}/{path}", json={}).status_code == 409
