# ruff: noqa: E501, F811 — SQL reads better on one line; `t` is the shared fixture
"""One list of departments (db/150), on a real database: who is in which, as what, and what they open because of
it. Two people change it, and what would stop work is refused in words before it is sent."""
from __future__ import annotations

import uuid
from typing import Any

import pytest

from tests.one_bank import (  # noqa: F401
    DEALS_ONLY,
    OFFERS,
    RICH,
    URL,
    _new,
    _offer,
    _sees,
    _where,
    asks,
    both,
    dept,
    live,
    selling,
    set_up,
    t,
)
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import d  # noqa: F401
from tests.test_origination_controls_db import (  # noqa: F401
    _approve,
    _ok,
    _refused,
    _shown,
    a,
    o,
)

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")


def _opens(t: Flow, who: str) -> dict[str, Any]:
    got: dict[str, Any] = _ok(t.as_(getattr(t.w, who)).http.get("/members/my-access"))
    return got


def _check(t: Flow, *save: dict[str, Any], remove: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
    got: dict[str, Any] = _ok(t.as_(t.w.maker).http.post(URL + "/check", json={"save": list(save), "remove": list(remove)}))
    return got


# ── What people open ─────────────────────────────────────────────────────────


def test_people_open_what_their_departments_open(t: Flow) -> None:
    w = t.w
    set_up(t, *selling(t), dept(t, "credit", "Credit risk", opens=["inst:approvals", "inst:pipeline"], checks="head", give="open"))
    assert _opens(t, "rita")["modules"] == sorted(OFFERS) and _opens(t, "rita")["departments"] == [{"key": "private", "name": "Private banking", "role": "works"}]
    assert _opens(t, "cara")["modules"] == sorted([*OFFERS, "inst:bid_approval"]), "approving offers comes with checking in a department that makes them"
    head = _opens(t, "head")
    assert head["modules"] == sorted([*OFFERS, "inst:approvals", "inst:bid_approval"]), "two departments: what both open"
    assert _opens(t, "office")["modules"] == DEALS_ONLY
    admin = _opens(t, "maker")
    assert admin["is_admin"] and "*" in admin["modules"] and admin["departments"] == []
    claims = t.claims(w.cara)
    assert (claims["user_role"], claims["member_role"]) == ("member", "checker")


def test_checking_in_a_department_that_makes_no_offers_approves_none(t: Flow) -> None:
    """A checker of Legal had the same word in front of their name as a checker of Sales."""
    set_up(t, *selling(t), dept(t, "legal", "Legal", opens=DEALS_ONLY, checks="office", works="sam"))
    assert "inst:bid_approval" not in _opens(t, "office")["modules"]
    asked = _ok(_offer(t, "sam", t.w.request))
    assert _approve(t, "office", asked).status_code >= 400
    _ok(_approve(t, "cara", asked))


def test_products_of_the_departments_that_price(t: Flow) -> None:
    """Seeing every deal of the bank in one department never lets somebody price every product in another."""
    w, other = t.w, str(uuid.uuid4())
    w.q("INSERT INTO catalog.product (id, family_id, code, label, pricing) SELECT %s, family_id, 'test_car', 'Car loan', 'instalment_loan' FROM catalog.product LIMIT 1", other)
    w.q("INSERT INTO institution.product_config (institution_id, product_id, enabled) VALUES (%s, %s, true)", w.bank, other)
    set_up(t, dept(t, "cars", "Cars", works="sam", checks="cara", products=[other]), dept(t, "office", "Back office", opens=DEALS_ONLY, works="office sam", see="bank"),
           dept(t, "private", "Private banking", head="head", works="rita ravi"))
    assert _opens(t, "sam")["products"] == [other] and _opens(t, "office")["products"] is None
    r = _offer(t, "sam", w.request)
    assert r.status_code >= 400 and "None of your departments prices this product" in r.text
    _ok(_offer(t, "rita", w.request))


def test_somebody_who_only_looks_changes_nothing(t: Flow) -> None:
    w = t.w
    set_up(t, *selling(t, {"works": "rita"}, {"looks": "ravi"}))
    assert t.claims(w.ravi)["member_role"] == "viewer" and w.request in _sees(t, "ravi")
    assert _offer(t, "ravi", w.request).status_code >= 400
    both_ways = selling(t, {"works": "rita ravi"}, {"looks": "ravi"})
    _refused(asks(t, *both_ways), 409, "Ravi only looks in one department and works in another")
    _refused(asks(t, dept(t, "audit", "Audit", opens=["inst:audit"], looks="maker")), 409, "is an administrator")


# ── Changing departments ─────────────────────────────────────────────────────


def test_two_people_change_departments_and_read_all_of_it(t: Flow) -> None:
    w = t.w
    asked = _ok(asks(t, *selling(t), reason="How we work from Monday"))
    shown = _shown(t, asked)
    assert shown["New department"][1] in {"Private banking", "Retail", "Back office"}
    assert shown["Private banking: heads"] == (None, "Head") and shown["Private banking: do the work"][1] == "Ravi, Rita"
    assert shown["Retail: opens"][1] == "Bids, Deals, Requests and messages" and shown["Retail: work is shared"][1] == "In turn"
    assert shown["Rita"][1] == "Will also open Bids, Deals, Requests and messages" and "Approve offers" in shown["Cara"][1]
    assert shown["Reason"][1] == "How we work from Monday"
    _refused(asks(t, *selling(t), who="checker"), 409, "already waits for approval")
    assert _opens(t, "rita")["modules"] == [], "nothing before the second person"
    assert _ok(t.as_(w.maker).http.get(URL))["pending"]["action_id"] == asked["action_id"]
    assert _approve(t, "maker", asked).status_code >= 400, "never your own change"
    _ok(_approve(t, "checker", asked))
    got = _ok(t.as_(w.maker).http.get(URL))
    assert [k["name"] for k in got["departments"]] == ["Back office", "Private banking", "Retail"] and got["problems"] == [] and got["pending"] is None
    _refused(asks(t, got_as_sent(got, "retail")), 409, "Nothing changed")
    [change] = _ok(t.as_(w.maker).http.get(URL + "/history"))
    assert (change["asked_by"], change["approved_by"]) == ("Maker", "Checker")


def got_as_sent(got: dict[str, Any], key: str) -> dict[str, Any]:
    return {k: v for k, v in next(x for x in got["departments"] if x["key"] == key).items() if k not in ("requests", "steps", "used_by")}


def test_only_administrators_change_departments(t: Flow) -> None:
    w = t.w
    set_up(t, *selling(t), dept(t, "people", "Human resources", opens=["inst:team"], checks="cara", give="open"))
    assert len(_ok(t.as_(w.cara).http.get(URL))["departments"]) == 4, "whoever manages people reads them"
    assert asks(t, *selling(t), who="cara").status_code == 403
    for path in (URL, URL + "/history"):
        assert t.as_(w.rita).http.get(path).status_code == 403


@pytest.mark.parametrize(("change", "why"), [
    (lambda k, w: k.update(name=" PRIVATE  banking "), "Two departments are called PRIVATE banking"),
    (lambda k, w: k.update(name=" "), "a name of up to 40"),
    (lambda k, w: k.update(key="Retail Bank"), "a key of its own"),
    (lambda k, w: k.update(opens=["inst:bid_approval"]), "choose what its people open"),
    (lambda k, w: k.update(opens=["everything"]), "choose what its people open"),
    (lambda k, w: k.update(products=[str(uuid.uuid4())]), "not one your bank offers"),
    (lambda k, w: k.update(people=[{"id": str(uuid.uuid4()), "role": "works"}]), "not an active member of your bank"),
    (lambda k, w: k.update(people=[*k["people"], k["people"][0]]), "somebody is in it twice"),
    (lambda k, w: k.update(people=[], give="open"), "is in no department, so they open nothing"),
    (lambda k, w: k.update(give="lottery"), "choose how its work is shared"),
    (lambda k, w: k.update(people=[p for p in k["people"] if p["role"] != "works"]), "somebody must do the work to have it shared in turn"),
    (lambda k, w: k.update(people=[p for p in k["people"] if p["role"] == "works"], give="head"), "add a head, or a checker"),
    (lambda k, w: k.update(people=[p for p in k["people"] if p["role"] == "works"], late={"hours": 4, "then": None}), "add a head, or a checker"),
    (lambda k, w: k.update(late={"hours": 0, "then": None}), "late after 1 to 240 hours"),
    (lambda k, w: k.update(late={"hours": 4, "then": {"hours": 2, "to": "retail"}}), "moves to another department"),
    (lambda k, w: k.update(late={"hours": 4, "then": {"hours": 2, "to": "office"}}), "so its people must open Requests"),
])
def test_a_set_up_that_cannot_work_is_refused_in_words(t: Flow, change: Any, why: str) -> None:
    set_up(t, *selling(t))
    k = selling(t)[1]
    change(k, t.w)
    said = _check(t, k)
    assert why in said["problem"] and said["effect"] == [], said
    _refused(asks(t, k), 409, why)


def test_trying_a_change_changes_nothing(t: Flow) -> None:
    set_up(t, *selling(t))
    said = _check(t, {**selling(t)[1], "opens": ["inst:marketplace", "inst:benefits"]})
    assert said["problem"] is None
    assert {e["name"]: e["said"] for e in said["effect"]}["Sam"] == "Will also open Benefits. Will no longer open Bids, Deals"
    assert "inst:benefits" not in _opens(t, "sam")["modules"]


def test_names_are_swapped_in_one_go_and_keys_never_used_again(t: Flow) -> None:
    w = t.w
    set_up(t, *selling(t))
    private, retail, _ = selling(t)
    set_up(t, {**private, "name": "Retail"}, {**retail, "name": "Private banking"})
    w.q("RESET ROLE")
    assert dict(w.q("SELECT jsonb_object_agg(key, name) FROM institution.department WHERE institution_id = %s", w.bank)) == {"private": "Retail", "retail": "Private banking", "office": "Back office"}
    set_up(t, {**private, "people": [*private["people"], *retail["people"]]}, remove=({"key": "retail", "to": None},))
    assert _ok(t.as_(w.maker).http.get(URL))["gone"] == ["retail"]
    _refused(asks(t, retail), 409, "its key belonged to a department you removed")
    set_up(t, {**retail, "key": "retail_2"})       # the name is free again


def test_removing_a_department_hands_its_work_to_another(t: Flow) -> None:
    live(t)
    w, rid = t.w, _new(t, **RICH)
    private, retail, _ = selling(t)
    merged = {**retail, "people": [*private["people"], *retail["people"]]}
    _refused(asks(t, merged, remove=({"key": "private", "to": "retail"},)), 409, "New requests are still sent to Private banking")
    w.q("UPDATE institution.work_policy SET policy = jsonb_set(policy, '{requests,rules}', '[]') WHERE institution_id = %s AND is_live", w.bank)
    _refused(asks(t, merged, remove=({"key": "private"},)), 409, "Private banking still has open work")
    _refused(asks(t, merged, remove=({"key": "private", "to": "office"},)), 409, "the people of Back office don't open Requests")
    asked = _ok(asks(t, merged, remove=({"key": "private", "to": "retail"},)))
    assert _shown(t, asked)["Private banking"] == ("In use", "Removed. Its open work goes to Retail")
    _ok(_approve(t, "checker", asked))
    assert _where(t, rid)[0] == "retail" and rid in _sees(t, "rita")


def test_what_was_wrong_before_is_shown_and_blocks_nothing(t: Flow) -> None:
    w = t.w
    set_up(t, *selling(t, {"late": {"hours": 4, "then": None}}))
    w.q("UPDATE institution.member SET active = false WHERE id = %s", w.head)
    assert _ok(t.as_(w.maker).http.get(URL))["problems"] == ["Private banking: add a head, or a checker. They give out the work, or hear of it, the way you chose."]
    set_up(t, {**selling(t)[1], "about": "People and families"})


# ── One person ───────────────────────────────────────────────────────────────


def test_one_persons_departments_change_in_one_request(t: Flow) -> None:
    w = t.w
    set_up(t, *selling(t), dept(t, "people", "Human resources", opens=["inst:team"], head="cara", works="office"))
    http = t.as_(w.office).http                 # manages people, and is no administrator
    asked = _ok(http.put(f"/members/{w.ravi}/departments", json={"departments": [{"key": "private", "role": "checks"}, {"key": "retail", "role": "works"}], "reason": "Covers Retail"}))
    shown = _shown(t, asked)
    assert shown["Departments"] == ("Private banking (does the work)", "Private banking (checker), Retail (does the work)")
    assert shown["Ravi"][1] == "Will also open Approve offers" and shown["Reason"][1] == "Covers Retail"
    _refused(http.put(f"/members/{w.ravi}/departments", json={"departments": [{"key": "retail", "role": "works"}]}), 409, "already waits for approval")
    _ok(_approve(t, "checker", asked))
    assert [(k["key"], k["role"]) for k in _opens(t, "ravi")["departments"]] == [("private", "checks"), ("retail", "works")]
    for departments, why in (([], "Choose at least one department"), ([{"key": "gone", "role": "works"}], "is gone. Refresh the page"),
                             ([{"key": "private", "role": "looks"}, {"key": "retail", "role": "works"}], "only looks"), ([{"key": "retail", "role": "works"}] * 2, "is there twice")):
        _refused(t.as_(w.office).http.put(f"/members/{w.rita}/departments", json={"departments": departments}), 409, why)
    assert t.as_(w.rita).http.put(f"/members/{w.rita}/departments", json={"departments": [{"key": "people", "role": "head"}]}).status_code == 403


def test_deactivating_somebody_says_what_it_leaves_behind(t: Flow) -> None:
    w = t.w
    live(t)
    _new(t, **RICH)          # Rita's
    asked = _ok(t.as_(w.maker).http.post(f"/members/{w.rita}/deactivate", json={}))
    shown = _shown(t, asked)
    assert shown["Access"] == ("Active", "Deactivated: can no longer sign in")
    assert shown["Their open work"][1] == "1 case goes back to its department. To choose who gets it, hand it over first."
    asked = _ok(t.as_(w.maker).http.post(f"/members/{w.head}/deactivate", json={}))
    assert _shown(t, asked)["Afterwards"][1] == "Private banking gets new requests, and nobody in it can approve an offer. Add a checker or a head."
    _ok(_approve(t, "checker", asked)), "never refused: somebody may have to lose access today"
    t.w.q("RESET ROLE")
    assert t.w.q("SELECT active FROM institution.member WHERE id = %s", w.head) is False


def test_the_list_of_people_says_where_each_is(t: Flow) -> None:
    w = t.w
    set_up(t, *selling(t))
    people = {p["full_name"]: p for p in _ok(t.as_(w.maker).http.get("/members"))}
    assert people["Cara"]["departments"] == [{"key": "retail", "name": "Retail", "role": "checks"}] and people["Maker"]["is_admin"]
    assert "Outsider" not in people, "no longer in the bank"
