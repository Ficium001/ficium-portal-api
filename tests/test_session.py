"""GET /session: one context shape for ficium-auth and Keycloak callers."""
from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.api import session as session_mod
from app.deps import current_claims
from app.main import app

SUB = "87189d8d-5388-442f-a53b-8b1523b66756"
INST = "98510795-e46e-44f1-877e-288ec6d1e15c"
MEMBER = "11111111-2222-3333-4444-555555555555"


class _Rows:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def mappings(self) -> _Rows:
        return self

    def first(self) -> dict[str, Any] | None:
        return self._row


class _Conn:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row
        self.calls: list[dict[str, Any]] = []

    def execute(self, _stmt: Any, params: dict[str, Any]) -> _Rows:
        self.calls.append(params)
        return _Rows(self.row)


def _client(claims: dict[str, Any], conn: _Conn) -> TestClient:
    async def fake_claims() -> dict[str, Any]:
        return claims

    @contextlib.contextmanager
    def fake_tenant(c: dict[str, Any]) -> Iterator[_Conn]:
        assert c is claims or c == claims   # RLS scope is the caller's own claims
        yield conn

    app.dependency_overrides[current_claims] = fake_claims
    patcher = patch.object(session_mod, "tenant_session", fake_tenant)
    patcher.start()
    _patchers.append(patcher)
    return TestClient(app)


_patchers: list[Any] = []


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    yield
    app.dependency_overrides.clear()
    while _patchers:
        _patchers.pop().stop()


def test_keycloak_caller_gets_bank_context_and_name() -> None:
    claims = {"sub": SUB, "idp": "keycloak", "email": "k@example.com",
              "user_role": "institution_admin", "institution_id": INST,
              "member_id": MEMBER, "module_permissions": ["inst:deals"]}
    conn = _Conn({"member_id": MEMBER, "full_name": "Namara Jeebun", "email": "k@example.com",
                  "country": "MU", "currency": "MUR", "locale": "en-MU",
                  "id_document_label": "NIC"})
    r = _client(claims, conn).get("/session")
    assert r.status_code == 200
    body = r.json()
    assert body == {
        "sub": SUB, "idp": "keycloak", "email": "k@example.com",
        "user_role": "institution_admin", "institution_id": INST, "member_id": MEMBER,
        "module_permissions": ["inst:deals"], "display_name": "Namara Jeebun",
        "idle_timeout_minutes": 5,           # the bank's policy; {} = the default
        "market": {"country": "MU", "currency": "MUR", "locale": "en-MU",
                  "id_document_label": "NIC"},
    }
    assert conn.calls == [{"sub": SUB}, {"iid": INST}]


def test_ficium_auth_caller_keeps_token_values() -> None:
    claims = {"sub": SUB, "idp": "ficium-auth", "email": "a@example.com",
              "user_role": "member", "institution_id": INST, "display_name": "From Token",
              "module_permissions": []}
    conn = _Conn({"member_id": MEMBER, "full_name": "From DB", "email": "db@example.com",
                  "country": "MU", "currency": "MUR", "locale": "en-MU",
                  "id_document_label": "NIC"})
    body = _client(claims, conn).get("/session").json()
    assert body["display_name"] == "From Token"     # token value wins
    assert body["email"] == "a@example.com"
    assert body["member_id"] == MEMBER              # filled from the bank DB


def test_platform_admin_needs_no_bank_connection() -> None:
    claims = {"sub": SUB, "idp": "ficium-auth", "user_role": "super_admin"}
    conn = _Conn(None)
    body = _client(claims, conn).get("/session").json()
    assert body["user_role"] == "super_admin"
    assert body["institution_id"] is None
    assert conn.calls == []                          # never opened a bank session


def test_requires_a_login() -> None:
    with TestClient(app) as c:
        assert c.get("/session").status_code in (401, 403)
