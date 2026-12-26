"""
Two regressions found together in Oct 2026 via the workflow editor's
"Failed to fetch":

1. A 500 carried no CORS header, so browsers reported a CORS error instead
   of the failure (the Aug 2026 handler assumed it ran inside CORSMiddleware;
   Starlette actually runs Exception handlers outermost).
2. `:param::type` in text() SQL is not a bind parameter in SQLAlchemy (the
   `::` stops the match), so Postgres received a literal ":sk::..." and every
   workflow create / add-stage / edit-stage failed with a syntax error.
"""
from __future__ import annotations

import os
import pathlib
import re

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")

from app import main  # noqa: E402

_boom_path = "/__test_boom"
if not any(getattr(r, "path", None) == _boom_path for r in main.app.routes):
    @main.app.get(_boom_path, include_in_schema=False)
    def _boom() -> None:
        raise RuntimeError("deliberate")


def _get(origin: str | None):
    headers = {"Origin": origin} if origin else {}
    return TestClient(main.app, raise_server_exceptions=False).get(_boom_path, headers=headers)


def test_500_from_allowed_origin_is_readable_by_the_browser() -> None:
    allowed = "https://portal.ficium.net"
    r = _get(allowed)
    assert r.status_code == 500
    assert r.headers.get("access-control-allow-origin") == allowed
    # The id a person quotes is on screen, in the header, and in the log line of the error.
    assert r.json()["request_id"] == r.headers["x-request-id"] and "support" in r.json()["detail"]


def test_500_to_unknown_origin_gets_no_cors() -> None:
    r = _get("https://evil.example")
    assert r.status_code == 500
    assert "access-control-allow-origin" not in r.headers


def _may_call(origin: str) -> bool:
    """Asked the way a browser asks, before it sends the real call."""
    r = TestClient(main.app).options("/health", headers={
        "Origin": origin, "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization"})
    allowed = r.headers.get("access-control-allow-origin") == origin
    assert allowed == bool(main._cors_headers(_Asks(origin)))  # type: ignore[arg-type]  # a 500 says the same
    return allowed


class _Asks:
    def __init__(self, origin: str) -> None:
        self.headers = {"origin": origin}


@pytest.mark.parametrize("origin", [
    "https://portal.ficium.net", "https://portal-uat.ficium.net",
    "https://mcb.portal.ficium.net", "https://mcb.portal-uat.ficium.net"])
def test_the_portal_may_call_from_a_browser(origin: str) -> None:
    assert _may_call(origin)


@pytest.mark.parametrize("origin", [
    "https://app.ficium.net", "https://app-uat.ficium.net", "http://portal.ficium.net", "https://ficium.net",
    "https://notportal.ficium.net", "https://a.b.portal.ficium.net", "https://portal.ficium.net.example.com",
    "https://portal.example.com", "null"])
def test_no_other_site_may(origin: str) -> None:
    assert not _may_call(origin)


def test_no_param_cast_shorthand_in_sql() -> None:
    """`:name::type` silently isn't bound. Use CAST(:name AS type)."""
    bad = re.compile(r"(?<![:\w]):[A-Za-z_]\w*::")
    root = pathlib.Path(__file__).resolve().parents[1] / "app"
    hits = [f"{p.relative_to(root)}:{i}"
            for p in root.rglob("*.py")
            for i, line in enumerate(p.read_text().splitlines(), 1) if bad.search(line)]
    assert hits == [], hits
