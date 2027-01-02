"""Scheduled maintenance that runs inside portal-api.

Every `maintenance_interval_s` seconds: close expired bid windows (each closed app request emits
request.window_closed to the borrower side). At most hourly: publish market.intelligence (skipped by
the database when nothing changed), and market.institutions when a bank came, went or changed
products. All go through the contract outbox: no direct call to the
borrower app. Safe with several replicas: closing takes a transaction-scoped advisory lock (see
marketplace.close_expired_once); a duplicate market snapshot is skipped as unchanged.
OFF unless MAINTENANCE_CLOSE_EXPIRED_ENABLED=true.
"""

from __future__ import annotations

import asyncio
import time

import structlog
from sqlalchemy import text

from .api.marketplace import close_expired_once
from .core import autobid_engine, public_holidays
from .core.config import settings
from .core.db import service_session

log = structlog.get_logger()


async def run_once() -> dict[str, int] | None:
    try:
        counts = await asyncio.to_thread(close_expired_once)
    except Exception:  # noqa: BLE001 - a DB blip must not kill the loop
        log.exception("maintenance_close_expired_error")
        return None
    if counts["closed"] or counts["expired"] or counts.get("lapsed"):
        log.info("maintenance_close_expired", **counts)
    return counts


MARKET_EVERY_S = 3600
_last_market = 0.0


def _publish_market() -> bool:
    with service_session() as conn:
        row = conn.execute(text("SELECT integration.publish_market_intelligence()"))
        return bool(row.scalar_one())


async def publish_market_if_due(now: float | None = None) -> bool | None:
    """market.intelligence at most hourly. True = a new snapshot was enqueued."""
    global _last_market
    now = time.monotonic() if now is None else now
    if _last_market and now - _last_market < MARKET_EVERY_S:
        return None
    _last_market = now
    try:
        published = await asyncio.to_thread(_publish_market)
    except Exception:  # noqa: BLE001 - a DB blip must not kill the loop
        log.exception("maintenance_market_intelligence_error")
        return None
    if published:
        log.info("maintenance_market_intelligence_published")
    return published


def _publish_institutions() -> bool:
    with service_session() as conn:
        return bool(conn.execute(text("SELECT integration.publish_institutions()")).scalar_one())


async def institutions_once() -> bool | None:
    """The banks a client can choose from, when they changed (market.institutions, db/149)."""
    try:
        published = await asyncio.to_thread(_publish_institutions)
    except Exception:  # noqa: BLE001 - a DB blip must not kill the loop
        log.exception("maintenance_institutions_error")
        return None
    if published:
        log.info("maintenance_institutions_published")
    return published


async def autobid_sweep() -> int | None:
    """Requests the autobid trigger missed (deploy, restart, a bank switched on later)."""
    try:
        return await asyncio.to_thread(autobid_engine.sweep)
    except Exception:  # noqa: BLE001 - a DB blip must not kill the loop
        log.exception("maintenance_autobid_sweep_error")
        return None


def _run_sections() -> dict[str, int]:
    with service_session() as conn:
        done = conn.execute(text("SELECT institution.run_sections()")).scalar()
        return dict(done or {})


async def sections_once() -> dict[str, int] | None:
    """Requests inside a bank (db/150): to their department, told about when late, then moved."""
    try:
        done = await asyncio.to_thread(_run_sections)
    except Exception:  # noqa: BLE001 - a DB blip must not kill the loop
        log.exception("maintenance_sections_error")
        return None
    if any(done.values()):
        log.info("maintenance_sections", **done)
    return done


def _run_steps() -> dict[str, int]:
    with service_session() as conn:
        done = conn.execute(text("SELECT marketplace.run_steps()")).scalar()
        return dict(done or {})


async def steps_once() -> dict[str, int] | None:
    """Steps of deals: tell who has a late one, and replace who has left (db/143)."""
    try:
        done = await asyncio.to_thread(_run_steps)
    except Exception:  # noqa: BLE001 - a DB blip must not kill the loop
        log.exception("maintenance_steps_error")
        return None
    if any(done.values()):
        log.info("maintenance_steps", **done)
    return done


def _run_client_waits() -> dict[str, int]:
    with service_session() as conn:
        done = conn.execute(text("SELECT marketplace.run_client_waits()")).scalar()
        return dict(done or {})


async def clients_once() -> dict[str, int] | None:
    """Deals that wait for the client: tell the bank, remind clients if it wants (db/144)."""
    try:
        done = await asyncio.to_thread(_run_client_waits)
    except Exception:  # noqa: BLE001 - a DB blip must not kill the loop
        log.exception("maintenance_clients_error")
        return None
    if any(done.values()):
        log.info("maintenance_clients", **done)
    return done


HOLIDAYS_EVERY_S = 6 * 3600      # each year at most once in 20 hours (core/public_holidays.py)
_last_holidays = 0.0


async def holidays_if_due(now: float | None = None) -> dict[str, int] | None:
    """The public holidays banks don't work, from the online source (db/145)."""
    global _last_holidays
    now = time.monotonic() if now is None else now
    if _last_holidays and now - _last_holidays < HOLIDAYS_EVERY_S:
        return None
    _last_holidays = now
    try:
        done = await asyncio.to_thread(public_holidays.load)
    except Exception:  # noqa: BLE001 - a DB blip must not kill the loop
        log.exception("maintenance_holidays_error")
        return None
    if any(done.values()):
        log.info("maintenance_holidays", **done)
    return done


async def run_forever(stop: asyncio.Event) -> None:
    log.info("maintenance_started", interval_s=settings.maintenance_interval_s)
    while not stop.is_set():
        await run_once()
        await publish_market_if_due()
        await institutions_once()
        await sections_once()    # before automatic offers, which read the department
        await autobid_sweep()
        await steps_once()
        await clients_once()
        await holidays_if_due()
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.maintenance_interval_s)
        except TimeoutError:
            pass
    log.info("maintenance_stopped")
