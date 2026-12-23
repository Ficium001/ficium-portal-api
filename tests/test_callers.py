"""Who is calling and how much: the address, the limits, and the two doors (people and keys)."""
from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from limits import parse

from app.core import ratelimit
from app.core.client_ip import client_ip, forwarded_ip, is_public
from app.core.config import settings
from app.core.observability import RequestObservabilityMiddleware
from app.main import app

TUNNEL, CALLER = "100.64.0.3", "102.119.0.7"


def _request(peer: str = TUNNEL, **headers: str) -> Request:
    return Request({"type": "http", "client": (peer, 1), "headers": [
        (k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]})


def test_the_header_counts_only_when_the_tunnel_is_the_one_way_in(monkeypatch: Any) -> None:
    call = _request(cf_connecting_ip=CALLER)
    assert client_ip(call) == TUNNEL                    # off: anyone could have written it
    monkeypatch.setattr(settings, "trust_cf_connecting_ip", True)
    assert client_ip(call) == CALLER
    assert client_ip(_request(cf_connecting_ip="1.2.3.4, 5.6.7.8")) == TUNNEL
    assert client_ip(_request()) == TUNNEL              # another service of ours, not Cloudflare


def test_x_forwarded_for_is_never_the_callers_address(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "trust_cf_connecting_ip", True)
    forged = _request(cf_connecting_ip=CALLER, x_forwarded_for="8.8.8.8")
    assert client_ip(forged) == CALLER
    assert forwarded_ip(forged) == "8.8.8.8"            # only to share a limit out


def test_only_a_real_address_is_counted_by_address() -> None:
    assert is_public(CALLER) and not is_public(TUNNEL) and not is_public("10.0.0.1")
    assert not is_public(None)


@pytest.fixture()
def flooded(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(ratelimit, "FLOOD_LIMIT", parse("3/minute"))
    monkeypatch.setattr(settings, "trust_cf_connecting_ip", True)
    ratelimit._window.storage.reset()
    small = FastAPI()
    small.add_middleware(RequestObservabilityMiddleware)

    @small.get("/x")
    async def x() -> dict[str, bool]:
        return {"ok": True}

    yield TestClient(small)
    ratelimit._window.storage.reset()


def test_one_address_cannot_flood_the_api_for_the_others(flooded: TestClient) -> None:
    def call(ip: str) -> Any:
        return flooded.get("/x", headers={"cf-connecting-ip": ip})

    assert [call(CALLER).status_code for _ in range(4)] == [200, 200, 200, 429]
    refused = call(CALLER)
    assert refused.json()["error"] == "rate_limited" and int(refused.headers["retry-after"]) > 0
    assert refused.headers["x-request-id"]
    assert call("41.212.200.9").status_code == 200


def test_everyone_behind_one_private_address_is_not_one_caller(flooded: TestClient) -> None:
    assert {flooded.get("/x").status_code for _ in range(10)} == {200}


# ── The bank API's reference ─────────────────────────────────────────────────

def test_a_bank_can_read_its_api_and_nothing_else() -> None:
    client = TestClient(app)
    spec = client.get("/v1/openapi.json").json()
    assert "/v1/bids" in spec["paths"] and "/v1/requests" in spec["paths"]
    assert all(p.startswith("/v1/") for p in spec["paths"])
    assert not [p for p in spec["paths"] if p.startswith(("/v1/autobid", "/v1/entitlements"))]
    assert spec["security"] == [{"ApiKey": []}]
    assert "/v1/openapi.json" in client.get("/v1/docs").text


@pytest.mark.parametrize("path", ["/docs", "/openapi.json", "/redoc", "/metrics"])
def test_what_names_every_route_is_closed(path: str) -> None:
    assert TestClient(app).get(path).status_code == 404
