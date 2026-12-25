# ruff: noqa: E501  (sentences and calls read better on one line)
"""Is what this service needs really working? Asked every minute from outside (ficium-infra, uptime.tf).

/health only says that this process runs, so a restart never waits for anybody else. These two do
the work itself: on 25 December 2026 the sign-in service's database stopped, nobody could sign in,
and every page we watched still answered.

Anybody may ask, so an answer is kept for a few seconds and says no more than ok or down.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable

import httpx
import structlog
from sqlalchemy import text

from .config import settings
from .db import service_session

log = structlog.get_logger()
KEEP_S = 20.0


def database() -> None:
    with service_session() as conn:
        conn.execute(text("SELECT 1"))


def sign_in() -> None:
    """A new token, the way every sign-in ends: Keycloak needs its own database for it. Not one from
    RealmAdmin, which keeps its token."""
    r = httpx.post(f"{settings.keycloak_internal_url.rstrip('/')}/realms/master/protocol/openid-connect/token",
                   data={"grant_type": "client_credentials"}, timeout=6.0,
                   auth=(settings.keycloak_realm_admin_client_id, settings.keycloak_realm_admin_secret))
    r.raise_for_status()


class Check:
    def __init__(self, name: str, work: Callable[[], None]) -> None:
        self._name, self._work = name, work
        self._lock = threading.Lock()
        self._at, self._ok = float("-inf"), False

    def ok(self) -> bool:
        with self._lock:        # one question at a time, whoever asks
            if time.monotonic() - self._at > KEEP_S:
                try:
                    self._work()
                    self._ok = True
                except Exception as e:  # noqa: BLE001 - whatever it was, it does not work
                    self._ok = False
                    log.error("health_check_failed", check=self._name, reason=type(e).__name__)
                self._at = time.monotonic()
            return self._ok


CHECKS = {"database": Check("database", database), "sign-in": Check("sign-in", sign_in)}
