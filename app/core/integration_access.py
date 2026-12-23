"""Shared by the API key and webhook routes: administrators only, refusals from the database."""
from __future__ import annotations

from typing import Any

from fastapi import Depends, HTTPException
from sqlalchemy.exc import DBAPIError

from ..deps import current_claims
from .roles import INSTITUTION_ADMIN_ROLES

_REFUSED = "INTEGRATION_REFUSED: "


def integration_admin(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    """The database enforces this too (db/116); here it is a clear answer before any work."""
    if not claims.get("institution_id"):
        raise HTTPException(status_code=403, detail="No institution context.")
    if claims.get("user_role") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403,
                            detail="Only an administrator can manage API keys and webhooks.")
    return claims


def refusal(exc: DBAPIError) -> HTTPException:
    """The sentence db/116 wrote for the caller, or the error itself if it is not a refusal."""
    message = str(getattr(exc, "orig", exc))
    if _REFUSED not in message:
        raise exc
    return HTTPException(status_code=409, detail=message.split(_REFUSED, 1)[1].split("\n")[0])
