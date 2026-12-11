"""portal-api no longer reads or writes ficium-auth's schema (retired 11 Dec 2026).

Logins live in Keycloak; db/101 drops auth_portal. Any SQL naming it would fail at run
time, so it fails here first.
"""
from __future__ import annotations

import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_no_code_touches_auth_portal() -> None:
    hits = [f"{f.relative_to(ROOT)}" for f in (ROOT / "app").rglob("*.py")
            if "auth_portal." in f.read_text()]
    assert hits == [], hits
