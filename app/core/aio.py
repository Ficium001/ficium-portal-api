"""Async helpers from a plain `def` endpoint.

Endpoints that use the database are `def`, so FastAPI runs them in a worker thread and a slow
query never stops the event loop (tests/test_no_db_on_event_loop.py). Some of them also call an
async helper (storage, email). run_async() runs that helper on the event loop, where it does not
block anyone, while this worker thread waits for its result.
"""
from __future__ import annotations

from collections.abc import Callable, Coroutine
from functools import partial
from typing import Any

from anyio import from_thread


def run_async[**P, T](
    fn: Callable[P, Coroutine[Any, Any, T]], *args: P.args, **kwargs: P.kwargs,
) -> T:
    return from_thread.run(partial(fn, *args, **kwargs))
