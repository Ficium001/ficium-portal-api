"""Keycloak follows institution.member: active, email and name.

Deactivate / reactivate and email / name changes are four-eyes actions the database
applies on approval (governance.execute, db/040), so no API code runs at that moment.
Instead each worker tick compares every member with their Keycloak user and fixes the
difference:
  - deactivated: disabled AND signed out everywhere; reactivated: enabled again.
  - email changed: Keycloak's email (also the sign-in name) follows; the new address
    must be verified at the next sign-in and current sessions end.
  - name changed: first / last name follow.
It is idempotent, safe on several replicas, and also repairs drift from any other cause.

Access is already refused before this runs: portal-api answers 403 to any token whose
member is not active (core/member_context.py). This closes the sign-in itself.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import structlog
from sqlalchemy import text

from .config import settings
from .db import service_session
from .identity import IdentityError, KeycloakDirectory, directory, split_name
from .realms import SecurityPolicy, policy_problems, realm_admin, realm_settings

log = structlog.get_logger()


def reconcile_once() -> dict[str, int]:
    if not (settings.keycloak_internal_url and settings.keycloak_provisioner_secret):
        return {}                     # not configured: nothing to reconcile against
    with service_session() as conn:
        # One bank per login (db/099), so one member row per Keycloak user. Each bank's
        # users live in its own realm (ADR 0009); NULL = the shared realm.
        rows = conn.execute(text("""
            SELECT i.keycloak_realm AS realm, m.auth_user_id::text AS uid,
                   bool_or(m.active) AS active,
                   lower(min(m.email)) AS email, min(m.full_name) AS full_name
              FROM institution.member m
              JOIN institution.institution i ON i.id = m.institution_id
             WHERE m.auth_user_id IS NOT NULL
             GROUP BY i.keycloak_realm, m.auth_user_id
        """)).fetchall()
        policies = conn.execute(text("""
            SELECT keycloak_realm AS realm, security_policy
              FROM institution.institution
             WHERE keycloak_realm IS NOT NULL
        """)).fetchall()
    out = {"disabled": 0, "enabled": 0, "profile": 0, "failed": 0, "policy": 0}
    by_realm: dict[str | None, list] = {}
    for r in rows:
        by_realm.setdefault(r.realm, []).append(r)
    for realm, members in by_realm.items():
        try:
            d = directory(realm)
            kc = d.users_by_id()
        except IdentityError as e:
            out["failed"] += 1
            log.warning("identity_sync_realm_unavailable", realm=realm, code=e.code)
            continue
        _reconcile_members(d, kc, members, out)
    _reconcile_policies(policies, out)
    return out


def _reconcile_members(d: KeycloakDirectory, kc: dict[str, dict], rows: list,
                       out: dict[str, int]) -> None:
    for r in rows:
        u = kc.get(r.uid)
        if u is None:
            continue          # no such Keycloak user
        if u["enabled"] != bool(r.active):
            try:
                d.set_enabled(r.uid, bool(r.active))
                out["enabled" if r.active else "disabled"] += 1
                log.info("identity_sync_applied", user=r.uid, enabled=bool(r.active))
            except IdentityError as e:
                out["failed"] += 1
                log.warning("identity_sync_failed", user=r.uid, code=e.code)
                continue
        if not r.email:
            continue
        first, last = split_name(r.full_name or "", r.email)
        email_changed = u["email"] != r.email
        if email_changed or (u["firstName"], u["lastName"]) != (first, last):
            try:
                d.set_profile(r.uid, r.email, r.full_name or "", email_changed=email_changed)
                out["profile"] += 1
                log.info("identity_sync_profile", user=r.uid, email_changed=email_changed)
            except IdentityError as e:
                out["failed"] += 1
                log.warning("identity_sync_failed", user=r.uid, code=e.code)


def _reconcile_policies(rows: Sequence[Any], out: dict[str, int]) -> None:
    """Each bank's approved security policy (institution.security_policy, four-eyes) is
    what its realm enforces. Applied here, not at approval, so Keycloak being down at that
    moment only delays it; any drift (a console edit) is put back."""
    if not rows or not settings.keycloak_realm_admin_secret:
        return
    admin = realm_admin()
    for r in rows:
        policy = SecurityPolicy.from_dict(r.security_policy)
        if policy_problems(policy):
            log.error("identity_sync_policy_invalid", realm=r.realm)
            continue
        try:
            if admin.current_settings(r.realm) != realm_settings(policy):
                admin.apply_policy(r.realm, policy)
                out["policy"] += 1
                log.info("identity_sync_policy_applied", realm=r.realm)
        except IdentityError as e:
            out["failed"] += 1
            log.warning("identity_sync_policy_failed", realm=r.realm, code=e.code)
