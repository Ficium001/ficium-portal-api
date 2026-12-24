"""An address under /v1 that does not exist, or does not take the method used.

The key is checked first, so the bank finds the mistake in its own call log like any other failed
call. Included last in main.py: every real route is matched before this one."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.routing import APIRoute

from ...core.problems import Problem
from ...deps import api_key_claims
from . import marketplace

router = APIRouter(prefix="/v1", include_in_schema=False)


@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def unknown_address(request: Request, claims: dict[str, Any] = Depends(api_key_claims)) -> None:
    takes = sorted({m for route in marketplace.router.routes
                    if isinstance(route, APIRoute) and route.path_regex.match(request.url.path)
                    for m in route.methods or ()})
    if takes:
        raise HTTPException(405, f"This address takes {', '.join(takes)}, not {request.method}.",
                            headers={"Allow": ", ".join(takes)})
    raise Problem(404, "unknown_address", "There is no such address in the bank API. The list is at /v1/docs.")
