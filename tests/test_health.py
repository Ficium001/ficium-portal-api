import httpx
import pytest
from fastapi.testclient import TestClient

import app.main as m
from app.core import health


@pytest.fixture
def client(monkeypatch):
    # init_pool is skipped in unit context; health needs no DB.
    async def _noop():  # avoid real DB connection at startup
        return None

    monkeypatch.setattr(m, "init_pool", _noop)
    monkeypatch.setattr(m, "close_pool", _noop)
    with TestClient(m.app) as c:
        yield c


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["service"] == "ficium-portal-api"


@pytest.mark.parametrize("what", ["database", "sign-in"])
def test_it_says_when_something_does_not_work(client, monkeypatch, what):
    asked, broken = [], True

    def work():
        asked.append(1)
        if broken:
            raise RuntimeError("password=hunter2")

    monkeypatch.setitem(health.CHECKS, what, health.Check(what, work))
    r = client.get(f"/health/{what}")
    assert (r.status_code, r.json()) == (503, {"status": "down"})
    client.get(f"/health/{what}")
    assert len(asked) == 1, "anybody may ask, so not every question is work"
    broken = False
    health.CHECKS[what]._at = float("-inf")
    r = client.get(f"/health/{what}")
    assert (r.status_code, r.json()) == (200, {"status": "ok"})


def test_sign_in_needs_a_new_token(monkeypatch):
    answer = 200
    monkeypatch.setattr(health.httpx, "post", lambda url, **kw: httpx.Response(
        answer, request=httpx.Request("POST", url)))
    health.sign_in()
    answer = 500            # what Keycloak said when its database had stopped
    with pytest.raises(httpx.HTTPStatusError):
        health.sign_in()

