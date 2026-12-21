# =============================================================================
# ficium-portal-api — Token verification
#
# Verifies RS256 access tokens against the issuer's published JWKS. No shared
# secret. Caches each keyset; refreshes on unknown kid (rotation).
#
# Keycloak is the only issuer (ADR 0008; ficium-auth retired 11 Dec 2026):
#   bank realm    every user request (KEYCLOAK_ISSUER; empty = nothing accepted)
#   staff realm   only the admin channel (verify_token(staff=True)), never bank requests
# Nothing in the token body is read before its signature is checked; the realm's own
# issuer and audience are then enforced on top.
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
from .realms import BANK_REALM_PREFIX, bank_realm_of_issuer, issuer_for_realm

log = structlog.get_logger()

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

    async def get_key(self, kid: str) -> dict:
        age = time.monotonic() - self._fetched_at
        if age > self._ttl or (kid not in self._keys and age > _MIN_FORCED_REFRESH_S):
            await self._refresh()
        if kid not in self._keys:
            # Unknown kid even after refresh → not this issuer's key.
            raise _UnknownKey("Token signed with an unknown key.")
        return self._keys[kid]


_keycloak_jwks: _JWKSCache | None = None


def _keycloak_keys() -> _JWKSCache:
    global _keycloak_jwks
    if _keycloak_jwks is None:
        url = settings.keycloak_jwks_url or (
            settings.keycloak_issuer.rstrip("/") + "/protocol/openid-connect/certs")
        _keycloak_jwks = _JWKSCache(url, settings.jwks_cache_ttl)
    return _keycloak_jwks


# One cache per bank realm (ADR 0009), fetched on Keycloak's private address. Bounded: an
# issuer is only cached once it names a bank realm on Ficium's own Keycloak.
_bank_jwks: dict[str, _JWKSCache] = {}
_MAX_BANK_REALMS = 2000


def _bank_keys(realm: str) -> _JWKSCache:
    if not realm.startswith(BANK_REALM_PREFIX):
        raise TokenError("Unknown realm.")
    cache = _bank_jwks.get(realm)
    if cache is None:
        if len(_bank_jwks) >= _MAX_BANK_REALMS:
            raise TokenError("Too many realms.")
        base = settings.keycloak_internal_url.rstrip("/")
        root = f"{base}/realms/{realm}" if base else issuer_for_realm(realm)
        cache = _bank_jwks[realm] = _JWKSCache(root + "/protocol/openid-connect/certs",
                                               settings.jwks_cache_ttl)
    return cache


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


async def verify_token(token: str, *, staff: bool = False,
                       bank_realm: str | None = None) -> dict[str, Any]:
    """
    Verify an access token and return its claims, with "idp" set to the realm kind.
    Raises TokenError on any failure (caller maps to 401).

    staff=False: a bank realm: bank_realm (from the request's portal address, ADR 0009),
    else the legacy shared realm. staff=True (admin channel): the staff realm only, so
    a bank user's token can never act as staff. The staff rules (client, passkey, email)
    are the caller's: see api/internal_admin.py.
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

    if staff:
        if not settings.keycloak_staff_issuer:
            raise TokenError("Staff sign-in is not configured.")
        cache, issuer, audience, idp = (_staff_keys(), settings.keycloak_staff_issuer.rstrip("/"),
                                        settings.keycloak_staff_audience, IDP_KEYCLOAK_STAFF)
    else:
        if not settings.keycloak_issuer:
            raise TokenError("Sign-in is not configured.")
        # Which realm: the bank's own (ADR 0009), named by the portal address the request
        # comes from (realm_for_origin), or the legacy shared realm. The token body is never
        # read before its signature is checked; jwt.decode then requires that realm's exact
        # issuer, and member_context requires it to be the member's own bank's realm.
        if bank_realm:
            cache, issuer = _bank_keys(bank_realm), issuer_for_realm(bank_realm)
        else:
            cache, issuer = _keycloak_keys(), settings.keycloak_issuer
        audience, idp = settings.keycloak_audience, IDP_KEYCLOAK

    key = await cache.get_key(kid)       # TokenError: unknown key or keys unavailable
    try:
        claims = jwt.decode(
            token,
            PyJWK(key, algorithm="RS256").key,
            algorithms=["RS256"],
            audience=audience,
            issuer=issuer,
            leeway=settings.jwt_leeway_seconds,
            options={"require": ["exp", "iat", "iss", "aud", "sub"], "verify_iat": False},
        )
    except PyJWTError as e:
        # Expired, bad signature, wrong issuer/audience — all untrusted.
        raise TokenError(str(e)) from e
    # Issued-at is bounded by hand: Keycloak's clock can run ahead of ours by more than the
    # expiry leeway, and a slightly-future iat carries no risk (exp still limits the token).
    iat = claims.get("iat")
    if not isinstance(iat, (int, float)) or iat > time.time() + settings.jwt_max_future_iat_seconds:
        raise TokenError("The token is not yet valid (iat)")
    claims["idp"] = idp
    if not staff:
        # The realm the token came from; None = the legacy shared realm `ficium`.
        claims["realm"] = bank_realm_of_issuer(str(claims.get("iss", "")))
    return claims
