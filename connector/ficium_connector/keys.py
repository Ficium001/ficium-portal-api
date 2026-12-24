"""This connector's own keys. Made here, on the bank's machine, and never sent anywhere.

The file is the connector's identity: whoever has it can open what Ficium sends this bank. Back it up like
any other private key. If it is lost, what Ficium had not delivered yet cannot be opened by anyone."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from .wire import b64, fingerprint, unb64


class KeysError(Exception):
    pass


@dataclass
class Keys:
    sign: Ed25519PrivateKey
    seal: X25519PrivateKey
    connector_id: str = ""
    bank: str = ""
    ficium: tuple[str, ...] = ()        # Ficium's public signing keys, trusted since the enrolment
    path: Path | None = None

    @classmethod
    def new(cls) -> Keys:
        return cls(Ed25519PrivateKey.generate(), X25519PrivateKey.generate())

    @property
    def public(self) -> tuple[str, str]:
        return b64(self.sign.public_key().public_bytes_raw()), b64(self.seal.public_key().public_bytes_raw())

    @property
    def fingerprint(self) -> str:
        return fingerprint(*(unb64(k) for k in self.public))

    def save(self, path: Path) -> None:
        """Readable by this user only, and never half written."""
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        new = path.with_suffix(".new")
        with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump({"connector_id": self.connector_id, "bank": self.bank, "ficium": list(self.ficium),
                       "sign": b64(self.sign.private_bytes_raw()), "seal": b64(self.seal.private_bytes_raw())}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(new, path)

    @classmethod
    def load(cls, path: Path) -> Keys:
        try:
            d = json.loads(path.read_text())
            return cls(Ed25519PrivateKey.from_private_bytes(unb64(d["sign"])),
                       X25519PrivateKey.from_private_bytes(unb64(d["seal"])),
                       d["connector_id"], d["bank"], tuple(d["ficium"]), path)
        except FileNotFoundError:
            raise KeysError(f"Not enrolled yet: there is no {path}. Run: ficium-connector enrol CODE") from None
        except (OSError, ValueError, KeyError) as e:
            raise KeysError(f"{path} cannot be read ({type(e).__name__}). Restore it from your backup.") from e
