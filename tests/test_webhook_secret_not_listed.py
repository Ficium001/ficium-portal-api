"""A bank session never reads a webhook's signing secret (db/102).

GET /webhooks used to be served by a catalog handler doing SELECT * on institution.webhook,
which returned signing_secret to every member of the bank. The webhooks router answers it
now, without the secret, and the secret is read only as portal_service.
"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_catalog_no_longer_serves_webhooks() -> None:
    # It was registered before the webhooks router, so it answered GET /webhooks.
    assert '"/webhooks"' not in (ROOT / "app/api/catalog.py").read_text()


def test_no_select_star_on_webhook() -> None:
    star = re.compile(r"SELECT\s+\*\s+FROM\s+institution\.webhook\b", re.I)
    # core/webhooks.py sends them: it needs the secret, and runs as the service only.
    hits = [str(f.relative_to(ROOT)) for f in (ROOT / "app").rglob("*.py")
            if f != ROOT / "app/core/webhooks.py" and star.search(f.read_text())]
    assert hits == [], hits


def test_secret_read_only_in_service_sessions() -> None:
    # core/webhooks.py is the delivery worker: every caller passes a service_session().
    worker = ROOT / "app/core/webhooks.py"
    for f in (ROOT / "app").rglob("*.py"):
        if f == worker:
            continue
        src = f.read_text()
        for m in re.finditer(r"SELECT\b[^\"]*?\bsigning_secret\b", src):
            before = src[max(0, m.start() - 300): m.start()]
            assert "svc.execute" in before or "service_session" in before, (
                f"{f.relative_to(ROOT)}: signing_secret selected outside a service session")
