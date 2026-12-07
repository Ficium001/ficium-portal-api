# =============================================================================
# ficium-portal-api — Token verification
#
# Verifies RS256 access tokens against the issuer's published JWKS. No shared
# secret. Caches each keyset; refreshes on unknown kid (rotation).
#
# Two issuers while bank logins move to Keycloak (ADR 0008, ficium-identity
# docs/CUTOVER.md):
#   ficium-auth   always trusted (until ADR 0008 step 4 removes it)
#   Keycloak      trusted only when KEYCLOAK_ISSUER is set
# The issuer is read from the token only to choose which keys, issuer and
# audience to check it against; nothing is trusted before that check passes.
# Every returned claims dict carries "idp" (set here, never taken from the token).
# =============================================================================

from __future__ import annotations

import time
from typing import Any

import httpx
import jwt
import structlog
from jwt import PyJWK, PyJWTError

from .config import settings

log = structlog.get_logger()

IDP_FICIUM_AUTH = "ficium-auth"
IDP_KEYCLOAK = "keycloak"


class TokenError(Exception):
    """Raised when a token is missing, malformed, expired, or untrusted."""


# An unknown kid forces a refresh (key rotation), but at most this often: otherwise
# every request carrying a made-up kid made portal-api fetch the JWKS again.
_MIN_FORCED_REFRESH_S = 30.0


class _JWKSCache:
    """Fetch-and-cache one issuer's JWKS; refresh when stale, or on an unknown kid
    (rotation) at most every _MIN_FORCED_REFRESH_S. A failed fetch is a TokenError
    (401), never an unhandled error (500)."""

    def __init__(self, url: str, ttl: int) -> None:
        self._url = url
        self._ttl = ttl
        self._keys: dict[str, dict] = {}
        self._fetched_at: float = 0.0

    async def _refresh(self) -> None:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(self._url)
                resp.raise_for_status()
                data = resp.json()
        except (httpx.HTTPError, ValueError) as e:
            log.error("jwks_fetch_failed", url=self._url, error=str(e))
            raise TokenError("Signing keys unavailable.") from e
        # Signing keys only: Keycloak also publishes encryption keys (use = "enc").
        self._keys = {k["kid"]: k for k in data.get("keys", [])
                      if "kid" in k and k.get("use", "sig") == "sig"}
        self._fetched_at = time.monotonic()
        log.info("jwks_refreshed", url=self._url, count=len(self._keys))

    async def get_key(self, kid: str) -> dict:
        age = time.monotonic() - self._fetched_at
        if age > self._ttl or (kid not in self._keys and age > _MIN_FORCED_REFRESH_S):
            await self._refresh()
        if kid not in self._keys:
            # Unknown kid even after refresh → genuinely untrusted.
            raise TokenError("Token signed with an unknown key.")
        return self._keys[kid]


_jwks = _JWKSCache(settings.auth_jwks_url, settings.jwks_cache_ttl)
_keycloak_jwks: _JWKSCache | None = None


def _keycloak_keys() -> _JWKSCache:
    global _keycloak_jwks
    if _keycloak_jwks is None:
        url = settings.keycloak_jwks_url or (
            settings.keycloak_issuer.rstrip("/") + "/protocol/openid-connect/certs")
        _keycloak_jwks = _JWKSCache(url, settings.jwks_cache_ttl)
    return _keycloak_jwks


async def verify_token(token: str, *, allow_keycloak: bool = True) -> dict[str, Any]:
    """
    Verify an access token and return its claims, with "idp" set to the issuer kind.
    Raises TokenError on any failure (caller maps to 401).

    allow_keycloak=False restricts to ficium-auth (the staff admin channel, until staff
    move to realm ficium-staff in ADR 0008 step 3).
    """
    try:
        header = jwt.get_unverified_header(token)
        # Routing only: which issuer's keys to check against. Verified below.
        unverified_iss = jwt.decode(token, options={"verify_signature": False}).get("iss")
    except PyJWTError as e:
        raise TokenError("Malformed token.") from e

    kid = header.get("kid")
    if not kid:
        raise TokenError("Token missing key id.")
    if header.get("alg") != "RS256":
        raise TokenError("Token algorithm not allowed.")

    keycloak = bool(allow_keycloak and settings.keycloak_issuer
                    and unverified_iss == settings.keycloak_issuer)
    if keycloak:
        cache, issuer, audience, idp = (_keycloak_keys(), settings.keycloak_issuer,
                                        settings.keycloak_audience, IDP_KEYCLOAK)
    else:
        cache, issuer, audience, idp = (_jwks, settings.auth_issuer,
                                        settings.auth_audience, IDP_FICIUM_AUTH)

    key = await cache.get_key(kid)
    try:
        claims = jwt.decode(
            token,
            PyJWK(key, algorithm="RS256").key,
            algorithms=["RS256"],
            audience=audience,
            issuer=issuer,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except PyJWTError as e:
        # Expired, bad signature, wrong issuer/audience — all untrusted.
        raise TokenError(str(e)) from e
    claims["idp"] = idp
    return claims
