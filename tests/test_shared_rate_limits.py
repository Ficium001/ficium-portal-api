# ruff: noqa: E501  (sentences and calls read better on one line)
"""Rate limits counted together by two copies of the service, on a real Redis, and what happens without it."""
from __future__ import annotations

import os
import time
import uuid

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from limits import parse
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded

from app.core import ratelimit

STORE = os.environ.get("RATE_LIMIT_TEST_STORE", "")
NOWHERE = "redis://127.0.0.1:1/0"
THREE = parse("3/minute")
needs_store = pytest.mark.skipif(not STORE, reason="RATE_LIMIT_TEST_STORE not set")


@pytest.fixture
def who() -> str:
    return f"key:{uuid.uuid4()}"


@needs_store
def test_two_copies_allow_what_one_would(who: str) -> None:
    copies = [ratelimit._Shared(STORE), ratelimit._Shared(STORE)]
    assert [copies[n % 2].count(THREE, who)[0] for n in range(5)] == [True, True, True, False, False]
    allowed, reset_at, remaining = copies[0].count(THREE, who)
    assert not allowed and remaining == 0 and 0 < reset_at - time.time() <= 60


def test_without_the_store_calls_go_on_and_are_still_limited(who: str, monkeypatch: pytest.MonkeyPatch) -> None:
    alone = ratelimit._Shared(NOWHERE)
    assert [alone.count(THREE, who)[0] for _ in range(4)] == [True, True, True, False]
    # It is not asked again for every call: a store that hangs would slow all of them.
    monkeypatch.setattr(alone._window, "hit", lambda *_: pytest.fail("asked again too soon"))
    alone.count(THREE, who)


@needs_store
def test_the_store_is_used_again_once_it_is_back(who: str) -> None:
    copy = ratelimit._Shared(STORE)
    copy._not_before = time.monotonic() + 100
    copy.count(THREE, who)
    copy._not_before = 0
    assert copy.count(THREE, who)[2] == 2, "the shared count starts where the store left it"


@pytest.mark.parametrize("store", [pytest.param(STORE, marks=needs_store), NOWHERE])
def test_limits_on_single_routes_hold_too(store: str) -> None:
    def copy() -> TestClient:
        limiter = Limiter(key_func=lambda: "one caller", storage_uri=store, storage_options=dict(ratelimit._STORE_TIMEOUTS),
                          in_memory_fallback_enabled=True, key_prefix=prefix)
        app = FastAPI()
        app.state.limiter = limiter
        app.add_exception_handler(RateLimitExceeded, ratelimit.too_many_requests)

        @app.get("/x")
        @limiter.limit("3/minute")
        def x(request: Request) -> dict[str, bool]:
            return {"ok": True}

        return TestClient(app)

    prefix = str(uuid.uuid4())
    copies = [copy(), copy()] if store != NOWHERE else [copy()] * 2
    assert [copies[n % 2].get("/x").status_code for n in range(5)] == [200, 200, 200, 429, 429]
