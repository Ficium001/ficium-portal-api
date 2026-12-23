# ruff: noqa: E501, F811 — SQL reads better on one line; `f` is the shared fixture
"""Each bank sets how soon it contacts a client (db/117), end to end on a real database."""
from __future__ import annotations

import json
from typing import Any

import pytest

from app import deps
from app.main import app
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
URL = "/institution/client-contact"


def _admin(f: Flow, member: str) -> Flow:
    f.as_(member)
    claims = {**f.claims(member), "user_role": "institution_admin"}

    async def who() -> dict[str, Any]:
        return claims

    app.dependency_overrides[deps.current_claims] = who
    return f


@pytest.fixture
def b(f: Flow) -> Flow:  # noqa: F811
    f.w.q("""UPDATE institution."group" SET module_permissions = array_append(module_permissions, 'inst:settings')""")
    return f


def _accepted(f: Flow) -> dict[str, Any]:
    bid = f.w.place()
    f.w.q("RESET ROLE")
    r = f.w.q("SELECT marketplace.accept_bid(%s, %s, %s, '{\"full_name\":\"A B\",\"email\":\"a@b.test\"}')",
              f.w.request, bid, f.w.consumer)
    return r if isinstance(r, dict) else json.loads(r)


def test_nothing_is_promised_until_the_bank_says_so(b: Flow) -> None:
    assert _admin(b, b.w.maker).http.get(URL).json() == {"days": None, "pending": None}
    assert _accepted(b)["contact_within_business_days"] is None


def test_two_people_change_it_and_the_client_gets_the_new_promise(b: Flow) -> None:
    w = b.w
    r = _admin(b, w.maker).http.put(URL, json={"days": 3})
    assert r.status_code == 200, r.text
    assert r.json() == {"days": None, "pending": {"days": 3}}, "nothing changes before the second person"
    assert b.http.put(URL, json={"days": 4}).status_code == 409, "one change at a time"

    aid, change = w.q("SELECT id::text, change FROM governance.action WHERE category = 'sla.client_contact'")
    row = change["rows"][0]
    assert (row["before"], row["after"]) == ("No time promised", "Contact within 3 business days")
    own = b.http.post(f"/approvals/{aid}/approve", json={})
    assert own.status_code >= 400, "never your own change"
    ok = _admin(b, w.checker).http.post(f"/approvals/{aid}/approve", json={})
    assert ok.status_code == 200, ok.text

    assert b.http.get(URL).json() == {"days": 3, "pending": None}
    assert b.http.put(URL, json={"days": 3}).status_code == 409, "no change to ask for"
    assert _accepted(b)["contact_within_business_days"] == 3


def test_the_promise_can_be_taken_back(b: Flow) -> None:
    w = b.w
    w.q("UPDATE institution.institution SET client_contact_days = 1 WHERE id = %s", w.bank)
    w.four_eyes("sla.client_contact", False)
    assert _admin(b, w.maker).http.put(URL, json={"days": None}).json() == {"days": None, "pending": None}


@pytest.mark.parametrize("body", [{}, {"days": 0}, {"days": 31}, {"days": "3"}, {"days": 2.5}])
def test_only_whole_days_from_1_to_30(b: Flow, body: dict[str, Any]) -> None:
    assert _admin(b, b.w.maker).http.put(URL, json=body).status_code == 422


def test_only_an_administrator_can_ask(b: Flow) -> None:
    assert b.as_(b.w.maker).http.put(URL, json={"days": 3}).status_code == 403


def test_a_bank_user_cannot_write_it_directly(b: Flow) -> None:
    w = b.w
    with b.role("authenticated", b.claims(w.maker)) as s:
        from sqlalchemy import text
        assert s.execute(text("UPDATE institution.institution SET client_contact_days = 9")).rowcount == 0
