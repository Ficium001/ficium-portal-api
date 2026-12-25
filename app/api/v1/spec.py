"""How a bank API route is declared: what it does, the permission it needs, what it answers and why
it refuses. One statement, used twice: FastAPI enforces it and /v1/docs shows it (reference.py)."""
from __future__ import annotations

from typing import Any

from fastapi import Depends, Header

from ...core.live import require_live_api
from ...deps import require_scope

# The groups of the reference, in order.
BIDS, CLIENTS, DEALS, FIGURES, TESTING = "Requests and bids", "Clients", "Deals", "Figures", "Testing"
GROUPS = (BIDS, CLIENTS, DEALS, FIGURES, TESTING)


IDEMPOTENCY_KEY = Header(min_length=8, max_length=100, examples=["los-2027-000123"],
                         description="Your own reference. Sent again with the same one, a call does nothing twice.")


def call(summary: str, scope: str, group: str, *, live: bool = False,
         answers: dict[int, tuple[Any, str]] | None = None,
         refused: dict[str, str] | None = None) -> dict[str, Any]:
    """Keyword arguments for @router.get/post/put.

    live      only for a bank Ficium has approved
    answers   status -> (model, what it means), where the route builds its own response
    refused   error code -> when this call gives it. Codes any call can give are not repeated.
    """
    needs = [Depends(require_scope(scope))]
    if live:
        needs.append(Depends(require_live_api))
    return {
        "summary": summary, "tags": [group], "dependencies": needs,
        "responses": {s: {"model": m, "description": d} for s, (m, d) in (answers or {}).items()},
        "openapi_extra": {"x-permission": scope, "x-refused": refused or {}},
    }
