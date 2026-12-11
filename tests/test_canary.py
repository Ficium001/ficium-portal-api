"""scripts/canary.py: an unsigned probe must read 401 as ON and 503 as OFF."""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import canary  # noqa: E402


def _with(monkeypatch: pytest.MonkeyPatch, status: int, body: str = "") -> None:
    transport = httpx.MockTransport(lambda req: httpx.Response(status, text=body))
    monkeypatch.setattr(canary, "_client", lambda: httpx.Client(transport=transport))


def test_signature_required_means_on(monkeypatch: pytest.MonkeyPatch) -> None:
    _with(monkeypatch, 401, '{"error":"bad_signature"}')
    assert canary.unsigned_probe("https://x/integration/v1/events", "keys not set")()[0] == "PASS"


def test_503_means_off_and_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    _with(monkeypatch, 503, '{"error":"integration_disabled"}')
    status, detail = canary.unsigned_probe("https://x/integration/v1/events", "keys not set")()
    assert status == "FAIL" and "OFF: keys not set" in detail and "integration_disabled" in detail


@pytest.mark.parametrize("code", [200, 404, 500])
def test_anything_else_fails(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    _with(monkeypatch, code)
    assert canary.unsigned_probe("https://x", "off")()[0] == "FAIL"


def test_health(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"status": "ok", "version": "1.2"})
    )
    monkeypatch.setattr(canary, "_client", lambda: httpx.Client(transport=transport))
    assert canary.health() == ("PASS", "up, version 1.2")


def test_a_crashing_check_is_reported_not_raised() -> None:
    canary.results.clear()

    def boom() -> tuple[str, str]:
        raise RuntimeError("APP_DB_DSN not set")

    canary.record("x", boom)
    assert canary.results[0].status == "FAIL" and "APP_DB_DSN not set" in canary.results[0].detail
    canary.results.clear()


# ── Cloudflare Access (UAT front ends) ───────────────────────────────────────

GATE = {"location": "https://ficium.cloudflareaccess.com/cdn-cgi/access/login/app-uat.ficium.net"}


def test_probe_behind_access_warns_not_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = httpx.MockTransport(lambda req: httpx.Response(302, headers=GATE))
    monkeypatch.setattr(canary, "_client", lambda: httpx.Client(transport=transport))
    status, detail = canary.unsigned_probe(
        "https://app-uat.ficium.net/api/internal?op=events", "x"
    )()
    assert status == "WARN" and "Cloudflare Access" in detail


def test_probe_sends_the_access_token_when_set(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.update(req.headers)
        return httpx.Response(401, text='{"error":"bad_signature"}')

    monkeypatch.setattr(
        canary, "ACCESS", {"CF-Access-Client-Id": "id", "CF-Access-Client-Secret": "s"}
    )
    monkeypatch.setattr(
        canary, "_client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert (
        canary.unsigned_probe("https://app-uat.ficium.net/api/internal?op=events", "x")()[0]
        == "PASS"
    )
    assert seen["cf-access-client-id"] == "id"


def _page(monkeypatch: pytest.MonkeyPatch, handler) -> tuple[str, str]:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(
        canary, "_page_client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    return canary.page("https://portal-uat.ficium.net")()


def test_page_behind_access_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _page(monkeypatch, lambda r: httpx.Response(302, headers=GATE))[0] == "WARN"


def test_page_up_passes_and_app_redirects_are_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/":
            return httpx.Response(302, headers={"location": "https://portal-uat.ficium.net/login"})
        return httpx.Response(200, text="<html>")

    assert _page(monkeypatch, handler) == ("PASS", "HTTP 200")


def test_page_error_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _page(monkeypatch, lambda r: httpx.Response(502))[0] == "FAIL"


def test_defaults_are_the_current_hosts() -> None:
    assert canary.APP_URL == "https://app-uat.ficium.net"
    assert canary.PORTAL_URL == "https://portal-uat.ficium.net"
