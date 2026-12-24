# ruff: noqa: E501  (SQL and message text)
"""Webhooks: Ficium tells a bank's system what happened.

An event is first a row in institution.webhook_delivery, written by queue_event() in the same
transaction as the change it reports. So it cannot be lost by a crash or a deploy, and nothing is
sent for a change that was rolled back. run_forever() then sends it, on every replica.

What a bank receives (the Standard Webhooks format, standardwebhooks.com, so there is a ready
library in most languages; docs/API-INTEGRATION-GUIDE.md has the text for banks):

    POST <endpoint>
    webhook-id:         the event's id, the same on every retry. Ignore one you already have.
    webhook-timestamp:  unix seconds of this attempt
    webhook-signature:  v1,<base64 HMAC-SHA256(secret, "<id>.<timestamp>.<body>")>
                        two of them, a space between, while a replaced secret is still in use
    {"event_id", "event_type", "occurred_at", ...}

The time is part of what is signed, so an old message cannot be passed off as new.

Any 2xx within TIMEOUT_S is delivered. Otherwise it is tried again, ATTEMPTS times over about
three days. An endpoint that has failed for WARN_AFTER gets its bank told; after SWITCH_OFF_AFTER
without one success it is paused, and the bank is told again. While an endpoint is paused its
events wait, up to KEEP_WAITING, and go out when it is switched on. As soon as an endpoint that
was down answers, everything waiting for it is sent: nobody waits out the last long interval.

One bank's dead endpoint cannot hold up another's: sends run side by side, a few at a time per
endpoint, and one at a time while it is failing.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import random
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog
from sqlalchemy import text
from sqlalchemy.orm import Session

from . import api_traffic, bank_alerts, sealed
from .bank_alerts import Alert
from .db import service_session
from .onprem import keep
from .onprem.filling import fill
from .onprem.queue import BankStoreError
from .ssrf import WebhookUrlError, public_target

log = structlog.get_logger()

CHANNEL = "webhooks.out"
_MIN, _HOUR = 60, 3600
RETRY_AFTER_S = (5, 5 * _MIN, 30 * _MIN, 2 * _HOUR, 5 * _HOUR, 10 * _HOUR, 14 * _HOUR, 20 * _HOUR, 24 * _HOUR)
ATTEMPTS = len(RETRY_AFTER_S) + 1
TIMEOUT_S = 15.0
WARN_AFTER, SWITCH_OFF_AFTER = "30 minutes", "3 days"
OUTAGE = "5 minutes"    # failing this long is an outage, not one event the bank cannot read
KEEP_WAITING, KEEP_LOG = "7 days", "90 days"
AT_ONCE, AT_ONCE_PER_ENDPOINT = 40, 5
LEASE_S = 60          # longer than one attempt: after it, a sender that died is replaced
POLL_S = 2.0
_ANSWER_BYTES = 1000  # how much of the bank's answer the log keeps
_SETUP_LINK = "/setup?section=institution&tab=webhooks"
# Name lookups can hang for half a minute. Their own threads, so they only ever delay webhooks.
_dns = ThreadPoolExecutor(8, thread_name_prefix="webhook-dns")


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------

def queue_event(conn: Session, institution_id: str, event_type: str, data: dict[str, Any]) -> int:
    """Store one event for the bank, in the caller's transaction (a service session). Returns how
    many endpoints will get it. Event types: core/webhook_events.py. An on-premise bank's own copy of
    the deal is brought up to date with it."""
    keep.deal(conn, institution_id, data.get("loan_id"))
    return int(conn.execute(
        text("SELECT institution.queue_webhook_event(CAST(:i AS uuid), :t, CAST(:d AS jsonb))"),
        {"i": str(institution_id), "t": event_type, "d": json.dumps(data, default=str)}).scalar_one())


@dataclass(frozen=True)
class Delivery:
    id: str
    webhook_id: str
    institution_id: str
    event_id: str
    event_type: str
    occurred_at: datetime
    payload: dict[str, Any]
    attempts: int
    endpoint_url: str
    signing_secret: str                 # encrypted, as stored (core/sealed.py)
    previous_secret: str | None

    def secrets(self) -> list[str]:
        """What to sign with: the secret, and the one it replaced while that is still in use."""
        owner = sealed.webhook_owner(self.institution_id)
        return [sealed.unseal(s, owner) for s in (self.signing_secret, self.previous_secret) if s]


# The secret that was replaced, until its time is up.
_PREVIOUS = "CASE WHEN w.previous_secret_until > now() THEN w.previous_secret END AS previous_secret"

# nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL)
_CLAIM = text(f"""
    WITH due AS (
      SELECT q.id
        FROM institution.webhook w
        JOIN institution.institution i ON i.id = w.institution_id AND i.suspended_at IS NULL
       CROSS JOIN LATERAL (
          SELECT d.id, d.next_retry_at
            FROM institution.webhook_delivery d
           WHERE d.webhook_id = w.id AND d.status IN ('pending', 'retrying') AND d.next_retry_at <= now()
             AND (d.claimed_until IS NULL OR d.claimed_until < now())
           ORDER BY d.next_retry_at
           LIMIT greatest(0, CASE WHEN w.failing_since IS NULL THEN :each ELSE 1 END
                 - (SELECT count(*) FROM institution.webhook_delivery b
                     WHERE b.webhook_id = w.id AND b.status IN ('pending', 'retrying') AND b.claimed_until >= now()))
             FOR UPDATE SKIP LOCKED) q
       WHERE w.active
       ORDER BY w.failing_since IS NOT NULL, q.next_retry_at
       LIMIT :n)
    UPDATE institution.webhook_delivery d
       SET claimed_until = now() + make_interval(secs => :lease), attempts = d.attempts + 1, last_attempt_at = now()
      FROM due, institution.webhook w
     WHERE d.id = due.id AND w.id = d.webhook_id
    RETURNING d.id::text, d.webhook_id::text, d.institution_id::text, d.event_id::text, d.event_type,
              d.created_at AS occurred_at, d.payload, d.attempts, w.endpoint_url, w.signing_secret, {_PREVIOUS}
""")


def claim(limit: int = AT_ONCE) -> list[Delivery]:
    """Take up to `limit` due events. Healthy endpoints first; nobody else gets the same ones."""
    with service_session() as conn:
        rows = conn.execute(_CLAIM, {"n": limit, "each": AT_ONCE_PER_ENDPOINT, "lease": LEASE_S}).mappings().all()
    return [Delivery(**r) for r in rows]


# ---------------------------------------------------------------------------
# One send
# ---------------------------------------------------------------------------

def new_secret() -> str:
    return "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()


def sign(secret: str, message_id: str, timestamp: int, body: bytes) -> str:
    key = base64.b64decode(secret.removeprefix("whsec_"))
    mac = hmac.new(key, f"{message_id}.{timestamp}.".encode() + body, hashlib.sha256)
    return "v1," + base64.b64encode(mac.digest()).decode()


def encode(event_id: str, event_type: str, occurred_at: datetime, payload: dict[str, Any]) -> bytes:
    return json.dumps({"event_id": event_id, "event_type": event_type, "occurred_at": occurred_at.astimezone(UTC).isoformat(),
                       **payload}, separators=(",", ":"), ensure_ascii=False).encode()


@dataclass(frozen=True)
class Answer:
    ok: bool
    status: int | None      # None: no HTTP answer
    text: str
    ms: int


def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=TIMEOUT_S)


def _unreachable(e: Exception) -> str:
    """A failed connection, in words the bank's engineer can act on."""
    why = str(e) or type(e).__name__
    if "CERTIFICATE_VERIFY_FAILED" in why:
        return f"Your certificate is not valid: {why.split('verify failed: ')[-1].split(' (_ssl')[0]}."
    return f"Could not connect: {why}"[:300]


async def post_event(client: httpx.AsyncClient, url: str, keys: list[str], event_id: str, body: bytes) -> Answer:
    """One attempt. Never raises: a failure is an Answer that says what went wrong."""
    timestamp = int(time.time())
    headers = {
        "Content-Type": "application/json", "User-Agent": "Ficium-Webhooks/1", "Accept-Encoding": "identity",
        "webhook-id": event_id, "webhook-timestamp": str(timestamp),
        "webhook-signature": " ".join(sign(k, event_id, timestamp, body) for k in keys),
    }
    started = time.perf_counter()
    status, answer = None, b""
    try:
        async with asyncio.timeout(TIMEOUT_S):
            target = await asyncio.get_running_loop().run_in_executor(_dns, public_target, url)
            async with client.stream("POST", target.url, content=body, headers={**headers, "Host": target.host},
                                     extensions={"sni_hostname": target.hostname}) as resp:
                status = resp.status_code
                async for chunk in resp.aiter_raw():
                    answer += chunk
                    if len(answer) >= _ANSWER_BYTES:
                        break
        said = answer[:_ANSWER_BYTES].decode("utf-8", "replace").replace("\x00", "")
        api_traffic.record(CHANNEL, api_traffic.outcome_for_status(status), started,
                           f"HTTP {status}" if status >= 500 else None)
    except WebhookUrlError as e:
        said = f"Not sent: {e}"
        api_traffic.record(CHANNEL, api_traffic.CLIENT, started)
    except (TimeoutError, httpx.TimeoutException):
        said = f"No answer within {TIMEOUT_S:.0f} seconds."
        api_traffic.record(CHANNEL, api_traffic.NETWORK, started, "timeout")
    except (httpx.HTTPError, OSError) as e:
        said = _unreachable(e)
        api_traffic.record(CHANNEL, api_traffic.NETWORK, started, type(e).__name__)
    ok = status is not None and 200 <= status < 300
    return Answer(ok, status, said, int((time.perf_counter() - started) * 1000))


# ---------------------------------------------------------------------------
# What came of it
# ---------------------------------------------------------------------------

_WEBHOOK_WORKED = text("""
    UPDATE institution.webhook w
       SET last_fired_at = now(), last_status = 'success', failure_count = 0, failing_since = NULL, warned_at = NULL
      FROM (SELECT x.id, coalesce(x.failing_since <= now() - CAST(:outage AS interval), false) AS back
              FROM institution.webhook x WHERE x.id = CAST(:w AS uuid) FOR UPDATE) old
     WHERE w.id = old.id
    RETURNING old.back
""")
_WEBHOOK_FAILED = text("""
    UPDATE institution.webhook w
       SET last_fired_at = now(), last_status = 'failed', failure_count = w.failure_count + 1,
           failing_since = coalesce(w.failing_since, now()),
           warned_at     = CASE WHEN w.warned_at IS NULL AND w.failing_since <= now() - CAST(:warn AS interval)
                                THEN now() ELSE w.warned_at END,
           active        = w.active AND NOT off.due,
           paused_at     = CASE WHEN w.active AND off.due THEN now() ELSE w.paused_at END,
           paused_reason = CASE WHEN w.active AND off.due THEN 'failing' ELSE w.paused_reason END
      FROM (SELECT x.id, coalesce(x.failing_since <= now() - CAST(:off AS interval), false) AS due
              FROM institution.webhook x WHERE x.id = CAST(:w AS uuid) FOR UPDATE) off
     WHERE w.id = off.id
    RETURNING w.institution_id::text, w.label, coalesce(w.warned_at = now(), false) AS warn,
              coalesce(w.paused_at = now(), false) AS switched_off
""")


def finish(d: Delivery, answer: Answer) -> Alert | None:
    """Record the attempt and, when it failed, what that means for the endpoint."""
    last = d.attempts >= ATTEMPTS
    status = "delivered" if answer.ok else "failed" if last else "retrying"
    wait = 0.0 if answer.ok or last else RETRY_AFTER_S[d.attempts - 1] * random.uniform(0.9, 1.1)
    with service_session() as conn:
        ours = conn.execute(text("""
            UPDATE institution.webhook_delivery
               SET status = :s, claimed_until = NULL, response_status = :code, response_body = :said,
                   delivered_at  = CASE WHEN :s = 'delivered' THEN now() END,
                   next_retry_at = CASE WHEN :s = 'retrying' THEN now() + make_interval(secs => :wait) END
             WHERE id = CAST(:id AS uuid) AND attempts = :n AND status IN ('pending', 'retrying')
            RETURNING 1
        """), {"s": status, "code": answer.status, "said": answer.text, "wait": wait, "id": d.id,
               "n": d.attempts}).first()
        if ours is None:
            return None     # this attempt outlived its lease and somebody else has the event now
        if answer.ok:
            if conn.execute(_WEBHOOK_WORKED, {"w": d.webhook_id, "outage": OUTAGE}).scalar():
                conn.execute(text("""
                    UPDATE institution.webhook_delivery SET next_retry_at = now()
                     WHERE webhook_id = CAST(:w AS uuid) AND status IN ('pending', 'retrying') AND next_retry_at > now()
                """), {"w": d.webhook_id})
            return None
        hook = conn.execute(_WEBHOOK_FAILED, {"w": d.webhook_id, "warn": WARN_AFTER, "off": SWITCH_OFF_AFTER}
                            ).mappings().first()
        if hook is None or not (hook["warn"] or hook["switched_off"]):
            return None
        return _alert(conn, d, dict(hook), answer)


def _alert(conn: Session, d: Delivery, hook: dict[str, Any], answer: Answer) -> Alert:
    said = f"HTTP {answer.status}" if answer.status else answer.text
    if hook["switched_off"]:
        title = f"Webhook switched off: {hook['label']}"
        body = (f"It has not worked for {SWITCH_OFF_AFTER}. Last answer: {said}. New events are kept for "
                f"{KEEP_WAITING}. Fix the endpoint, then switch it on again under Developers > Webhooks.")
        conn.execute(text("""
            INSERT INTO audit.event (actor_type, institution_id, action, resource_type, resource_id, resource_label,
                                     outcome, metadata)
            VALUES ('system', CAST(:i AS uuid), 'webhook.switched_off', 'webhook', CAST(:w AS uuid), :l, 'success',
                    CAST(:m AS jsonb))
        """), {"i": hook["institution_id"], "w": d.webhook_id, "l": hook["label"], "m": json.dumps({"last_answer": said})})
    else:
        title = f"Webhook not working: {hook['label']}"
        body = (f"Your endpoint has not accepted an event for {WARN_AFTER}. Last answer: {said}. "
                f"Ficium keeps trying and switches it off after {SWITCH_OFF_AFTER}.")
    log.warning("webhook_switched_off" if hook["switched_off"] else "webhook_not_working",
                institution_id=hook["institution_id"], webhook_id=d.webhook_id, reason=said[:200])
    return bank_alerts.raise_alert(conn, hook["institution_id"], title, body, _SETUP_LINK,
                                   {"webhook_id": d.webhook_id})


def _postpone(d: Delivery) -> None:
    """Not the endpoint's fault, so it counts neither as an attempt nor against the endpoint."""
    with service_session() as conn:
        conn.execute(text("""
            UPDATE institution.webhook_delivery
               SET claimed_until = NULL, attempts = attempts - 1, next_retry_at = now() + interval '1 minute'
             WHERE id = CAST(:id AS uuid) AND attempts = :n AND status IN ('pending', 'retrying')
        """), {"id": d.id, "n": d.attempts})


async def deliver(client: httpx.AsyncClient, d: Delivery) -> Answer:
    try:
        # What an on-premise bank keeps itself is put in here, on the way to its own endpoint.
        payload = await fill(d.payload, d.institution_id, "webhook")
    except BankStoreError as e:
        await asyncio.to_thread(_postpone, d)
        log.warning("webhook_postponed", webhook_id=d.webhook_id, event_id=d.event_id, reason=e.code)
        return Answer(False, None, e.said, 0)
    answer = await post_event(client, d.endpoint_url, d.secrets(), d.event_id,
                              encode(d.event_id, d.event_type, d.occurred_at, payload))
    alert = await asyncio.to_thread(finish, d, answer)
    log.info("webhook_sent", webhook_id=d.webhook_id, event_id=d.event_id, event_type=d.event_type,
             ok=answer.ok, http_status=answer.status, attempt=d.attempts, ms=answer.ms)
    if alert is not None:
        await bank_alerts.tell(alert)
    return answer


# ---------------------------------------------------------------------------
# Test ping
# ---------------------------------------------------------------------------

def start_test(institution_id: str, webhook_id: str) -> Delivery | None:
    """One 'ping' event, held by the caller from the start so the worker leaves it alone."""
    with service_session() as conn:
        # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL)
        row = conn.execute(text(f"""
            WITH hook AS (
              SELECT w.id, w.institution_id, w.endpoint_url, w.signing_secret, {_PREVIOUS} FROM institution.webhook w
               WHERE w.id = CAST(:w AS uuid) AND w.institution_id = CAST(:i AS uuid) AND w.mc_status = 'approved'),
            made AS (
              INSERT INTO institution.webhook_delivery (webhook_id, institution_id, event_type, event_id, payload,
                                                        attempts, last_attempt_at, claimed_until)
              SELECT id, institution_id, 'ping', CAST(:e AS uuid), CAST(:p AS jsonb), 1, now(),
                     now() + make_interval(secs => :lease) FROM hook
              RETURNING *)
            SELECT made.id::text, made.webhook_id::text, made.institution_id::text, made.event_id::text, made.event_type,
                   made.created_at AS occurred_at, made.payload, made.attempts, hook.endpoint_url, hook.signing_secret,
                   hook.previous_secret
              FROM made, hook
        """), {"w": webhook_id, "i": institution_id, "e": str(uuid.uuid4()), "lease": LEASE_S,
               "p": json.dumps({"message": "Test from Ficium. Nothing happened in your bank's data."})}).mappings().first()
    return Delivery(**row) if row else None


def finish_test(d: Delivery, answer: Answer) -> None:
    """In the log like any other, but never retried and no mark against the endpoint."""
    with service_session() as conn:
        conn.execute(text("""
            UPDATE institution.webhook_delivery
               SET status = :s, claimed_until = NULL, response_status = :code, response_body = :said,
                   delivered_at = CASE WHEN :s = 'delivered' THEN now() END
             WHERE id = CAST(:id AS uuid)
        """), {"s": "delivered" if answer.ok else "failed", "code": answer.status, "said": answer.text, "id": d.id})


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

def tidy() -> dict[str, int]:
    with service_session() as conn:
        conn.execute(text("""
            UPDATE institution.webhook SET previous_secret = NULL, previous_secret_until = NULL
             WHERE previous_secret_until < now()
        """))
        given_up = conn.execute(text("""
            UPDATE institution.webhook_delivery d
               SET status = 'abandoned', claimed_until = NULL, next_retry_at = NULL,
                   response_body = 'Not sent: the endpoint was paused for ' || :keep || '.'
              FROM institution.webhook w
             WHERE w.id = d.webhook_id AND NOT w.active AND d.status IN ('pending', 'retrying')
               AND d.created_at < now() - CAST(:keep AS interval) RETURNING 1
        """), {"keep": KEEP_WAITING}).all()
        removed = conn.execute(text("""
            DELETE FROM institution.webhook_delivery
             WHERE (status IN ('delivered', 'failed', 'abandoned') AND created_at < now() - CAST(:keep AS interval))
                OR (event_type = 'ping' AND status = 'pending' AND created_at < now() - interval '1 hour')
            RETURNING 1
        """), {"keep": KEEP_LOG}).all()
    return {"given_up": len(given_up), "removed": len(removed)}


async def run_forever(stop: asyncio.Event) -> None:
    log.info("webhook_queue_started")
    stopping = asyncio.create_task(stop.wait())
    sending: set[asyncio.Task[Any]] = set()
    next_tidy = 0.0
    async with new_client() as client:
        while not stop.is_set():
            try:
                free = AT_ONCE - len(sending)
                # Paused by Ficium, or no key to sign with: take nothing. Events wait and no attempt
                # is used up.
                if free > 0 and not api_traffic.paused(CHANNEL) and sealed.ready():
                    for d in await asyncio.to_thread(claim, free):
                        sending.add(asyncio.create_task(deliver(client, d)))
                if time.monotonic() >= next_tidy:
                    next_tidy = time.monotonic() + _HOUR
                    counts = await asyncio.to_thread(tidy)
                    if any(counts.values()):
                        log.info("webhook_queue_tidied", **counts)
            except Exception:  # noqa: BLE001 - a database blip must not stop the queue
                log.exception("webhook_queue_error")
            # Look again when a send ends (its endpoint may have more waiting), or after POLL_S.
            done, _ = await asyncio.wait({stopping, *sending}, timeout=POLL_S, return_when=asyncio.FIRST_COMPLETED)
            for task in done - {stopping}:
                sending.discard(task)
                if task.exception() is not None:   # not recorded: the lease ends and it is sent again
                    log.error("webhook_send_error", error=f"{type(task.exception()).__name__}: {task.exception()}")
        if sending:
            await asyncio.wait(sending, timeout=TIMEOUT_S)
    log.info("webhook_queue_stopped")
