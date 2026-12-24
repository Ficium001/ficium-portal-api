# ruff: noqa: E501  (SQL and message text)
"""The bank's own log of its API calls (institution.api_call, db/121). What it says and adds up to:
core/call_report.py.

Every /v1 call whose key we know becomes one row, a refused key included: "our integration stopped"
is then a question the bank can answer itself. No body and no query string are kept.

Rows wait in memory and are written together every few seconds, so a call never waits for its log
line and a thousand calls cost one insert. What a crash can lose is those few seconds; the service
log (stdout) has them too. If the database is away, up to _MAX_WAITING rows are held.
"""
from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from datetime import UTC, datetime
from threading import Lock
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from starlette.requests import Request

from . import api_keys, bank_alerts, failure_alert, sealed
from .client_ip import client_ip
from .db import service_session
from .problems import code_for

log = structlog.get_logger()

KEEP_DAYS, KEEP_TOTALS_DAYS = 90, 400
FLUSH_EVERY_S, UPKEEP_EVERY_S = 2.0, 3600.0
_MAX_WAITING, _BATCH, _PRUNE_BATCH = 50_000, 1000, 10_000
_waiting: deque[dict[str, Any]] = deque()
_lock = Lock()
_dropped = 0


def record(request: Request, status: int, elapsed_s: float) -> None:
    """Called once per request, after the answer. Anything but a bank API call is ignored."""
    global _dropped
    who = getattr(request.state, "log", {})
    if "api_key_id" not in who:
        return
    code, message = getattr(request.state, "problem", (None, None))
    error = (code or code_for(status)) if status >= 400 else None
    route: Any = request.scope.get("route")
    row = {
        "k": who["api_key_id"], "at": datetime.now(UTC).isoformat(),
        "r": request.state.request_id, "m": request.method, "p": request.url.path.replace("\x00", "")[:300], "s": status,
        # The route's name is the call's operationId. An address that does not exist has none.
        "o": route.name if getattr(route, "include_in_schema", False) else None,
        "d": round(elapsed_s * 1000), "ip": client_ip(request),
        "e": error, "msg": message[:300] if error and message else None,
    }
    if error and "institution_id" in who:
        failure_alert.seen(who["institution_id"], error)
    with _lock:
        if len(_waiting) >= _MAX_WAITING:
            _waiting.popleft()
            _dropped += 1
        _waiting.append(row)


# One statement for the whole batch. The bank is read from the key, not from the row.
_INSERT = text("""
    INSERT INTO institution.api_call
           (institution_id, api_key_id, at, request_id, operation, method, path, status, duration_ms, client_ip, error, message)
    SELECT k.institution_id, k.id, x.at, x.r, x.o, x.m, x.p, x.s, x.d, x.ip, x.e, x.msg
      FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS x(k uuid, at timestamptz, r text, o text, m text, p text, s smallint,
                                                         d integer, ip inet, e text, msg text)
      JOIN institution.api_key k ON k.id = x.k
     ORDER BY x.at
""")


def flush() -> int:
    """Write what waits. Returns how many rows."""
    global _dropped
    written = 0
    while True:
        with _lock:
            batch = [_waiting.popleft() for _ in range(min(_BATCH, len(_waiting)))]
            dropped, _dropped = _dropped, 0
        if dropped:
            log.error("call_log_overflow", rows_lost=dropped)
        if not batch:
            return written
        try:
            with service_session() as conn:
                conn.execute(_INSERT, {"rows": json.dumps(batch)})
        except Exception as e:  # noqa: BLE001 - logging must never take the API down
            if isinstance(e, DBAPIError) and not isinstance(e, (OperationalError, InterfaceError)):
                log.error("call_log_batch_refused", rows_lost=len(batch), error=type(e.orig).__name__)
                continue        # the database will not take these: do not hold up the rest
            with _lock:
                _waiting.extendleft(reversed(batch))
            log.warning("call_log_flush_failed", waiting=len(_waiting))
            return written
        written += len(batch)


def prune() -> int:
    """Delete what is too old, a little at a time so no lock is held for long. Returns how many calls."""
    with service_session() as conn:
        conn.execute(text("DELETE FROM institution.api_usage WHERE hour < now() - make_interval(days => :d)"),
                     {"d": KEEP_TOTALS_DAYS})
    removed = 0
    while True:
        with service_session() as conn:
            n = len(conn.execute(text("""
                DELETE FROM institution.api_call WHERE id IN (
                  SELECT id FROM institution.api_call WHERE at < now() - make_interval(days => :d)
                   LIMIT :n) RETURNING 1
            """), {"d": KEEP_DAYS, "n": _PRUNE_BATCH}).all())
        removed += n
        if n < _PRUNE_BATCH:
            return removed


async def _upkeep() -> None:
    try:
        if sealed.ready() and (moved := await asyncio.to_thread(sealed.reseal)):
            log.info("secrets_resealed", values=moved)
        removed = await asyncio.to_thread(prune)
        if removed:
            log.info("call_log_pruned", rows=removed)
        for alert in await asyncio.to_thread(api_keys.warn_expiring):
            await bank_alerts.tell(alert)
    except Exception:  # noqa: BLE001 - tried again in an hour
        log.exception("bank_api_upkeep_failed")


async def run_forever(stop: asyncio.Event) -> None:
    log.info("call_log_started")
    next_check = next_upkeep = 0.0
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=FLUSH_EVERY_S)
        except TimeoutError:
            pass
        await asyncio.to_thread(flush)
        if not stop.is_set() and time.monotonic() >= next_check:
            next_check = time.monotonic() + failure_alert.CHECK_EVERY_S
            await failure_alert.watch()
        if not stop.is_set() and time.monotonic() >= next_upkeep:
            next_upkeep = time.monotonic() + UPKEEP_EVERY_S
            await _upkeep()
    log.info("call_log_stopped")
