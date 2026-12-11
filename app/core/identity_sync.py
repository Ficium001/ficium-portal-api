"""Keycloak follows institution.member.active.

Deactivate / reactivate are four-eyes actions the database applies on approval
(governance.execute, db/040), so no API code runs at that moment. Instead each worker
tick compares every member's `active` with their Keycloak user's `enabled` and fixes
the difference: a deactivated member is disabled AND signed out everywhere; a
reactivated one is enabled again. It is idempotent, safe on several replicas, and also
repairs drift from any other cause.

Access is already refused before this runs: portal-api answers 403 to any token whose
member is not active (core/member_context.py). This closes the sign-in itself.
"""

from __future__ import annotations

import structlog
from sqlalchemy import text

from .config import settings
from .db import service_session
from .identity import IdentityError, directory

log = structlog.get_logger()


def reconcile_once() -> dict[str, int]:
    if not (settings.keycloak_internal_url and settings.keycloak_provisioner_secret):
        return {}                     # not configured: nothing to reconcile against
    with service_session() as conn:
        rows = conn.execute(text("""
            SELECT auth_user_id::text AS uid, bool_or(active) AS active
              FROM institution.member
             WHERE auth_user_id IS NOT NULL
             GROUP BY auth_user_id
        """)).fetchall()
    kc = directory().enabled_by_id()
    disabled = enabled = failed = 0
    for r in rows:
        current = kc.get(r.uid)
        if current is None or current == bool(r.active):
            continue          # no such Keycloak user, or already right
        try:
            directory().set_enabled(r.uid, bool(r.active))
        except IdentityError as e:
            failed += 1
            log.warning("identity_sync_failed", user=r.uid, code=e.code)
            continue
        if r.active:
            enabled += 1
        else:
            disabled += 1
        log.info("identity_sync_applied", user=r.uid, enabled=bool(r.active))
    return {"disabled": disabled, "enabled": enabled, "failed": failed}
