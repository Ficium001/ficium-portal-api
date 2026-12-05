"""The webhook event catalog is the only list (app/core/webhook_events.py)."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.api import webhooks as api
from app.core import approval_outbox
from app.core.webhook_events import CATALOG, WEBHOOK_EVENTS
from app.deps import current_claims
from app.main import app

APP = Path(__file__).resolve().parents[1] / "app"


def test_every_event_the_code_dispatches_can_be_subscribed_to() -> None:
    # request.rejected was dispatched but missing from the list: nobody could receive it.
    sent: set[str] = set()
    for path in APP.rglob("*.py"):
        sent |= set(re.findall(r'dispatch_event\(\s*[^,]+,\s*"([a-z_.]+)"', path.read_text()))
    assert sent, "pattern found no dispatch_event calls"
    assert sent - WEBHOOK_EVENTS == set()


def test_every_outbox_event_is_in_the_catalog() -> None:
    src = (APP / "core" / "approval_outbox.py").read_text()
    events = set(re.findall(r'event == "((?:approval|esign)\.[a-z_.]+)"', src))
    assert len(events) == 11 and events <= WEBHOOK_EVENTS


def test_catalog_keys_are_unique_and_described() -> None:
    keys = [e.key for e in CATALOG]
    assert len(keys) == len(set(keys))
    assert all(e.group and e.label and e.description.endswith(".") for e in CATALOG)


def test_subscriptions_are_validated_against_the_catalog() -> None:
    assert api._VALID_EVENTS is WEBHOOK_EVENTS
    assert approval_outbox.WEBHOOK_EVENTS is WEBHOOK_EVENTS


def test_portal_reads_the_catalog() -> None:
    async def claims() -> dict[str, Any]:
        return {"sub": "u", "institution_id": "i", "user_role": "institution_admin"}

    app.dependency_overrides[current_claims] = claims
    try:
        r = TestClient(app).get("/webhooks/events")
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 200
    body = r.json()
    assert [e["key"] for e in body] == [e.key for e in CATALOG]
    assert {"Marketplace", "Deals", "Approvals", "E-signature"} == {e["group"] for e in body}
