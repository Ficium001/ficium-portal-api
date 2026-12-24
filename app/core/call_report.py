# ruff: noqa: E501  (SQL)
"""What a bank's API calls look like: one by one (institution.api_call) and added up
(institution.api_usage, db/127). For the bank's administrators, whose session sees its own rows
only (row level security), and for Ficium's staff, who name a bank or look across all of them.
"""
from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from .api_traffic import LATENCY_BOUNDS_MS, percentile_ms

_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
UNKNOWN = "unknown"         # as an operation: an address that does not exist


# ── One by one ───────────────────────────────────────────────────────────────

_FILTERS = {
    "bank": "c.institution_id = CAST(:bank AS uuid)",
    "key": "c.api_key_id = CAST(:key AS uuid)",
    "error": "c.error = :error",
    "since": "c.at >= :since",
}


def calls(conn: Session, *, bank: str | None = None, key: str | None = None, operation: str | None = None,
          failed: bool = False, error: str | None = None, q: str | None = None, since: datetime | None = None,
          until: datetime | None = None, before: int | None = None, limit: int = 50,
          ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Newest first, and where the next page starts ({until, before}).

    q  a request id, the start of an address, or the id of a deal or bid the call was about
    """
    asked = {"bank": bank, "key": key, "error": error, "since": since}
    params: dict[str, Any] = {name: value for name, value in asked.items() if value is not None}
    where = ["true", *(_FILTERS[name] for name in params)]
    params["lim"] = limit + 1
    if failed or error:
        where.append("c.status >= 400")     # also what lets the index of failed calls serve this
    if operation == UNKNOWN:
        where.append("c.operation IS NULL")
    elif operation:
        where.append("c.operation = :operation")
        params["operation"] = operation
    if q and (term := q.strip()):
        params["q"] = term
        if term.startswith("/"):
            where.append("starts_with(c.path, :q)")
        elif _UUID.fullmatch(term):
            params |= {"deal": f"/v1/pipeline/{term.lower()}", "bid": f"/v1/bids/{term.lower()}"}
            where.append("(c.request_id = :q OR starts_with(c.path, :deal) OR starts_with(c.path, :bid))")
        else:
            where.append("c.request_id = :q")
    if until and before is not None:
        where.append("(c.at, c.id) < (:until, :before)")
        params |= {"until": until, "before": before}
    elif until:
        where.append("c.at <= :until")
        params["until"] = until
    # The page first, then its keys: joined first, the log would be read once for each key.
    # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant pieces; values are bound)
    rows = conn.execute(text(f"""
        WITH page AS MATERIALIZED (
          SELECT * FROM institution.api_call c WHERE {' AND '.join(where)} ORDER BY c.at DESC, c.id DESC LIMIT :lim)
        SELECT c.id, c.at, c.request_id, c.operation, c.method, c.path, c.status, c.duration_ms,
               host(c.client_ip) AS client_ip, c.error, c.message, c.institution_id, c.api_key_id,
               k.label AS key_label, k.key_prefix
          FROM page c JOIN institution.api_key k ON k.id = c.api_key_id ORDER BY c.at DESC, c.id DESC
    """), params).mappings().all()
    page = [dict(r) for r in rows[:limit]]
    return page, {"until": page[-1]["at"], "before": page[-1]["id"]} if len(rows) > limit else None


# ── Added up ─────────────────────────────────────────────────────────────────

# period -> (hours in one bar of the graph, bars)
PERIODS = {"day": (1, 24), "week": (6, 28), "month": (24, 30)}
_LATENCY = tuple(f"lat_b{i}" for i in range(len(LATENCY_BOUNDS_MS) + 1))
_BY = {0b0111: "hour", 0b1011: "error", 0b1101: "operation", 0b1110: "api_key_id"}

# One pass over the bank's rows, added up four ways. `by` says which way a row is.
# nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant column names)
_USAGE = text(f"""
    SELECT u.hour, u.error, u.operation, u.api_key_id, grouping(u.hour, u.error, u.operation, u.api_key_id) AS by,
           sum(u.calls)::bigint AS calls, coalesce(sum(u.calls) FILTER (WHERE u.error <> ''), 0)::bigint AS failed,
           {', '.join(f'sum(u.{c})::bigint AS {c}' for c in _LATENCY)}
      FROM institution.api_usage u
     WHERE u.hour >= :since AND (CAST(:bank AS uuid) IS NULL OR u.institution_id = CAST(:bank AS uuid))
     GROUP BY GROUPING SETS ((u.hour), (u.error), (u.operation), (u.api_key_id))
""")


def bars(period: str, zone: ZoneInfo, now: datetime) -> list[datetime]:
    """When each bar starts: the last 24 hours, or quarters of a day or whole days in the bank's time."""
    hours, count = PERIODS[period]
    if hours == 1:
        last = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        return [last - timedelta(hours=n) for n in reversed(range(count))]
    here = now.astimezone(zone)
    last = here.replace(hour=here.hour - here.hour % hours, minute=0, second=0, microsecond=0, tzinfo=None)
    return [(last - timedelta(hours=hours * n)).replace(tzinfo=zone).astimezone(UTC) for n in reversed(range(count))]


def _speed(rows: Sequence[Any]) -> dict[str, int | None]:
    seen = [sum(getattr(r, c) for r in rows) for c in _LATENCY]
    return {"p50_ms": percentile_ms(seen, 0.50), "p95_ms": percentile_ms(seen, 0.95)}


def usage(conn: Session, period: str, zone: ZoneInfo, *, bank: str | None = None,
          now: datetime | None = None) -> dict[str, Any]:
    """Calls and failures over time, and by error, call and key, most first."""
    starts = bars(period, zone, now or datetime.now(UTC))
    # The totals are by whole UTC hour: where a bank's day starts at half past, that hour counts in full.
    rows = conn.execute(_USAGE, {"since": starts[0].replace(minute=0), "bank": bank}).all()
    by: dict[str, list[Any]] = {name: [] for name in _BY.values()}
    for r in rows:
        by[_BY[r.by]].append(r)

    graph = [{"at": at, "calls": 0, "failed": 0} for at in starts]
    for r in by["hour"]:
        bar = graph[max(bisect_right(starts, r.hour) - 1, 0)]
        bar["calls"] += r.calls
        bar["failed"] += r.failed

    def most(what: str) -> list[dict[str, Any]]:
        return [{what: str(getattr(r, what)), "calls": r.calls, "failed": r.failed, **_speed([r])}
                for r in sorted(by[what], key=lambda r: (-r.calls, str(getattr(r, what))))]

    return {"bar_hours": PERIODS[period][0], "bars": graph,
            "calls": sum(r.calls for r in by["hour"]), "failed": sum(r.failed for r in by["hour"]), **_speed(by["hour"]),
            "errors": [e for e in most("error") if e["error"]],
            "operations": most("operation"), "keys": most("api_key_id")}


# ── All banks, for Ficium's staff ────────────────────────────────────────────

_BANKS = text("""
    SELECT i.id::text AS institution_id, i.name, u.calls, u.failed, k.keys, k.last_used_at, a.failing_since,
           w.endpoints, w.not_answering, d.not_delivered
      FROM institution.institution i
      LEFT JOIN institution.api_alert a ON a.institution_id = i.id
     CROSS JOIN LATERAL (
        SELECT coalesce(sum(x.calls), 0)::bigint AS calls,
               coalesce(sum(x.calls) FILTER (WHERE x.error <> ''), 0)::bigint AS failed
          FROM institution.api_usage x WHERE x.institution_id = i.id AND x.hour > now() - interval '24 hours') u
     CROSS JOIN LATERAL (
        SELECT count(*) FILTER (WHERE x.active AND x.revoked_at IS NULL AND x.expires_at > now()) AS keys,
               max(x.last_used_at) AS last_used_at
          FROM institution.api_key x WHERE x.institution_id = i.id) k
     CROSS JOIN LATERAL (
        SELECT count(*) AS endpoints, count(*) FILTER (WHERE x.failing_since IS NOT NULL) AS not_answering
          FROM institution.webhook x WHERE x.institution_id = i.id AND x.active) w
     CROSS JOIN LATERAL (
        SELECT count(*) AS not_delivered
          FROM institution.webhook_delivery x
         WHERE x.institution_id = i.id AND x.created_at > now() - interval '7 days'
           AND x.status IN ('failed', 'abandoned') AND x.event_type <> 'ping') d
     WHERE k.keys > 0 OR k.last_used_at IS NOT NULL OR w.endpoints > 0
     ORDER BY u.calls DESC, i.name
""")


def banks(conn: Session) -> list[dict[str, Any]]:
    """Every bank with a key or an endpoint: calls in the last 24 hours, events not delivered in 7 days."""
    return [dict(r) for r in conn.execute(_BANKS).mappings()]
