"""What has to happen by itself for on-premise banks, once a minute.
Runs where CONNECTOR_SIGNING_KEY is set."""
from __future__ import annotations

import asyncio
from collections.abc import Callable

import structlog
from fastapi.concurrency import run_in_threadpool

from .. import bank_alerts
from . import connectors, queue

log = structlog.get_logger()

EVERY_S = 60.0


async def run_once(seal_late: Callable[[], int]) -> None:
    alerts: list[bank_alerts.Alert] = []
    for step in (queue.tidy, connectors.tidy_codes, seal_late,
                 lambda: alerts.extend(connectors.watch())):
        try:
            await run_in_threadpool(step)
        except Exception:  # noqa: BLE001 - one step must not stop the others, or the loop
            log.exception("onprem_upkeep_error")
    for alert in alerts:
        await bank_alerts.tell(alert)


async def run_forever(stop: asyncio.Event, seal_late: Callable[[], int]) -> None:
    """seal_late: api/esign.py, which this package does not import."""
    log.info("onprem_upkeep_started", every_s=EVERY_S)
    while not stop.is_set():
        await run_once(seal_late)
        try:
            await asyncio.wait_for(stop.wait(), timeout=EVERY_S)
        except TimeoutError:
            pass
