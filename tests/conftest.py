"""Shared test setup.

Route tests run without a database. The marketplace "is this bank live?" check
(app/core/live.py, db/086) would need one, so by default every bank counts as
live; tests/test_live_lock.py turns that off to prove an unapproved bank is
refused (mark a test with @pytest.mark.real_live_check to do the same).
"""

from __future__ import annotations

import os
from typing import Any

import pytest

# Route tests have no database: the approval outbox loop (app/core/approval_outbox.py)
# would start with every TestClient and fail against it. Its own tests call it directly.
os.environ.setdefault("APPROVAL_OUTBOX_ENABLED", "false")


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
