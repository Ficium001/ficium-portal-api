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

log = structlog.get_logger()

PREFIX = "fic_live_"
_SHOWN = len(PREFIX) + 8


class ApiKeyError(Exception):
    def __init__(self, message: str, status: int = 401) -> None:
        super().__init__(message)
        self.status = status


def generate_api_key() -> tuple[str, str, str]:
    """(the key, shown once and never stored; its prefix; its hash)"""
    raw = PREFIX + secrets.token_hex(32)
    return raw, raw[:_SHOWN], hash_key(raw)


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


def _problem(row: Any) -> tuple[str, str, int] | None:
    """(reason for the log, sentence for the caller, status) or None when the key works."""
    if row is None:
        return "unknown", "Invalid API key.", 401
    if row.revoked_at is not None:
        return "revoked", "This API key was revoked.", 401
    if row.mc_status == "rejected":
        return "rejected", "This API key was not approved.", 401
    if row.mc_status != "approved" or not row.active:
        return ("not_approved", "This API key is waiting for a second administrator to approve it "
                "in the portal's Inbox.", 401)
    if row.expires_at <= datetime.now(UTC):
        ended = f"{row.expires_at:%d %B %Y}"
        return "expired", f"This API key expired on {ended}. Create a new one.", 401
    if row.suspended_at is not None:
        return "bank_suspended", "Your institution is suspended on Ficium. Contact Ficium.", 403
    return None


def verify_api_key(conn: Session, raw_key: str, client_ip: str | None = None) -> dict[str, Any]:
    """{institution_id, scopes, key_id, auth_method}, or ApiKeyError. Service session."""
    row = conn.execute(text("""
        SELECT k.id, k.institution_id, k.scopes, k.active, k.mc_status, k.expires_at, k.revoked_at,
               i.suspended_at
          FROM institution.api_key k JOIN institution.institution i ON i.id = k.institution_id
         WHERE k.key_hash = :h
    """), {"h": hash_key(raw_key)}).fetchone()
    problem = _problem(row)
    if problem is not None:
        reason, message, status = problem
        log.warning("api_key_refused", reason=reason, key_prefix=raw_key[:_SHOWN],
                    client_ip=client_ip, api_key_id=str(row.id) if row else None,
                    institution_id=str(row.institution_id) if row else None)
        raise ApiKeyError(message, status)
    assert row is not None
    # When and from where, for the bank. At most once a minute: a write on every call would make
    # calls with one key wait for each other.
    conn.execute(text("""
        UPDATE institution.api_key SET last_used_at = now(), last_used_ip = CAST(:ip AS inet)
         WHERE id = :id AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute'
                             OR last_used_ip IS DISTINCT FROM CAST(:ip AS inet))
    """), {"id": row.id, "ip": client_ip})
    return {"institution_id": str(row.institution_id), "scopes": list(row.scopes or []),
            "key_id": str(row.id), "auth_method": "api_key"}
