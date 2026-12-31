# ruff: noqa: E501
"""One Keycloak realm per bank (ADR 0009): names, derived secrets, the policy floor, the
realm template, and realm creation with clean-up. No network: Keycloak is a fake."""
from __future__ import annotations

import json

import httpx
import pytest

from app.core import realms
from app.core.config import settings
from app.core.identity import IdentityError
from app.core.realms import FLOOR, SecurityPolicy, policy_problems


@pytest.fixture(autouse=True)
def _cfg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "keycloak_issuer", "https://identity-uat.ficium.net/realms/ficium")
    monkeypatch.setattr(settings, "bank_portal_url_template", "https://{slug}.portal-uat.ficium.net")
    monkeypatch.setattr(settings, "keycloak_portal_client_root", "portal-root")
    monkeypatch.setattr(settings, "keycloak_provisioner_root", "prov-root")
    monkeypatch.setattr(settings, "keycloak_smtp_host", "smtp.resend.com")
    monkeypatch.setattr(settings, "keycloak_smtp_password", "pw\"with\\quotes")


# ── names ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("name", "slug"), [("ABSA (MAURITIUS)", "absa"),
                                            ("Bank One Ltd", "bank-one"),
                                            ("The Mauritius Commercial Bank", "commercial-bank")])
def test_suggest_slug(name: str, slug: str) -> None:
    assert realms.suggest_slug(name) == slug


@pytest.mark.parametrize("bad", ["ab", "1bank", "bank-", "b@nk", "a--b", "admin", "x" * 31, ""])
def test_bad_slugs_refused(bad: str) -> None:
    with pytest.raises(ValueError):
        realms.validate_slug(bad)


@pytest.mark.parametrize(("origin", "realm"), [
    ("https://absa.portal-uat.ficium.net", "bank-absa"),
    ("https://ABSA.portal-uat.ficium.net/", "bank-absa"),
    ("https://portal-uat.ficium.net", None),             # the shared address
    ("https://absa.portal-uat.ficium.net.evil.com", None),
    ("https://evil.com/absa.portal-uat.ficium.net", None),
    ("https://a.b.portal-uat.ficium.net", None),          # not a valid slug
    ("https://admin.portal-uat.ficium.net", None),        # reserved
    ("", None),
])
def test_realm_for_origin(origin: str, realm: str | None) -> None:
    assert realms.realm_for_origin(origin) == realm


def test_bank_realm_of_issuer_only_trusts_ficiums_keycloak() -> None:
    kc = "https://identity-uat.ficium.net/realms/"
    assert realms.bank_realm_of_issuer(kc + "bank-absa") == "bank-absa"
    assert realms.bank_realm_of_issuer("https://evil.example/realms/bank-absa") is None
    assert realms.bank_realm_of_issuer("https://identity-uat.ficium.net/realms/ficium") is None


def test_secrets_are_derived_per_realm_and_need_a_root() -> None:
    a = realms.derive_secret("root", "bank-absa")
    assert a == realms.derive_secret("root", "bank-absa")
    assert a != realms.derive_secret("root", "bank-mcb")
    assert len(a) == 64
    with pytest.raises(IdentityError):
        realms.derive_secret("", "bank-absa")


# ── policy: a bank may only tighten Ficium's floor ────────────────────────────

def test_floor_is_allowed() -> None:
    assert policy_problems(FLOOR) == []


@pytest.mark.parametrize("weaker", [
    {"password_min_length": 8}, {"password_history": 2}, {"lockout_after_failures": 20},
    {"idle_timeout_minutes": 60}, {"max_session_hours": 24}, {"second_factor": "none"},
    {"idle_timeout_minutes": 30, "max_session_hours": 0},
])
def test_weaker_than_the_floor_is_refused(weaker: dict) -> None:
    assert policy_problems(SecurityPolicy.from_dict({**FLOOR.to_dict(), **weaker}))


def test_stricter_policy_maps_to_keycloak() -> None:
    p = SecurityPolicy(password_min_length=16, require_upper=True, require_digit=True,
                       require_special=True, password_history=10, password_expiry_days=90,
                       lockout_after_failures=3, second_factor="passkey",
                       idle_timeout_minutes=10, max_session_hours=8)
    assert policy_problems(p) == []
    s = realms.realm_settings(p)
    assert s["passwordPolicy"] == ("length(16) and maxLength(128) and notUsername and notEmail and "
                                   "passwordHistory(10) and upperCase(1) and digits(1) and "
                                   "specialChars(1) and forceExpiredPasswordChange(90)")
    assert (s["failureFactor"], s["ssoSessionIdleTimeout"], s["ssoSessionMaxLifespan"],
            s["browserFlow"]) == (3, 600, 28800, "bank browser passkey")
    assert realms.default_required_action(p) == "webauthn-register"


def test_every_second_factor_has_a_flow_in_the_template() -> None:
    rep = realms.realm_representation("absa", "ABSA", "iid-1")
    aliases = {f["alias"] for f in rep["authenticationFlows"]}
    for f in realms.SECOND_FACTORS:
        assert realms.realm_settings(SecurityPolicy(second_factor=f))["browserFlow"] in aliases


def test_realm_representation_fills_the_template() -> None:
    rep = realms.realm_representation("absa", "ABSA (MAURITIUS)", "iid-1")
    raw = json.dumps(rep)
    assert "{{" not in raw
    assert rep["realm"] == "bank-absa" and rep["displayName"] == "ABSA (MAURITIUS)"
    portal = next(c for c in rep["clients"] if c["clientId"] == "ficium-portal")
    assert portal["redirectUris"] == ["https://absa.portal-uat.ficium.net/auth/callback"]
    assert portal["secret"] == realms.derive_secret("portal-root", "bank-absa")
    prov = next(c for c in rep["clients"] if c["clientId"] == "ficium-provisioner")
    assert prov["secret"] == realms.derive_secret("prov-root", "bank-absa")
    assert rep["smtpServer"]["password"] == "pw\"with\\quotes"      # JSON-escaped correctly
    assert rep["attributes"]["ficium.institution_id"] == "iid-1"
    assert rep["registrationAllowed"] is False and rep["bruteForceProtected"] is True
    assert rep["browserFlow"] == "bank browser"


# ── RealmAdmin against a fake Keycloak ────────────────────────────────────────

class FakeKeycloak:
    def __init__(self, *, existing: dict[str, str] | None = None, fail_roles: bool = False,
                 hidden: bool = False, refuse_create: bool = False) -> None:
        # hidden: like the real Keycloak, a realm this client did not create answers 403
        self.hidden, self.refuse_create, self.created_here = hidden, refuse_create, set()
        self.realms: dict[str, dict] = {k: {"attributes": {"ficium.institution_id": v}}
                                        for k, v in (existing or {}).items()}
        self.fail_roles = fail_roles
        self.calls: list[tuple[str, str]] = []
        self.reset_flow: list[dict] | None = None       # the steps of RESET_FLOW

    def _flows(self, m: str, rest: list[str], req: httpx.Request) -> httpx.Response:
        steps, body = self.reset_flow, json.loads(req.content or b"{}")
        if rest == ["flows"] and m == "GET":
            return httpx.Response(200, json=[{"id": "f1", "alias": realms.RESET_FLOW}] if steps is not None else [])
        if rest == ["flows"] and m == "POST":
            self.reset_flow = []
        elif m == "DELETE":
            self.reset_flow = None
        elif steps is None:
            return httpx.Response(404)
        elif rest[-1] == "execution":
            steps.append({"id": f"e{len(steps)}", "providerId": body["provider"], "requirement": "DISABLED"})
        elif rest[-1] == "config":
            next(e for e in steps if e["id"] == rest[-2])["authenticationConfig"] = body["config"]
        elif m == "PUT":
            next(e for e in steps if e["id"] == body["id"]).update(body)
        else:
            return httpx.Response(200, json=steps)
        return httpx.Response(204)

    def handler(self, req: httpx.Request) -> httpx.Response:
        path, m = req.url.path, req.method
        self.calls.append((m, path))
        if path.endswith("/protocol/openid-connect/token"):
            return httpx.Response(200, json={"access_token": "t", "expires_in": 60})
        tail = path.split("/admin/realms")[1].strip("/") if "/admin/realms" in path else ""
        parts = tail.split("/") if tail else []
        if m == "POST" and not parts:
            if self.refuse_create:
                return httpx.Response(403)
            body = json.loads(req.content)
            if body["realm"] in self.realms:
                return httpx.Response(409)
            self.realms[body["realm"]] = body
            self.created_here.add(body["realm"])
            return httpx.Response(201)
        realm = parts[0] if parts else ""
        if m == "DELETE" and len(parts) == 1:
            self.realms.pop(realm, None)
            return httpx.Response(204)
        if self.hidden and realm not in self.created_here:
            return httpx.Response(403)
        if realm not in self.realms:
            return httpx.Response(404)
        if parts[1:2] == ["authentication"] and parts[2] in ("flows", "executions"):
            return self._flows(m, parts[2:], req)
        if m == "GET" and len(parts) == 1:
            return httpx.Response(200, json=self.realms[realm])
        if m == "GET" and parts[1:] == ["clients"]:
            return httpx.Response(200, json=[{"id": req.url.params["clientId"] + "-id"}])
        if path.endswith("/service-account-user"):
            return httpx.Response(200, json={"id": "sa-1"})
        if m == "GET" and path.endswith("/roles"):
            return httpx.Response(200, json=[{"name": n, "id": n} for n in
                                             ("manage-users", "view-users", "view-events", "x")])
        if m == "POST" and "/scope-mappings/" in path:
            return httpx.Response(204)
        if m == "POST" and "/role-mappings/" in path:
            return httpx.Response(500 if self.fail_roles else 204)
        if m == "PUT" and len(parts) == 1:
            self.realms[realm].update(json.loads(req.content))
            return httpx.Response(204)
        return httpx.Response(404)


def _admin(fake: FakeKeycloak) -> realms.RealmAdmin:
    return realms.RealmAdmin("http://kc.internal:8080", "ficium-realm-admin", "s",
                             http=httpx.Client(transport=httpx.MockTransport(fake.handler)))


def test_create_bank_realm_and_grant_the_provisioner() -> None:
    fake = FakeKeycloak()
    assert _admin(fake).create_bank_realm("absa", "ABSA", "iid-1") == "bank-absa"
    assert "bank-absa" in fake.realms
    grant = "/admin/realms/bank-absa/users/sa-1/role-mappings/clients/realm-management-id"
    assert ("POST", grant) in fake.calls
    # full scope is off: the roles must be in the token's scope too, or user creation is 403
    scope = ("/admin/realms/bank-absa/clients/ficium-provisioner-id"
             "/scope-mappings/clients/realm-management-id")
    assert ("POST", scope) in fake.calls


def test_create_is_idempotent_for_the_same_bank() -> None:
    fake = FakeKeycloak(existing={"bank-absa": "iid-1"})
    assert _admin(fake).create_bank_realm("absa", "ABSA", "iid-1") == "bank-absa"


def test_an_address_owned_by_another_bank_is_refused() -> None:
    fake = FakeKeycloak(existing={"bank-absa": "someone-else"})
    with pytest.raises(IdentityError) as e:
        _admin(fake).create_bank_realm("absa", "ABSA", "iid-1")
    assert e.value.code == "realm_taken"


def test_a_new_address_is_created_when_keycloak_hides_unknown_realms() -> None:
    # 21 Dec 2026: create-realm alone gets 403 for a realm it cannot see, which read as "taken".
    fake = FakeKeycloak(hidden=True)
    assert _admin(fake).create_bank_realm("absa", "ABSA", "iid-1") == "bank-absa"
    assert "bank-absa" in fake.realms


def test_a_hidden_existing_realm_is_another_banks() -> None:
    fake = FakeKeycloak(existing={"bank-absa": "iid-1"}, hidden=True)
    with pytest.raises(IdentityError) as e:
        _admin(fake).create_bank_realm("absa", "ABSA", "iid-2")
    assert e.value.code == "realm_taken"


def test_no_create_right_is_a_config_error_not_taken() -> None:
    with pytest.raises(IdentityError) as e:
        _admin(FakeKeycloak(refuse_create=True)).create_bank_realm("absa", "ABSA", "iid-1")
    assert e.value.code == "identity_unauthorised"


def test_a_failed_setup_deletes_the_new_realm() -> None:
    fake = FakeKeycloak(fail_roles=True)
    with pytest.raises(IdentityError):
        _admin(fake).create_bank_realm("absa", "ABSA", "iid-1")
    assert "bank-absa" not in fake.realms       # nothing half-made is left


def test_apply_policy_sets_the_realm() -> None:
    fake = FakeKeycloak(existing={"bank-absa": "iid-1"})
    p = SecurityPolicy(password_min_length=14, second_factor="either", idle_timeout_minutes=15)
    _admin(fake).apply_policy("bank-absa", p)
    assert fake.realms["bank-absa"]["passwordPolicy"].startswith("length(14)")
    assert fake.realms["bank-absa"]["browserFlow"] == "bank browser either"
    assert fake.realms["bank-absa"]["ssoSessionIdleTimeout"] == 900


def test_a_forgotten_password_leaves_the_second_factor_alone() -> None:
    # 30 Dec 2026: Keycloak's own flow had the person set up a new authenticator from the email alone.
    rep = realms.realm_representation("absa", "ABSA", "iid-1")
    flow = next(f for f in rep["authenticationFlows"] if f["alias"] == rep["resetCredentialsFlow"])
    assert [(e["authenticator"], e["requirement"]) for e in flow["authenticationExecutions"]] == [
        ("reset-credentials-choose-user", "REQUIRED"), ("reset-credential-email", "REQUIRED"),
        ("reset-password", "REQUIRED")]
    config = {c["alias"]: c["config"] for c in rep["authenticatorConfig"]}
    # and signing in after it takes the password and the second factor, as always
    assert config[flow["authenticationExecutions"][1]["authenticatorConfig"]] == {"force-login": "true"}


@pytest.mark.parametrize("left", [None, [], [{"id": "e0", "providerId": "reset-otp", "requirement": "REQUIRED"}]])
def test_a_bank_from_before_gets_the_same_reset(left: list[dict] | None) -> None:
    fake = FakeKeycloak(existing={"bank-absa": "iid-1"})
    fake.reset_flow = left                              # none, or half-made by an earlier try
    admin = _admin(fake)
    admin.apply_policy("bank-absa", SecurityPolicy())
    assert fake.realms["bank-absa"]["resetCredentialsFlow"] == realms.RESET_FLOW
    assert [(e["providerId"], e["requirement"], e.get("authenticationConfig")) for e in fake.reset_flow or []] == [
        ("reset-credentials-choose-user", "REQUIRED", None),
        ("reset-credential-email", "REQUIRED", {"force-login": "true"}),
        ("reset-password", "REQUIRED", None)]
    assert admin.current_settings("bank-absa") == realms.realm_settings(SecurityPolicy())
    fake.calls.clear()
    admin.apply_policy("bank-absa", SecurityPolicy())
    assert not [c for c in fake.calls if "flows" in c[1] and c[0] != "GET"], "nothing to build twice"


def test_only_bank_realms_can_be_deleted() -> None:
    with pytest.raises(ValueError):
        _admin(FakeKeycloak()).delete("ficium-staff")

