"""The guide banks build from (docs/API-INTEGRATION-GUIDE.md) says what the code does."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.api.v1.docs import bank_openapi
from app.core import ratelimit, webhooks
from app.core.scopes import SCOPE_KEYS
from app.core.webhook_events import WEBHOOK_EVENTS

GUIDE = (Path(__file__).resolve().parents[1] / "docs/API-INTEGRATION-GUIDE.md").read_text()
SECRET = webhooks.new_secret()


def _sample(language: str, name: str) -> str:
    return next(b for b in re.findall(rf"```{language}\n(.*?)```", GUIDE, re.S) if name in b)


def _message(age: int = 0) -> tuple[dict[str, str], bytes]:
    sent = int(time.time()) - age
    body = webhooks.encode("e-1", "bid.accepted", datetime.now(UTC), {"bid_id": "b", "note": "é"})
    return {"webhook-id": "e-1", "webhook-timestamp": str(sent),
            "webhook-signature": webhooks.sign(SECRET, "e-1", sent, body)}, body


def _python(secret: str, head: dict[str, str], body: bytes) -> bool:
    space: dict[str, Any] = {}
    exec(_sample("python", "from_ficium"), space)  # noqa: S102 - our own document
    return space["from_ficium"](secret, head, body)


def _node(secret: str, head: dict[str, str], body: bytes) -> bool:
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    script = _sample("javascript", "fromFicium") + """
    const [secret, headers, body] = JSON.parse(require("fs").readFileSync(0));
    console.log(fromFicium(secret, headers, Buffer.from(body, "hex")));"""
    out = subprocess.run(["node", "-e", script], input=json.dumps([secret, head, body.hex()]),
                         capture_output=True, text=True, check=True)
    return out.stdout.strip() == "true"


@pytest.mark.parametrize("check", [_python, _node])
def test_the_samples_accept_our_messages_and_no_others(check: Any) -> None:
    head, body = _message()
    assert check(SECRET, head, body)
    assert not check(SECRET, head, body.replace(b'"b"', b'"c"'))
    assert not check(webhooks.new_secret(), head, body)
    assert not check(SECRET, *_message(age=301))
    assert not check(SECRET, {**head, "webhook-timestamp": str(int(time.time()) + 1)}, body)
    other = webhooks.sign(webhooks.new_secret(), "e-1", 1, body)
    both = f"{other} {head['webhook-signature']}"
    assert check(SECRET, {**head, "webhook-signature": both}, body)


def test_every_event_scope_and_address_is_in_it_and_no_other() -> None:
    table = GUIDE.split("### Events")[1].split("\n---")[0]
    named = {e for row in table.splitlines() if row.startswith("| `")
             for e in re.findall(r"`([^`]+)`", row.split("|")[1])}
    assert named == set(WEBHOOK_EVENTS)
    assert set(re.findall(r"^\| `([a-z]+:[a-z]+)` \|", GUIDE, re.M)) == set(SCOPE_KEYS)

    real = {re.sub(r"\{\w+\}", "{}", p) for p in bank_openapi()["paths"]}
    told = {re.sub(r"\{\w+\}", "{}", p) for p in re.findall(r"/v1/[\w/{}.-]+", GUIDE)}
    assert told - {"/v1/docs", "/v1/openapi.json"} == real


def test_the_numbers_are_the_real_ones() -> None:
    def spoken(seconds: int) -> str:
        units = (("h", 3600), ("min", 60), ("s", 1))
        return next(f"{seconds // size} {unit}" for unit, size in units if seconds >= size)

    waits = [spoken(s) for s in webhooks.RETRY_AFTER_S]
    assert f"after {', '.join(waits[:-1])} and {waits[-1]}: {webhooks.ATTEMPTS} attempts" in GUIDE
    assert f"2xx within {webhooks.TIMEOUT_S:.0f} seconds" in GUIDE
    assert f"After {webhooks.WARN_AFTER} without success" in GUIDE
    assert f"After {webhooks.SWITCH_OFF_AFTER} without success" in GUIDE
    assert f"wait up to {webhooks.KEEP_WAITING}" in GUIDE and f"for {webhooks.KEEP_LOG}." in GUIDE
    assert f"{ratelimit.CALLER_LIMIT.amount} calls a minute" in GUIDE


def test_the_guide_lists_every_error_code() -> None:
    """The table is the code's own list, word for word."""
    from app.core.problems import BANK_CODES
    rows = re.findall(r"^\| `(\w+)` \| (\d{3}) \| (.*) \| (.*) \|$", GUIDE, re.M)
    assert {c: (int(status), means, fix) for c, status, means, fix in rows} == {
        c: (x.status, x.means, x.fix) for c, x in BANK_CODES.items()}
