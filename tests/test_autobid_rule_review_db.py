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


def _state(b: Any, w: Any, rule: str) -> tuple[Any, ...]:
    """(what the bank's screen says, what the engine would bid with)"""
    from sqlalchemy import text

    from app.core.autobid_engine import _RULES_SQL

    [r] = [x for x in b(w.checker, "get", "").json() if x["id"] == rule]
    with autobid.service_session() as s:
        bids_with = [x["version_no"] for x in s.execute(text(_RULES_SQL), {"iid": w.bank}).mappings()]
    assert r["bidding"] is bool(bids_with)
    return r["status"], r["live_version_no"], bids_with


def test_the_approved_version_bids_until_the_next_one_is_approved(b: Any, f: Flow) -> None:
    w = f.w
    rule, first = _submitted(b, w)
    assert _state(b, w, rule) == ("pending_approval", None, [])
    b(w.checker, "post", f"/{rule}/approve", {"version_id": first})
    assert _state(b, w, rule) == ("active", 1, [1])

    second = b(w.maker, "post", f"/{rule}/versions", _priced(9.0)).json()["version_id"]
    assert _state(b, w, rule) == ("draft", 1, [1])
    b(w.maker, "post", f"/{rule}/submit")
    assert _state(b, w, rule) == ("pending_approval", 1, [1])
    b(w.checker, "post", f"/{rule}/reject", {"version_id": second, "note": "Too dear"})
    assert _state(b, w, rule) == ("rejected", 1, [1])

    third = b(w.maker, "post", f"/{rule}/versions", _priced(8.5)).json()["version_id"]
    b(w.maker, "post", f"/{rule}/submit")
    assert b(w.checker, "post", f"/{rule}/approve", {"version_id": third}).json()["status"] == "active"
    assert _state(b, w, rule) == ("active", 3, [3])
    assert b(w.maker, "post", f"/{rule}/retire").status_code == 200
    assert _state(b, w, rule) == ("retired", 3, [])


def test_pause_stops_it_at_once_and_an_approval_does_not_start_it(b: Any, f: Flow) -> None:
    w = f.w
    rule, first = _submitted(b, w)
    assert b(w.maker, "post", f"/{rule}/pause").status_code == 409            # nothing bids yet
    b(w.checker, "post", f"/{rule}/approve", {"version_id": first})
    second = b(w.maker, "post", f"/{rule}/versions", _priced(9.0)).json()["version_id"]
    assert b(w.maker, "post", f"/{rule}/pause").status_code == 200            # while it is edited
    assert _state(b, w, rule) == ("draft", 1, [])
    assert b(w.maker, "post", f"/{rule}/pause").status_code == 409
    b(w.maker, "post", f"/{rule}/submit")
    assert b(w.checker, "post", f"/{rule}/approve", {"version_id": second}).json()["status"] == "paused"
    assert _state(b, w, rule) == ("paused", 2, [])
    assert b(w.maker, "post", f"/{rule}/resume").status_code == 200
    assert _state(b, w, rule) == ("active", 2, [2])


def test_a_new_version_can_be_dropped(b: Any, f: Flow) -> None:
    w = f.w
    rule, first = _submitted(b, w)
    assert "Retire it instead" in b(w.maker, "post", f"/{rule}/discard").json()["detail"]
    b(w.checker, "post", f"/{rule}/approve", {"version_id": first})
    assert b(w.maker, "post", f"/{rule}/discard").status_code == 409
    second = b(w.maker, "post", f"/{rule}/versions", _priced(9.0)).json()["version_id"]
    b(w.maker, "post", f"/{rule}/submit")
    assert b(w.maker, "post", f"/{rule}/discard").json()["status"] == "active"
    assert _state(b, w, rule) == ("active", 1, [1])
    assert b(w.checker, "post", f"/{rule}/approve", {"version_id": second}).status_code == 409
    # The number is not used again: the history stays readable.
    assert b(w.maker, "post", f"/{rule}/versions", _priced(8.0)).json()["version_no"] == 3


def test_the_database_lets_only_an_approved_version_bid(b: Any, f: Flow) -> None:
    import psycopg2

    w = f.w
    rule, first = _submitted(b, w)
    w.q("RESET ROLE")
    w.q("SAVEPOINT s")
    with pytest.raises(psycopg2.errors.CheckViolation):
        w.q("UPDATE autobid.rule SET live_version_id = %s WHERE id = %s", first, rule)
    w.q("ROLLBACK TO s")
