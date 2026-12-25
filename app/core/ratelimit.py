"""Rate limits.

Three, each counting something nobody can forge:

  caller   600 a minute for each API key and for each signed-in person. Charged after the key
           or token is verified (app/deps.py), so a made-up token never spends a bank's budget.
           API answers carry X-RateLimit-Limit, -Remaining and -Reset; a refusal is 429 with
           Retry-After.
  flood    3000 a minute for each real address, before anything is verified. Off while the
           address is the tunnel's own (core/client_ip.py): that would count everyone as one.
  route    tighter limits on single endpoints, with @limiter.limit(...).

Counters are in memory: right for one copy of this service. With more, set RATE_LIMIT_STORE_URL
(Redis) and the copies count caller and route together; without it each allows the full amount.
Flood is counted by each copy, as it runs before everything and only has to be roughly right.
If the store does not answer, each copy counts on its own for a while: a limit must never be the
reason a bank cannot bid.
"""
from __future__ import annotations

import math
import time
from typing import Any

import structlog
from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from limits import RateLimitItem, parse
from limits.storage import MemoryStorage, storage_from_string
from limits.strategies import FixedWindowRateLimiter
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded

from .client_ip import client_ip, is_public
from .config import settings
from .problems import problem_response

CALLER_LIMIT = parse("600/minute")
FLOOD_LIMIT = parse("3000/minute")
_window = FixedWindowRateLimiter(MemoryStorage())
_STORE_TIMEOUTS: dict[str, Any] = {"socket_timeout": 0.25, "socket_connect_timeout": 0.25}
RETRY_STORE_S = 15.0
log = structlog.get_logger()


class _Shared:
    """Counts in the store all copies share, or here while it does not answer."""

    def __init__(self, url: str) -> None:
        self._window = FixedWindowRateLimiter(storage_from_string(url, **_STORE_TIMEOUTS))
        self._not_before = 0.0

    def count(self, limit: RateLimitItem, who: str) -> tuple[bool, float, int]:
        if time.monotonic() >= self._not_before:
            try:
                return _count(self._window, limit, who)
            except Exception as e:  # noqa: BLE001 - whatever is wrong with the store, the call goes on
                self._not_before = time.monotonic() + RETRY_STORE_S
                log.error("rate_limit_store_down", reason=type(e).__name__)
        return _count(_window, limit, who)


def _count(
    window: FixedWindowRateLimiter, limit: RateLimitItem, who: str,
) -> tuple[bool, float, int]:
    allowed = window.hit(limit, who)
    reset_at, remaining = window.get_window_stats(limit, who)
    return allowed, reset_at, remaining


_shared = _Shared(settings.rate_limit_store_url) if settings.rate_limit_store_url else None


class TooManyRequests(Exception):
    def __init__(self, limit: RateLimitItem, reset_at: float) -> None:
        self.limit, self.reset_at = limit, reset_at


async def charge_caller(request: Request, who: str) -> None:
    """Count one call for a verified caller. `who` is what the counters and logs are kept by."""
    request.state.caller = who
    if _shared:
        allowed, reset_at, remaining = await run_in_threadpool(_shared.count, CALLER_LIMIT, who)
    else:
        allowed, reset_at, remaining = _count(_window, CALLER_LIMIT, who)
    request.state.rate_limit = (CALLER_LIMIT.amount, remaining, reset_at)
    if not allowed:
        raise TooManyRequests(CALLER_LIMIT, reset_at)


def flooded(request: Request) -> TooManyRequests | None:
    ip = client_ip(request)
    if not is_public(ip) or _window.hit(FLOOD_LIMIT, f"ip:{ip}"):
        return None
    return TooManyRequests(FLOOD_LIMIT, _window.get_window_stats(FLOOD_LIMIT, f"ip:{ip}")[0])


def rate_headers(request: Request) -> dict[str, str]:
    state = getattr(request.state, "rate_limit", None)
    if state is None:
        return {}
    amount, remaining, reset_at = state
    return {"X-RateLimit-Limit": str(amount), "X-RateLimit-Remaining": str(remaining),
            "X-RateLimit-Reset": str(math.ceil(reset_at))}


def _refusal(request: Request, limit: str, reset_at: float | None) -> JSONResponse:
    wait = max(1, math.ceil((reset_at or time.time() + 60) - time.time()))
    return problem_response(
        request, 429, "rate_limited",
        f"Too many requests: the limit is {limit}. Try again in {wait} seconds.",
        {"Retry-After": str(wait)})


async def too_many_requests(request: Request, exc: Exception) -> JSONResponse:
    """The one 429 answer, for every limit above."""
    if isinstance(exc, TooManyRequests):
        return _refusal(request, str(exc.limit), exc.reset_at)
    assert isinstance(exc, RateLimitExceeded)
    item = getattr(request.state, "view_rate_limit", None)      # (limit, keys), set by slowapi
    reset_at = limiter.limiter.get_window_stats(item[0], *item[1])[0] if item else None
    return _refusal(request, str(exc.detail), reset_at)


def _route_key(request: Request) -> str:
    """Per verified caller where there is one, else per address."""
    return getattr(request.state, "caller", None) or f"ip:{client_ip(request)}"


# headers_enabled stays off: with it on, slowapi raises after the work is done whenever a
# decorated endpoint returns a plain dict (a saved bid once came back as a 500).
limiter = Limiter(key_func=_route_key, headers_enabled=False,
                  storage_uri=settings.rate_limit_store_url or "memory://",
                  storage_options=dict(_STORE_TIMEOUTS) if settings.rate_limit_store_url else {},
                  in_memory_fallback_enabled=bool(settings.rate_limit_store_url))
