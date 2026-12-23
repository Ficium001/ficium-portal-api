"""Rate limits.

Three, each counting something nobody can forge:

  caller   600 a minute for each API key and for each signed-in person. Charged after the key
           or token is verified (app/deps.py), so a made-up token never spends a bank's budget.
           API answers carry X-RateLimit-Limit, -Remaining and -Reset; a refusal is 429 with
           Retry-After.
  flood    3000 a minute for each real address, before anything is verified. Off while the
           address is the tunnel's own (core/client_ip.py): that would count everyone as one.
  route    tighter limits on single endpoints, with @limiter.limit(...).

Counters are in memory: right for one instance. With more, give both a shared storage
(storage_uri="redis://..."), or each instance allows the full amount.
"""
from __future__ import annotations

import math
import time

from fastapi import Request
from fastapi.responses import JSONResponse
from limits import RateLimitItem, parse
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded

from .client_ip import client_ip, is_public

CALLER_LIMIT = parse("600/minute")
FLOOD_LIMIT = parse("3000/minute")
_window = FixedWindowRateLimiter(MemoryStorage())


class TooManyRequests(Exception):
    def __init__(self, limit: RateLimitItem, reset_at: float) -> None:
        self.limit, self.reset_at = limit, reset_at


def charge_caller(request: Request, who: str) -> None:
    """Count one call for a verified caller. `who` is what the counters and logs are kept by."""
    request.state.caller = who
    allowed = _window.hit(CALLER_LIMIT, who)
    reset_at, remaining = _window.get_window_stats(CALLER_LIMIT, who)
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


def refusal(limit: str, reset_at: float | None) -> JSONResponse:
    wait = max(1, math.ceil((reset_at or time.time() + 60) - time.time()))
    return JSONResponse(
        status_code=429,
        content={"error": "rate_limited",
                 "detail": f"Too many requests: the limit is {limit}. "
                           f"Try again in {wait} seconds."},
        headers={"Retry-After": str(wait)})


async def too_many_requests(request: Request, exc: Exception) -> JSONResponse:
    """The one 429 answer, for every limit above."""
    if isinstance(exc, TooManyRequests):
        return refusal(str(exc.limit), exc.reset_at)
    assert isinstance(exc, RateLimitExceeded)
    item = getattr(request.state, "view_rate_limit", None)      # (limit, keys), set by slowapi
    reset_at = limiter.limiter.get_window_stats(item[0], *item[1])[0] if item else None
    return refusal(str(exc.detail), reset_at)


def _route_key(request: Request) -> str:
    """Per verified caller where there is one, else per address."""
    return getattr(request.state, "caller", None) or f"ip:{client_ip(request)}"


# headers_enabled stays off: with it on, slowapi raises after the work is done whenever a
# decorated endpoint returns a plain dict (a saved bid once came back as a 500).
limiter = Limiter(key_func=_route_key, headers_enabled=False)
