# =============================================================================
# ficium-portal-api — Request dependencies
#
# Two authentication paths:
#
#   1. RS256 JWT (portal users — human operators in the browser)
#      Header: Authorization: Bearer <jwt>
#      Resolved via Keycloak JWKS → current_claims() → tenant_conn()
#
#   2. API Key (machine-to-machine — institution LOS, middleware, scripts)
#      Header: Authorization: Bearer fic_live_<hex>
#      Resolved via institution.api_key (SHA-256 lookup) → api_key_claims()
#
#   api_or_jwt_claims() accepts EITHER, returns a unified claims dict.
#   Use this for any endpoint exposed on the /v1/ public API.
#
# Unified claims shape:
#   JWT path:     Keycloak identity + bank context from the bank DB
#   API key path: {institution_id, scopes, key_id, auth_method="api_key"}
# =============================================================================

from __future__ import annotations

import time
from collections.abc import Generator
from typing import Any

from fastapi import Depends, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import text
from sqlalchemy.orm import Session

from .core.api_keys import ApiKeyError, verify_api_key
from .core.config import settings
from .core.db import service_session, tenant_session
from .core.member_context import NotAMember, member_claims
from .core.realms import realm_for_origin
from .core.security import TokenError, verify_token

_API_KEY_PREFIX = "fic_live_"


async def _user_claims(token: str, origin: str = "") -> dict[str, Any]:
    """Verify a user's Keycloak JWT -> claims, or 401 / 403.

    The token carries identity only: the bank, role and module permissions are read
    from the bank database at each request (core/member_context.py)."""
    try:
        claims = await verify_token(token, bank_realm=realm_for_origin(origin))
    except TokenError as e:
        raise HTTPException(status_code=401, detail=str(e)) from e
    amr = claims.get("amr")
    if settings.keycloak_require_otp and not (
        isinstance(amr, list) and ("otp" in amr or "hwk" in amr)
    ):
        # Signed in without the second factor (e.g. the sign-in that only enrolled the
        # authenticator app): the portal sends the user to sign in again.
        raise HTTPException(status_code=401, detail="mfa_required")
    try:
        return await run_in_threadpool(member_claims, claims)
    except NotAMember as e:
        raise HTTPException(status_code=403, detail=str(e)) from e


async def current_claims(authorization: str = Header(default=""),
                         origin: str = Header(default="")) -> dict[str, Any]:
    """Extract and verify an RS256 JWT bearer token; return its claims or 401. The portal
    address the request comes from (Origin) names the bank's realm (ADR 0009)."""
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token.")
    # (Called directly, e.g. by other dependencies, origin is FastAPI's Header default.)
    return await _user_claims(authorization[7:].strip(), origin if isinstance(origin, str) else "")


def tenant_conn(
    claims: dict[str, Any] = Depends(current_claims),
) -> Generator[Session]:
    """
    Yield a DB session scoped to the caller via RLS.
    Synchronous generator — FastAPI handles sync dependencies correctly.
    """
    with tenant_session(claims) as session:
        yield session


# ---------------------------------------------------------------------------
# API Key authentication
# ---------------------------------------------------------------------------

async def api_key_claims(
    request: Request,
    authorization: str = Header(default=""),
) -> dict[str, Any]:
    """
    Verify an institution API key (fic_live_*).
    Returns a unified claims dict: {institution_id, scopes, key_id, auth_method}.
    """
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token.")
    raw_key = authorization[7:].strip()
    if not raw_key.startswith(_API_KEY_PREFIX):
        raise HTTPException(status_code=401, detail="Not a Ficium API key.")

    client_ip = request.client.host if request.client else None

    try:
        with service_session() as conn:
            return verify_api_key(conn, raw_key, client_ip=client_ip)
    except ApiKeyError as e:
        raise HTTPException(status_code=401, detail=str(e)) from e


def api_key_conn(
    claims: dict[str, Any] = Depends(api_key_claims),
) -> Generator[Session]:
    """
    Yield a privileged service session for API key authenticated requests.
    Row filtering is done explicitly by institution_id from claims (not RLS).
    """
    with service_session() as session:
        yield session


# ---------------------------------------------------------------------------
# Unified: accepts either JWT (portal) or API key (machine)
# ---------------------------------------------------------------------------

async def api_or_jwt_claims(
    request: Request,
    authorization: str = Header(default=""),
) -> dict[str, Any]:
    """
    Accept EITHER a portal RS256 JWT OR an institution API key.
    Detects by prefix — fic_live_* → API key; anything else → JWT.

    Returns a unified claims dict always containing institution_id.
    For JWT callers, institution_id is taken from the `institution_id` claim.
    """
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token.")
    token = authorization[7:].strip()

    if token.startswith(_API_KEY_PREFIX):
        client_ip = request.client.host if request.client else None
        try:
            with service_session() as conn:
                return verify_api_key(conn, token, client_ip=client_ip)
        except ApiKeyError as e:
            raise HTTPException(status_code=401, detail=str(e)) from e

    # JWT path
    claims = await _user_claims(token, request.headers.get("origin", ""))
    claims.setdefault("auth_method", "jwt")
    return claims


# Licensed modules per institution, cached briefly. require_module runs on
# most portal requests and used to open its own DB connection each time
# (pre-ping, query, commit: three extra round trips per call). Licensing
# changes rarely; a change takes effect within _MODULES_TTL seconds.
_MODULES_TTL = 30.0
_modules_cache: dict[str, tuple[float, list[str]]] = {}


def _institution_modules(institution_id: str) -> list[str]:
    now = time.monotonic()
    hit = _modules_cache.get(institution_id)
    if hit and now - hit[0] < _MODULES_TTL:
        return hit[1]
    with service_session() as conn:
        row = conn.execute(
            text("SELECT institution.licensed_modules(CAST(:iid AS uuid)) AS modules"),
            {"iid": institution_id},
        ).fetchone()
    modules = list(row.modules) if row and row.modules else []
    _modules_cache[institution_id] = (now, modules)
    return modules


def require_module(module_key: str):
    """
    Dependency factory — 403s unless the caller's institution is entitled
    to `module_key` in institution.institution.modules (pricing/licensing
    gate, distinct from the per-user group module_permissions RBAC check).

    Usage:
        @router.get("", dependencies=[Depends(require_module("pipeline"))])
    """
    def _check(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
        institution_id = claims.get("institution_id")
        if not institution_id:
            raise HTTPException(status_code=403, detail="Not associated with an institution.")
        modules = _institution_modules(str(institution_id))
        if module_key not in modules:
            raise HTTPException(
                status_code=403,
                detail=f"Your institution is not licensed for the '{module_key}' module.",
            )
        return claims
    return _check


def require_scope(scope: str):
    """
    Dependency factory — injects after api_key_claims and checks a specific scope.
    JWT-authenticated users bypass scope checks (they have full portal access).

    Usage:
        @router.post("/bids", dependencies=[Depends(require_scope("bids:write"))])
    """
    def _check(claims: dict[str, Any] = Depends(api_or_jwt_claims)) -> dict[str, Any]:
        if claims.get("auth_method") == "jwt":
            return claims  # portal users always authorised
        if scope not in claims.get("scopes", []):
            raise HTTPException(
                status_code=403,
                detail=f"API key missing required scope: {scope}",
            )
        return claims
    return _check
