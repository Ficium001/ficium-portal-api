# =============================================================================
# ficium-portal-api — Identity directory (who owns bank users' logins)
# =============================================================================
# Bank users' logins live in Keycloak's realm (ADR 0008; ficium-auth retired 11 Dec
# 2026). This module is the only code that changes them, through the service-account
# client `ficium-provisioner`, which can manage users in that realm and nothing else
# (plus view-events, read-only, for the member login history).
#
# Keycloak is reached on its PRIVATE address (settings.keycloak_internal_url):
# its /admin paths are behind Cloudflare Access, and admin calls should never
# leave Railway's network anyway.
#
# Nobody sees a password: new users and resets get Keycloak's set-password email
# (execute-actions-email), valid for keycloak_action_lifespan_s.
# Every call is synchronous (httpx, short timeouts); callers run it in a thread.
# =============================================================================

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .config import settings

_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


class IdentityError(Exception):
    """A directory call failed. `status` is what the API should answer."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status, self.code, self.detail = status, code, detail


@dataclass(frozen=True)
class LoginState:
    exists: bool
    enabled: bool
    password_set: bool
    otp_set: bool
    pending_actions: tuple[str, ...]


class KeycloakDirectory:
    """Users in one Keycloak realm, through its admin REST API."""

    def __init__(self, base_url: str, realm: str, client_id: str, client_secret: str,
                 *, http: httpx.Client | None = None) -> None:
        if not base_url or not client_secret:
            raise IdentityError(503, "identity_not_configured",
                                "Keycloak user management is not configured.")
        self._base = base_url.rstrip("/")
        self._realm = realm
        self._client_id = client_id
        self._secret = client_secret
        self._http = http or httpx.Client(timeout=_TIMEOUT)
        self._lock = threading.Lock()
        self._token: str | None = None
        self._token_exp = 0.0

    # ── plumbing ──────────────────────────────────────────────────────────────
    def _access_token(self) -> str:
        with self._lock:
            if self._token and time.monotonic() < self._token_exp - 30:
                return self._token
            try:
                r = self._http.post(
                    f"{self._base}/realms/{self._realm}/protocol/openid-connect/token",
                    data={"grant_type": "client_credentials"},
                    auth=(self._client_id, self._secret),
                )
            except httpx.HTTPError as e:
                raise IdentityError(503, "identity_unavailable", "Keycloak is unreachable.") from e
            if r.status_code != 200:
                raise IdentityError(503, "identity_unauthorised",
                                    "Keycloak refused the provisioner's credentials.")
            body = r.json()
            self._token = body["access_token"]
            self._token_exp = time.monotonic() + float(body.get("expires_in", 60))
            return self._token

    def _call(self, method: str, path: str, **kw) -> httpx.Response:
        url = f"{self._base}/admin/realms/{self._realm}{path}"
        try:
            r = self._http.request(method, url, headers={
                "Authorization": f"Bearer {self._access_token()}"}, **kw)
        except httpx.HTTPError as e:
            raise IdentityError(503, "identity_unavailable", "Keycloak is unreachable.") from e
        if r.status_code == 401:            # token revoked or expired early: once more, fresh
            with self._lock:
                self._token = None
            r = self._http.request(method, url, headers={
                "Authorization": f"Bearer {self._access_token()}"}, **kw)
        return r

    @staticmethod
    def _fail(r: httpx.Response, what: str) -> IdentityError:
        if r.status_code == 404:
            return IdentityError(404, "login_not_found", "That login does not exist in Keycloak.")
        return IdentityError(502, "identity_error",
                             f"Keycloak could not {what} (HTTP {r.status_code}).")

    # ── users ─────────────────────────────────────────────────────────────────
    def find_by_email(self, email: str) -> str | None:
        r = self._call("GET", "/users", params={"email": email, "exact": "true"})
        if r.status_code != 200:
            raise self._fail(r, "look the user up")
        users = [u for u in r.json() if (u.get("email") or "").lower() == email.lower()]
        return users[0]["id"] if users else None

    def create_user(self, email: str, full_name: str) -> tuple[str, bool]:
        """(id, created). An existing user with that email is returned, not duplicated."""
        first, last = split_name(full_name, email)
        r = self._call("POST", "/users", json={
            "username": email, "email": email, "enabled": True, "emailVerified": False,
            "firstName": first, "lastName": last,
        })
        if r.status_code == 201:
            loc = r.headers.get("location", "")
            uid = loc.rstrip("/").rsplit("/", 1)[-1]
            if not uid:
                uid = self.find_by_email(email) or ""
            if not uid:
                raise IdentityError(502, "identity_error",
                                    "Keycloak created the user but gave no id.")
            return uid, True
        if r.status_code == 409:
            uid = self.find_by_email(email)
            if uid:
                return uid, False
        raise self._fail(r, "create the user")

    def send_setup_email(self, user_id: str, *, reset_otp: bool = False,
                         new_user: bool = False) -> None:
        """Email a link to set (or reset) the password, and set up the authenticator if needed."""
        if reset_otp:
            self._remove_otp(user_id)
        actions = ["UPDATE_PASSWORD"]
        if new_user:
            actions = ["VERIFY_EMAIL", "UPDATE_PASSWORD", self._second_factor_action()]
        elif reset_otp:
            actions.append(self._second_factor_action())
        r = self._call("PUT", f"/users/{user_id}/execute-actions-email", params={
            "client_id": settings.keycloak_login_client_id,
            "lifespan": str(settings.keycloak_action_lifespan_s),
        }, json=actions)
        if r.status_code not in (200, 204):
            if r.status_code == 500:
                raise IdentityError(502, "email_not_sent",
                                    "Keycloak could not send the email (is its SMTP set up?).")
            raise self._fail(r, "send the email")

    def _second_factor_action(self) -> str:
        """What a new user sets up as their second factor: the realm's default
        (CONFIGURE_TOTP, or webauthn-register for a bank that chose passkeys, ADR 0009)."""
        r = self._call("GET", "/authentication/required-actions")
        if r.status_code == 200:
            for a in r.json():
                if (a.get("alias") == "webauthn-register" and a.get("defaultAction")
                        and a.get("enabled")):
                    return "webauthn-register"
        return "CONFIGURE_TOTP"

    def _remove_otp(self, user_id: str) -> None:
        r = self._call("GET", f"/users/{user_id}/credentials")
        if r.status_code != 200:
            raise self._fail(r, "read the user's credentials")
        for c in r.json():
            if c.get("type") == "otp":
                d = self._call("DELETE", f"/users/{user_id}/credentials/{c['id']}")
                if d.status_code not in (200, 204, 404):
                    raise self._fail(d, "remove the authenticator")

    def set_enabled(self, user_id: str, enabled: bool) -> None:
        r = self._call("PUT", f"/users/{user_id}", json={"enabled": enabled})
        if r.status_code not in (200, 204):
            raise self._fail(r, "enable or disable the user")
        if not enabled:
            self.logout(user_id)

    def logout(self, user_id: str) -> None:
        r = self._call("POST", f"/users/{user_id}/logout")
        if r.status_code not in (200, 204, 404):
            raise self._fail(r, "end the user's sessions")

    def set_profile(self, user_id: str, email: str, full_name: str, *,
                    email_changed: bool) -> None:
        """Make the Keycloak user's email and name match the member's (an approved
        four-eyes change, applied by the database). A new email is the sign-in name too
        (realm: email as username), so it must be proved: it is marked unverified, the
        person must verify it at their next sign-in, and their sessions end now."""
        r = self._call("GET", f"/users/{user_id}")
        if r.status_code != 200:
            raise self._fail(r, "read the user")
        current = r.json()
        first, last = split_name(full_name, email)
        body: dict = {"firstName": first, "lastName": last}
        if email_changed:
            actions = list(current.get("requiredActions") or [])
            if "VERIFY_EMAIL" not in actions:
                actions.append("VERIFY_EMAIL")
            body.update({"email": email, "emailVerified": False, "requiredActions": actions})
        u = self._call("PUT", f"/users/{user_id}", json=body)
        if u.status_code == 409:
            raise IdentityError(409, "login_exists",
                                "Another Keycloak user already has that email.")
        if u.status_code not in (200, 204):
            raise self._fail(u, "update the user")
        if email_changed:
            self.logout(user_id)

    def users_by_id(self, page: int = 200) -> dict[str, dict]:
        """Every user in the realm: id -> {enabled, email, firstName, lastName} (paged)."""
        out: dict[str, dict] = {}
        first = 0
        while True:
            r = self._call("GET", "/users", params={"briefRepresentation": "true",
                                                    "first": str(first), "max": str(page)})
            if r.status_code != 200:
                raise self._fail(r, "list users")
            batch = r.json()
            for u in batch:
                out[u["id"]] = {"enabled": bool(u.get("enabled")),
                                "email": (u.get("email") or "").lower(),
                                "firstName": u.get("firstName") or "",
                                "lastName": u.get("lastName") or ""}
            if len(batch) < page:
                return out
            first += page

    def login_state(self, user_id: str) -> LoginState:
        r = self._call("GET", f"/users/{user_id}")
        if r.status_code == 404:
            return LoginState(False, False, False, False, ())
        if r.status_code != 200:
            raise self._fail(r, "read the user")
        u = r.json()
        c = self._call("GET", f"/users/{user_id}/credentials")
        types = {x.get("type") for x in c.json()} if c.status_code == 200 else set()
        return LoginState(True, bool(u.get("enabled")), "password" in types, "otp" in types,
                          tuple(u.get("requiredActions") or ()))

    def login_events(self, user_id: str, limit: int = 50) -> list[dict]:
        """Sign-ins and failed sign-ins (Keycloak user events), newest first.
        Needs view-events on the provisioner; Keycloak keeps them 90 days (realm setting)."""
        r = self._call("GET", "/events", params=[("user", user_id), ("type", "LOGIN"),
                                                 ("type", "LOGIN_ERROR"), ("max", str(limit))])
        if r.status_code != 200:
            raise self._fail(r, "read the sign-in history")
        out = []
        for e in r.json():
            details = e.get("details") or {}
            out.append({
                "id": e.get("id"),
                "email": details.get("username"),
                "ip": e.get("ipAddress"),
                "user_agent": None,
                "country": None,
                "city": None,
                "outcome": "success" if e.get("type") == "LOGIN" else "failure",
                "failure_reason": e.get("error"),
                "occurred_at": e.get("time"),      # epoch ms; converted by the caller
            })
        return out


_directories: dict[str, KeycloakDirectory] = {}
_dir_lock = threading.Lock()


def split_name(full_name: str, email: str) -> tuple[str, str]:
    """Keycloak needs first and last names; the portal keeps one full name."""
    first, _, last = (full_name or "").strip().partition(" ")
    return first or email, last.strip() or "-"


def directory(realm: str | None = None) -> KeycloakDirectory:
    """The Keycloak directory for a bank's realm (ADR 0009), or the legacy shared realm when
    realm is None (a bank not yet moved). 503 identity_not_configured until configured.
    A bank realm's provisioner secret is derived from the root, never stored per bank."""
    key = realm or settings.keycloak_realm
    with _dir_lock:
        d = _directories.get(key)
        if d is None:
            if realm:
                from .realms import derive_secret  # realms imports this module
                secret = derive_secret(settings.keycloak_provisioner_root, realm)
            else:
                secret = settings.keycloak_provisioner_secret
            d = _directories[key] = KeycloakDirectory(
                settings.keycloak_internal_url, key,
                settings.keycloak_provisioner_client_id, secret)
        return d


def realm_of_institution(conn: Any, institution_id: str) -> str | None:
    """institution.keycloak_realm: the bank's own realm, or None (legacy shared realm)."""
    from sqlalchemy import text
    row = conn.execute(text(
        "SELECT keycloak_realm FROM institution.institution WHERE id = CAST(:i AS uuid)"),
        {"i": institution_id}).fetchone()
    return row.keycloak_realm if row else None


def directory_for(institution_id: str) -> KeycloakDirectory:
    """The directory of the realm this bank signs in through."""
    from .db import service_session
    with service_session() as conn:
        return directory(realm_of_institution(conn, institution_id))
