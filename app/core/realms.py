# =============================================================================
# ficium-portal-api — One Keycloak realm per bank (ADR 0009)
# =============================================================================
# Each bank signs in through its own realm, `bank-<slug>`, so it can set its own password
# rules, second factor and session timeouts (Setup > Security). This module:
#
#   - names: slug <-> realm <-> portal address, and the issuer a token from it carries
#   - secrets: each realm's client secrets are DERIVED, HMAC-SHA256(root, realm), so nothing
#     per bank is stored; the Worker derives the portal client's the same way
#   - policy: a bank's security policy, Ficium's floor (a bank can only tighten it), and its
#     translation into Keycloak realm settings
#   - RealmAdmin: creates a bank's realm from app/core/keycloak/bank_realm.json through the
#     master-realm client `ficium-realm-admin` (may create realms; Keycloak then makes it an
#     admin of each realm it creates, and of nothing else), and applies a policy to it
# =============================================================================

from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import structlog

from .config import settings
from .identity import IdentityError

BANK_REALM_PREFIX = "bank-"
SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,28}[a-z0-9]$")
# Hostnames Ficium uses itself, so no bank can take them.
RESERVED_SLUGS = frozenset({
    "www", "api", "app", "admin", "portal", "auth", "identity", "login", "mail", "status",
    "docs", "uat", "prod", "staging", "test", "demo", "ficium", "staff", "master", "support",
})

log = structlog.get_logger(__name__)

_TEMPLATE = Path(__file__).parent / "keycloak" / "bank_realm.json"
_TIMEOUT = httpx.Timeout(15.0, connect=5.0)


# ── names ─────────────────────────────────────────────────────────────────────

def suggest_slug(name: str) -> str:
    """'ABSA (MAURITIUS)' -> 'absa'; 'Bank One Ltd' -> 'bank-one'. A suggestion only:
    Ficium confirms it when provisioning (it becomes the bank's sign-in address)."""
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    words = [w for w in words if w not in {"ltd", "limited", "plc", "the", "mauritius", "co"}]
    slug = "-".join(words[:2])[:30].strip("-")
    return slug


def validate_slug(slug: str) -> str:
    s = (slug or "").strip().lower()
    if not SLUG_RE.match(s) or "--" in s:
        raise ValueError("The bank's address must be 3-30 lowercase letters, digits or "
                         "single hyphens, starting with a letter.")
    if s in RESERVED_SLUGS:
        raise ValueError(f"'{s}' is reserved. Choose another address for this bank.")
    return s


def realm_for_slug(slug: str) -> str:
    return BANK_REALM_PREFIX + slug


def portal_url(slug: str) -> str:
    """https://absa.portal-uat.ficium.net (settings.bank_portal_url_template)."""
    return settings.bank_portal_url_template.format(slug=slug).rstrip("/")


def public_base() -> str:
    """https://identity-uat.ficium.net: Keycloak's public address, from the legacy issuer."""
    iss = settings.keycloak_issuer.rstrip("/")
    return iss[: iss.index("/realms/")] if "/realms/" in iss else iss


def issuer_for_realm(realm: str) -> str:
    return f"{public_base()}/realms/{realm}"


def realm_for_origin(origin: str) -> str | None:
    """The bank realm for a request's Origin: https://absa.portal-uat.ficium.net -> bank-absa.
    None for any other origin (the legacy shared portal address, tools, servers)."""
    tpl = settings.bank_portal_url_template.rstrip("/")
    if "{slug}" not in tpl:
        return None
    pre, post = tpl.split("{slug}", 1)
    o = (origin or "").strip().rstrip("/").lower()
    if not (o.startswith(pre) and o.endswith(post)):
        return None
    slug = o[len(pre): len(o) - len(post)]
    try:
        return realm_for_slug(validate_slug(slug))
    except ValueError:
        return None


_BANK_ISSUER_RE = re.compile(r"^(?P<base>.+)/realms/(?P<realm>bank-[a-z0-9-]{3,30})$")


def bank_realm_of_issuer(iss: str) -> str | None:
    """The bank realm a token's issuer names, or None if it is not one of Ficium's bank realms."""
    m = _BANK_ISSUER_RE.match((iss or "").rstrip("/"))
    if not m or m.group("base") != public_base():
        return None
    return m.group("realm")


# ── derived secrets ───────────────────────────────────────────────────────────

def derive_secret(root: str, realm: str) -> str:
    """Per-realm client secret: HMAC-SHA256(root, realm), hex. The portal Worker derives the
    portal client's secret identically (worker/index.ts), so no per-bank secret is stored."""
    if not root:
        raise IdentityError(503, "identity_not_configured", "Realm secrets are not configured.")
    return hmac.new(root.encode(), realm.encode(), hashlib.sha256).hexdigest()


# ── security policy ───────────────────────────────────────────────────────────

SECOND_FACTORS = ("otp", "passkey", "either")


@dataclass(frozen=True)
class SecurityPolicy:
    password_min_length: int = 12
    require_upper: bool = False
    require_lower: bool = False
    require_digit: bool = False
    require_special: bool = False
    password_history: int = 5
    password_expiry_days: int = 0          # 0 = passwords do not expire
    lockout_after_failures: int = 5
    second_factor: str = "otp"            # otp | passkey | either
    idle_timeout_minutes: int = 5         # the portal's sign-out since before ADR 0009
    max_session_hours: int = 10

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> SecurityPolicy:
        d = dict(d or {})
        known = {k: d[k] for k in cls.__dataclass_fields__ if k in d}
        return cls(**known)

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


# A new bank's policy (ADR 0009): Ficium's floor for passwords, lockout and second factor,
# and the 5-minute idle sign-out the portal already had. LIMITS bound what a bank may choose.
FLOOR = SecurityPolicy()

# Hard ceilings so a "stricter" setting stays usable.
LIMITS = {
    "password_min_length": (FLOOR.password_min_length, 64),
    "password_history": (FLOOR.password_history, 24),
    "password_expiry_days": (0, 365),
    "lockout_after_failures": (3, 10),
    "idle_timeout_minutes": (5, 30),
    "max_session_hours": (1, FLOOR.max_session_hours),
}


def policy_problems(p: SecurityPolicy) -> list[str]:
    """Why a policy is not allowed (empty if it is). A bank may only tighten Ficium's floor."""
    out: list[str] = []
    labels = {
        "password_min_length": "Minimum password length",
        "password_history": "Passwords remembered",
        "password_expiry_days": "Password expiry (days)",
        "lockout_after_failures": "Lock after failed attempts",
        "idle_timeout_minutes": "Idle timeout (minutes)",
        "max_session_hours": "Longest session (hours)",
    }
    for k, (lo, hi) in LIMITS.items():
        v = getattr(p, k)
        if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
            out.append(f"{labels[k]} must be a whole number from {lo} to {hi}.")
    if p.lockout_after_failures > 10:
        out.append("Lock after failed attempts can't be more than 10.")
    if p.second_factor not in SECOND_FACTORS:
        out.append("The second factor must be an authenticator app, a passkey, or either.")
    if p.max_session_hours * 60 < p.idle_timeout_minutes:
        out.append("The longest session can't be shorter than the idle timeout.")
    return out


def password_policy_string(p: SecurityPolicy) -> str:
    parts = [f"length({p.password_min_length})", "maxLength(128)", "notUsername", "notEmail",
             f"passwordHistory({p.password_history})"]
    if p.require_upper:
        parts.append("upperCase(1)")
    if p.require_lower:
        parts.append("lowerCase(1)")
    if p.require_digit:
        parts.append("digits(1)")
    if p.require_special:
        parts.append("specialChars(1)")
    if p.password_expiry_days:
        parts.append(f"forceExpiredPasswordChange({p.password_expiry_days})")
    return " and ".join(parts)


# Forgot password: a new password and nothing else. Keycloak's own flow also has the person set up a
# new authenticator, so whoever could read their email could replace both factors (30 Dec 2026).
RESET_FLOW = "bank reset password"
_FLOW = {"otp": "bank browser", "passkey": "bank browser passkey", "either": "bank browser either"}


def realm_settings(p: SecurityPolicy) -> dict[str, Any]:
    """The realm fields this policy sets (PUT /admin/realms/{realm}, partial)."""
    return {
        "passwordPolicy": password_policy_string(p),
        "bruteForceProtected": True,
        "failureFactor": p.lockout_after_failures,
        "ssoSessionIdleTimeout": p.idle_timeout_minutes * 60,
        "ssoSessionMaxLifespan": p.max_session_hours * 3600,
        "browserFlow": _FLOW[p.second_factor],
        "resetCredentialsFlow": RESET_FLOW,
    }


def default_required_action(p: SecurityPolicy) -> str:
    """What a new user is asked to set up first."""
    return "webauthn-register" if p.second_factor == "passkey" else "CONFIGURE_TOTP"


# ── realm template ────────────────────────────────────────────────────────────

def realm_representation(slug: str, display: str, institution_id: str,
                         policy: SecurityPolicy | None = None) -> dict[str, Any]:
    """The full realm for a bank, from the template, with this bank's values filled in."""
    realm = realm_for_slug(slug)
    values = {
        "REALM": realm,
        "DISPLAY": display,
        "PORTAL_URL": portal_url(slug),
        "PORTAL_SECRET": derive_secret(settings.keycloak_portal_client_root, realm),
        "PROVISIONER_SECRET": derive_secret(settings.keycloak_provisioner_root, realm),
        "INSTITUTION_ID": institution_id,
        "SMTP_HOST": settings.keycloak_smtp_host,
        "SMTP_PORT": str(settings.keycloak_smtp_port),
        "SMTP_FROM": settings.keycloak_smtp_from,
        "SMTP_USER": settings.keycloak_smtp_user,
        "SMTP_PASSWORD": settings.keycloak_smtp_password,
    }
    raw = _TEMPLATE.read_text()
    for k, v in values.items():
        raw = raw.replace("{{" + k + "}}", json.dumps(v)[1:-1])   # JSON-escaped, unquoted
    rep: dict[str, Any] = json.loads(raw)
    rep.update(realm_settings(policy or FLOOR))
    for a in rep.get("requiredActions", []):
        if a["alias"] in ("CONFIGURE_TOTP", "webauthn-register"):
            a["defaultAction"] = a["alias"] == default_required_action(policy or FLOOR)
    if not settings.keycloak_smtp_host:
        rep.pop("smtpServer", None)
    return rep


# ── admin API ─────────────────────────────────────────────────────────────────

class RealmAdmin:
    """Creates bank realms and applies their policies, as `ficium-realm-admin` (master)."""

    def __init__(self, base_url: str, client_id: str, client_secret: str,
                 *, http: httpx.Client | None = None) -> None:
        if not base_url or not client_secret:
            raise IdentityError(503, "identity_not_configured",
                                "Bank realm management is not configured.")
        self._base = base_url.rstrip("/")
        self._client_id, self._secret = client_id, client_secret
        self._http = http or httpx.Client(timeout=_TIMEOUT)
        self._lock = threading.Lock()
        self._token: str | None = None
        self._exp = 0.0

    def _access_token(self) -> str:
        with self._lock:
            if self._token and time.monotonic() < self._exp - 30:
                return self._token
            try:
                r = self._http.post(f"{self._base}/realms/master/protocol/openid-connect/token",
                                    data={"grant_type": "client_credentials"},
                                    auth=(self._client_id, self._secret))
            except httpx.HTTPError as e:
                raise IdentityError(503, "identity_unavailable", "Keycloak is unreachable.") from e
            if r.status_code != 200:
                raise IdentityError(503, "identity_unauthorised",
                                    "Keycloak refused the realm administrator's credentials.")
            body = r.json()
            self._token = str(body["access_token"])
            self._exp = time.monotonic() + float(body.get("expires_in", 60))
            return self._token

    def _call(self, method: str, path: str, **kw: Any) -> httpx.Response:
        try:
            return self._http.request(method, f"{self._base}/admin/realms{path}",
                                      headers={"Authorization": f"Bearer {self._access_token()}"},
                                      **kw)
        except httpx.HTTPError as e:
            raise IdentityError(503, "identity_unavailable", "Keycloak is unreachable.") from e

    def owner(self, realm: str) -> str | None:
        """The institution a realm was created for (its ficium.institution_id attribute), or
        None if the realm cannot be read. A realm this client created is always readable (its
        creator is given the realm's admin roles), so an unreadable realm is someone else's."""
        r = self._call("GET", f"/{realm}")
        if r.status_code != 200:
            return None
        return (r.json().get("attributes") or {}).get("ficium.institution_id")

    def create_bank_realm(self, slug: str, display: str, institution_id: str,
                          policy: SecurityPolicy | None = None) -> str:
        """Create `bank-<slug>` and give its provisioner its roles. Idempotent for the same
        institution; 409 if the address belongs to another. On a failure after the realm was
        created, the realm is deleted so nothing half-made is left.

        Creates first and asks only on a conflict: this client holds create-realm alone, and
        Keycloak refuses (403) to say whether a realm it cannot see exists, so asking first
        turned every new address into "already used" (21 Dec 2026, ABSA)."""
        realm = realm_for_slug(slug)
        r = self._call("POST", "", json=realm_representation(slug, display, institution_id, policy))
        if r.status_code == 409:
            if self.owner(realm) == institution_id:
                self._grant_provisioner_roles(realm)
                return realm
            raise IdentityError(409, "realm_taken",
                                f"The address '{slug}' is already used by another bank.")
        if r.status_code in (401, 403):
            log.warning("realm_create_refused", realm=realm, status=r.status_code)
            raise IdentityError(503, "identity_unauthorised",
                                "Keycloak refused to create the bank's realm: the realm "
                                "administrator needs the create-realm role.")
        if r.status_code != 201:
            log.warning("realm_create_failed", realm=realm, status=r.status_code)
            raise IdentityError(502, "identity_error",
                                f"Keycloak could not create the bank's realm ({r.status_code}).")
        try:
            self._grant_provisioner_roles(realm)
        except Exception:
            self.delete(realm)
            raise
        return realm

    def _grant_provisioner_roles(self, realm: str) -> None:
        clients = self._call("GET", f"/{realm}/clients", params={"clientId": "ficium-provisioner"})
        mgmt = self._call("GET", f"/{realm}/clients", params={"clientId": "realm-management"})
        ok = clients.status_code == 200 and mgmt.status_code == 200
        if not ok or not clients.json() or not mgmt.json():
            raise IdentityError(502, "identity_error", "The bank realm's clients are missing.")
        prov_id, mgmt_id = clients.json()[0]["id"], mgmt.json()[0]["id"]
        sa = self._call("GET", f"/{realm}/clients/{prov_id}/service-account-user")
        if sa.status_code != 200:
            raise IdentityError(502, "identity_error", "The provisioner has no service account.")
        roles = self._call("GET", f"/{realm}/clients/{mgmt_id}/roles")
        names = ("manage-users", "view-users", "view-events")
        want = [x for x in roles.json() if x["name"] in names]
        if len(want) != 3:
            raise IdentityError(502, "identity_error", "realm-management roles are missing.")
        r = self._call("POST", f"/{realm}/users/{sa.json()['id']}/role-mappings/clients/{mgmt_id}",
                       json=want)
        if r.status_code not in (200, 204):
            raise IdentityError(502, "identity_error", "Could not give the provisioner its roles.")
        # The provisioner has full scope off, so its token carries only roles in its scope
        # too (as realm ficium's CUTOVER step 4). Without this, user creation is 403.
        r = self._call("POST", f"/{realm}/clients/{prov_id}/scope-mappings/clients/{mgmt_id}",
                       json=want)
        if r.status_code not in (200, 204):
            raise IdentityError(502, "identity_error",
                                "Could not put the provisioner's roles in its token.")

    def _have_reset_flow(self, realm: str) -> None:
        """A realm from before RESET_FLOW was in the template gets it, built from the template."""
        template = json.loads(_TEMPLATE.read_text())
        flow = next(f for f in template["authenticationFlows"] if f["alias"] == RESET_FLOW)
        configs = {c["alias"]: c for c in template["authenticatorConfig"]}
        want = [(e["authenticator"], e["requirement"], "authenticatorConfig" in e)
                for e in flow["authenticationExecutions"]]
        steps = f"/{realm}/authentication/flows/{RESET_FLOW}/executions"

        def have() -> list[dict[str, Any]]:
            r = self._call("GET", steps)
            return list(r.json()) if r.status_code == 200 else []

        def done(rows: list[dict[str, Any]]) -> bool:
            return want == [(e.get("providerId"), e.get("requirement"),
                             bool(e.get("authenticationConfig"))) for e in rows]

        def do(method: str, path: str, body: dict[str, Any] | None = None) -> None:
            r = self._call(method, path, json=body)
            if r.status_code >= 300:
                raise IdentityError(502, "identity_error",
                                    f"Keycloak refused the reset flow ({r.status_code}).")

        if done(have()):
            return
        flows = self._call("GET", f"/{realm}/authentication/flows")
        for f in flows.json() if flows.status_code == 200 else []:
            if f["alias"] == RESET_FLOW:                    # left half-made by an earlier try
                do("DELETE", f"/{realm}/authentication/flows/{f['id']}")
        do("POST", f"/{realm}/authentication/flows",
           {k: flow[k] for k in ("alias", "description", "providerId", "topLevel", "builtIn")})
        for e in flow["authenticationExecutions"]:
            do("POST", f"{steps}/execution", {"provider": e["authenticator"]})
        for e, made in zip(flow["authenticationExecutions"], have(), strict=True):
            do("PUT", steps, {**made, "requirement": e["requirement"], "priority": e["priority"]})
            if "authenticatorConfig" in e:
                do("POST", f"/{realm}/authentication/executions/{made['id']}/config",
                   configs[e["authenticatorConfig"]])
        if not done(have()):
            raise IdentityError(502, "identity_error", "The reset flow is not as it should be.")

    def apply_policy(self, realm: str, policy: SecurityPolicy) -> None:
        self._have_reset_flow(realm)
        r = self._call("PUT", f"/{realm}", json=realm_settings(policy))
        if r.status_code not in (200, 204):
            raise IdentityError(502, "identity_error",
                                f"Keycloak refused the security settings ({r.status_code}).")
        for alias in ("CONFIGURE_TOTP", "webauthn-register"):
            cur = self._call("GET", f"/{realm}/authentication/required-actions/{alias}")
            if cur.status_code != 200:
                continue
            body = cur.json()
            want = alias == default_required_action(policy)
            if body.get("defaultAction") != want:
                body["defaultAction"] = want
                self._call("PUT", f"/{realm}/authentication/required-actions/{alias}", json=body)

    def current_settings(self, realm: str) -> dict[str, Any]:
        r = self._call("GET", f"/{realm}")
        if r.status_code != 200:
            raise IdentityError(502, "identity_error", f"Keycloak answered {r.status_code}.")
        body = r.json()
        return {k: body.get(k) for k in realm_settings(FLOOR)}

    def delete(self, realm: str) -> None:
        if not realm.startswith(BANK_REALM_PREFIX):
            raise ValueError("only bank realms can be deleted here")
        self._call("DELETE", f"/{realm}")


_admin: RealmAdmin | None = None
_admin_lock = threading.Lock()


def realm_admin() -> RealmAdmin:
    global _admin
    with _admin_lock:
        if _admin is None:
            _admin = RealmAdmin(settings.keycloak_internal_url,
                                settings.keycloak_realm_admin_client_id,
                                settings.keycloak_realm_admin_secret)
        return _admin
