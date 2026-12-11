# =============================================================================
# ficium-portal-api — Token verification
#
# Verifies RS256 access tokens against the issuer's published JWKS. No shared
# secret. Caches each keyset; refreshes on unknown kid (rotation).
#
# Two issuers while bank logins move to Keycloak (ADR 0008, ficium-identity
# docs/CUTOVER.md):
#   ficium-auth   always trusted (until ADR 0008 step 4 removes it)
#   Keycloak      trusted only when KEYCLOAK_ISSUER is set (bank realm)
#   Keycloak staff realm: only for the admin channel (verify_token(staff=True)),
#                 only when KEYCLOAK_STAFF_ISSUER is set; never for bank requests
# Nothing in the token body is read before its signature is checked. The issuer is
# chosen by the key that signed it (header "kid"): each issuer publishes its own
# keys, and the matching issuer and audience are then enforced on top.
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
IDP_KEYCLOAK_STAFF = "keycloak-staff"


class TokenError(Exception):
    """Raised when a token is missing, malformed, expired, or untrusted."""


class _UnknownKey(TokenError):
    """This issuer does not publish the token's key (another issuer may)."""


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

    def knows(self, kid: str) -> bool:
        """Already holds this key (no fetch)."""
        return kid in self._keys

    async def get_key(self, kid: str) -> dict:
        age = time.monotonic() - self._fetched_at
        if age > self._ttl or (kid not in self._keys and age > _MIN_FORCED_REFRESH_S):
            await self._refresh()
        if kid not in self._keys:
            # Unknown kid even after refresh → not this issuer's key.
            raise _UnknownKey("Token signed with an unknown key.")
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


_staff_jwks: _JWKSCache | None = None


def _staff_keys() -> _JWKSCache:
    """The staff realm's keys, on Keycloak's private address when it is configured."""
    global _staff_jwks
    if _staff_jwks is None:
        issuer = settings.keycloak_staff_issuer.rstrip("/")
        base = settings.keycloak_internal_url.rstrip("/")
        realm_path = issuer[issuer.index("/realms/"):] if "/realms/" in issuer else ""
        root = base + realm_path if base and realm_path else issuer
        url = root + "/protocol/openid-connect/certs"
        _staff_jwks = _JWKSCache(url, settings.jwks_cache_ttl)
    return _staff_jwks


async def verify_token(token: str, *, allow_keycloak: bool = True,
                       staff: bool = False) -> dict[str, Any]:
    """
    Verify an access token and return its claims, with "idp" set to the issuer kind.
    Raises TokenError on any failure (caller maps to 401).

    allow_keycloak=False restricts to ficium-auth.
    staff=True is the admin channel: ficium-auth or the Keycloak STAFF realm, never the
    bank realm (a bank user's token can never act as staff). The staff rules (client,
    passkey, email) are the caller's: see api/internal_admin.py.
    """
    try:
        header = jwt.get_unverified_header(token)   # kid and alg only; the body is not read
    except PyJWTError as e:
        raise TokenError("Malformed token.") from e

    kid = header.get("kid")
    if not kid:
        raise TokenError("Token missing key id.")
    if header.get("alg") != "RS256":
        raise TokenError("Token algorithm not allowed.")

    issuers = [(_jwks, settings.auth_issuer, settings.auth_audience, IDP_FICIUM_AUTH)]
    if staff:
        if settings.keycloak_staff_issuer:
            issuers.append((_staff_keys(), settings.keycloak_staff_issuer.rstrip("/"),
                            settings.keycloak_staff_audience, IDP_KEYCLOAK_STAFF))
    elif allow_keycloak and settings.keycloak_issuer:
        issuers.append((_keycloak_keys(), settings.keycloak_issuer,
                        settings.keycloak_audience, IDP_KEYCLOAK))
    # An issuer that already holds the key goes first, so a valid token never makes
    # portal-api re-fetch the other issuer's keys.
    issuers.sort(key=lambda i: not i[0].knows(kid))

    failure: TokenError | None = None
    for cache, issuer, audience, idp in issuers:
        try:
            key = await cache.get_key(kid)
        except _UnknownKey as e:
            failure = failure or e
            continue
        except TokenError as e:          # this issuer's keys are unavailable; try the other
            failure = e
            continue
        # The key decides the issuer: from here the verdict is final.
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
    raise failure or TokenError("Token signed with an unknown key.")
