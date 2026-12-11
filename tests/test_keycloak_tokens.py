"""Keycloak as a second token issuer (ADR 0008; ficium-identity docs/CUTOVER.md).

Real RS256 tokens signed with throwaway keys; each issuer's JWKS cache is preloaded,
so nothing goes to the network.
"""
from __future__ import annotations

import contextlib
import time
import uuid
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from jwt.algorithms import RSAAlgorithm

from app import deps
from app.core import member_context, security
from app.core.config import settings

KC_ISS = "https://auth-uat.ficium.test/realms/ficium"
SUB = str(uuid.uuid4())
IID = str(uuid.uuid4())


def _key(kid: str) -> tuple[Any, dict]:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = RSAAlgorithm.to_jwk(priv.public_key(), as_dict=True)
    jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
    return priv, jwk


AUTH_PRIV, AUTH_JWK = _key("auth-1")
KC_PRIV, KC_JWK = _key("kc-1")


def _token(priv: Any, kid: str, **claims: Any) -> str:
    now = int(time.time())
    body = {"iat": now, "exp": now + 300, "sub": SUB, **claims}
    return jwt.encode(body, priv, algorithm="RS256", headers={"kid": kid})


def kc_token(**claims: Any) -> str:
    return _token(KC_PRIV, "kc-1", **{"iss": KC_ISS, "aud": "ficium-portal-api",
                                       "email": "a@zz.test", "amr": ["pwd", "otp"], **claims})


def auth_token(**claims: Any) -> str:
    return _token(AUTH_PRIV, "auth-1", **{"iss": settings.auth_issuer,
                                           "aud": settings.auth_audience,
                                           "institution_id": IID, "user_role": "institution_admin",
                                           **claims})


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> Any:
    far = time.monotonic()   # just fetched: within the TTL and the forced-refresh floor
    monkeypatch.setattr(security._jwks, "_keys", {"auth-1": AUTH_JWK})
    monkeypatch.setattr(security._jwks, "_fetched_at", far)
    kc = security._JWKSCache("https://kc.invalid/certs", 3600)
    kc._keys, kc._fetched_at = {"kc-1": KC_JWK}, far
    monkeypatch.setattr(security, "_keycloak_jwks", kc)
    yield


@pytest.fixture
def keycloak_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "keycloak_issuer", KC_ISS)


# ── verify_token ──────────────────────────────────────────────────────────────

async def test_ficium_auth_tokens_work_as_before() -> None:
    claims = await security.verify_token(auth_token())
    assert claims["idp"] == "ficium-auth" and claims["institution_id"] == IID


async def test_keycloak_tokens_are_refused_while_switched_off() -> None:
    assert settings.keycloak_issuer == ""
    with pytest.raises(security.TokenError):
        await security.verify_token(kc_token())


async def test_keycloak_token_accepted_when_switched_on(keycloak_on: None) -> None:
    claims = await security.verify_token(kc_token())
    assert claims["idp"] == "keycloak" and claims["sub"] == SUB


@pytest.mark.parametrize("bad", [
    {"aud": "ficium-admin-api"},                                   # token for another API
    {"iss": "https://auth-uat.ficium.test/realms/ficium-staff"},   # another realm
    {"exp": int(time.time()) - 10},                                # expired
])
async def test_keycloak_token_checks(keycloak_on: None, bad: dict) -> None:
    with pytest.raises(security.TokenError):
        await security.verify_token(kc_token(**bad))


async def test_keycloak_key_cannot_sign_a_ficium_auth_token(keycloak_on: None) -> None:
    forged = _token(KC_PRIV, "kc-1", iss=settings.auth_issuer, aud=settings.auth_audience,
                    institution_id=IID, user_role="super_admin")
    with pytest.raises(security.TokenError):
        await security.verify_token(forged)


async def test_idp_claim_in_a_token_is_ignored(keycloak_on: None) -> None:
    claims = await security.verify_token(auth_token(idp="keycloak"))
    assert claims["idp"] == "ficium-auth"


async def test_symmetric_algorithm_refused(keycloak_on: None) -> None:
    hs = jwt.encode({"iss": KC_ISS, "aud": "ficium-portal-api", "sub": SUB,
                     "iat": int(time.time()), "exp": int(time.time()) + 300},
                    "secret", algorithm="HS256", headers={"kid": "kc-1"})
    with pytest.raises(security.TokenError):
        await security.verify_token(hs)


async def test_staff_channel_never_accepts_keycloak(keycloak_on: None) -> None:
    with pytest.raises(security.TokenError):
        await security.verify_token(kc_token(), allow_keycloak=False)


async def test_subject_is_required(keycloak_on: None) -> None:
    now = int(time.time())
    no_sub = jwt.encode({"iss": KC_ISS, "aud": "ficium-portal-api", "iat": now, "exp": now + 60},
                        KC_PRIV, algorithm="RS256", headers={"kid": "kc-1"})
    with pytest.raises(security.TokenError):
        await security.verify_token(no_sub)


# ── member_claims: bank, role and permissions come from the database ─────────

class _Conn:
    def __init__(self, rows: list[dict]) -> None:
        self.rows, self.params = rows, None

    def execute(self, _stmt: Any, params: dict) -> Any:
        self.params = params
        rows = self.rows
        return type("R", (), {"mappings": lambda s: type("M", (), {"all": lambda s2: rows})()})()


def _db(monkeypatch: pytest.MonkeyPatch, rows: list[dict]) -> _Conn:
    conn = _Conn(rows)

    @contextlib.contextmanager
    def session():  # noqa: ANN202
        yield conn
    monkeypatch.setattr(member_context, "service_session", session)
    return conn


def _row(admin: bool, modules: list[str] | None = None) -> dict:
    return {"member_id": "m-1", "institution_id": IID, "is_admin": admin,
            "modules": modules if modules is not None else ["inst:documents"]}


def test_bank_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _db(monkeypatch, [_row(True)])
    c = member_context.member_claims({"sub": SUB, "idp": "keycloak"})
    assert conn.params == {"sub": SUB}
    assert (c["institution_id"], c["member_id"], c["user_role"], c["module_permissions"],
            c["role"]) == (IID, "m-1", "institution_admin", ["inst:documents"], "authenticated")


def test_other_members_get_module_access_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _db(monkeypatch, [_row(False, [])])
    c = member_context.member_claims({"sub": SUB})
    assert c["user_role"] == "member" and c["module_permissions"] == []


def test_claims_in_the_token_cannot_choose_bank_or_role(monkeypatch: pytest.MonkeyPatch) -> None:
    _db(monkeypatch, [_row(False)])
    c = member_context.member_claims({"sub": SUB, "institution_id": str(uuid.uuid4()),
                                      "user_role": "super_admin", "module_permissions": ["*"]})
    assert c["institution_id"] == IID and c["user_role"] == "member"
    assert c["module_permissions"] == ["inst:documents"]


@pytest.mark.parametrize("rows", [[], [_row(True), _row(False)]])
def test_no_membership_or_ambiguous_is_refused(monkeypatch: pytest.MonkeyPatch,
                                                rows: list[dict]) -> None:
    _db(monkeypatch, rows)
    with pytest.raises(member_context.NotAMember):
        member_context.member_claims({"sub": SUB})


# ── deps: the request path ────────────────────────────────────────────────────

async def test_request_with_keycloak_token_gets_bank_context(
        keycloak_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _db(monkeypatch, [_row(True)])
    c = await deps.current_claims(f"Bearer {kc_token()}")
    assert c["institution_id"] == IID and c["user_role"] == "institution_admin"


async def test_request_from_a_non_member_is_403(
        keycloak_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _db(monkeypatch, [])
    with pytest.raises(HTTPException) as e:
        await deps.current_claims(f"Bearer {kc_token()}")
    assert e.value.status_code == 403


async def test_ficium_auth_request_never_touches_the_member_lookup(
        keycloak_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_c: dict) -> dict:
        raise AssertionError("member lookup must not run for ficium-auth tokens")
    monkeypatch.setattr(deps, "member_claims", boom)
    c = await deps.current_claims(f"Bearer {auth_token()}")
    assert c["institution_id"] == IID and c["idp"] == "ficium-auth"


# ── JWKS refresh (unknown kid) ────────────────────────────────────────────────

async def test_unknown_kid_does_not_refetch_on_every_request(
        monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def refresh(self: Any) -> None:
        nonlocal calls
        calls += 1
    monkeypatch.setattr(security._JWKSCache, "_refresh", refresh)
    for _ in range(20):
        with pytest.raises(security.TokenError):
            await security.verify_token(_token(AUTH_PRIV, f"made-up-{_}", iss=settings.auth_issuer,
                                               aud=settings.auth_audience))
    assert calls == 0   # keys were fetched moments ago: a made-up kid is simply unknown


async def test_rotation_still_picks_up_a_new_key(monkeypatch: pytest.MonkeyPatch) -> None:
    new_priv, new_jwk = _key("auth-2")

    async def refresh(self: Any) -> None:
        self._keys = {"auth-1": AUTH_JWK, "auth-2": new_jwk}
        self._fetched_at = time.monotonic()
    monkeypatch.setattr(security._JWKSCache, "_refresh", refresh)
    monkeypatch.setattr(security._jwks, "_fetched_at", time.monotonic() - 60)  # past the floor
    tok = _token(new_priv, "auth-2", iss=settings.auth_issuer, aud=settings.auth_audience)
    assert (await security.verify_token(tok))["sub"] == SUB


async def test_key_fetch_failure_is_401_not_500(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    class Down:
        async def __aenter__(self) -> Down:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def get(self, _url: str) -> Any:
            raise httpx.ConnectError("down")
    monkeypatch.setattr(security.httpx, "AsyncClient", lambda **_: Down())
    monkeypatch.setattr(security._jwks, "_fetched_at", time.monotonic() - 100_000)  # stale
    with pytest.raises(security.TokenError, match="unavailable"):
        await security.verify_token(auth_token())


# ── Issuer chosen by the signing key, never by the unverified body ───────────

async def test_keycloak_token_does_not_refetch_ficium_auth_keys(
        keycloak_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def refresh(self: Any) -> None:
        nonlocal calls
        calls += 1
    monkeypatch.setattr(security._JWKSCache, "_refresh", refresh)
    monkeypatch.setattr(security._jwks, "_fetched_at", time.monotonic() - 60)  # past the floor
    assert (await security.verify_token(kc_token()))["idp"] == "keycloak"
    assert calls == 0   # Keycloak already holds kc-1: ficium-auth is never asked


async def test_one_issuer_down_does_not_block_the_other(
        keycloak_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(self: Any) -> None:
        raise security.TokenError("Signing keys unavailable.")
    monkeypatch.setattr(security._JWKSCache, "_refresh", down)
    monkeypatch.setattr(security._jwks, "_fetched_at", time.monotonic() - 100_000)  # stale
    assert (await security.verify_token(kc_token()))["idp"] == "keycloak"


async def test_claimed_issuer_cannot_pick_the_keys(keycloak_on: None) -> None:
    # Body claims Keycloak, but the key is ficium-auth's: checked as a ficium-auth token,
    # so the Keycloak issuer is refused.
    tok = _token(AUTH_PRIV, "auth-1", iss=KC_ISS, aud="ficium-portal-api")
    with pytest.raises(security.TokenError):
        await security.verify_token(tok)


def test_no_unverified_decode_of_the_token_body() -> None:
    import inspect
    src = inspect.getsource(security)
    assert "verify_signature" not in src


# ── Staff realm: admin channel only (ADR 0008 step 3) ─────────────────────────

STAFF_ISS = "https://auth-uat.ficium.test/realms/ficium-staff"
STAFF_PRIV, STAFF_JWK = _key("staff-1")


def staff_token(**claims: Any) -> str:
    base = {"iss": STAFF_ISS, "aud": "ficium-admin-portal-api", "azp": "ficium-admin-portal",
            "email": "kj@ficium.net", "email_verified": True, "amr": ["pwd", "hwk"]}
    return _token(STAFF_PRIV, "staff-1", **{**base, **claims})


@pytest.fixture
def staff_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "keycloak_staff_issuer", STAFF_ISS)
    st = security._JWKSCache("https://kc.invalid/staff/certs", 3600)
    st._keys, st._fetched_at = {"staff-1": STAFF_JWK}, time.monotonic()
    monkeypatch.setattr(security, "_staff_jwks", st)


async def test_staff_channel_accepts_a_staff_realm_token(staff_on: None) -> None:
    claims = await security.verify_token(staff_token(), staff=True)
    assert claims["idp"] == security.IDP_KEYCLOAK_STAFF and claims["azp"] == "ficium-admin-portal"


async def test_staff_channel_never_trusts_the_bank_realm(staff_on: None, keycloak_on: None) -> None:
    with pytest.raises(security.TokenError):
        await security.verify_token(kc_token(), staff=True)


async def test_bank_requests_never_trust_the_staff_realm(staff_on: None, keycloak_on: None) -> None:
    with pytest.raises(security.TokenError):
        await security.verify_token(staff_token())


async def test_staff_token_for_another_api_is_refused(staff_on: None) -> None:
    with pytest.raises(security.TokenError):
        await security.verify_token(staff_token(aud="ficium-admin-app-api"), staff=True)


async def test_staff_realm_off_means_ficium_auth_only() -> None:
    with pytest.raises(security.TokenError):
        await security.verify_token(staff_token(), staff=True)
    assert (await security.verify_token(auth_token(), staff=True))["idp"] == "ficium-auth"


def test_staff_keys_use_the_private_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "keycloak_staff_issuer",
                        "https://identity-uat.ficium.net/realms/ficium-staff")
    monkeypatch.setattr(settings, "keycloak_internal_url", "http://ficium-identity.railway.internal:8080")
    monkeypatch.setattr(security, "_staff_jwks", None)
    assert security._staff_keys()._url == (
        "http://ficium-identity.railway.internal:8080/realms/ficium-staff/protocol/openid-connect/certs")


# ── second factor (amr "otp", realm flow "bank browser") ──────────────────────

@pytest.mark.parametrize("amr", [["pwd"], [], None, "otp"])
async def test_keycloak_token_without_the_code_is_401(
        keycloak_on: None, monkeypatch: pytest.MonkeyPatch, amr: Any) -> None:
    lookups: list[dict] = []
    monkeypatch.setattr(deps, "member_claims", lambda c: lookups.append(c) or c)
    with pytest.raises(HTTPException) as e:
        await deps.current_claims(f"Bearer {kc_token(amr=amr)}")
    assert e.value.status_code == 401 and e.value.detail == "mfa_required"
    assert lookups == []          # refused before the bank database is read


async def test_ficium_auth_tokens_are_not_held_to_amr() -> None:
    c = await deps.current_claims(f"Bearer {auth_token()}")
    assert c["idp"] == "ficium-auth"
