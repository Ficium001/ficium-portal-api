# ruff: noqa: E501  (SQL and message text)
"""Secrets Ficium must be able to read again (it signs with them), encrypted before they are stored.

    enc:v1:<key id>:<base64url(nonce + AES-256-GCM ciphertext)>

SECRETS_KEY holds the keys, base64 of 32 random bytes each, comma separated: the first encrypts, all
of them decrypt. It lives in Doppler, never in the database, so a copy of the database holds no
usable secret; the database refuses a value that is not encrypted (db/121). `owner` (what the secret
is for, and whose) is authenticated with it: a value copied to another bank's row does not open.

To change the key: put the new one first and keep the old one until every value names the new one
(the key id is in the stored text). reseal() moves them over, soon after a start.
Losing the key means every bank replaces its signing secrets. API keys are not affected: only their
hash is stored.
"""
from __future__ import annotations

import base64
import hashlib
import os
from functools import lru_cache

import structlog
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import text

from .config import settings
from .db import service_session

log = structlog.get_logger()

_MARK = "enc:v1:"


class SealError(RuntimeError):
    """SECRETS_KEY is missing, or does not open this value."""


@lru_cache(maxsize=4)
def _parse(raw: str) -> dict[str, AESGCM]:
    ring: dict[str, AESGCM] = {}
    for part in filter(None, (p.strip() for p in raw.split(","))):
        try:
            key = base64.b64decode(part, validate=True)
        except ValueError:
            key = b""
        if len(key) != 32:
            raise SealError("SECRETS_KEY must be base64 of 32 bytes: openssl rand -base64 32")
        ring[hashlib.sha256(key).hexdigest()[:8]] = AESGCM(key)
    return ring


def _keys() -> dict[str, AESGCM]:
    ring = _parse(settings.secrets_key)
    if not ring:
        raise SealError("SECRETS_KEY is not set")
    return ring


def ready() -> bool:
    try:
        return bool(_keys())
    except SealError:
        return False


def seal(plain: str, owner: str) -> str:
    key_id, aes = next(iter(_keys().items()))
    nonce = os.urandom(12)
    body = nonce + aes.encrypt(nonce, plain.encode(), owner.encode())
    return f"{_MARK}{key_id}:{base64.urlsafe_b64encode(body).decode()}"


def unseal(stored: str, owner: str) -> str:
    if not stored.startswith(_MARK):
        raise SealError("not an encrypted value")
    key_id, _, body = stored.removeprefix(_MARK).partition(":")
    aes = _keys().get(key_id)
    if aes is None:
        raise SealError(f"SECRETS_KEY has no key {key_id}")
    raw = base64.urlsafe_b64decode(body)
    try:
        return aes.decrypt(raw[:12], raw[12:], owner.encode()).decode()
    except InvalidTag:
        raise SealError("the value does not belong here or was changed") from None


def webhook_owner(institution_id: str) -> str:
    return f"webhook:{institution_id}"


def engine_owner(institution_id: str) -> str:
    return f"autobid-engine:{institution_id}"


# table, column, owner: every place a sealed value is stored.
_PLACES = (
    ("institution.webhook", "signing_secret", webhook_owner),
    ("institution.webhook", "previous_secret", webhook_owner),
    ("autobid.institution_config", "engine_signing_secret", engine_owner),
)


def reseal() -> int:
    """Encrypt again, with the first key, whatever an older key encrypted. Returns how many."""
    first, moved = next(iter(_keys())), 0
    for table, column, owner in _PLACES:
        with service_session() as conn:
            # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
            rows = conn.execute(text(  # constant names from _PLACES
                f"SELECT ctid::text AS row, institution_id::text AS bank, {column} AS value FROM {table} "
                f"WHERE {column} IS NOT NULL AND {column} NOT LIKE :mine FOR UPDATE"),
                {"mine": f"{_MARK}{first}:%"}).all()
            for r in rows:
                try:
                    again = seal(unseal(r.value, owner(r.bank)), owner(r.bank))
                except SealError as e:
                    log.error("secret_unreadable", table=table, institution_id=r.bank, reason=str(e))
                    continue
                # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
                conn.execute(text(f"UPDATE {table} SET {column} = :v WHERE ctid = CAST(:row AS tid)"),
                             {"v": again, "row": r.row})
                moved += 1
    return moved
