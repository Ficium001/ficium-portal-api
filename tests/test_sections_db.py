# ruff: noqa: E501, F811 — SQL reads better on one line; `a` is the shared fixture
"""Sections inside a bank (db/141), on a real database: from the set-up two people approve, to who gets
a request, who can see it, who can price it, and what happens when nobody answers."""
from __future__ import annotations

import copy
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text

from app import deps, maintenance
from app.api import (
    approval_engine,
    autobid,
    client_tiers,
    marketplace,
    notifications,
    pipeline,
    sections,
)
from app.core import autobid_engine as eng
from app.core import entitlements
from app.core.autobid_facts import request_object
from tests.test_bid_flow_db import Flow, _terms, _ws, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_client_tiers_db import GRID, _c, _offer_rule, _run
from tests.test_deals_db import _win, d  # noqa: F401
from tests.test_origination_controls_db import (  # noqa: F401
    _access,
    _approve,
    _chain,
    _ok,
    _refused,
    _rule,
    _shown,
    _to,
    a,
    o,
)

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
URL = "/institution/sections"


@pytest.fixture
def t(a: Flow, monkeypatch: pytest.MonkeyPatch) -> Flow:
    """A bank with the add-on. maker and checker are administrators; the others work in sections."""
    from app.api import bids

    for m in (client_tiers, marketplace, approval_engine, autobid, eng, sections, notifications, maintenance, deps, pipeline):
        monkeypatch.setattr(m, "service_session", bids.service_session)
    monkeypatch.setattr(entitlements, "resolve_entitlement", lambda iid, module: None)
    monkeypatch.setattr(deps, "_modules_cache", {})
    w = a.w
    _access(a, maker=["inst:marketplace", "inst:bids", "inst:pipeline", "inst:approvals", "inst:products", "inst:autobid"],
            checker=["inst:bid_approval", "inst:pipeline", "inst:approvals", "inst:marketplace"])
    w.q("SET session_replication_role = replica")
    for name in ("head", "rita", "ravi", "sam", "office"):
        who, group = str(uuid.uuid4()), str(uuid.uuid4())
        setattr(w, name, who)
        w.uid[who] = str(uuid.uuid4())
        mods = ["inst:pipeline"] if name == "office" else ["inst:marketplace", "inst:bids", "inst:bid_approval", "inst:pipeline"]
        a.modules[who] = mods
        w.q('INSERT INTO institution."group" (id, institution_id, slug, label, module_permissions, created_by) VALUES (%s, %s, %s, %s, %s, %s)', group, w.bank, name, name, mods, w.maker)
        w.q("INSERT INTO institution.member (id, institution_id, auth_user_id, email, full_name, custom_group_id, member_role) VALUES (%s, %s, %s, %s, %s, %s, 'maker')",
            who, w.bank, w.uid[who], f"{name}@bank.test", name.capitalize(), group)
    w.q("SET session_replication_role = origin")
    _licence(a)
    return a


def _licence(t: Flow, status: str = "active") -> None:
    t.w.q("INSERT INTO entitlements.institution_entitlement (institution_id, module_code, status) VALUES (%s, 'SECTIONS', %s) "
          "ON CONFLICT (institution_id, module_code) DO UPDATE SET status = excluded.status", t.w.bank, status)
    deps._modules_cache.clear()


def _section(key: str, name: str, people: list[str], heads: list[str], **over: Any) -> dict[str, Any]:
    return {"key": key, "name": name, "people": people, "heads": heads, "give": "turn", "see": "section", "offer": "anyone",
            "auto": True, "tell": "owner", "late": None, **over}


def _policy(t: Flow, private: dict[str, Any] | None = None, **over: Any) -> dict[str, Any]:
    """Private banking (Rita, Ravi, led by Head) takes incomes from 150,000; Sam's Retail takes the rest."""
    w = t.w
    return {
        "sections": [_section("retail", "Retail", [w.sam], []), _section("private", "Private banking", [w.rita, w.ravi], [w.head], **(private or {}))],
        "rules": [{"section": "private", "when": [_c("gross_monthly_income", "gte", 150000)]}],
        "default": "retail", "others": "none", "admins": False, "pass_on": "heads", "deals": "section", "hours": None, **over}


def _live(t: Flow, policy: Any) -> None:
    asked = _ok(t.as_(t.w.maker).http.put(URL, json={"policy": policy}))
    _ok(_approve(t, "checker", asked))
    t.w.q("RESET ROLE")


def _new(t: Flow, **facts: Any) -> str:
    """A request that arrives now."""
    w, rid = t.w, str(uuid.uuid4())
    w.q("RESET ROLE")
    w.q("""INSERT INTO marketplace.request (id, consumer_id, consumer_ref, product_id, country, currency, amount, term_months, params, metadata, status,
             bid_window_opens_at, bid_window_closes_at, idempotency_key, source)
           VALUES (%s, %s, 'C-9', %s, 'MU', 'MUR', 2000000, 240, '{}', %s, 'bidding', now() - interval '1 minute', now() + interval '5 days', %s, 'app')""",
        rid, w.consumer, w.product, json.dumps(facts), rid)
    return rid


RICH = {"gross_monthly_income": 300000}


def _where(t: Flow, rid: str) -> tuple[str, str | None]:
    t.w.q("RESET ROLE")
    key, who = t.w.q("SELECT section_key, owner_id::text FROM marketplace.request_section WHERE request_id = %s AND institution_id = %s", rid, t.w.bank)
    return key, who


def _sees(t: Flow, who: str) -> set[str]:
    return {str(r["id"]) for r in _ok(t.as_(getattr(t.w, who)).http.get("/marketplace/requests"))}


def _step(t: Flow, who: str, rid: str, what: str, **more: Any) -> Any:
    return t.as_(getattr(t.w, who)).http.post(f"{URL}/requests/{rid}", json={"what": what, **more})


def _notices(t: Flow, who: str) -> list[str]:
    return [n["title"] for n in _ok(t.as_(getattr(t.w, who)).http.get("/notifications"))]


def _offer(t: Flow, who: str, rid: str) -> Any:
    return t.as_(getattr(t.w, who)).http.post("/marketplace/bids", json={**_terms(t), "request_id": rid})


# ── Setting up ───────────────────────────────────────────────────────────────


def test_two_people_set_it_up_and_requests_are_sorted(t: Flow) -> None:
    w = t.w
    start = _ok(t.as_(w.maker).http.get(URL))
    assert start["live"] is None and {p["name"] for p in start["people"]} >= {"Rita", "Ravi", "Sam", "Head", "Office"}
    assert next(p for p in start["people"] if p["name"] == "Office")["prices"] is False
    w.q("RESET ROLE")
    assert w.q("SELECT institution.section_policy_problem(%s, %s)", w.bank, json.dumps(start["starter"])) is None, "the starting point works as it is"
    rich = _new(t, **RICH)
    seen = _ok(t.as_(w.maker).http.post(URL + "/preview", json={"policy": _policy(t)}))
    assert {s["name"]: s["count"] for s in seen["sections"]} == {"Retail": 1, "Private banking": 1} and seen["rules"] == [1]
    assert seen["left_out"] == []

    asked = _ok(t.http.put(URL, json={"policy": _policy(t), "reason": "Private clients stay private"}))
    assert asked["pending"] and rich in _sees(t, "sam"), "nothing changes before the second person"
    _refused(t.as_(w.maker).http.put(URL, json={"policy": _policy(t)}), 409, "already waits")
    shown = _shown(t, asked)
    assert shown["Sections"] == ("One shared list", "Each request goes to a section")
    assert "Gets: Monthly income at least 300,000" not in shown["Private banking"][1]
    assert "Gets: Monthly income at least 150,000. Heads: Head. People: Ravi, Rita. Given in turn" in shown["Private banking"][1]
    assert "Gets: everything no rule fits" in shown["Retail"][1] and shown["People in no section"][1] == "See no request"
    assert _approve(t, "maker", asked).status_code >= 400
    _ok(_approve(t, "checker", asked))
    assert _where(t, rich)[0] == "private" and _where(t, w.request)[0] == "retail"
    assert _sees(t, "sam") == {w.request} and _sees(t, "rita") == {rich}
    history = _ok(t.as_(w.maker).http.get(URL + "/history"))
    assert history[0]["is_live"] and history[0]["asked_by"] == "Maker"


def test_without_the_add_on_there_is_nothing_to_set(t: Flow) -> None:
    _licence(t, "suspended")
    for r in (t.as_(t.w.maker).http.get(URL), t.http.put(URL, json={"policy": _policy(t)})):
        assert r.status_code == 403
    assert _ok(t.http.get(URL + "/mine")) == {"on": False, "sections": [], "me": None}


def test_when_the_add_on_ends_what_was_private_stays_private(t: Flow) -> None:
    _live(t, _policy(t))
    before = _new(t, **RICH)
    _licence(t, "suspended")
    after = _new(t, **RICH)
    assert before not in _sees(t, "sam") and after in _sees(t, "sam")


def test_only_administrators_set_it_up(t: Flow) -> None:
    for r in (t.as_(t.w.head).http.get(URL), t.http.put(URL, json={"policy": None})):
        assert r.status_code == 403


@pytest.mark.parametrize(("change", "why"), [
    (lambda p, w: p["sections"][1].update(name="retail"), "Two sections are called"),
    (lambda p, w: p["sections"][1].update(key="Private Banking"), "key of its own"),
    (lambda p, w: p["sections"][0].update(people=[]), "at least one person"),
    (lambda p, w: p["sections"][0].update(people=[str(uuid.uuid4())]), "not in your bank"),
    (lambda p, w: p["sections"][0].update(give="head"), "add a head"),
    (lambda p, w: p["sections"][0].update(late={"hours": 4, "then": None}), "add a head of section to tell"),
    (lambda p, w: p["sections"][1].update(late={"hours": 4, "then": {"hours": 2, "to": "private"}}), "another section"),
    (lambda p, w: p["sections"][1].update(late={"hours": 0, "then": None}), "1 to 240"),
    (lambda p, w: p["sections"][1].update(give="random"), "choose every option"),
    (lambda p, w: p.update(default="gone"), "everything no rule fits"),
    (lambda p, w: p.update(others="some"), "who sees what"),
    (lambda p, w: p["rules"][0].update(section="gone"), "Rule 1: choose a section"),
    (lambda p, w: p["rules"][0].update(when=[]), "1 to 12 conditions"),
    (lambda p, w: p["rules"][0].update(when=[_c("product", "in", ["spaceship"])]), "choose from the list"),
    (lambda p, w: p["rules"][0].update(when=[_c("age", "gte", 60)]), "unknown condition"),
    (lambda p, w: p.update(hours={"days": [8], "from": "08:00", "to": "16:00"}), "days you work"),
    (lambda p, w: p.update(hours={"days": [1], "from": "16:00", "to": "08:00"}), "an hour or more"),
    (lambda p, w: p.update(hours={"days": [1], "from": "08:00", "to": "16:00", "closed": ["2027-02-30"]}), "is not a date"),
])
def test_a_set_up_that_cannot_work_is_refused_in_words(t: Flow, change: Any, why: str) -> None:
    p = _policy(t)
    change(p, t.w)
    _refused(t.as_(t.w.maker).http.put(URL, json={"policy": p}), 422, why)


# ── Who gets it ──────────────────────────────────────────────────────────────


def test_requests_are_shared_in_turn_and_their_people_told(t: Flow) -> None:
    w = t.w
    _live(t, _policy(t))
    got = [_where(t, _new(t, **RICH))[1] for _ in range(4)]
    assert got == [w.rita, w.ravi, w.rita, w.ravi]
    assert _notices(t, "rita") == ["A new request for you"] * 2 and _notices(t, "sam") == [] and _notices(t, "office") == []


def test_the_one_with_fewest_gets_the_next(t: Flow) -> None:
    w = t.w
    _live(t, _policy(t, {"give": "least"}))
    first = _new(t, **RICH)
    second = _new(t, **RICH)
    assert (_where(t, first)[1], _where(t, second)[1]) == (w.rita, w.ravi)
    _ok(_offer(t, "ravi", second))      # answered: no longer on Ravi's plate
    assert _where(t, _new(t, **RICH))[1] == w.ravi


def test_people_take_it_themselves(t: Flow) -> None:
    w = t.w
    _live(t, _policy(t, {"give": "open", "see": "own"}))
    rid = _new(t, **RICH)
    assert _where(t, rid) == ("private", None) and rid in _sees(t, "rita") and rid in _sees(t, "ravi")
    assert _notices(t, "ravi") == ["New request for Private banking"], "nobody has it, so everyone who could take it hears"
    _ok(_step(t, "rita", rid, "take"))
    assert rid not in _sees(t, "ravi") and rid in _sees(t, "head"), "each their own; the head sees all"
    assert _step(t, "ravi", rid, "take").status_code == 404
    _ok(_step(t, "rita", rid, "put_back", reason="I know the client"))
    assert _where(t, rid) == ("private", None)
    row = next(r for r in _ok(t.as_(w.ravi).http.get("/marketplace/requests")) if str(r["id"]) == rid)
    assert row["section"]["can_take"] and not row["section"]["can_give"] and row["section"]["name"] == "Private banking"


def test_the_head_gives_it(t: Flow) -> None:
    w = t.w
    _live(t, _policy(t, {"give": "head", "tell": "heads"}))
    rid = _new(t, **RICH)
    assert _where(t, rid)[1] is None and _notices(t, "head") == ["New request for Private banking"] and _notices(t, "rita") == []
    _refused(_step(t, "rita", rid, "give", member_id=w.ravi), 409, "Only a head")
    _refused(_step(t, "head", rid, "give", member_id=w.sam), 409, "Choose someone in Private banking")
    seen = _ok(t.as_(w.head).http.get(f"{URL}/requests/{rid}"))
    assert [(p["name"], p["can"], p["head"]) for p in seen["people"]] == [("Head", True, True), ("Ravi", True, False), ("Rita", True, False)]
    _ok(_step(t, "head", rid, "give", member_id=w.ravi, reason="Speaks Hindi"))
    assert _where(t, rid)[1] == w.ravi and _notices(t, "ravi") == ["A request for you"]
    last = _ok(t.as_(w.ravi).http.get(f"{URL}/requests/{rid}"))["history"][-1]
    assert (last["what"], last["owner"], last["by"], last["reason"]) == ("given", "Ravi", "Head", "Speaks Hindi")


def test_moving_it_to_another_section(t: Flow) -> None:
    w = t.w
    _live(t, _policy(t))
    rid = _new(t, **RICH)
    _refused(_step(t, "rita", rid, "move", section="retail", reason="x"), 409, "Only a head")
    _refused(_step(t, "head", rid, "move", section="retail"), 409, "Say why")
    _ok(_step(t, "head", rid, "move", section="retail", reason="Asks for a small loan"))
    assert _where(t, rid) == ("retail", w.sam)
    assert rid in _sees(t, "sam") and rid not in _sees(t, "rita") and rid not in _sees(t, "head")
    # A later change of rules does not pull it back.
    later = _policy(t, others="default")
    _live(t, later)
    assert _where(t, rid) == ("retail", w.sam)


def test_somebody_away_gets_nothing_new_and_can_pass_on(t: Flow) -> None:
    w = t.w
    _live(t, _policy(t))
    rid = _new(t, **RICH)
    assert _where(t, rid)[1] == w.rita
    assert t.as_(w.ravi).http.put(URL + "/away", json={"member_id": w.rita, "away": True}).status_code == 409, "not for a colleague"
    until = (datetime.now(UTC) + timedelta(days=3)).date().isoformat()
    assert _ok(t.as_(w.rita).http.put(URL + "/away", json={"away": True, "until": until, "pass_on": True}))["passed_on"] == 1
    assert _where(t, rid)[1] == w.ravi and _where(t, _new(t, **RICH))[1] == w.ravi
    mine = _ok(t.as_(w.rita).http.get(URL + "/mine"))
    assert mine["me"] == {"away": True, "until": until}
    [private] = _ok(t.as_(w.head).http.get(URL + "/mine"))["sections"]
    assert {p["name"]: p["away"] for p in private["people"]} == {"Rita": True, "Ravi": False, "Head": False}
    _ok(t.as_(w.head).http.put(URL + "/away", json={"member_id": w.rita, "away": False}))
    assert _where(t, _new(t, **RICH))[1] == w.rita


def test_a_product_they_do_not_price_is_never_given_to_them(t: Flow) -> None:
    w = t.w
    w.q('UPDATE institution."group" g SET product_scope = %s::uuid[] FROM institution.member m WHERE m.id = %s AND g.id = m.custom_group_id', [str(uuid.uuid4())], w.rita)
    _live(t, _policy(t))
    assert {_where(t, _new(t, **RICH))[1] for _ in range(3)} == {w.ravi}


# ── The walls ────────────────────────────────────────────────────────────────


def test_another_section_finds_nothing_anywhere(t: Flow) -> None:
    """The list, the offer, the approval, the messages, the identity, the deal, its papers, the notices."""
    w = t.w
    w.q("UPDATE marketplace.request SET metadata = %s WHERE id = %s", json.dumps(RICH), w.request)
    _live(t, _policy(t))
    assert w.request in _sees(t, "rita") and w.request not in _sees(t, "sam") and w.request not in _sees(t, "office")
    for who in ("sam", "maker"):      # administrators too: this bank said so
        assert _step(t, who, w.request, "take").status_code == 404
        assert _offer(t, who, w.request).status_code >= 400
        assert t.as_(getattr(w, who)).http.post(f"/marketplace/requests/{w.request}/reject", json={}).status_code == 404
    asked = _ok(_offer(t, "rita", w.request))
    assert asked["status"] == "pending_approval"
    assert _ws(t, w.sam)["awaiting"] == [] and [x["action_id"] for x in _ws(t, w.ravi)["awaiting"]] == [asked["action_id"]]
    assert asked["action_id"] not in [x["id"] for x in _ok(t.as_(w.sam).http.get("/approvals/pending"))]
    refused = _approve(t, "sam", asked)
    assert refused.status_code >= 400, "a person outside the section can't approve it either"
    _ok(_approve(t, "ravi", asked))
    w.q("RESET ROLE")
    bid = w.q("SELECT id::text FROM marketplace.bid WHERE request_id = %s", w.request)
    assert t.as_(w.sam).http.get(f"/marketplace/bids/{bid}").status_code == 404
    assert _ok(t.as_(w.ravi).http.get(f"/marketplace/bids/{bid}"))["looked_after_by"] == "Rita"
    w.accept(bid)
    pid = w.q("SELECT id::text FROM marketplace.loan_pipeline WHERE bid_id = %s", bid)
    for path in (f"/pipelines/{pid}", f"/pipelines/{pid}/documents", f"/pipelines/{pid}/tasks", f"/pipelines/{pid}/standing", f"/pipelines/{pid}/booking"):
        assert t.as_(w.sam).http.get(path).status_code == 404, path
    assert t.as_(w.sam).http.post(f"/pipelines/{pid}/close", json={"reason": "x"}).status_code == 404
    _ok(t.as_(w.rita).http.get(f"/pipelines/{pid}"))
    assert _ok(t.as_(w.sam).http.get("/pipelines")) == [] and len(_ok(t.as_(w.rita).http.get("/pipelines"))) == 1
    assert t.as_(w.sam).http.get(f"/marketplace/bids/{bid}/reveal").status_code == 404
    assert not [x for x in _notices(t, "sam") if "accept" in x.lower()]
    # Asked to do something on the deal: then they see it.
    w.q("RESET ROLE")
    w.q("INSERT INTO marketplace.deal_task (institution_id, pipeline_id, stage_id, what, assignee_id, asked_by, due_on) SELECT %s, %s, current_stage_id, 'Check', %s, %s, current_date + 1 "
        "FROM marketplace.loan_pipeline WHERE id = %s", w.bank, pid, w.office, w.rita, pid)
    _ok(t.as_(w.office).http.get(f"/pipelines/{pid}"))


def test_a_bank_can_share_its_deals_with_everyone_who_works_on_them(t: Flow) -> None:
    w = t.w
    _live(t, _policy(t, deals="all", admins=True))
    w.q("DELETE FROM marketplace.request_section")
    pid = _win(t)
    assert len(_ok(t.as_(w.office).http.get("/pipelines"))) == 1
    _ok(t.http.get(f"/pipelines/{pid}"))


@pytest.mark.parametrize(("others", "admins", "office", "maker"), [("all", False, 2, 2), ("default", False, 1, 1), ("none", True, 0, 2), ("none", False, 0, 0)])
def test_what_people_in_no_section_see(t: Flow, others: str, admins: bool, office: int, maker: int) -> None:
    _live(t, _policy(t, others=others, admins=admins))
    _new(t, **RICH)
    assert (len(_sees(t, "office")), len(_sees(t, "maker"))) == (office, maker)


def test_a_bank_without_sections_is_as_before(t: Flow) -> None:
    w = t.w
    assert w.q("SELECT count(*) FROM marketplace.request_section") == 0
    assert w.request in _sees(t, "office")
    row = _ok(t.as_(w.sam).http.get("/marketplace/requests"))[0]
    assert row["section"] is None
    _live(t, _policy(t))
    _live(t, None)
    assert w.request in _sees(t, "office") and _ok(t.http.get(URL + "/mine"))["on"] is False


# ── Offers ───────────────────────────────────────────────────────────────────


def test_only_the_person_who_has_it_makes_the_offer(t: Flow) -> None:
    _live(t, _policy(t, {"offer": "owner"}))
    rid = _new(t, **RICH)
    r = _offer(t, "ravi", rid)
    assert r.status_code >= 400 and "Rita looks after this request" in r.text
    _ok(_offer(t, "rita", rid))
    other = _new(t, **RICH)
    _ok(_offer(t, "head", other))       # a head may always
    t.w.q("RESET ROLE")
    assert t.w.q("SELECT offered_by::text FROM marketplace.request_section WHERE request_id = %s", other) == t.w.head


def test_automatic_offers_follow_the_section(t: Flow) -> None:
    w = t.w
    p = _policy(t)
    p["sections"][1]["auto"] = False
    _live(t, p)
    vocabulary = _ok(t.as_(w.maker).http.get("/v1/autobid/config"))["vocabulary"]
    assert vocabulary["sections"] == {"retail": "Retail", "private": "Private banking"} and "section" in {x["field"] for x in vocabulary["fields"]}
    rule = {"predicate": {"all": [_c("product", "eq", "mortgage"), _c("section", "eq", "elsewhere")]}, "action": GRID, "days": 90}
    _refused(t.http.post("/v1/autobid/rules/preview", json=rule), 422, "Its sections are Retail, Private banking.")
    action = {**{k: v for k, v in GRID.items() if k != "grid"}, "rate_pct": 7}
    _offer_rule(t, action, _c("section", "eq", "retail"), name="Retail only")
    o = _run(t)     # the request that was there: Retail
    assert o.outcome == "bid_placed" and o.detail["section"]["name"] == "Retail"
    w.q("RESET ROLE")
    assert w.q("SELECT offered_at IS NOT NULL AND offered_by IS NULL FROM marketplace.request_section WHERE request_id = %s", w.request)
    w.request = _new(t, **RICH)
    o = _run(t)
    assert o.outcome == "no_match" and "Private banking takes no automatic offers" in o.detail["reason"]
    assert _ok(t.as_(w.maker).http.get(URL))["used_by"] == [{"kind": "automatic_offer", "name": "Retail only", "live": True, "sections": ["retail"]}]


def test_credit_approval_by_section(t: Flow) -> None:
    w = t.w
    w.q("UPDATE marketplace.request SET metadata = %s WHERE id = %s", json.dumps(RICH), w.request)
    _live(t, _policy(t, admins=True))
    w.q("UPDATE institution.pipeline_stage_def SET decision_source = 'internal'")
    w.q("UPDATE institution.member SET member_role = 'checker' WHERE id = %s", w.checker)
    _rule(t, 10, '{"sections": ["private"]}', _chain(t, "Private credit"))
    _rule(t, 9999, "{}", _chain(t, "Everything else"))
    pid = _win(t)
    credit = _to(t, pid, "board_approval")
    _ok(t.as_(w.maker).http.post(f"/pipelines/{pid}/stages/{credit['id']}/advance", json={}))
    chain, seen = w.q("SELECT t.name, i.entity_snapshot FROM institution.approval_instance i JOIN institution.approval_template t ON t.id = i.template_id WHERE i.entity_id = %s", pid)
    assert chain == "Private credit" and seen["section"] == "Private banking"
    rule = {"entity_type": "facility", "priority": 11, "conditions": {"sections": ["gone"]}, "template_id": str(uuid.uuid4())}
    _refused(t.as_(w.maker).http.post("/approval-engine/doa-rules", json=rule), 422, "no such section")


# ── Nobody answers ───────────────────────────────────────────────────────────


def _hours_pass(t: Flow, rid: str, hours: int) -> dict[str, int]:
    t.w.q("RESET ROLE")
    t.w.q("UPDATE marketplace.request_section SET due_at = due_at - make_interval(hours => %s), move_at = move_at - make_interval(hours => %s) WHERE request_id = %s", hours, hours, rid)
    return maintenance._run_sections()


def test_a_late_request_is_told_once_then_moves(t: Flow) -> None:
    w = t.w
    _live(t, _policy(t, {"late": {"hours": 4, "then": {"hours": 2, "to": "retail"}}}))
    rid = _new(t, **RICH)
    assert _hours_pass(t, rid, 3)["late"] == 0
    assert _hours_pass(t, rid, 2)["late"] == 1 and maintenance._run_sections()["late"] == 0
    assert _notices(t, "head") == ["No answer yet in Private banking"] and _notices(t, "ravi") == []
    [row] = [r for r in _ok(t.as_(w.rita).http.get("/marketplace/requests")) if str(r["id"]) == rid]
    assert row["section"]["late"]
    assert _hours_pass(t, rid, 2)["moved"] == 1
    assert _where(t, rid) == ("retail", w.sam) and rid not in _sees(t, "rita")
    history = _ok(t.as_(w.sam).http.get(f"{URL}/requests/{rid}"))["history"]
    assert [h["what"] for h in history] == ["placed", "given", "late", "moved", "given"] and history[3]["reason"] == "No answer in time"


@pytest.mark.parametrize("answer", ["offer", "decline"])
def test_an_answer_stops_the_clock(t: Flow, answer: str) -> None:
    _live(t, _policy(t, {"late": {"hours": 4, "then": {"hours": 2, "to": "retail"}}}))
    rid = _new(t, **RICH)
    _ok(_offer(t, "rita", rid) if answer == "offer" else t.as_(t.w.rita).http.post(f"/marketplace/requests/{rid}/reject", json={"reason": "No"}))
    assert _hours_pass(t, rid, 40) == {"placed": 0, "shared": 0, "late": 0, "moved": 0}


def test_what_the_trigger_missed_and_who_left_are_put_right(t: Flow) -> None:
    w = t.w
    _live(t, _policy(t))
    rid = _new(t, **RICH)
    w.q("DELETE FROM marketplace.request_section WHERE request_id = %s", rid)
    assert rid not in _sees(t, "rita"), "not sorted yet: with the default section, never open to all"
    assert rid in _sees(t, "sam")
    assert maintenance._run_sections()["placed"] == 1 and _where(t, rid)[0] == "private"
    who = _where(t, rid)[1]
    w.q("UPDATE institution.member SET active = false WHERE id = %s", who)
    assert maintenance._run_sections()["shared"] == 1
    assert _where(t, rid)[1] == ({w.rita, w.ravi} - {who}).pop()


@pytest.mark.parametrize(("start", "hours", "due"), [
    ("2026-12-28T06:00:00+00:00", 4, "2026-12-28T10:00:00+00:00"),      # Monday 10:00, same day
    ("2026-12-28T11:30:00+00:00", 4, "2026-12-29T07:30:00+00:00"),      # 15:30: one hour today, three tomorrow
    ("2026-12-26T06:00:00+00:00", 1, "2026-12-28T05:30:00+00:00"),      # a Saturday
    ("2026-12-31T12:00:00+00:00", 2, "2027-01-04T06:00:00+00:00"),      # 16:00, then a holiday and a weekend
])
def test_only_working_hours_count(t: Flow, start: str, hours: int, due: str) -> None:
    h = {"days": [1, 2, 3, 4, 5], "from": "08:30", "to": "16:30", "closed": ["2027-01-01"]}
    got = t.w.q("SELECT institution.after_work_hours(%s, %s, %s, 'Indian/Mauritius')", start, hours, json.dumps(h))
    assert got == datetime.fromisoformat(due)


# ── What it adds up to, and the bank's own systems ───────────────────────────


def test_results_for_heads(t: Flow) -> None:
    w = t.w
    _live(t, _policy(t, {"late": {"hours": 4, "then": None}}))
    first, second = _new(t, **RICH), _new(t, **RICH)
    _ok(_offer(t, "rita", first))
    _hours_pass(t, second, 5)
    [private] = _ok(t.as_(w.head).http.get(URL + "/results"))["sections"]
    assert (private["received"], private["offered"], private["late"], private["waiting"]) == (2, 1, 1, 1)
    assert {p["name"]: p["offered"] for p in private["people"]} == {"Rita": 1, "Ravi": 0}
    assert t.as_(w.sam).http.get(URL + "/results").status_code == 403


def test_the_bank_api_says_where_it_went(t: Flow) -> None:
    _live(t, _policy(t))
    t.w.request = _new(t, **RICH)
    with eng.service_session() as s:
        row = eng.load_request(s, t.w.request, t.w.bank)
    assert row
    obj = request_object(row)
    assert obj["section"] == {"key": "private", "name": "Private banking", "owner": "Rita"} and obj["facts"]["section"] == "private"


def test_another_bank_reads_nothing(t: Flow) -> None:
    _live(t, _policy(t))
    with t.role("authenticated", {"sub": str(uuid.uuid4()), "institution_id": str(uuid.uuid4()), "role": "authenticated"}) as s:
        for table in ("institution.section_policy", "marketplace.request_section", "marketplace.request_section_event", "institution.member_away"):
            assert s.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0


def test_the_approval_checks_again(t: Flow) -> None:
    w = t.w
    p = copy.deepcopy(_policy(t))
    asked = _ok(t.as_(w.maker).http.put(URL, json={"policy": p}))
    _licence(t, "suspended")
    _refused(_approve(t, "checker", asked), 409, "not part of your package")


@pytest.mark.parametrize("others", ["all", "default", "none"])
@pytest.mark.parametrize("see", ["section", "own"])
@pytest.mark.parametrize("deals", ["all", "section"])
def test_the_walls_and_the_single_question_agree(t: Flow, others: str, see: str, deals: str) -> None:
    """Lists ask row-level security (once per query), alerts and single steps ask member_sees_request."""
    w = t.w
    w.q("UPDATE marketplace.request SET metadata = %s WHERE id = %s", json.dumps(RICH), w.request)
    pid = _win(t)
    _live(t, _policy(t, {"see": see, "give": "open"}, others=others, deals=deals))
    free, taken, plain, unsorted = _new(t, **RICH), _new(t, **RICH), _new(t), _new(t, **RICH)
    _ok(_step(t, "rita", taken, "take"))
    w.q("RESET ROLE")
    w.q("DELETE FROM marketplace.request_section WHERE request_id = %s", unsorted)
    # A credit approver outside the section, by role, on the deal.
    w.q("UPDATE institution.member SET member_role = 'checker' WHERE id = %s", w.checker)
    chain = _chain(t, "Decide")
    _rule(t, 10, "{}", chain)
    w.q("WITH i AS (INSERT INTO institution.approval_instance (institution_id, template_id, template_version, doa_rule_id, entity_type, entity_id, entity_maker_id, entity_snapshot, status) "
        "SELECT %s, %s, 1, r.id, 'facility', %s, %s, '{}', 'in_progress' FROM institution.doa_rule r WHERE r.priority = 10 LIMIT 1 RETURNING id) "
        "INSERT INTO institution.approval_stage_instance (instance_id, seq, stage_def_id, status) SELECT i.id, 1, d.id, 'active' FROM i, institution.approval_stage_def d WHERE d.template_id = %s",
        w.bank, chain, pid, w.uid[w.maker], chain)
    every = {str(x) for x in (w.request, free, taken, plain, unsorted)}
    for who in ("maker", "checker", "head", "rita", "ravi", "sam", "office"):
        me = getattr(w, who)
        with t.role("authenticated", t.claims(me)) as s:
            listed = {str(r[0]) for r in s.execute(text("SELECT id FROM marketplace.request"))} & every
            deal = s.execute(text("SELECT count(*) FROM marketplace.loan_pipeline")).scalar()
        asked = {r for r in every if w.q("SELECT institution.member_sees_request(%s, %s)", me, r)}
        assert listed == asked, who
        assert (deal == 1) == (w.request in asked), who
    if deals == "section":
        assert w.q("SELECT institution.member_sees_request(%s, %s)", w.checker, w.request), "whoever decides on its credit sees the deal"
