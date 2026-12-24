"""Shared test setup.

Route tests run without a database. The marketplace "is this bank live?" check
(app/core/live.py, db/086) would need one, so by default every bank counts as
live; tests/test_live_lock.py turns that off to prove an unapproved bank is
refused (mark a test with @pytest.mark.real_live_check to do the same). For the
same reason no bank is on-premise there; on a real database the real check runs.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

# Route tests have no database: the loops that empty the approval outbox and the webhook
# queue would start with every TestClient and fail against it. Their own tests call them.
os.environ.setdefault("APPROVAL_OUTBOX_ENABLED", "false")
os.environ.setdefault("WEBHOOK_QUEUE_ENABLED", "false")
os.environ.setdefault("SECRETS_KEY", "MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE=")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "real_live_check: use the real institution-live check")


@pytest.fixture(autouse=True)
def _banks_are_live(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    if request.node.get_closest_marker("real_live_check"):
        yield
        return
    import app.core.live as live
    monkeypatch.setattr(live, "_check", lambda claims: None)
    yield


@pytest.fixture(autouse=True)
def _no_bank_is_on_premise(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.onprem import keep
    if "bank" not in request.fixturenames:
        monkeypatch.setattr(keep, "keeps_own", lambda conn, institution_id: False)


# ── A real bank on a real database (tests/bank_cell.py) ──────────────────────

@pytest.fixture(scope="module")
def bank() -> Any:
    from tests import bank_cell
    if not bank_cell.DSN:
        pytest.skip("BID_RULES_DSN not set")
    with bank_cell.cell() as c:
        yield c


@pytest.fixture()
def api(bank: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The whole application on that database. api(who).get(...) calls as ann, bob, sam or zoe;
    api(key=...) as a bank's system. Only the token check is replaced: Keycloak is not here."""
    from fastapi.testclient import TestClient

    from app import deps, main
    from app.core import db, ratelimit

    async def verified(token: str, **_: Any) -> dict[str, Any]:
        if token not in bank.uid:
            raise deps.TokenError("Invalid token.")
        return {"sub": bank.uid[token], "amr": ["otp"]}

    monkeypatch.setattr(deps, "verify_token", verified)
    monkeypatch.setattr(main.settings, "database_url", bank.app_dsn)
    monkeypatch.setattr(main.settings, "webhook_queue_enabled", False)   # tests run it by hand
    monkeypatch.setattr(db, "ssl_connect_args", lambda *_: {"sslmode": "prefer"})
    ratelimit._window.storage.reset()
    ratelimit.limiter.reset()
    with TestClient(main.app, raise_server_exceptions=False) as client:
        class As:
            def __init__(self, who: str | None, key: str | None) -> None:
                self.head = {"Authorization": f"Bearer {key or who}"}

            def __getattr__(self, method: str) -> Any:
                return lambda path, **kw: getattr(client, method)(
                    path, headers={**self.head, **kw.pop("headers", {})}, **kw)

        def as_(who: str | None = None, key: str | None = None) -> As:
            return As(who, key)

        as_.client = client         # type: ignore[attr-defined]
        yield as_
