# ruff: noqa: E501  (SQL and message text)
"""API keys: how a bank's system signs in to the bank API.

    fic_live_<64 hex characters>      256 random bits

Only the SHA-256 of a key is stored. That is enough for a random 256-bit value (there is
nothing to guess, so no salt or slow hash is needed) and it makes the lookup one indexed read.
key_prefix, the first characters, is what people and logs call a key by.

A key works while it is approved, not revoked, not expired, and its bank is not suspended. Each
is checked on every call, so revoking or suspending takes effect at once. A refusal says why:
only somebody who holds the whole key can see it. Each refusal is logged with the bank and the
key, so "our integration stopped" is one search.
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.orm import Session

from .bank_alerts import Alert, raise_alert
from .db import service_session

log = structlog.get_logger()

PREFIX = "fic_live_"
_SHOWN = len(PREFIX) + 8


class ApiKeyError(Exception):
    """`code` is for programs (core/problems.py). `key_id` and `institution_id` are set when we know
    the key: the refusal is then in the bank's own call log."""
    def __init__(self, message: str, status: int = 401, code: str = "invalid_api_key",
                 key_id: str | None = None, institution_id: str | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.key_id, self.institution_id = status, code, key_id, institution_id


def generate_api_key() -> tuple[str, str, str]:
    """(the key, shown once and never stored; its prefix; its hash)"""
    raw = PREFIX + secrets.token_hex(32)
    return raw, raw[:_SHOWN], hash_key(raw)


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


def _problem(row: Any) -> tuple[str, str, int] | None:
    """(code, sentence for the caller, status) or None when the key works."""
    if row is None:
        return "invalid_api_key", "Invalid API key.", 401
    if row.revoked_at is not None:
        return "api_key_revoked", "This API key was revoked.", 401
    if row.mc_status == "rejected":
        return "api_key_rejected", "This API key was not approved.", 401
    if row.mc_status != "approved" or not row.active:
        return ("api_key_not_approved", "This API key is waiting for a second administrator to approve it "
                "in the portal, under Approvals.", 401)
    if row.expires_at <= datetime.now(UTC):
        ended = f"{row.expires_at:%d %B %Y}"
        return "api_key_expired", f"This API key expired on {ended}. Create a new one.", 401
    if row.suspended_at is not None:
        return "institution_suspended", "Your institution is suspended on Ficium. Contact Ficium.", 403
    return None


def verify_api_key(conn: Session, raw_key: str, client_ip: str | None = None) -> dict[str, Any]:
    """{institution_id, scopes, key_id, auth_method, key_label, keeps_own_data}, or ApiKeyError.
    Service session."""
    row = conn.execute(text("""
        SELECT k.id, k.institution_id, k.label, k.scopes, k.active, k.mc_status, k.expires_at, k.revoked_at,
               i.suspended_at, i.deployment_model = 'on_prem' AS keeps_own_data
          FROM institution.api_key k JOIN institution.institution i ON i.id = k.institution_id
         WHERE k.key_hash = :h
    """), {"h": hash_key(raw_key)}).fetchone()
    problem = _problem(row)
    if problem is not None:
        reason, message, status = problem
        log.warning("api_key_refused", reason=reason, key_prefix=raw_key[:_SHOWN],
                    client_ip=client_ip, api_key_id=str(row.id) if row else None,
                    institution_id=str(row.institution_id) if row else None)
        raise ApiKeyError(message, status, reason, str(row.id) if row else None,
                          str(row.institution_id) if row else None)
    assert row is not None
    # When and from where, for the bank. At most once a minute: a write on every call would make
    # calls with one key wait for each other.
    conn.execute(text("""
        UPDATE institution.api_key SET last_used_at = now(), last_used_ip = CAST(:ip AS inet)
         WHERE id = :id AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute'
                             OR last_used_ip IS DISTINCT FROM CAST(:ip AS inet))
    """), {"id": row.id, "ip": client_ip})
    return {"institution_id": str(row.institution_id), "scopes": list(row.scopes or []),
            "key_id": str(row.id), "auth_method": "api_key", "key_label": row.label,
            "keeps_own_data": bool(row.keeps_own_data)}


def warn_expiring() -> list[Alert]:
    """Tell a bank 30 days and again 7 days before a key that is in use ends, unless its
    replacement already works. Safe on several replicas: each notice is taken once."""
    with service_session() as conn:
        due = conn.execute(text("""
            UPDATE institution.api_key k SET expiry_notice = d.days
              FROM (SELECT x.id, CASE WHEN x.expires_at <= now() + interval '7 days' THEN 7 ELSE 30 END AS days
                      FROM institution.api_key x
                     WHERE x.active AND x.revoked_at IS NULL AND x.expires_at > now()
                       AND x.expires_at <= now() + interval '30 days'
                       AND x.created_at < x.expires_at - interval '30 days'
                       AND NOT EXISTS (SELECT 1 FROM institution.api_key n
                                        WHERE n.replaces = x.id AND n.active AND n.revoked_at IS NULL)) d
             WHERE k.id = d.id AND (k.expiry_notice IS NULL OR k.expiry_notice > d.days)
            RETURNING k.id::text, k.institution_id::text, k.label, k.key_prefix, k.expires_at
        """)).all()
        return [raise_alert(
            conn, k.institution_id, f"API key ends soon: {k.label}",
            f"The key {k.key_prefix}... stops working on {k.expires_at:%d %B %Y}. Replace it under "
            "Developers > API keys: both keys work while you switch over.",
            "/setup?section=institution&tab=api-keys", {"api_key_id": k.id}) for k in due]
