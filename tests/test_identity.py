"""Keycloak user management (core/identity.py, core/identity_sync.py, admin-channel invites)."""
from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from app.core import identity, identity_sync
from app.core.identity import IdentityError, KeycloakDirectory

BASE = "http://ficium-identity.railway.internal:8080"
ADMIN = f"{BASE}/admin/realms/ficium"
UID = "87189d8d-5388-442f-a53b-8b1523b66756"


class FakeKeycloak:
    """Just enough of Keycloak's token + admin API, recording every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.users: dict[str, dict[str, Any]] = {}
        self.creds: dict[str, list[dict[str, str]]] = {}
        self.tokens_issued = 0
        self.email_status = 204
        self.down = False

    def handler(self, req: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        path, q = req.url.path, dict(req.url.params)
        body = json.loads(req.content) if req.content and req.headers.get(
            "content-type", "").startswith("application/json") else None
        self.calls.append((req.method, path, body if body is not None else q))
        if path.endswith("/protocol/openid-connect/token"):
            if req.headers.get("authorization") != httpx.BasicAuth(
                    "ficium-provisioner", "s3cret")._auth_header:
                return httpx.Response(401, json={"error": "unauthorized_client"})
            self.tokens_issued += 1
            return httpx.Response(200, json={"access_token": f"t{self.tokens_issued}",
                                             "expires_in": 300})
        assert req.headers["authorization"].startswith("Bearer t")
        if req.method == "GET" and path == "/admin/realms/ficium/users":
            if "email" in q:
                hits = [u for u in self.users.values() if u["email"] == q["email"]]
                return httpx.Response(200, json=hits)
            first, mx = int(q.get("first", 0)), int(q.get("max", 100))
            return httpx.Response(200, json=list(self.users.values())[first:first + mx])
        if req.method == "POST" and path == "/admin/realms/ficium/users":
            if any(u["email"] == body["email"] for u in self.users.values()):
                return httpx.Response(409, json={"errorMessage": "User exists with same email"})
            uid = f"new-{len(self.users) + 1}"
            self.users[uid] = {"id": uid, "enabled": True, **body}
            return httpx.Response(201, headers={"location": f"{ADMIN}/users/{uid}"})
        parts = path.split("/")
        uid = parts[5] if len(parts) > 5 else ""
        if uid not in self.users:
            return httpx.Response(404)
        if path.endswith("/execute-actions-email"):
            return httpx.Response(self.email_status)
        if path.endswith("/logout"):
            return httpx.Response(204)
        if path.endswith("/credentials") and req.method == "GET":
            return httpx.Response(200, json=self.creds.get(uid, []))
        if "/credentials/" in path and req.method == "DELETE":
            self.creds[uid] = [c for c in self.creds.get(uid, []) if c["id"] != parts[-1]]
            return httpx.Response(204)
        if req.method == "PUT" and path == f"/admin/realms/ficium/users/{uid}":
            if "email" in body and any(u["email"] == body["email"] and k != uid
                                       for k, u in self.users.items()):
                return httpx.Response(409, json={"errorMessage": "User exists with same email"})
            self.users[uid].update(body)
            return httpx.Response(204)
        if req.method == "GET" and path == f"/admin/realms/ficium/users/{uid}":
            return httpx.Response(200, json=self.users[uid])
        return httpx.Response(500)


@pytest.fixture
def kc() -> FakeKeycloak:
    return FakeKeycloak()


def _dir(kc: FakeKeycloak, secret: str = "s3cret") -> KeycloakDirectory:
    return KeycloakDirectory(BASE, "ficium", "ficium-provisioner", secret,
                             http=httpx.Client(transport=httpx.MockTransport(kc.handler)))


# ── the client ───────────────────────────────────────────────────────────────

def test_not_configured_is_a_clear_503() -> None:
    with pytest.raises(IdentityError) as e:
        KeycloakDirectory("", "ficium", "ficium-provisioner", "")
    assert e.value.status == 503 and e.value.code == "identity_not_configured"


def test_creates_a_user_and_reuses_the_token(kc: FakeKeycloak) -> None:
    d = _dir(kc)
    uid, created = d.create_user("a@bank.test", "Ana Banker")
    assert (uid, created) == ("new-1", True)
    assert kc.users["new-1"]["firstName"] == "Ana" and kc.users["new-1"]["lastName"] == "Banker"
    assert kc.users["new-1"]["emailVerified"] is False            # the emailed link proves it
    d.create_user("b@bank.test", "Bo")
    assert kc.tokens_issued == 1                                    # cached across calls


def test_an_existing_email_is_reused_not_duplicated(kc: FakeKeycloak) -> None:
    d = _dir(kc)
    first, _ = d.create_user("a@bank.test", "Ana")
    again, created = d.create_user("a@bank.test", "Ana")
    assert again == first and created is False
    assert len(kc.users) == 1


def test_new_user_email_asks_for_password_authenticator_and_email_check(kc: FakeKeycloak) -> None:
    d = _dir(kc)
    uid, _ = d.create_user("a@bank.test", "Ana")
    d.send_setup_email(uid, new_user=True)
    method, path, body = kc.calls[-1]
    assert (method, path) == ("PUT", f"/admin/realms/ficium/users/{uid}/execute-actions-email")
    assert body == ["VERIFY_EMAIL", "UPDATE_PASSWORD", "CONFIGURE_TOTP"]


def test_reset_keeps_the_authenticator_unless_asked(kc: FakeKeycloak) -> None:
    d = _dir(kc)
    uid, _ = d.create_user("a@bank.test", "Ana")
    kc.creds[uid] = [{"id": "c1", "type": "password"}, {"id": "c2", "type": "otp"}]
    d.send_setup_email(uid)
    assert kc.calls[-1][2] == ["UPDATE_PASSWORD"]
    assert any(c["type"] == "otp" for c in kc.creds[uid])
    d.send_setup_email(uid, reset_otp=True)
    assert kc.calls[-1][2] == ["UPDATE_PASSWORD", "CONFIGURE_TOTP"]
    assert [c["type"] for c in kc.creds[uid]] == ["password"]


def test_email_failure_says_so(kc: FakeKeycloak) -> None:
    d = _dir(kc)
    uid, _ = d.create_user("a@bank.test", "Ana")
    kc.email_status = 500
    with pytest.raises(IdentityError) as e:
        d.send_setup_email(uid, new_user=True)
    assert e.value.code == "email_not_sent"


def test_disabling_also_signs_the_user_out(kc: FakeKeycloak) -> None:
    d = _dir(kc)
    uid, _ = d.create_user("a@bank.test", "Ana")
    d.set_enabled(uid, False)
    assert kc.users[uid]["enabled"] is False
    assert kc.calls[-1][:2] == ("POST", f"/admin/realms/ficium/users/{uid}/logout")
    d.set_enabled(uid, True)
    assert kc.users[uid]["enabled"] is True
    assert kc.calls[-1][0] == "PUT"                                 # no logout on enable


def test_login_state(kc: FakeKeycloak) -> None:
    d = _dir(kc)
    uid, _ = d.create_user("a@bank.test", "Ana")
    kc.creds[uid] = [{"id": "c1", "type": "password"}]
    st = d.login_state(uid)
    assert st.exists and st.enabled and st.password_set and not st.otp_set
    assert d.login_state("missing").exists is False


def test_lists_every_user_across_pages(kc: FakeKeycloak) -> None:
    d = _dir(kc)
    for i in range(5):
        d.create_user(f"u{i}@bank.test", f"U{i}")
    kc.users["new-3"]["enabled"] = False
    got = d.users_by_id(page=2)
    assert len(got) == 5 and got["new-3"]["enabled"] is False
    assert got["new-1"]["email"] == "u0@bank.test" and got["new-1"]["firstName"] == "U0"


def test_wrong_secret_and_outage_are_503s(kc: FakeKeycloak) -> None:
    with pytest.raises(IdentityError) as e:
        _dir(kc, secret="wrong").find_by_email("a@bank.test")
    assert e.value.status == 503 and e.value.code == "identity_unauthorised"
    kc.down = True
    with pytest.raises(IdentityError) as e2:
        _dir(kc).find_by_email("a@bank.test")
    assert e2.value.code == "identity_unavailable"


# ── the reconciler (deactivate / reactivate) ─────────────────────────────────

class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def fetchall(self) -> list[Any]:
        return self._rows


class _Row:
    def __init__(self, uid: str, active: bool, email: str | None = None,
                 full_name: str | None = None) -> None:
        self.uid, self.active = uid, active
        self.realm = None            # the shared realm (no bank has its own here)
        # Default: what the user was created with (see create_user calls), i.e. no change.
        self.email = email
        self.full_name = full_name


def _fake_session(rows: list[_Row]):
    @contextlib.contextmanager
    def cm() -> Iterator[Any]:
        class C:
            n = 0

            def execute(self, *_: Any, **__: Any) -> _Rows:
                # 1st query: members; 2nd: banks with their own realm (none here).
                C.n += 1
                return _Rows(rows if C.n == 1 else [])
        yield C()
    return cm


def test_reconciler_does_nothing_until_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(identity.settings, "keycloak_provisioner_secret", "")
    assert identity_sync.reconcile_once() == {}


def test_reconciler_disables_deactivated_and_enables_reactivated(
        monkeypatch: pytest.MonkeyPatch, kc: FakeKeycloak) -> None:
    d = _dir(kc)
    off, _ = d.create_user("off@bank.test", "Off")
    back, _ = d.create_user("back@bank.test", "Back")
    same, _ = d.create_user("same@bank.test", "Same")
    kc.users[back]["enabled"] = False
    monkeypatch.setattr(identity.settings, "keycloak_internal_url", "http://kc.test")
    monkeypatch.setattr(identity.settings, "keycloak_provisioner_secret", "s")
    monkeypatch.setattr(identity_sync, "directory", lambda *_a: d)
    monkeypatch.setattr(identity_sync, "service_session", _fake_session([
        _Row(off, False, "off@bank.test", "Off"), _Row(back, True, "back@bank.test", "Back"),
        _Row(same, True, "same@bank.test", "Same"),
        _Row("not-in-keycloak", False),                           # not in Keycloak: left alone
    ]))
    assert identity_sync.reconcile_once() == dict(disabled=1, enabled=1, profile=0, failed=0,
                                                  policy=0)
    assert kc.users[off]["enabled"] is False and kc.users[back]["enabled"] is True
    assert ("POST", f"/admin/realms/ficium/users/{off}/logout", {}) in kc.calls
    # Second run: nothing left to change.
    assert identity_sync.reconcile_once() == dict(disabled=0, enabled=0, profile=0, failed=0,
                                                  policy=0)


# ── the reconciler (email / name changes) ────────────────────────────────────

def _on(monkeypatch: pytest.MonkeyPatch, d: KeycloakDirectory, rows: list[_Row]) -> None:
    monkeypatch.setattr(identity.settings, "keycloak_internal_url", "http://kc.test")
    monkeypatch.setattr(identity.settings, "keycloak_provisioner_secret", "s")
    monkeypatch.setattr(identity_sync, "directory", lambda *_a: d)
    monkeypatch.setattr(identity_sync, "service_session", _fake_session(rows))


def test_an_approved_email_change_reaches_keycloak_must_be_verified_and_ends_sessions(
        monkeypatch: pytest.MonkeyPatch, kc: FakeKeycloak) -> None:
    d = _dir(kc)
    uid, _ = d.create_user("old@bank.test", "Asha Patel")
    kc.users[uid]["requiredActions"] = ["CONFIGURE_TOTP"]
    _on(monkeypatch, d, [_Row(uid, True, "new@bank.test", "Asha Patel")])
    assert identity_sync.reconcile_once()["profile"] == 1
    u = kc.users[uid]
    assert u["email"] == "new@bank.test" and u["emailVerified"] is False
    assert u["requiredActions"] == ["CONFIGURE_TOTP", "VERIFY_EMAIL"]   # kept, not replaced
    assert ("POST", f"/admin/realms/ficium/users/{uid}/logout", {}) in kc.calls
    assert identity_sync.reconcile_once()["profile"] == 0               # settled


def test_a_name_change_follows_without_touching_email_or_sessions(
        monkeypatch: pytest.MonkeyPatch, kc: FakeKeycloak) -> None:
    d = _dir(kc)
    uid, _ = d.create_user("a@bank.test", "Asha Patel")
    kc.calls.clear()
    _on(monkeypatch, d, [_Row(uid, True, "a@bank.test", "Asha Ramdin")])
    assert identity_sync.reconcile_once()["profile"] == 1
    put = next(b for m, p, b in kc.calls if m == "PUT")
    assert put == {"firstName": "Asha", "lastName": "Ramdin"}
    assert not any(p.endswith("/logout") for _, p, _ in kc.calls)


def test_an_email_taken_by_another_login_is_reported_not_forced(
        monkeypatch: pytest.MonkeyPatch, kc: FakeKeycloak) -> None:
    d = _dir(kc)
    uid, _ = d.create_user("a@bank.test", "A")
    d.create_user("b@bank.test", "B")
    _on(monkeypatch, d, [_Row(uid, True, "b@bank.test", "A")])
    assert identity_sync.reconcile_once() == dict(disabled=0, enabled=0, profile=0, failed=1,
                                                  policy=0)
    assert kc.users[uid]["email"] == "a@bank.test"


# ── admin channel: invites go out once, after commit ─────────────────────────

def test_invites_only_after_a_fresh_successful_command(
        monkeypatch: pytest.MonkeyPatch, kc: FakeKeycloak) -> None:
    from app.api import internal_admin as ia
    d = _dir(kc)
    uid, _ = d.create_user("admin@bank.test", "Bank Admin")
    monkeypatch.setattr(ia, "directory", lambda *_a: d)
    monkeypatch.setattr(ia, "directory_for", lambda *_a: d)
    result = {"data": {"admins": [{"email": "admin@bank.test", "login_id": uid}]}}
    calls: list[str] = []

    def fake_once(raw: bytes, body: dict, actor: str) -> tuple[int, dict, bool]:
        calls.append(body["op"])
        return body["status"], json.loads(json.dumps(result)), body["fresh"]

    monkeypatch.setattr(ia, "_run_command_once", fake_once)
    fresh = {"op": "institution.provision", "status": 200, "fresh": True}
    _, out = ia._run_command(b"", fresh, "x")
    assert out["data"]["identity"] == "keycloak"
    assert out["data"]["invites"] == [{"email": "admin@bank.test", "email_sent": True}]
    sent = [c for c in kc.calls if c[1].endswith("/execute-actions-email")]
    assert len(sent) == 1

    for body in ({"op": "institution.provision", "status": 200, "fresh": False},   # replay
                 {"op": "institution.provision", "status": 409, "fresh": True},    # refused
                 {"op": "commission.set", "status": 200, "fresh": True}):          # not inviting
        _, out = ia._run_command(b"", body, "x")
        assert "invites" not in out["data"]
    assert len([c for c in kc.calls if c[1].endswith("/execute-actions-email")]) == 1


def test_a_failed_invite_email_is_reported_not_fatal(
        monkeypatch: pytest.MonkeyPatch, kc: FakeKeycloak) -> None:
    from app.api import internal_admin as ia
    d = _dir(kc)
    uid, _ = d.create_user("admin@bank.test", "Bank Admin")
    kc.email_status = 500
    monkeypatch.setattr(ia, "directory", lambda *_a: d)
    monkeypatch.setattr(ia, "directory_for", lambda *_a: d)
    payload = {"data": {"admin_email": "admin@bank.test", "admin_login_id": uid}}
    ia._send_invites(payload)
    assert payload["data"]["invites"] == [{"email": "admin@bank.test", "email_sent": False,
                                           "error": "email_not_sent"}]
