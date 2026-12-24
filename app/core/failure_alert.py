# ruff: noqa: E501  (SQL and message text)
"""Tell a bank's administrators when its API calls start failing (institution.api_alert, db/127).

Failing: the bank's share (25 % unless it chose another) is reached over the last ten minutes with
at least ten failed calls, or over the last hour with at least five, for a bank that calls seldom.
Over: less than half that share fails in both. So one bad call is no alert, and a share that moves
up and down around the limit is one alert, not ten.

not_found and conflict do not count: they are answers about the bank's data, not a broken connection.

Each replica looks once a minute, only at banks with a failed call it answered since the last time,
and at those already failing. The database decides which replica tells the bank, so it is told once.
"""
from __future__ import annotations

import asyncio
from threading import Lock
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.orm import Session

from . import bank_alerts
from .bank_alerts import Alert, raise_alert
from .db import service_session
from .problems import BANK_CODES

log = structlog.get_logger()

CHECK_EVERY_S = 60.0
DEFAULT_PERCENT = 25
_ANSWERS = ["not_found", "conflict"]
_LINK = "/setup?section=institution&tab=api-calls"
_with_failures: set[str] = set()
_lock = Lock()


def seen(institution_id: str, error: str) -> None:
    """A call failed. Called for each one, so it only remembers the bank."""
    if error not in _ANSWERS:
        with _lock:
            _with_failures.add(institution_id)


_LOOK = text("""
    SELECT i.id::text AS bank, coalesce(a.percent, :percent) AS percent, a.failing_since IS NOT NULL AS told, c.*
      FROM institution.institution i
      LEFT JOIN institution.api_alert a ON a.institution_id = i.id
     CROSS JOIN LATERAL (
        SELECT count(*) AS calls, count(*) FILTER (WHERE bad) AS failed,
               count(*) FILTER (WHERE recent) AS calls_now, count(*) FILTER (WHERE bad AND recent) AS failed_now,
               mode() WITHIN GROUP (ORDER BY error) FILTER (WHERE bad) AS most
          FROM (SELECT error, error IS NOT NULL AND error <> ALL (:answers) AS bad, at > now() - interval '10 minutes' AS recent
                  FROM institution.api_call WHERE institution_id = i.id AND at > now() - interval '1 hour') x) c
     WHERE coalesce(a.enabled, true) AND (i.id = ANY (CAST(:banks AS uuid[])) OR a.failing_since IS NOT NULL)
""")


def _failing(r: Any) -> str | None:
    """What to say, or None when it is not failing."""
    for failed, calls, least, when in ((r.failed_now, r.calls_now, 10, "in the last 10 minutes"),
                                       (r.failed, r.calls, 5, "in the last hour")):
        if failed >= least and failed * 100 >= r.percent * calls:
            return f"{failed} of {calls} calls failed {when}."
    return None


def _over(r: Any) -> bool:
    return all(failed * 200 < r.percent * calls for failed, calls in ((r.failed_now, r.calls_now), (r.failed, r.calls)) if calls)


def _tell(conn: Session, r: Any, said: str) -> Alert | None:
    first = conn.execute(text("""
        INSERT INTO institution.api_alert AS a (institution_id, failing_since) VALUES (CAST(:i AS uuid), now())
        ON CONFLICT (institution_id) DO UPDATE SET failing_since = now() WHERE a.failing_since IS NULL AND a.enabled
        RETURNING 1
    """), {"i": r.bank}).scalar()
    if first is None:
        return None             # another replica was first
    known = BANK_CODES.get(r.most)
    why = f" Most of them: {r.most}. {known.means}" if known else ""
    log.warning("bank_api_failing", institution_id=r.bank, failed=r.failed, calls=r.calls, most=r.most)
    return raise_alert(conn, r.bank, "Your API calls are failing",
                       f"{said}{why} What to do is next to each call under Developers > API calls.",
                       f"{_LINK}&result=failed", {"api_alert": "failing"})


def _tell_it_is_over(conn: Session, r: Any) -> None:
    ended = conn.execute(text("""
        UPDATE institution.api_alert SET failing_since = NULL
         WHERE institution_id = CAST(:i AS uuid) AND failing_since IS NOT NULL RETURNING 1
    """), {"i": r.bank}).scalar()
    if ended and r.calls:       # no call for an hour says nothing about whether it works
        raise_alert(conn, r.bank, "Your API calls work again", f"{r.calls - r.failed} of {r.calls} calls worked in the last hour.",
                    _LINK, {"api_alert": "over"})


def check() -> list[Alert]:
    """Look at every bank that may have started or stopped failing. Returns what to email."""
    with _lock:
        banks = sorted(_with_failures)
        _with_failures.clear()
    alerts = []
    with service_session() as conn:
        for r in conn.execute(_LOOK, {"banks": banks, "answers": _ANSWERS, "percent": DEFAULT_PERCENT}).all():
            said = _failing(r)
            if said and not r.told and (alert := _tell(conn, r, said)):
                alerts.append(alert)
            elif r.told and not said and _over(r):
                _tell_it_is_over(conn, r)
    return alerts


async def watch() -> None:
    """One look, and the emails after it is stored. Never takes the caller's loop down."""
    try:
        for alert in await asyncio.to_thread(check):
            await bank_alerts.tell(alert)
    except Exception:  # noqa: BLE001 - tried again in a minute
        log.exception("bank_api_failure_check_failed")
