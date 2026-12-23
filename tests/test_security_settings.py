"""Setup > Security (ADR 0009): admin only, the bank's own realm only, never weaker than
Ficium's floor, and every change through locked four-eyes with readable lines."""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")

from app.core.realms import FLOOR  # noqa: E402
from app.deps import current_claims, tenant_conn  # noqa: E402
from app.main import app  # noqa: E402

INST = "31b3ee32-2864-4875-8920-cc5f27240971"
GOOD = {**FLOOR.to_dict(), "password_min_length": 14, "require_special": True,
        "second_factor": "either", "idle_timeout_minutes": 15}


class _R:
    def __init__(self, row: Any = None) -> None:
        self.row = row

    def mappings(self) -> _R:
        return self

    def first(self) -> Any:
        return self.row

    def fetchone(self) -> Any:
        return SimpleNamespace(**self.row) if self.row else None


class Conn:
    def __init__(self, realm: str | None) -> None:
        self.realm, self.sql, self.params, self.committed = realm, [], [], False

    def execute(self, stmt: Any, params: Any = None) -> _R:
        q = str(stmt)
        self.sql.append(q)
        self.params.append(params)
        if "submit_for_approval" in q:
            return _R({"id": "act-1", "status": "pending", "control": "dual"})
        if "FROM governance.action" in q:
            return _R(None)
        if "FROM institution.institution" in q:
            return _R({"keycloak_realm": self.realm, "portal_slug": "absa" if self.realm else None,
                       "security_policy": {}})
        return _R()

    def commit(self) -> None:
        self.committed = True


@contextmanager
def client(role: str = "institution_admin", realm: str | None = "bank-absa"):
    conn = Conn(realm)

    async def claims() -> dict:
        return {"sub": "u1", "institution_id": INST, "user_role": role, "member_id": "m1"}

    app.dependency_overrides[current_claims] = claims
    app.dependency_overrides[tenant_conn] = lambda: conn
    try:
        yield TestClient(app, raise_server_exceptions=False), conn
    finally:
        app.dependency_overrides.clear()


def p_of(conn: Conn) -> dict[str, Any]:
    return next(p for q, p in zip(conn.sql, conn.params, strict=True) if "submit_for_approval" in q)


def test_get_shows_policy_floor_and_address() -> None:
    with client() as (c, _):
        r = c.get("/institution/security")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["own_sign_in"] is True and body["policy"] == FLOOR.to_dict()
    assert body["limits"]["password_min_length"] == {"min": 12, "max": 64}
    assert body["sign_in_address"].startswith("https://absa.")


def test_change_goes_to_locked_four_eyes_with_readable_lines() -> None:
    with client() as (c, conn):
        r = c.put("/institution/security", json=GOOD)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending_approval" and conn.committed
    p = json.loads(p_of(conn)["p"])
    assert p["policy"]["password_min_length"] == 14
    assert p["rule_1"] == ("at least 14 characters, with a special character "
                           "(was at least 12 characters)")
    assert p_of(conn)["cat"] == "security.policy_update"


def test_weaker_than_the_floor_is_refused() -> None:
    with client() as (c, conn):
        r = c.put("/institution/security", json={**GOOD, "password_min_length": 8})
    assert r.status_code == 422 and "Minimum password length" in r.text
    assert not conn.committed


def test_admins_only() -> None:
    with client(role="member") as (c, conn):
        r = c.put("/institution/security", json=GOOD)
    assert r.status_code == 403 and not conn.committed


def test_a_bank_on_the_shared_sign_in_cannot_set_its_own() -> None:
    with client(realm=None) as (c, conn):
        r = c.put("/institution/security", json=GOOD)
    assert r.status_code == 409 and not conn.committed
