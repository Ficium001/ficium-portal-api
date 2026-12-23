"""The databases the writing suites may use: throwaway ones on this machine, nothing else.

These suites create banks, people and deals and switch roles. They roll everything back, but
they used to do it on the live databases, with logins that could change anything there. A
connection string that leaves this machine now stops the run before the first connection.
"""

from __future__ import annotations

import os

from psycopg2.extensions import parse_dsn

LOCAL = {"localhost", "127.0.0.1", "::1"}


def is_local(dsn: str) -> bool:
    """True only when every host the string names is this machine. No host named is a no:
    libpq would then take it from the environment."""
    parts = parse_dsn(dsn)
    if "service" in parts:
        return False
    hosts = [h for key in ("host", "hostaddr") for h in str(parts.get(key) or "").split(",") if h]
    return bool(parts.get("host")) and not os.environ.get("PGHOSTADDR") and all(
        h in LOCAL or h.startswith("/") for h in hosts
    )


def throwaway_dsn(name: str) -> str | None:
    dsn = os.environ.get(name)
    if dsn and not is_local(dsn):
        raise RuntimeError(
            f"{name} is not a database on this machine. These tests write, so they only run on "
            "a throwaway one: see tests/INTEGRATION_SETUP.md"
        )
    return dsn or None
