# ruff: noqa: E501, F811 — SQL reads better on one line; `t` is the shared fixture
"""A bank's own net worth ranges (db/142), on a real database: the figure arrives, no bank can read it, and
each bank's tiers, departments and automatic offers go by its own limits."""
from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg2
import pytest
from fastapi import HTTPException

from app.api import autobid, bids, net_worth
from app.core.autobid_facts import build_facts, load_request, request_object
from app.core.autobid_rules import RuleValidationError, evaluate, validate_predicate
from tests.one_bank import URL as DEPARTMENTS
from tests.one_bank import WORK, _new, live, rules, selling, set_up, t  # noqa: F401
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import d  # noqa: F401
from tests.test_origination_controls_db import _approve, _ok, _refused, a, o  # noqa: F401

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
URL = "/institution/net-worth-ranges"
TIERS = "/institution/client-tiers"
SECRET = 27_654_321
ANY = {"field": "product", "op": "in", "value": ["mortgage"]}


@pytest.fixture
def n(t: Flow, monkeypatch: pytest.MonkeyPatch) -> Flow:
    monkeypatch.setattr(net_worth, "service_session", bids.service_session)
    return t


def _w(op: str, value: Any) -> dict[str, Any]:
    return {"field": "net_worth", "op": op, "value": value}


def _sent(when: dict[str, Any]) -> dict[str, Any]:
    """New requests this fits go to Private banking, the rest to Retail."""
    return {"rules": [{"department": "private", "when": [when]}], "default": "retail", "hours": False}


def _set(n: Flow, limits: list[int] | None) -> None:
    asked = _ok(n.as_(n.w.maker).http.put(URL, json={"limits": limits}))
    assert asked["pending"]
    _ok(_approve(n, "checker", asked))
    n.w.q("RESET ROLE")


def _band(n: Flow, rid: str) -> Any:
    n.w.q("RESET ROLE")
    return n.w.q("SELECT institution.net_worth_facts(%s, %s)", n.w.bank, rid)


def _tiers(limit: int) -> dict[str, Any]:
    return {"tiers": [{"code": "A", "name": "Wealth"}, {"code": "B", "name": "Core"}],
            "criteria": [{"products": ["mortgage"], "rules": {"A": [_w("gte", limit)], "B": []}}]}


def test_the_figure_is_taken_out_of_the_request_and_nobody_can_read_it(n: Flow) -> None:
    w, rid = n.w, _new(n, net_worth=SECRET, gross_monthly_income=200000)
    assert w.q("SELECT amount FROM marketplace.request_net_worth WHERE request_id = %s", rid) == SECRET
    assert w.q("SELECT metadata ? 'net_worth' FROM marketplace.request WHERE id = %s", rid) is False
    for role in ("authenticated", "portal_service"):
        w.q("SAVEPOINT s")
        w.q(f"SET LOCAL ROLE {role}")
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            w.q("SELECT * FROM marketplace.request_net_worth")
        w.q("ROLLBACK TO SAVEPOINT s")
    w.q("SET LOCAL ROLE ci_readonly")
    assert w.q("SELECT count(*) FROM marketplace.request_net_worth") == 0
    w.q("RESET ROLE")


def test_no_answer_to_a_bank_holds_the_figure(n: Flow) -> None:
    w, rid = n.w, _new(n, net_worth=SECRET)
    live(n, admins=True, requests=_sent(_w("gte", 25_000_000)))
    rid = _new(n, net_worth=SECRET)
    for path in ("/marketplace/requests", "/marketplace/workspace", f"{DEPARTMENTS}/requests/{rid}", URL, DEPARTMENTS, WORK):
        said = n.as_(w.maker).http.get(path).text
        assert str(SECRET) not in said, path
        w.q("RESET ROLE")
    row = next(r for r in _ok(n.as_(w.maker).http.get("/marketplace/requests")) if r["id"] == rid)
    assert row["metadata"]["net_worth_band"] == "25M-50M"
    assert row["department"]["key"] == "private" and row["department"]["met"][0]["actual"] == "25M-50M"


def test_each_bank_reads_its_own_range(n: Flow) -> None:
    w = n.w
    ids = {x: _new(n, net_worth=x) for x in (-5, 1, 2_999_999, 3_000_000, SECRET, 90_000_000)}
    assert _band(n, ids[SECRET])["net_worth_band"] == "25M-50M"       # Ficium's starting limits
    _set(n, [3_000_000, 27_500_000])
    assert {x: _band(n, rid)["net_worth_band"] for x, rid in ids.items()} == {
        -5: "negative", 1: "< 3M", 2_999_999: "< 3M", 3_000_000: "3M-27.5M", SECRET: "> 27.5M", 90_000_000: "> 27.5M"}
    other = str(uuid.uuid4())                                           # a bank that set nothing
    assert w.q("SELECT institution.net_worth_facts(%s, %s)", other, ids[SECRET])["net_worth_band"] == "25M-50M"
    _set(n, None)
    assert _band(n, ids[SECRET])["net_worth_band"] == "25M-50M"


@pytest.mark.parametrize(("worth", "op", "value", "want"), [
    (3_000_000, "gte", 3_000_000, True), (2_999_999, "gte", 3_000_000, False), (2_999_999, "lte", 3_000_000, True),
    (3_000_000, "lte", 3_000_000, False), (9_999_999, "between", [3_000_000, 10_000_000], True),
    (10_000_000, "between", [3_000_000, 10_000_000], False), (-1, "lte", 0, True), (5, "lte", 0, False), (5, "gte", 0, True)])
def test_a_rule_is_exact_on_the_banks_own_limits(n: Flow, worth: int, op: str, value: Any, want: bool) -> None:
    """The database (tiers, departments) and the automatic offers give the same answer."""
    w = n.w
    _set(n, [3_000_000, 10_000_000])
    rid = _new(n, net_worth=worth)
    assert w.q("SELECT institution.client_tier_condition(institution.request_facts(%s, %s), %s)", w.bank, rid, json.dumps(_w(op, value))) is want
    with bids.service_session() as svc:
        row = load_request(svc, rid, w.bank)
    validate_predicate({"all": [ANY, _w(op, value)]})
    assert evaluate(_w(op, value), build_facts(row)) is want
    assert "net_worth" not in request_object(row)["facts"] and "net_worth_band" in request_object(row)["facts"]


def test_an_old_request_keeps_its_range_and_matches_no_rule(n: Flow) -> None:
    rid = _new(n, net_worth_band="> 5M")
    w = n.w
    assert w.q("SELECT institution.client_tier_condition(institution.request_facts(%s, %s), %s)", w.bank, rid, json.dumps(_w("gte", 5_000_000))) is None
    row = next(r for r in _ok(n.as_(w.maker).http.get("/marketplace/requests")) if r["id"] == rid)
    assert row["metadata"]["net_worth_band"] == "> 5M"


def test_rules_take_the_banks_limits_only(n: Flow) -> None:
    w = n.w
    _set(n, [3_000_000, 30_000_000])
    fields = {x["field"]: x for x in _ok(n.as_(w.maker).http.get(TIERS))["fields"]}
    assert fields["net_worth"]["choices"] == [3_000_000, 30_000_000] and "net_worth_band" not in fields
    w.q("RESET ROLE")
    _refused(n.as_(w.maker).http.put(TIERS, json={"policy": _tiers(27_000_000)}), 422, "own limits")
    w.q("RESET ROLE")
    _refused(n.as_(w.maker).http.post(f"{TIERS}/preview", json={"policy": _tiers(27_000_000)}), 422, "own limits")
    w.q("RESET ROLE")
    set_up(n, *selling(n))
    bad = rules(requests=_sent(_w("between", [3_000_000, 27_000_000])))
    _refused(n.as_(w.maker).http.put(WORK, json={"policy": bad}), 422, "own limits")
    w.q("RESET ROLE")
    with pytest.raises(RuleValidationError, match="operator"):
        validate_predicate({"all": [ANY, _w("eq", 3_000_000)]})
    with bids.service_session() as svc, pytest.raises(HTTPException, match="own limits"):
        autobid._know_tiers(svc, w.bank, {"all": [ANY, _w("gte", 27_000_000)]}, {})
    w.q("RESET ROLE")
    asked = _ok(n.as_(w.maker).http.put(TIERS, json={"policy": _tiers(30_000_000)}))
    if asked["pending"]:
        _ok(_approve(n, "checker", asked))
    w.q("RESET ROLE")
    assert w.q("SELECT institution.client_tier(%s, %s) ->> 'name'", w.bank, _new(n, net_worth=31_000_000)) == "Wealth"
    # A limit in use stays until the rule goes.
    w.q("RESET ROLE")
    _refused(n.as_(w.maker).http.put(URL, json={"limits": [3_000_000, 20_000_000]}), 422, "30M (Client tiers)")
    w.q("RESET ROLE")
    _refused(n.as_(w.maker).http.put(URL, json={"limits": None}), 422, "30M (Client tiers)")


@pytest.mark.parametrize(("limits", "says"), [
    ([], "1 to 10"), ([5_000_000, 1_000_000], "in order"), ([5_000_000, 5_000_000], "in order"), ([1_000_000, 1_100_000], "too close"), ([500], "1,000 or more")])
def test_limits_that_make_no_sense_are_refused(n: Flow, limits: list[int], says: str) -> None:
    _refused(n.as_(n.w.maker).http.put(URL, json={"limits": limits}), 422, says)


def test_only_an_administrator_asks_and_always_a_second_person_approves(n: Flow) -> None:
    w = n.w
    assert w.q("SELECT locked FROM governance.four_eyes_catalog WHERE category = 'product.net_worth_set'") is True
    _refused(n.as_(w.rita).http.put(URL, json={"limits": [2_000_000]}), 403, "administrator")
    w.q("RESET ROLE")
    asked = _ok(n.as_(w.maker).http.put(URL, json={"limits": [2_000_000, 40_000_000], "reason": "Private banking starts at 40M"}))
    w.q("RESET ROLE")
    assert _ok(n.as_(w.maker).http.get(URL))["pending"]["limits"] == [2_000_000, 40_000_000]
    w.q("RESET ROLE")
    rows = w.q("SELECT change -> 'rows' FROM governance.action WHERE id = %s", asked["action_id"])
    assert rows[0]["before"] == "500k, 1M, 5M, 10M, 25M, 50M" and rows[0]["after"] == "2M, 40M"
    _refused(n.as_(w.maker).http.put(URL, json={"limits": [9_000_000]}), 409, "waits")
    w.q("RESET ROLE")
    _ok(_approve(n, "checker", asked))
    w.q("RESET ROLE")
    now = _ok(n.as_(w.maker).http.get(URL))
    assert now["limits"] == [2_000_000, 40_000_000] and now["own"] and now["pending"] is None and now["history"][0]["asked_by"]


def test_it_comes_in_with_the_request_and_again_when_it_is_listed_again(n: Flow) -> None:
    w, rid, who = n.w, str(uuid.uuid4()), str(uuid.uuid4())
    w.q("RESET ROLE")
    kind = w.q("SELECT integration.app_type_for_product(code) FROM catalog.product WHERE id = %s", w.product)
    now = datetime.now(UTC)
    def send(worth: int) -> None:
        w.q("SELECT marketplace.ingest_request(%s, %s, %s, 1000000, 240, NULL, %s, 'open', %s, %s)", rid, who, kind, now + timedelta(days=2), now,
            json.dumps({"net_worth": worth, "gross_monthly_income": 90000}))
    send(SECRET)
    send(12_000_000)
    assert w.q("SELECT amount FROM marketplace.request_net_worth WHERE request_id = %s", rid) == 12_000_000
    assert _band(n, rid)["net_worth_band"] == "10M-25M"
    w.q("UPDATE marketplace.request SET status = 'expired' WHERE id = %s", rid)
    again = w.q("SELECT marketplace.relist_request(%s, %s)", rid, who)
    assert _band(n, again)["net_worth_band"] == "10M-25M"


def test_a_limit_that_sends_requests_cannot_be_taken_away(n: Flow) -> None:
    _set(n, [4_000_000, 60_000_000])
    live(n, requests=_sent(_w("gte", 60_000_000)))
    _refused(n.as_(n.w.maker).http.put(URL, json={"limits": [4_000_000]}), 422, "60M (New requests)")
