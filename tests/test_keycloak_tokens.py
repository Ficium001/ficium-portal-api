"""Keycloak is the only token issuer (ADR 0008; ficium-auth retired 11 Dec 2026).

Real RS256 tokens signed with throwaway keys; each realm's JWKS cache is preloaded,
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


OLD_PRIV, _ = _key("auth-1")          # a retired ficium-auth key: never trusted
KC_PRIV, KC_JWK = _key("kc-1")


def _token(priv: Any, kid: str, **claims: Any) -> str:
    now = int(time.time())
    body = {"iat": now, "exp": now + 300, "sub": SUB, **claims}
    return jwt.encode(body, priv, algorithm="RS256", headers={"kid": kid})


def kc_token(**claims: Any) -> str:
    return _token(KC_PRIV, "kc-1", **{"iss": KC_ISS, "aud": "ficium-portal-api",
                                       "email": "a@zz.test", "amr": ["pwd", "otp"], **claims})


def old_ficium_auth_token(**claims: Any) -> str:
    return _token(OLD_PRIV, "auth-1", **{"iss": "ficium-auth", "aud": "authenticated",
                                          "institution_id": IID, "user_role": "institution_admin",
                                          **claims})


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> Any:
    kc = security._JWKSCache("https://kc.invalid/certs", 3600)
    kc._keys, kc._fetched_at = {"kc-1": KC_JWK}, time.monotonic()   # just fetched
    monkeypatch.setattr(security, "_keycloak_jwks", kc)
    yield


@pytest.fixture
def keycloak_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "keycloak_issuer", KC_ISS)


# ── verify_token ──────────────────────────────────────────────────────────────

async def test_nothing_is_accepted_until_the_bank_realm_is_configured() -> None:
    assert settings.keycloak_issuer == ""
    with pytest.raises(security.TokenError):
        await security.verify_token(kc_token())


async def test_keycloak_token_accepted(keycloak_on: None) -> None:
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


async def test_a_ficium_auth_token_is_refused(keycloak_on: None) -> None:
    with pytest.raises(security.TokenError):
        await security.verify_token(old_ficium_auth_token())
    with pytest.raises(security.TokenError):
        await security.verify_token(old_ficium_auth_token(), staff=True)


async def test_keycloak_key_cannot_sign_another_issuer(keycloak_on: None) -> None:
    forged = _token(KC_PRIV, "kc-1", iss="ficium-auth", aud="authenticated",
                    institution_id=IID, user_role="super_admin")
    with pytest.raises(security.TokenError):
        await security.verify_token(forged)


async def test_idp_claim_in_a_token_is_ignored(keycloak_on: None) -> None:
    claims = await security.verify_token(kc_token(idp="keycloak-staff"))
    assert claims["idp"] == "keycloak"


async def test_symmetric_algorithm_refused(keycloak_on: None) -> None:
    hs = jwt.encode({"iss": KC_ISS, "aud": "ficium-portal-api", "sub": SUB,
                     "iat": int(time.time()), "exp": int(time.time()) + 300},
                    "secret", algorithm="HS256", headers={"kid": "kc-1"})
    with pytest.raises(security.TokenError):
        await security.verify_token(hs)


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
            "modules": modules if modules is not None else ["inst:documents"],
            "member_role": "viewer", "keycloak_realm": None, "member_name": "Ann",
            "keeps_own_data": False}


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
                                      "user_role": "super_admin", "module_permissions": ["*"],
                                      "member_role": "checker"})
    assert c["institution_id"] == IID and c["user_role"] == "member"
    assert c["module_permissions"] == ["inst:documents"] and c["member_role"] == "viewer"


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
    c = await deps._user_claims(kc_token())
    assert c["institution_id"] == IID and c["user_role"] == "institution_admin"


async def test_request_from_a_non_member_is_403(
        keycloak_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _db(monkeypatch, [])
    with pytest.raises(HTTPException) as e:
        await deps._user_claims(kc_token())
    assert e.value.status_code == 403


# ── JWKS refresh (unknown kid) ────────────────────────────────────────────────

async def test_unknown_kid_does_not_refetch_on_every_request(
        keycloak_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def refresh(self: Any) -> None:
        nonlocal calls
        calls += 1
    monkeypatch.setattr(security._JWKSCache, "_refresh", refresh)
    for i in range(20):
        with pytest.raises(security.TokenError):
            await security.verify_token(_token(KC_PRIV, f"made-up-{i}", iss=KC_ISS,
                                               aud="ficium-portal-api"))
    assert calls == 0   # keys were fetched moments ago: a made-up kid is simply unknown


async def test_rotation_still_picks_up_a_new_key(keycloak_on: None,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    new_priv, new_jwk = _key("kc-2")

    async def refresh(self: Any) -> None:
        self._keys = {"kc-1": KC_JWK, "kc-2": new_jwk}
        self._fetched_at = time.monotonic()
    monkeypatch.setattr(security._JWKSCache, "_refresh", refresh)
    monkeypatch.setattr(security._keycloak_jwks, "_fetched_at", time.monotonic() - 60)
    tok = _token(new_priv, "kc-2", iss=KC_ISS, aud="ficium-portal-api")
    assert (await security.verify_token(tok))["sub"] == SUB


async def test_key_fetch_failure_is_401_not_500(keycloak_on: None,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    class Down:
        async def __aenter__(self) -> Down:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def get(self, _url: str) -> Any:
            raise httpx.ConnectError("down")
    monkeypatch.setattr(security.httpx, "AsyncClient", lambda **_: Down())
    monkeypatch.setattr(security._keycloak_jwks, "_fetched_at", time.monotonic() - 100_000)
    with pytest.raises(security.TokenError, match="unavailable"):
        await security.verify_token(kc_token())


def test_no_unverified_decode_of_the_token_body() -> None:
    import inspect
    src = inspect.getsource(security)
    assert "verify_signature" not in src


# ── Staff realm: admin channel only (ADR 0008 step 3) ─────────────────────────

STAFF_ISS = "https://auth-uat.ficium.test/realms/ficium-staff"
STAFF_PRIV, STAFF_JWK = _key("staff-1")


def staff_token(**claims: Any) -> str:
    base = {"iss": STAFF_ISS, "aud": "ficium-admin-portal-api", "azp": "ficium-admin-portal",
            "email": "kj@ficium.net", "email_verified": True, "amr": ["hwk"]}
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


async def test_staff_realm_off_means_no_staff_actor() -> None:
    with pytest.raises(security.TokenError):
        await security.verify_token(staff_token(), staff=True)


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
        await deps._user_claims(kc_token(amr=amr))
    assert e.value.status_code == 401 and e.value.detail == "mfa_required"
    assert lookups == []          # refused before the bank database is read


# ── Clock skew (14 Dec 2026: Keycloak ahead of portal-api -> "not yet valid (iat)") ──

async def test_token_issued_seconds_in_the_future_is_accepted(keycloak_on: None) -> None:
    now = int(time.time())
    claims = await security.verify_token(kc_token(iat=now + 3, exp=now + 303))
    assert claims["sub"] == SUB


async def test_token_issued_a_minute_in_the_future_is_accepted(keycloak_on: None) -> None:
    # 21 Dec 2026: Keycloak ran ahead by more than the 5 s leeway; staff admin calls all 401'd.
    now = int(time.time())
    claims = await security.verify_token(kc_token(iat=now + 60, exp=now + 360))
    assert claims["sub"] == SUB


async def test_staff_token_issued_a_minute_ahead_is_accepted(
    keycloak_on: None, staff_on: None,
) -> None:
    now = int(time.time())
    claims = await security.verify_token(staff_token(iat=now + 60, exp=now + 360), staff=True)
    assert claims["sub"]


async def test_expiry_still_has_only_the_short_leeway(keycloak_on: None) -> None:
    now = int(time.time())
    with pytest.raises(security.TokenError):
        await security.verify_token(kc_token(iat=now - 400, exp=now - 30))


async def test_token_issued_well_in_the_future_is_refused(keycloak_on: None) -> None:
    now = int(time.time())
    with pytest.raises(security.TokenError):
        await security.verify_token(kc_token(iat=now + 600, exp=now + 900))



# ── One realm per bank (ADR 0009) ─────────────────────────────────────────────

BANK_PRIV, BANK_JWK = _key("bank-absa-1")
BANK_ISS = "https://auth-uat.ficium.test/realms/bank-absa"
ABSA_ORIGIN = "https://absa.portal-uat.ficium.net"


def bank_token(**claims: Any) -> str:
    return _token(BANK_PRIV, "bank-absa-1", **{"iss": BANK_ISS, "aud": "ficium-portal-api",
                                                "amr": ["pwd", "otp"], **claims})


@pytest.fixture
def bank_realm(keycloak_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = security._JWKSCache("https://kc.invalid/realms/bank-absa/certs", 3600)
    cache._keys, cache._fetched_at = {"bank-absa-1": BANK_JWK}, time.monotonic()
    monkeypatch.setattr(security, "_bank_jwks", {"bank-absa": cache})
    monkeypatch.setattr(settings, "bank_portal_url_template", "https://{slug}.portal-uat.ficium.net")


async def test_bank_realm_token_accepted_from_its_own_address(
        bank_realm: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _db(monkeypatch, [{**_row(True), "keycloak_realm": "bank-absa"}])
    c = await deps._user_claims(bank_token(), origin=ABSA_ORIGIN)
    assert c["institution_id"] == IID and c["realm"] == "bank-absa"


async def test_bank_token_from_another_banks_address_is_refused(
        bank_realm: None, monkeypatch: pytest.MonkeyPatch) -> None:
    # Presented at mcb's address: checked against bank-mcb's keys and issuer, so it fails.
    async def no_keys(self: Any) -> None:
        self._keys, self._fetched_at = {}, time.monotonic()   # bank-mcb's keys: not absa's
    monkeypatch.setattr(security._JWKSCache, "_refresh", no_keys)
    with pytest.raises(HTTPException) as e:
        await deps._user_claims(bank_token(),
                                  origin="https://mcb.portal-uat.ficium.net")
    assert e.value.status_code == 401


async def test_bank_token_at_the_shared_address_is_refused(bank_realm: None) -> None:
    with pytest.raises(HTTPException) as e:
        await deps._user_claims(bank_token(), origin="https://portal-uat.ficium.net")
    assert e.value.status_code == 401


async def test_realm_must_be_the_members_own_bank(bank_realm: None,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    # A valid bank-absa login whose member belongs to a bank on another realm: refused.
    _db(monkeypatch, [{**_row(True), "keycloak_realm": "bank-mcb"}])
    with pytest.raises(HTTPException) as e:
        await deps._user_claims(bank_token(), origin=ABSA_ORIGIN)
    assert e.value.status_code == 403


async def test_shared_realm_token_refused_for_a_bank_with_its_own_realm(
        keycloak_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _db(monkeypatch, [{**_row(True), "keycloak_realm": "bank-absa"}])
    with pytest.raises(HTTPException) as e:
        await deps._user_claims(kc_token())
    assert e.value.status_code == 403


async def test_passkey_counts_as_the_second_factor(bank_realm: None,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    _db(monkeypatch, [{**_row(True), "keycloak_realm": "bank-absa"}])
    c = await deps._user_claims(bank_token(amr=['pwd', 'hwk']), origin=ABSA_ORIGIN)
    assert c["realm"] == "bank-absa"
    with pytest.raises(HTTPException) as e:
        await deps._user_claims(bank_token(amr=['pwd']), origin=ABSA_ORIGIN)
    assert e.value.detail == "mfa_required"
