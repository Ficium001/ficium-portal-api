# ruff: noqa: E501, F811 — SQL and the shared fixtures
"""The second person decides on the rule they read, next to the one it replaces."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.api import autobid
from app.core import entitlements, four_eyes
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")

RULE: dict[str, Any] = {
    "predicate": {"field": "product", "op": "eq", "value": "mortgage"},
    "action": {"rate_pct": 8.75, "rate_type": "fixed", "amount": {"mode": "requested"}, "term": {"mode": "requested"},
               "rate_valid_days": 14, "fees": []},
    "guardrails": {"max_bids_per_day": 5, "max_amount_per_day": 1e7}}


def _priced(rate: float) -> dict[str, Any]:
    return {**RULE, "action": {**RULE["action"], "rate_pct": rate}}


@pytest.fixture
def b(f: Flow, monkeypatch: pytest.MonkeyPatch) -> Any:
    from app.api import bids

    for m in (autobid, entitlements, four_eyes):
        monkeypatch.setattr(m, "service_session", bids.service_session)
    entitlements.invalidate_cache()
    w = f.w
    # CI's database starts without the list of modules.
    w.q("INSERT INTO entitlements.module (module_code, name, billing_model) VALUES ('AUTOBID', 'Autobid', 'flat') ON CONFLICT DO NOTHING")
    w.q("INSERT INTO entitlements.institution_entitlement (institution_id, module_code, valid_from) VALUES (%s, 'AUTOBID', now() - interval '1 day')", w.bank)
    w.q("""UPDATE institution."group" SET module_permissions = array_append(module_permissions, 'inst:autobid') WHERE institution_id = %s""", w.bank)
    w.q("UPDATE institution.member SET member_role = 'checker' WHERE id = %s", w.checker)

    def call(who: str, method: str, path: str, body: Any = None) -> Any:
        kw = {} if body is None else {"json": body}
        return getattr(f.as_(who).http, method)(f"/v1/autobid/rules{path}", **kw)

    return call


def _submitted(b: Any, w: Any) -> tuple[str, str]:
    r = b(w.maker, "post", "", {"name": "Home loans", **RULE})
    assert r.status_code == 201, r.text
    rule = r.json()["id"]
    assert b(w.maker, "post", f"/{rule}/submit").status_code == 200
    return rule, r.json()["version_id"]


def test_the_approver_reads_what_the_new_version_replaces(b: Any, f: Flow) -> None:
    w = f.w
    rule, first = _submitted(b, w)
    seen = b(w.checker, "get", f"/{rule}").json()
    assert seen["current_version"]["id"] == first and seen["approved_version"] is None and seen["can_approve"]
    assert b(w.checker, "post", f"/{rule}/approve", {"version_id": first}).status_code == 200

    # A rejected version in between is not what the next one replaces.
    for rate in (9.0, 9.5):
        v = b(w.maker, "post", f"/{rule}/versions", _priced(rate)).json()["version_id"]
        assert b(w.maker, "post", f"/{rule}/submit").status_code == 200
        if rate == 9.0:
            assert b(w.checker, "post", f"/{rule}/reject", {"version_id": v, "note": "Too dear"}).status_code == 200
    seen = b(w.checker, "get", f"/{rule}").json()
    assert seen["current_version"]["action"]["rate_pct"] == 9.5
    assert (seen["approved_version"]["id"], seen["approved_version"]["action"]["rate_pct"]) == (first, 8.75)
    w.q("RESET ROLE")
    assert w.q("SELECT count(*) FROM audit.event WHERE action = 'autobid.rule_rejected' AND resource_id = %s", rule) == 1


def test_a_version_nobody_read_is_not_approved(b: Any, f: Flow) -> None:
    w = f.w
    rule, first = _submitted(b, w)
    # While the approver reads it, the maker sends another.
    assert b(w.maker, "post", f"/{rule}/versions", _priced(3.0)).status_code == 201
    assert b(w.checker, "post", f"/{rule}/approve", {"version_id": first}).status_code == 409      # back to draft
    assert b(w.maker, "post", f"/{rule}/submit").status_code == 200
    for step, body in (("approve", {}), ("reject", {"note": "no"})):
        r = b(w.checker, "post", f"/{rule}/{step}", {"version_id": first, **body})
        assert r.status_code == 409 and "changed since you opened it" in r.json()["detail"]
        assert b(w.checker, "post", f"/{rule}/{step}", body).status_code == 422                     # must say which
    assert b(w.checker, "post", f"/{rule}/approve", {"version_id": str(uuid.uuid4())}).status_code == 409
    seen = b(w.checker, "get", f"/{rule}").json()
    assert seen["rule"]["status"] == "pending_approval" and seen["current_version"]["approved_at"] is None


def test_the_maker_cannot_approve_it(b: Any, f: Flow) -> None:
    w = f.w
    w.q("UPDATE institution.member SET member_role = 'checker' WHERE id = %s", w.maker)
    rule, first = _submitted(b, w)
    r = b(w.maker, "post", f"/{rule}/approve", {"version_id": first})
    assert r.status_code == 403 and "Four eyes" in r.json()["detail"]
