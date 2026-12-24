# ruff: noqa: E501  (the same file as connector/ficium_connector/wire.py)
"""What Ficium and a bank's connector say to each other, and how it is protected.

The same file is on both sides: app/core/onprem/wire.py and connector/ficium_connector/wire.py
(tests/test_onprem_wire.py fails when they differ). Two locks, besides TLS:

  sealed   HPKE, RFC 9180 (X25519, HKDF-SHA256, AES-256-GCM). What Ficium sends opens only with the
           connector's key, which never leaves the bank. An answer opens only with a key that the
           asking Ficium process made for that one question and never stored. So Ficium's database,
           its backups, a proxy or the edge hold nothing they can read.
  signed   Ed25519. The connector does only what Ficium signed, and Ficium listens only to what the
           connector signed. Somebody who can write to Ficium's database still cannot ask a bank for
           anything: the signing key is not in it.

A message is a small JSON head and, for a file, its bytes behind it.
"""
from __future__ import annotations

import base64
import hashlib
import json
import struct
from typing import Any

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

VERSION = "ficium-connector/1"
MAX_FILE = 20 * 1024 * 1024
MAX_MESSAGE = MAX_FILE + 256 * 1024
CLOCK_S = 120       # how far apart the two clocks may be

_suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_256_GCM)


class WireError(ValueError):
    """Not for us, not from who it says, or changed on the way."""


# ── Text forms ───────────────────────────────────────────────────────────────

def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def unb64(text: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except ValueError as e:
        raise WireError("not base64") from e


def fingerprint(*public_keys: bytes) -> str:
    """Short enough to compare by eye or read out on the phone: 4F2A 91C0 7B3D 55E1 09AC."""
    h = hashlib.sha256(b"".join(public_keys)).hexdigest().upper()[:20]
    return " ".join(h[i:i + 4] for i in range(0, 20, 4))


# ── Signed ───────────────────────────────────────────────────────────────────

def _signed_text(parts: tuple[str, ...]) -> bytes:
    if any("\n" in p for p in parts):
        raise WireError("a signed part has a line break")
    return "\n".join((VERSION, *parts)).encode()


def sign(key: Ed25519PrivateKey, *parts: str) -> str:
    return b64(key.sign(_signed_text(parts)))


def signed_by(public_key: bytes, signature: str, *parts: str) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(unb64(signature), _signed_text(parts))
        return True
    except (InvalidSignature, ValueError):
        return False


def message_parts(connector_id: str, message_id: str, reply_key: str | None, box: bytes) -> tuple[str, ...]:
    """What Ficium signs on every message."""
    return ("message", connector_id, message_id, reply_key or "-", hashlib.sha256(box).hexdigest())


def request_parts(connector_id: str, at: int, method: str, path: str, body: bytes) -> tuple[str, ...]:
    """What the connector signs on every call."""
    return ("request", connector_id, str(at), method.upper(), path, hashlib.sha256(body).hexdigest())


def trust_parts(connector_id: str, keys: list[str]) -> tuple[str, ...]:
    """Ficium's signing keys from now on, signed with one the connector already trusts."""
    return ("trust", connector_id, *keys)


def enrol_parts(code: str, sign_key: str, seal_key: str) -> tuple[str, ...]:
    """Proves that whoever sends the public keys holds the private one."""
    return ("enrol", hashlib.sha256(code.encode()).hexdigest(), sign_key, seal_key)


# ── Sealed ───────────────────────────────────────────────────────────────────

def _about(kind: str, connector_id: str, message_id: str) -> bytes:
    return f"{VERSION}|{kind}|{connector_id}|{message_id}".encode()


def _pack(head: dict[str, Any], blob: bytes) -> bytes:
    j = json.dumps(head, separators=(",", ":"), ensure_ascii=False, default=str).encode()
    return struct.pack(">I", len(j)) + j + blob


def _unpack(raw: bytes) -> tuple[dict[str, Any], bytes]:
    (n,) = struct.unpack(">I", raw[:4])
    head = json.loads(raw[4:4 + n])
    if not isinstance(head, dict):
        raise WireError("not a message")
    return head, raw[4 + n:]


def seal(kind: str, connector_id: str, message_id: str, to: bytes, head: dict[str, Any], blob: bytes = b"") -> bytes:
    """kind is "ask" (Ficium to the bank) or "answer". A box made for one message opens as no other."""
    return _suite.encrypt(_pack(head, blob), X25519PublicKey.from_public_bytes(to),
                          _about(kind, connector_id, message_id))


def unseal(kind: str, connector_id: str, message_id: str, key: X25519PrivateKey, box: bytes) -> tuple[dict[str, Any], bytes]:
    try:
        return _unpack(_suite.decrypt(box, key, _about(kind, connector_id, message_id)))
    except (InvalidTag, ValueError, struct.error) as e:
        raise WireError("this box does not open here") from e
