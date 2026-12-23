"""A bank is live once Ficium approves it (and it is not suspended): db/086.

Before that its admins use the whole portal to set up (users, groups, templates,
products, documents), but the borrower marketplace is closed to it: no open
requests, no request.new webhooks, no autobid, no bids. The database enforces
the important parts too (marketplace.request read policy, db/050 bid guard);
these checks give a clear answer instead of an empty list or a database error.
"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, HTTPException
from sqlalchemy import text

from ..deps import api_key_claims, current_claims
from .db import service_session

NOT_LIVE = ("Your institution is not live yet. The marketplace opens once Ficium approves it; "
            "until then you can set up your users, products and documents.")
NOT_LIVE_HEADERS = {"X-Ficium-Reason": "institution_not_live"}


def is_live(conn: Any, institution_id: str) -> bool:
    return bool(conn.execute(text("SELECT institution.is_live(CAST(:i AS uuid))"),
                             {"i": institution_id}).scalar())


def _check(claims: dict[str, Any]) -> None:
    iid = claims.get("institution_id")
    if not iid:
        return  # not a bank user: the route's own authorisation decides
    with service_session() as conn:
        live = is_live(conn, str(iid))
    if not live:
        raise HTTPException(status_code=403, detail=NOT_LIVE, headers=NOT_LIVE_HEADERS)


def require_live(claims: dict[str, Any] = Depends(current_claims)) -> None:
    """Portal routes (bank users signed in)."""
    _check(claims)


def require_live_api(claims: dict[str, Any] = Depends(api_key_claims)) -> None:
    """The bank API, /v1 (API keys)."""
    _check(claims)
