"""A bank that Ficium has not approved yet (or has suspended) cannot use the
marketplace: no open requests, no bids, no declines, no borrower chat, by the
portal or by the /v1 API (db/086). Everything else in the portal stays open."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import app.core.live as live
from app import deps
from app.main import app

pytestmark = pytest.mark.real_live_check

BANK = "11111111-1111-4111-8111-111111111111"
CLAIMS = {"sub": "22222222-2222-4222-8222-222222222222", "institution_id": BANK,
          "role": "authenticated", "user_role": "institution_admin", "auth_method": "api_key",
          "scopes": ["marketplace:read", "bids:write"]}


class Svc:
    def __init__(self, live_: bool) -> None:
        self.live, self.sql = live_, []

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
        self.sql.append((str(stmt), params))
        return SimpleNamespace(scalar=lambda: self.live)


def _client(svc: Svc) -> tuple[TestClient, Any]:
    @contextmanager
    def _session():  # noqa: ANN202
        yield svc

    async def claims() -> dict[str, Any]:
        return CLAIMS

    app.dependency_overrides[deps.current_claims] = claims
    app.dependency_overrides[deps.api_or_jwt_claims] = claims
    p = patch.object(live, "service_session", _session)
    p.start()
    return TestClient(app, raise_server_exceptions=False), p


@pytest.fixture(autouse=True)
def _cleanup() -> Any:
    yield
    app.dependency_overrides.pop(deps.current_claims, None)
    app.dependency_overrides.pop(deps.api_or_jwt_claims, None)
    patch.stopall()


ROUTES = [
    ("GET", "/marketplace/requests", None),
    ("GET", "/marketplace/intelligence", None),
    ("POST", "/marketplace/bids", {}),
    ("POST", "/marketplace/requests/33333333-3333-4333-8333-333333333333/reject", {}),
    ("POST", "/marketplace/requests/33333333-3333-4333-8333-333333333333/messages", {}),
    ("GET", "/v1/requests", None),
    ("POST", "/v1/bids", {}),
]


@pytest.mark.parametrize("method,path,body", ROUTES)
def test_a_bank_that_is_not_live_is_refused_with_a_clear_reason(
    method: str, path: str, body: Any,
) -> None:
    svc = Svc(live_=False)
    c, _ = _client(svc)
    r = c.request(method, path, json=body)
    assert r.status_code == 403, (path, r.status_code, r.text)
    assert r.headers.get("x-ficium-reason") == "institution_not_live"
    assert "not live yet" in r.json()["detail"]
    assert any("institution.is_live" in q and p == {"i": BANK} for q, p in svc.sql)


def test_a_live_bank_passes_and_only_its_own_id_is_asked() -> None:
    svc = Svc(live_=True)
    with patch.object(live, "service_session", lambda: _ctx(svc)):
        live._check(CLAIMS)                 # live: no exception
    assert svc.sql and svc.sql[0][1] == {"i": BANK}


def test_a_caller_without_a_bank_is_left_to_the_route() -> None:
    live._check({"sub": "staff"})           # no institution_id: no query, no refusal


@contextmanager
def _ctx(svc: Svc):  # noqa: ANN202
    yield svc
