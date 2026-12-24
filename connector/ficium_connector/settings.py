"""What the bank sets. Every value can also come from a file (NAME_FILE), which is how Docker, Kubernetes
and password vaults hand over a secret without showing it in the process list."""
from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class SettingsError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)       # holds a password
    ficium_url: str
    keys: Path
    schema: str | None
    database_args: dict[str, Any] = field(repr=False)
    ca_file: str | None
    clients_per_hour: int
    workers: int

    @classmethod
    def read(cls, env: Mapping[str, str] = os.environ) -> Settings:
        def get(name: str, default: str | None = None) -> str:
            if path := env.get(f"FICIUM_{name}_FILE"):
                try:
                    return Path(path).read_text().strip()
                except OSError as e:
                    raise SettingsError(f"FICIUM_{name}_FILE: {e.strerror}: {path}") from e
            value = env.get(f"FICIUM_{name}", default)
            if value is None:
                raise SettingsError(f"Set FICIUM_{name}")
            return value.strip()

        def number(name: str, default: int, most: int) -> int:
            try:
                n = int(get(name, str(default)))
            except ValueError as e:
                raise SettingsError(f"FICIUM_{name} must be a number") from e
            if not 1 <= n <= most:
                raise SettingsError(f"FICIUM_{name} must be 1 to {most}")
            return n

        url = get("URL").rstrip("/")
        if not url.startswith("https://") and not url.startswith("http://127.0.0.1"):
            raise SettingsError("FICIUM_URL must start with https://")
        try:
            args = json.loads(get("DATABASE_ARGS", "{}"))
        except ValueError as e:
            raise SettingsError("FICIUM_DATABASE_ARGS must be JSON, for example {\"ssl_server_dn_match\": true}") from e
        return cls(database_url=get("DATABASE_URL"), ficium_url=url, keys=Path(get("KEYS", "/var/lib/ficium/keys.json")),
                   schema=get("DATABASE_SCHEMA", "") or None, database_args=args, ca_file=get("CA_FILE", "") or None,
                   clients_per_hour=number("CLIENTS_PER_HOUR", 2000, 1_000_000), workers=number("WORKERS", 4, 32))
