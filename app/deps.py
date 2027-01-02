"""Who is calling: request dependencies.

Two doors, one per kind of caller:

  people    current_claims   Keycloak token (RS256). The portal's own routes.
  systems   api_key_claims   API key fic_live_<hex>. The bank API, /v1.

A person's token does not open the bank API and a key does not open the portal, so each route
has exactly one set of rules: the member's permissions, or the key's scopes.

Both end in a verified caller, who is then counted against the rate limit and named on the
request's log line (core/ratelimit.py, core/observability.py).

  person    Keycloak identity + bank context from the bank database (core/member_context.py)
  key       {institution_id, scopes, key_id, auth_method="api_key"}
"""

from __future__ import annotations

import re
import time
from collections.abc import AsyncGenerator
from contextlib import AbstractContextManager, asynccontextmanager
from typing import Any

from fastapi import Depends, Header, HTTPException, Request
from fastapi.concurrency import contextmanager_in_threadpool, run_in_threadpool
from sqlalchemy import text
from sqlalchemy.orm import Session

from .core import cell
from .core.api_keys import ApiKeyError, verify_api_key
from .core.client_ip import client_ip
from .core.config import settings
from .core.db import service_session, take_slot, tenant_session
from .core.member_context import NotAMember, member_claims
from .core.problems import Problem
from .core.ratelimit import charge_caller
from .core.realms import realm_for_origin
from .core.roles import INSTITUTION_ADMIN_ROLES, MODULE_LABELS
from .core.security import TokenError, verify_token


def _name_caller(request: Request, claims: dict[str, Any]) -> None:
    """Put the caller on the request: for the log line and the bank's call log."""
    request.state.log = {k: v for k, v in (("institution_id", claims.get("institution_id")),
                                           ("member_id", claims.get("member_id")),
                                           ("api_key_id", claims.get("key_id"))) if v}


async def _user_claims(token: str, origin: str = "") -> dict[str, Any]:
    """Verify a user's Keycloak JWT -> claims, or 401 / 403.

    The token carries identity only: the bank, role and module permissions are read
    from the bank database at each request (core/member_context.py)."""
    try:
        claims = await verify_token(token, bank_realm=cell.realm() or realm_for_origin(origin))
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


# What somebody who only looks may still send: their own notices, and questions that change nothing.
_LOOKING = re.compile(
    r"^(/notifications/.+|/marketplace/quote|/approval-engine/doa-rules/simulate|/v1/autobid/rules/preview"
    r"|/institution/(client-tiers|work)/preview|/institution/departments/check)$")


async def current_claims(request: Request, authorization: str = Header(default=""),
                         origin: str = Header(default="")) -> dict[str, Any]:
    """A signed-in person: verify the bearer token, return the claims or 401. The portal
    address the request comes from (Origin) names the bank's realm (ADR 0009). Somebody who only
    looks is refused every change here, so no route can forget to (db/150)."""
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token.")
    claims = await _user_claims(authorization[7:].strip(), origin)
    _name_caller(request, claims)
    await charge_caller(request, f"person:{claims.get('sub')}")
    if request.method not in ("GET", "HEAD", "OPTIONS") and not _LOOKING.match(request.url.path):
        refuse_viewer(claims)
    return claims


@asynccontextmanager
async def _held(session: AbstractContextManager[Session]) -> AsyncGenerator[Session]:
    """One session for the whole request. The wait for a free connection happens here, on the
    event loop, where it occupies no worker thread (core/db.py)."""
    try:
        slots = await take_slot()
    except TimeoutError:
        raise HTTPException(status_code=503, detail="Ficium is busy. Try again in a few seconds.",
                            headers={"Retry-After": "5"}) from None
    try:
        async with contextmanager_in_threadpool(session) as conn:
            yield conn
    finally:
        slots.release()


async def tenant_conn(claims: dict[str, Any] = Depends(current_claims)) -> AsyncGenerator[Session]:
    """A DB session scoped to the signed-in person by row-level security."""
    async with _held(tenant_session(claims, held=True)) as conn:
        yield conn


async def service_conn() -> AsyncGenerator[Session]:
    """Privileged session outside tenant RLS, for routes with no signed-in person: the
    public signing ceremony, where a one-time link identifies the signer."""
    async with _held(service_session(held=True)) as conn:
        yield conn


# ---------------------------------------------------------------------------
# API keys (the bank API, /v1)
# ---------------------------------------------------------------------------

def _verified_key(raw_key: str, ip: str | None) -> dict[str, Any]:
    with service_session() as conn:
        return verify_api_key(conn, raw_key, client_ip=ip)


async def api_key_claims(
    request: Request, authorization: str = Header(default=""),
) -> dict[str, Any]:
    """A bank's system: verify its API key, return {institution_id, scopes, key_id, ...}."""
    if not authorization.startswith("Bearer "):
        raise Problem(401, "missing_api_key",
                      "Send your API key: Authorization: Bearer fic_live_...")
    raw_key = authorization[7:].strip()
    if not raw_key.startswith("fic_"):
        raise Problem(403, "not_an_api_key",
                      "This address is for bank systems and takes an API key. "
                      "A portal sign-in does not work here.")
    try:
        claims = await run_in_threadpool(_verified_key, raw_key, client_ip(request))
    except ApiKeyError as e:
        if e.key_id:
            _name_caller(request, {"institution_id": e.institution_id, "key_id": e.key_id})
        raise Problem(e.status, e.code, str(e)) from e
    _name_caller(request, claims)
    await charge_caller(request, f"key:{claims['key_id']}")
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
    Dependency factory — 403s unless the caller's institution is licensed
    for `module_key` (institution.licensed_modules: a pricing gate, distinct
    from what the person's departments open).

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


def may(claims: dict[str, Any], *module_keys: str) -> bool:
    """Whether this person's departments open one of these. Administrators may always."""
    mine = claims.get("module_permissions") or []
    return (claims.get("user_role") in INSTITUTION_ADMIN_ROLES or "*" in mine
            or any(k in mine for k in module_keys))


def refuse_viewer(claims: dict[str, Any]) -> None:
    """Somebody who only looks reads and never writes, whatever their departments open."""
    if claims.get("member_role") == "viewer":
        raise HTTPException(status_code=403,
                            detail="You only look, so you can't change anything.")


def require_permission(*module_keys: str, write: bool = False):
    """Dependency factory: what this person's departments open, next to what the bank is licensed
    for (require_module). Any one of the keys is enough (may), and the refusal names the first.
    `write` also refuses view-only members.

    Usage:
        @router.post("/{id}/close",
                     dependencies=[Depends(require_permission("inst:pipeline", write=True))])
    """
    def _check(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
        if not may(claims, *module_keys):
            raise HTTPException(status_code=403, detail=(
                f"You need access to {MODULE_LABELS[module_keys[0]]} for this. "
                "An administrator can add it to your department."))
        if write:
            refuse_viewer(claims)
        return claims
    return _check


# Requests and offers hold what a client earns and owes: for those who price, approve or follow them.
OFFERS = ("inst:marketplace", "inst:bids", "inst:bid_approval")


def sees_deal(request: Request, claims: dict[str, Any] = Depends(current_claims)) -> None:
    """Router dependency for a deal's own pages: someone in another department of the bank does not
    find it (db/150). Those pages read on a service session, where row-level security is off."""
    pipeline_id = request.path_params.get("pipeline_id")
    if not pipeline_id:
        return
    with service_session() as conn:
        seen = conn.execute(text("""
            SELECT institution.member_sees_request(CAST(:me AS uuid), l.request_id)
              FROM marketplace.loan_pipeline l WHERE l.id::text = :p
        """), {"me": claims.get("member_id"), "p": pipeline_id}).scalar()
    if seen is False:
        raise HTTPException(status_code=404, detail="Deal not found.")


def require_scope(scope: str):
    """Dependency factory: the bank API route needs an API key that holds `scope`.

    Usage:
        @router.post("/bids", dependencies=[Depends(require_scope("bids:write"))])
    """
    def _check(claims: dict[str, Any] = Depends(api_key_claims)) -> dict[str, Any]:
        if scope not in claims.get("scopes", []):
            raise Problem(403, "missing_scope", f"This API key does not have the scope {scope}. "
                                                "Create a key with it under Developers > API keys.")
        return claims
    return _check
