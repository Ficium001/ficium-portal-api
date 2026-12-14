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

import structlog
from sqlalchemy import text

from .config import settings
from .db import service_session
from .identity import IdentityError, directory, split_name

log = structlog.get_logger()


def reconcile_once() -> dict[str, int]:
    if not (settings.keycloak_internal_url and settings.keycloak_provisioner_secret):
        return {}                     # not configured: nothing to reconcile against
    with service_session() as conn:
        # One bank per login (db/099), so one member row per Keycloak user.
        rows = conn.execute(text("""
            SELECT auth_user_id::text AS uid, bool_or(active) AS active,
                   lower(min(email)) AS email, min(full_name) AS full_name
              FROM institution.member
             WHERE auth_user_id IS NOT NULL
             GROUP BY auth_user_id
        """)).fetchall()
    kc = directory().users_by_id()
    out = {"disabled": 0, "enabled": 0, "profile": 0, "failed": 0}
    for r in rows:
        u = kc.get(r.uid)
        if u is None:
            continue          # no such Keycloak user
        if u["enabled"] != bool(r.active):
            try:
                directory().set_enabled(r.uid, bool(r.active))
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
                directory().set_profile(r.uid, r.email, r.full_name or "",
                                        email_changed=email_changed)
                out["profile"] += 1
                log.info("identity_sync_profile", user=r.uid, email_changed=email_changed)
            except IdentityError as e:
                out["failed"] += 1
                log.warning("identity_sync_failed", user=r.uid, code=e.code)
    return out
