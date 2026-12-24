# ruff: noqa: E501  (SQL)
"""The sealed messages between Ficium and the banks' connectors (integration.connector_message, db/130).

The connector always calls here, never the other way: it waits on POST /connector/v1/poll and gets what is
due for it. Two kinds of message:

  something to keep   post() stores it in the transaction that makes the change, so neither happens without the
                      other. It stays, sealed, until the connector says it is in the bank's database: a bank
                      that is offline for a night gets everything in the morning.
  a question          ask() waits a few seconds for the answer, which is sealed for a key that lives only in
                      this call. Nothing of it remains.

The database is the only thing the replicas of this service share, and all it ever holds is sealed. A replica
wakes its own waiting calls at once; a call waiting on another replica looks again after LOOK_S.
"""
from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from threading import Lock
from typing import Any

import structlog
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..config import settings
from ..db import connector_session
from . import wire

log = structlog.get_logger()

ASK_S = 8.0                 # a person is waiting
ASK_FILE_S = 45.0
LOOK_S = 1.0
ONLINE_S = 75               # a poll lasts 25 s; three missed in a row is not a slow network
LEASE_S = 60                # how long a connector may work on a message before it is handed out again
PART = 512 * 1024
INLINE = 256 * 1024         # smaller ones travel in the answer to the poll
AGAIN_S = (5, 30, 120, 600, 1800)
AGAIN_SOON_S = (0.3, 1.0, 2.0)
KEEP_LOG = "30 days"


class BankStoreError(Exception):
    """The bank's own database could not be used. `code` is for logs, `said` for the bank's staff."""

    def __init__(self, code: str, said: str) -> None:
        super().__init__(code)
        self.code, self.said = code, said


def _not_connected() -> BankStoreError:
    return BankStoreError("not_connected", "Your bank's database is not connected to Ficium. An administrator does this under Setup, On-premise.")


def _not_reachable() -> BankStoreError:
    return BankStoreError("not_reachable", "Your bank's database cannot be reached right now. Client details are kept there, not at Ficium. Try again in a moment, or ask your IT team to check the Ficium connector.")


_SAID = {
    "hourly_limit": "Your bank's own limit on how many clients can be opened in an hour was reached. It is set on the Ficium connector.",
    "database": "Your bank's database refused the request. Your IT team can see why in the log of the Ficium connector.",
}


# ── Ficium's signing key ─────────────────────────────────────────────────────

@lru_cache(maxsize=2)
def _signing_keys(raw: str) -> tuple[Ed25519PrivateKey, ...]:
    return tuple(Ed25519PrivateKey.from_private_bytes(wire.unb64(k.strip())) for k in raw.split(",") if k.strip())


def signing_keys() -> tuple[Ed25519PrivateKey, ...]:
    """CONNECTOR_SIGNING_KEY: base64 of 32 random bytes, comma separated while changing it, the new one first.
    Every message is signed with each, and a connector that trusts one learns the others (trust)."""
    try:
        return _signing_keys(settings.connector_signing_key)
    except ValueError:
        log.error("connector_signing_key_invalid", reason="CONNECTOR_SIGNING_KEY must be base64 of 32 bytes: openssl rand -base64 32")
        return ()


def ficium_keys() -> list[str]:
    return [wire.b64(k.public_key().public_bytes_raw()) for k in signing_keys()]


def trust(connector_id: str) -> dict[str, list[str]]:
    keys = ficium_keys()
    return {"keys": keys, "signatures": [wire.sign(k, *wire.trust_parts(connector_id, keys)) for k in signing_keys()]}


def ready() -> bool:
    return bool(signing_keys())


# ── Waking up ────────────────────────────────────────────────────────────────

_waiting: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
_lock = Lock()


@contextmanager
def _woken_by(key: str) -> Iterator[asyncio.Event]:
    """An event that wake(key) sets, for as long as somebody waits."""
    me = (asyncio.get_running_loop(), asyncio.Event())
    with _lock:
        _waiting.setdefault(key, set()).add(me)
    try:
        yield me[1]
    finally:
        with _lock:
            _waiting[key].discard(me)
            if not _waiting[key]:
                del _waiting[key]


def wake(key: str) -> None:
    """From any thread."""
    with _lock:
        waiting = list(_waiting.get(key, ()))
    for loop, bell in waiting:
        try:
            loop.call_soon_threadsafe(bell.set)
        except RuntimeError:        # it stopped a moment ago
            pass


async def _pause(bell: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(bell.wait(), max(0.0, seconds))
    except TimeoutError:
        pass
    bell.clear()


# ── Sending ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Connector:
    id: str
    institution_id: str
    seal_key: bytes
    online: bool


def connector_of(conn: Session, institution_id: str) -> Connector:
    """The bank's connector in use, for a service session or the bank's own."""
    row = conn.execute(text("""
        SELECT id::text, seal_key, coalesce(last_seen_at > now() - make_interval(secs => :s), false) AS online
          FROM institution.connector WHERE institution_id = CAST(:i AS uuid) AND status = 'active'
    """), {"i": institution_id, "s": ONLINE_S}).first()
    if row is None or not ready():
        raise _not_connected()
    return Connector(row.id, institution_id, wire.unb64(row.seal_key), row.online)


def _pieces(box: bytes) -> list[bytes]:
    return [box[i:i + PART] for i in range(0, max(1, len(box)), PART)]


def _store_parts(conn: Session, message_id: str, pieces: list[bytes], *, answer: bool, start: int = 0) -> None:
    for seq, body in enumerate(pieces, start):
        conn.execute(text("INSERT INTO integration.connector_part (message_id, answer, seq, body) VALUES (CAST(:m AS uuid), :a, :s, :b)"),
                     {"m": message_id, "a": answer, "s": seq, "b": body})


def _parts(conn: Session, message_id: str, *, answer: bool) -> bytes:
    return b"".join(bytes(b) for b in conn.execute(text("""
        SELECT body FROM integration.connector_part WHERE message_id = CAST(:m AS uuid) AND answer = :a ORDER BY seq
    """), {"m": message_id, "a": answer}).scalars())


def post(conn: Session, to: Connector, about: str, head: dict[str, Any], blob: bytes = b"", *,
         reply: X25519PrivateKey | None = None, message_id: str | None = None, seconds: float | None = None) -> str:
    """Seal it, sign it, queue it in the caller's transaction. Returns its id. Works in a bank's own session
    too, except for files: only a service session may store more than one piece."""
    message_id = message_id or str(uuid.uuid4())
    box = wire.seal("ask", to.id, message_id, to.seal_key, head, blob)
    if len(box) > wire.MAX_MESSAGE:
        raise ValueError("too large for a connector message")
    reply_key = wire.b64(reply.public_key().public_bytes_raw()) if reply else None
    signed, pieces = wire.message_parts(to.id, message_id, reply_key, box), _pieces(box)
    try:
        conn.execute(text("""
            SELECT institution.queue_for_connector(CAST(:id AS uuid), CAST(:c AS uuid), :about, :reply, CAST(:sig AS text[]),
                                                   CAST(:secs AS double precision), :size, :first)
        """), {"id": message_id, "c": to.id, "about": about, "reply": reply_key, "secs": seconds, "size": len(box),
               "sig": [wire.sign(k, *signed) for k in signing_keys()], "first": pieces[0]})
    except DBAPIError as e:
        if "ONPREM_NOT_CONNECTED" in str(e):        # stopped or replaced a moment ago
            raise _not_connected() from e
        raise
    _store_parts(conn, message_id, pieces[1:], answer=False, start=1)
    event.listen(conn, "after_commit", lambda _s: wake(f"to:{to.id}"), once=True)
    return message_id


# ── Asking ───────────────────────────────────────────────────────────────────

def _post_question(institution_id: str, head: dict[str, Any], key: X25519PrivateKey, message_id: str, seconds: float) -> Connector:
    with connector_session() as conn:
        to = connector_of(conn, institution_id)
        if not to.online:
            raise _not_reachable()
        post(conn, to, "question", head, reply=key, message_id=message_id, seconds=seconds)
        return to


def _forget(conn: Session, message_id: str) -> None:
    conn.execute(text("DELETE FROM integration.connector_message WHERE id = CAST(:m AS uuid)"), {"m": message_id})


def _give_up(message_id: str) -> None:
    with connector_session() as conn:
        _forget(conn, message_id)


def _collect(message_id: str) -> bytes | str | None:
    """The sealed answer, or why there is none, or None: not yet. Reading it removes the message."""
    with connector_session() as conn:
        row = conn.execute(text("SELECT status, problem FROM integration.connector_message WHERE id = CAST(:m AS uuid)"),
                           {"m": message_id}).first()
        if row is None:
            return "gone"
        if row.status == "waiting":
            return None
        found: bytes | str = _parts(conn, message_id, answer=True) if row.status == "done" else str(row.problem)
        _forget(conn, message_id)
        return found


async def ask(institution_id: str, head: dict[str, Any], *, seconds: float = ASK_S) -> tuple[dict[str, Any], bytes]:
    """Ask the bank's connector and wait for the answer. BankStoreError when there is none."""
    key, message_id = X25519PrivateKey.generate(), str(uuid.uuid4())
    now = asyncio.get_running_loop().time
    until = now() + seconds
    with _woken_by(f"answer:{message_id}") as bell:
        to = await run_in_threadpool(_post_question, institution_id, head, key, message_id, seconds)
        while (found := await run_in_threadpool(_collect, message_id)) is None:
            if now() >= until:
                await run_in_threadpool(_give_up, message_id)
                log.warning("connector_did_not_answer", institution_id=institution_id, connector_id=to.id)
                raise _not_reachable()
            await _pause(bell, min(until - now(), LOOK_S / 2))
    if isinstance(found, str):
        log.warning("connector_refused", institution_id=institution_id, connector_id=to.id, code=found)
        raise BankStoreError(found, _SAID.get(found, _not_reachable().said))
    return wire.unseal("answer", to.id, message_id, key, found)


# ── The connector's side of the queue ────────────────────────────────────────

_TAKE = text("""
    WITH due AS (
      SELECT id FROM integration.connector_message
       WHERE connector_id = CAST(:c AS uuid) AND status = 'waiting' AND next_try_at <= now()
         AND (expires_at IS NULL OR expires_at > now())
       ORDER BY (reply_key IS NULL), next_try_at      -- questions first: somebody is waiting
       LIMIT :n FOR UPDATE SKIP LOCKED)
    UPDATE integration.connector_message m
       SET attempts = m.attempts + 1, next_try_at = now() + make_interval(secs => :lease)
      FROM due WHERE m.id = due.id
    RETURNING m.id::text, m.reply_key, m.signatures, m.size
""")
_MINE = "id = CAST(:m AS uuid) AND connector_id = CAST(:c AS uuid) AND status = 'waiting'"
# nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL, here and below)
_IS_MINE = text(f"SELECT 1 FROM integration.connector_message WHERE {_MINE}")
# nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
_KEPT = text(f"UPDATE integration.connector_message SET status = 'done', ended_at = now(), problem = NULL WHERE {_MINE} AND reply_key IS NULL RETURNING 1")
# nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
_ANSWERED = text(f"UPDATE integration.connector_message SET status = 'done', ended_at = now() WHERE {_MINE} AND reply_key IS NOT NULL RETURNING 1")
# nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
_REFUSED = text(f"""
    UPDATE integration.connector_message
       SET problem = :code, status = CASE WHEN :final OR reply_key IS NOT NULL THEN 'refused' ELSE status END,
           ended_at = CASE WHEN :final OR reply_key IS NOT NULL THEN now() END,
           next_try_at = now() + make_interval(secs => (CAST(:again AS int[]))[least(attempts, :most)])
     WHERE {_MINE} RETURNING reply_key IS NOT NULL AS question
""")


def take(connector_id: str, room: int) -> list[dict[str, Any]]:
    """Up to `room` messages that are due. Nobody else gets them for LEASE_S."""
    with connector_session() as conn:
        rows = conn.execute(_TAKE, {"c": connector_id, "n": room, "lease": LEASE_S}).mappings().all()
        return [{"id": r["id"], "reply_key": r["reply_key"], "signatures": list(r["signatures"]),
                 "box": wire.b64(_parts(conn, r["id"], answer=False)) if r["size"] <= INLINE else None} for r in rows]


async def wait_for_work(connector_id: str, room: int, seconds: float) -> list[dict[str, Any]]:
    now = asyncio.get_running_loop().time
    until = now() + seconds
    with _woken_by(f"to:{connector_id}") as bell:
        while not (found := await run_in_threadpool(take, connector_id, room)) and now() < until:
            await _pause(bell, min(until - now(), LOOK_S))
    return found


def content(connector_id: str, message_id: str) -> bytes | None:
    with connector_session() as conn:
        if conn.execute(_IS_MINE, {"m": message_id, "c": connector_id}).first() is None:
            return None
        return _parts(conn, message_id, answer=False)


def done(connector_id: str, message_id: str) -> bool:
    """It is in the bank's database: our sealed copy goes."""
    with connector_session() as conn:
        mine = conn.execute(_KEPT, {"m": message_id, "c": connector_id}).first() is not None
        if mine:
            conn.execute(text("DELETE FROM integration.connector_part WHERE message_id = CAST(:m AS uuid)"), {"m": message_id})
        return mine


def answered(connector_id: str, message_id: str, box: bytes) -> bool:
    with connector_session() as conn:
        mine = conn.execute(_ANSWERED, {"m": message_id, "c": connector_id}).first() is not None
        if mine:
            _store_parts(conn, message_id, _pieces(box), answer=True)
    if mine:
        wake(f"answer:{message_id}")
    return mine


def refused(connector_id: str, message_id: str, code: str, *, final: bool) -> bool:
    """A question ends here. Something to keep comes back later, unless trying again cannot help."""
    with connector_session() as conn:
        row = conn.execute(_REFUSED, {"m": message_id, "c": connector_id, "code": code, "final": final,
                                      "again": list(AGAIN_S), "most": len(AGAIN_S)}).first()
    if row is None:
        return False
    if row.question:
        wake(f"answer:{message_id}")
    else:
        log.warning("connector_could_not_keep", connector_id=connector_id, message_id=message_id, code=code, final=final)
    return True


# ── What is still on its way ─────────────────────────────────────────────────

def on_its_way(institution_id: str) -> bool:
    """Is anything for this bank not in its database yet?"""
    with connector_session() as conn:
        return bool(conn.execute(text("""
            SELECT EXISTS (SELECT 1 FROM integration.connector_message
                            WHERE institution_id = CAST(:i AS uuid) AND status = 'waiting' AND reply_key IS NULL)
        """), {"i": institution_id}).scalar())


async def look_up(institution_id: str, question: dict[str, Any], *, seconds: float = ASK_S) -> tuple[dict[str, Any], bytes]:
    """ask() for something that may have been sent to the bank a moment ago. "Missing" is believed only when
    nothing was on its way before the question was put; otherwise it is put again, a few times."""
    waits, settled = iter(AGAIN_SOON_S), False
    while True:
        head, blob = await ask(institution_id, question, seconds=seconds)
        if settled or not head.get("missing"):
            return head, blob
        settled = not await run_in_threadpool(on_its_way, institution_id)
        if not settled:
            wait = next(waits, None)
            if wait is None:
                return head, blob
            await asyncio.sleep(wait)


def tidy() -> int:
    """Questions nobody waits for any more, and the record of what was delivered long ago."""
    with connector_session() as conn:
        return len(conn.execute(text("""
            DELETE FROM integration.connector_message
             WHERE expires_at < now() - interval '1 minute' OR (status = 'done' AND ended_at < now() - CAST(:keep AS interval))
            RETURNING 1
        """), {"keep": KEEP_LOG}).all())
