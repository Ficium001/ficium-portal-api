# ruff: noqa: E501, F811 — SQL reads better on one line; `t` is the shared fixture
"""Where new requests go (db/141, db/150), on a real database: from the set-up two people approve, to who gets
a request, who can see it, who can price it, and what happens when nobody answers."""
from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text

from app import maintenance
from app.core import autobid_engine as eng
from app.core.autobid_facts import request_object
from tests.one_bank import (  # noqa: F401
    RICH,
    URL,
    WORK,
    _c,
    _new,
    _notices,
    _offer,
    _row,
    _sees,
    _step,
    _where,
    add_on,
    asks,
    dept,
    live,
    rules,
    selling,
    send,
    set_up,
    t,
    won,
)
from tests.test_bid_flow_db import Flow, _ws, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_client_tiers_db import GRID, _offer_rule, _run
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


# ── Setting up ───────────────────────────────────────────────────────────────


def test_two_people_set_it_up_and_requests_are_sent(t: Flow) -> None:
    w = t.w
    set_up(t, *selling(t))
    start = _ok(t.as_(w.maker).http.get(WORK))
    assert start["policy"]["requests"] is None and start["live"] is None
    assert [k["name"] for k in start["departments"]] == ["Private banking", "Retail"], "the back office takes no requests"
    rich = _new(t, **RICH)
    seen = _ok(t.as_(w.maker).http.post(WORK + "/preview", json={"requests": rules()["requests"]}))
    assert {s["name"]: s["count"] for s in seen["departments"]} == {"Retail": 1, "Private banking": 1} and seen["rules"] == [1]

    asked = _ok(t.http.put(WORK, json={"policy": rules(), "reason": "Private clients stay private"}))
    assert asked["pending"] and rich in _sees(t, "sam"), "nothing changes before the second person"
    _refused(t.as_(w.maker).http.put(WORK, json={"policy": rules(admins=True)}), 409, "already waits")
    shown = _shown(t, asked)
    assert shown["New requests"] == ("One shared list", "Each goes to a department")
    assert shown["Private banking gets"] == (None, "Monthly income at least 150,000") and shown["Retail gets"][1] == "Everything no rule fits"
    assert shown["Administrators"] == ("See every case", "See a case only through a department") and shown["Reason"][1] == "Private clients stay private"
    assert _approve(t, "maker", asked).status_code >= 400, "never your own change"
    _ok(_approve(t, "checker", asked))
    assert _where(t, rich)[0] == "private" and _where(t, w.request)[0] == "retail"
    assert _sees(t, "sam") == {w.request} and _sees(t, "rita") == {rich}
    [change] = _ok(t.as_(w.maker).http.get(WORK + "/history"))
    assert (change["asked_by"], change["approved_by"]) == ("Maker", "Checker") and change["at"]


def test_without_the_add_on_everybody_shares_one_list(t: Flow) -> None:
    add_on(t, "suspended")
    plain = [dict(k, give="open", see="bank") for k in selling(t)]
    set_up(t, *plain)        # departments, people and what they open are in every package
    for r in (t.as_(t.w.maker).http.get(WORK), t.http.put(WORK, json={"policy": rules()})):
        assert r.status_code == 403
    _refused(asks(t, {**plain[0], "give": "turn"}), 409, "Sharing out work is not part of your package")
    rid = _new(t, **RICH)
    assert rid in _sees(t, "sam") & _sees(t, "rita") and _row(t, "sam", rid)["department"] is None
    mine = _ok(t.as_(t.w.rita).http.get(URL + "/mine"))
    assert mine["shared"] is False and [(k["name"], k["role"], k["leads"]) for k in mine["departments"]] == [("Private banking", "works", False)]


def test_when_the_add_on_ends_what_was_private_stays_private(t: Flow) -> None:
    live(t)
    before = _new(t, **RICH)
    add_on(t, "suspended")
    after = _new(t, **RICH)
    assert before not in _sees(t, "sam") and after in _sees(t, "sam")


def test_only_administrators_say_where_requests_go(t: Flow) -> None:
    set_up(t, *selling(t))
    for r in (t.as_(t.w.head).http.get(WORK), t.http.put(WORK, json={"policy": rules()})):
        assert r.status_code == 403


@pytest.mark.parametrize(("change", "why"), [
    (lambda p: p["requests"].update(default="office"), "everything no rule fits"),
    (lambda p: p["requests"]["rules"][0].update(department="office"), "Rule 1: choose a department whose people open Requests"),
    (lambda p: p["requests"]["rules"][0].update(department="gone"), "Rule 1: choose a department"),
    (lambda p: p["requests"]["rules"][0].update(when=[]), "1 to 12 conditions"),
    (lambda p: p["requests"]["rules"][0].update(when=[_c("product", "in", ["spaceship"])]), "choose from the list"),
    (lambda p: p["requests"]["rules"][0].update(when=[_c("age", "gte", 60)]), "unknown condition"),
])
def test_rules_that_cannot_work_are_refused_in_words(t: Flow, change: Any, why: str) -> None:
    set_up(t, *selling(t))
    p = rules()
    change(p)
    _refused(t.as_(t.w.maker).http.put(WORK, json={"policy": p}), 422, why)


def test_every_department_that_gets_requests_can_approve_its_offers(t: Flow) -> None:
    """Or the offers of Retail would wait for nobody, as its administrators do not see them either."""
    set_up(t, *selling(t, retail={"checks": ""}))
    _refused(t.as_(t.w.maker).http.put(WORK, json={"policy": rules()}), 409, "Retail gets new requests, and nobody in it can approve an offer")
    send(t, rules(admins=True))


# ── Who gets it ──────────────────────────────────────────────────────────────


def test_requests_are_shared_in_turn_and_their_people_told(t: Flow) -> None:
    live(t)
    assert [_where(t, _new(t, **RICH))[1] for _ in range(4)] == ["Rita", "Ravi", "Rita", "Ravi"]
    assert _notices(t, "rita") == ["A new request for you"] * 2 and _notices(t, "sam") == [] and _notices(t, "office") == []


def test_the_one_with_fewest_gets_the_next(t: Flow) -> None:
    live(t, {"give": "least"})
    first, second = _new(t, **RICH), _new(t, **RICH)
    assert (_where(t, first)[1], _where(t, second)[1]) == ("Rita", "Ravi")
    _ok(_offer(t, "ravi", second))      # answered: no longer on Ravi's plate
    assert _where(t, _new(t, **RICH))[1] == "Ravi"


def test_people_take_it_themselves(t: Flow) -> None:
    live(t, {"give": "open", "see": "own"})
    rid = _new(t, **RICH)
    assert _where(t, rid) == ("private", None) and rid in _sees(t, "rita") and rid in _sees(t, "ravi")
    assert _notices(t, "ravi") == ["New request for Private banking"], "nobody has it, so everyone who could take it hears"
    _ok(_step(t, "rita", rid, "take"))
    assert rid not in _sees(t, "ravi") and rid in _sees(t, "head"), "each their own; the head sees all"
    assert _step(t, "ravi", rid, "take").status_code == 404
    _ok(_step(t, "rita", rid, "put_back", reason="I know the client"))
    assert _where(t, rid) == ("private", None)
    now = _row(t, "ravi", rid)["department"]
    assert now["can_take"] and not now["can_give"] and now["name"] == "Private banking"


def test_the_head_gives_it(t: Flow) -> None:
    w = t.w
    live(t, {"give": "head", "tell": "heads"})
    rid = _new(t, **RICH)
    assert _where(t, rid)[1] is None and _notices(t, "head") == ["New request for Private banking"] and _notices(t, "rita") == []
    _refused(_step(t, "rita", rid, "give", member_id=w.ravi), 409, "Only a checker or head of Private banking")
    _refused(_step(t, "head", rid, "give", member_id=w.sam), 409, "Choose someone who works in Private banking")
    seen = _ok(t.as_(w.head).http.get(f"{URL}/requests/{rid}"))
    assert [(p["name"], p["can"], p["role"]) for p in seen["people"]] == [("Head", True, "head"), ("Ravi", True, "works"), ("Rita", True, "works")]
    assert seen["departments"] == [{"key": "retail", "name": "Retail"}]
    _ok(_step(t, "head", rid, "give", member_id=w.ravi, reason="Speaks Hindi"))
    assert _where(t, rid)[1] == "Ravi" and _notices(t, "ravi") == ["A request for you"]
    last = _ok(t.as_(w.ravi).http.get(f"{URL}/requests/{rid}"))["history"][-1]
    assert (last["what"], last["owner"], last["by"], last["reason"]) == ("given", "Ravi", "Head", "Speaks Hindi")


def test_whoever_has_it_passes_it_on_and_the_head_is_told(t: Flow) -> None:
    w = t.w
    live(t)
    rid = _new(t, **RICH)
    assert _where(t, rid)[1] == "Rita"
    now = _ok(t.as_(w.rita).http.get(f"{URL}/requests/{rid}"))
    assert now["department"]["can_give"] and {p["name"] for p in now["people"]} == {"Head", "Ravi", "Rita"}
    _refused(_step(t, "ravi", rid, "give", member_id=w.ravi), 409, "or whoever has it, can pass it on")
    _ok(_step(t, "rita", rid, "give", member_id=w.ravi, reason="On leave tomorrow"))
    assert _where(t, rid)[1] == "Ravi" and _notices(t, "ravi") == ["A request for you"]
    assert _notices(t, "head") == ["Rita gave a request to Ravi"]
    _ok(_step(t, "ravi", rid, "move", department="retail", reason="A small loan"))
    assert _where(t, rid) == ("retail", "Sam") and "Ravi moved a request to Retail" in _notices(t, "head")
    assert rid not in _sees(t, "ravi")


def test_a_bank_can_keep_passing_on_to_checkers_and_heads(t: Flow) -> None:
    w = t.w
    live(t, holders=False)
    rid = _new(t, **RICH)
    assert _ok(t.as_(w.rita).http.get(f"{URL}/requests/{rid}"))["people"] == []
    for what, more in (("give", {"member_id": w.ravi}), ("move", {"department": "retail", "reason": "x"})):
        _refused(_step(t, "rita", rid, what, **more), 409, "Only a checker or head of Private banking can pass it on.")
    _ok(_step(t, "rita", rid, "put_back"))      # back to the others: always


def test_moving_it_to_another_department(t: Flow) -> None:
    live(t)
    rid = _new(t, **RICH)
    _refused(_step(t, "head", rid, "move", department="retail"), 409, "Say why")
    for wrong in ("office", "private", "gone"):
        _refused(_step(t, "head", rid, "move", department=wrong, reason="x"), 409, "Choose another department that takes requests")
    _ok(_step(t, "head", rid, "move", department="retail", reason="Asks for a small loan"))
    assert _where(t, rid) == ("retail", "Sam") and "A request moved to Retail" in _notices(t, "cara")
    assert rid in _sees(t, "sam") and rid not in _sees(t, "rita") and rid not in _sees(t, "head")
    # A later change of the rules does not pull it back.
    send(t, rules(holders=False))
    assert _where(t, rid) == ("retail", "Sam")


def test_moving_never_gives_more_time(t: Flow) -> None:
    set_up(t, *selling(t, {"late": {"hours": 4, "then": None}}, {"late": {"hours": 48, "then": None}}))
    send(t, rules())
    rid = _new(t, **RICH)
    due = "SELECT due_at FROM marketplace.request_section WHERE request_id = %s"
    before = t.w.q(due, rid)
    _ok(_step(t, "head", rid, "move", department="retail", reason="A small loan"))
    t.w.q("RESET ROLE")
    assert t.w.q(due, rid) == before


def test_somebody_away_gets_nothing_new_and_can_pass_on(t: Flow) -> None:
    w = t.w
    live(t)
    rid = _new(t, **RICH)
    assert _where(t, rid)[1] == "Rita"
    assert t.as_(w.ravi).http.put(URL + "/away", json={"member_id": w.rita, "away": True}).status_code == 409, "not for a colleague"
    until = (datetime.now(UTC) + timedelta(days=3)).date().isoformat()
    assert _ok(t.as_(w.rita).http.put(URL + "/away", json={"away": True, "until": until, "pass_on": True}))["passed_on"] == 1
    assert _where(t, rid)[1] == "Ravi" and _where(t, _new(t, **RICH))[1] == "Ravi"
    assert _ok(t.as_(w.rita).http.get(URL + "/mine"))["me"] == {"away": True, "until": until}
    [private] = _ok(t.as_(w.head).http.get(URL + "/mine"))["departments"]
    assert {p["name"]: p["away"] for p in private["people"]} == {"Rita": True, "Ravi": False, "Head": False}
    _ok(t.as_(w.head).http.put(URL + "/away", json={"member_id": w.rita, "away": False}))
    assert _where(t, _new(t, **RICH))[1] == "Rita"


def test_a_product_they_do_not_price_is_never_given_to_them(t: Flow) -> None:
    w = t.w
    live(t)
    w.q("UPDATE institution.department SET products = %s::uuid[] WHERE key = 'private' AND institution_id = %s", [str(uuid.uuid4())], w.bank)
    rid = _new(t, **RICH)
    assert _where(t, rid) == ("private", None), "its department, and nobody in it can answer"
    _refused(_step(t, "head", rid, "give", member_id=w.ravi), 409, "can't price this product")


# ── The walls ────────────────────────────────────────────────────────────────


def test_another_department_finds_nothing_anywhere(t: Flow) -> None:
    """The list, the offer, the approval, the messages, the identity, the deal, its papers, the notices."""
    w = t.w
    w.q("UPDATE marketplace.request SET metadata = %s WHERE id = %s", json.dumps(RICH), w.request)
    live(t)
    assert w.request in _sees(t, "rita") and w.request not in _sees(t, "sam")
    for path in ("requests", "workspace", "workspace/history?stage=won", "my-bids"):       # opens deals, not requests or offers
        assert t.as_(w.office).http.get(f"/marketplace/{path}").status_code == 403, path
    for who in ("sam", "maker"):      # administrators too: this bank said so
        assert _step(t, who, w.request, "take").status_code == 404
        assert _offer(t, who, w.request).status_code >= 400
        assert t.as_(getattr(w, who)).http.post(f"/marketplace/requests/{w.request}/reject", json={}).status_code == 404
    asked = _ok(_offer(t, "rita", w.request))
    assert asked["status"] == "pending_approval"
    assert _ws(t, w.cara)["awaiting"] == [] and [x["action_id"] for x in _ws(t, w.head)["awaiting"]] == [asked["action_id"]]
    assert asked["action_id"] not in [x["id"] for x in _ok(t.as_(w.cara).http.get("/approvals/pending"))]
    assert _approve(t, "cara", asked).status_code >= 400, "a checker, but of another department"
    assert _approve(t, "ravi", asked).status_code >= 400, "in the department, but not one who checks"
    _ok(_approve(t, "head", asked))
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


def test_a_department_can_let_the_whole_bank_see_its_cases(t: Flow) -> None:
    w = t.w
    set_up(t, *selling(t, {"see": "bank"}))
    send(t, rules())
    rich = _new(t, **RICH)
    assert rich in _sees(t, "sam")
    r = _offer(t, "sam", rich)
    assert r.status_code >= 400 and "This request is with Private banking, so the offer is theirs to make" in r.text
    assert w.request in _sees(t, "sam") and w.request not in _sees(t, "rita"), "Retail keeps its own to itself"


def test_an_offer_waits_only_for_who_can_decide_on_it(t: Flow) -> None:
    """Everybody sees the cases of Private banking, and only its head can approve its offers."""
    live(t, {"see": "bank"}, admins=True)
    t.w.four_eyes("bid.submit", True)
    _ok(_offer(t, "rita", _new(t, **RICH)))

    def waits(who: str) -> tuple[int, int, int, list[bool]]:
        """(listed, needs me, the number in the menu, what the Bids page says)"""
        http = t.as_(getattr(t.w, who)).http
        counts = _ok(http.get("/approvals/queue/counts", params={"scope": "bids"}))
        return (counts["pending"], counts["needs_me"], _ok(http.get("/portal/badges"))["pending_bid_actions"],
                [a["can_decide"] for a in _ok(http.get("/marketplace/workspace"))["awaiting"]])

    assert waits("head") == (1, 1, 1, [True]) and waits("checker") == (1, 1, 1, [True])      # its head, and an administrator who sees every case
    assert waits("cara") == (1, 0, 0, [False])       # she checks in Retail
    assert waits("rita")[3] == [False]
    [a] = _ok(t.as_(t.w.cara).http.get("/approvals/pending", params={"scope": "bids"}))
    assert a["can_decide"] is False and a["maker_name"] == "Rita"
    _refused(t.as_(t.w.cara).http.post(f"/approvals/{a['id']}/approve", json={}), 409, "one of its checkers or its head decides")
    assert _ok(t.as_(t.w.head).http.post(f"/approvals/{a['id']}/approve", json={}))


@pytest.mark.parametrize(("admins", "seen"), [(True, 2), (False, 0)])
def test_administrators_see_every_case_or_only_those_of_their_departments(t: Flow, admins: bool, seen: int) -> None:
    live(t, admins=admins)
    _new(t, **RICH)
    assert len(_sees(t, "maker")) == seen


def test_a_bank_that_sends_nothing_anywhere_has_one_list(t: Flow) -> None:
    w = t.w
    set_up(t, *selling(t))
    assert w.q("SELECT count(*) FROM marketplace.request_section") == 0
    assert w.request in _sees(t, "rita") and _row(t, "sam", w.request)["department"] is None
    send(t, rules())
    send(t, rules(requests=None))
    assert w.request in _sees(t, "rita") and _ok(t.http.get(URL + "/mine"))["shared"] is False


# ── Offers ───────────────────────────────────────────────────────────────────


def test_only_the_person_who_has_it_makes_the_offer(t: Flow) -> None:
    live(t, {"offer": "owner"})
    rid = _new(t, **RICH)
    r = _offer(t, "ravi", rid)
    assert r.status_code >= 400 and "Rita looks after this request" in r.text
    _ok(_offer(t, "rita", rid))
    other = _new(t, **RICH)
    _ok(_offer(t, "head", other))       # a head may always
    t.w.q("RESET ROLE")
    assert t.w.q("SELECT offered_by::text FROM marketplace.request_section WHERE request_id = %s", other) == t.w.head


def test_somebody_who_only_looks_sees_and_does_nothing(t: Flow) -> None:
    set_up(t, *selling(t, {"works": "rita", "looks": "ravi"}))
    send(t, rules())
    rid = _new(t, **RICH)
    assert _where(t, rid)[1] == "Rita" and rid in _sees(t, "ravi")
    for r in (_offer(t, "ravi", rid), _step(t, "ravi", rid, "take")):
        assert r.status_code in (403, 409), r.text


def test_automatic_offers_follow_the_department(t: Flow) -> None:
    w = t.w
    live(t, {"auto": False})
    vocabulary = _ok(t.as_(w.maker).http.get("/v1/autobid/config"))["vocabulary"]
    assert vocabulary["departments"] == {"private": "Private banking", "retail": "Retail"} and "department" in {x["field"] for x in vocabulary["fields"]}
    rule = {"predicate": {"all": [_c("product", "eq", "mortgage"), _c("department", "eq", "elsewhere")]}, "action": GRID, "days": 90}
    _refused(t.http.post("/v1/autobid/rules/preview", json=rule), 422, "Private banking, Retail")
    action = {**{k: v for k, v in GRID.items() if k != "grid"}, "rate_pct": 7}
    _offer_rule(t, action, _c("department", "eq", "retail"), name="Retail only")
    o = _run(t)     # the request that was there: Retail
    assert o.outcome == "bid_placed" and o.detail["department"]["name"] == "Retail"
    w.q("RESET ROLE")
    assert w.q("SELECT offered_at IS NOT NULL AND offered_by IS NULL FROM marketplace.request_section WHERE request_id = %s", w.request)
    w.request = _new(t, **RICH)
    o = _run(t)
    assert o.outcome == "no_match" and "Private banking takes no automatic offers" in o.detail["reason"]
    assert _ok(t.as_(w.maker).http.get(WORK))["used_by"] == [{"kind": "automatic_offer", "name": "Retail only", "live": True, "departments": ["retail"]}]
    # A rule that names it keeps it from being removed by mistake.
    send(t, rules(requests={"rules": [], "default": "private", "hours": False}))
    _refused(asks(t, remove=({"key": "retail", "to": "private"},)), 409, 'Automatic offer rule "Retail only" names Retail, which is gone.')


# ── Nobody answers ───────────────────────────────────────────────────────────


def _hours_pass(t: Flow, rid: str, hours: int) -> dict[str, int]:
    t.w.q("RESET ROLE")
    t.w.q("UPDATE marketplace.request_section SET due_at = due_at - make_interval(hours => %s), move_at = move_at - make_interval(hours => %s) WHERE request_id = %s", hours, hours, rid)
    return maintenance._run_sections()


def test_a_late_request_is_told_once_then_moves(t: Flow) -> None:
    w = t.w
    live(t, {"late": {"hours": 4, "then": {"hours": 2, "to": "retail"}}})
    rid = _new(t, **RICH)
    assert _hours_pass(t, rid, 3)["late"] == 0
    assert _hours_pass(t, rid, 2)["late"] == 1 and maintenance._run_sections()["late"] == 0
    assert _notices(t, "head") == ["No answer yet in Private banking"] and _notices(t, "ravi") == []
    assert _row(t, "rita", rid)["department"]["late"]
    assert _hours_pass(t, rid, 2)["moved"] == 1
    assert _where(t, rid) == ("retail", "Sam") and rid not in _sees(t, "rita")
    history = _ok(t.as_(w.sam).http.get(f"{URL}/requests/{rid}"))["history"]
    assert [h["what"] for h in history] == ["placed", "given", "late", "moved", "given"] and history[3]["reason"] == "No answer in time"


@pytest.mark.parametrize("answer", ["offer", "decline"])
def test_an_answer_stops_the_clock(t: Flow, answer: str) -> None:
    live(t, {"late": {"hours": 4, "then": {"hours": 2, "to": "retail"}}})
    rid = _new(t, **RICH)
    _ok(_offer(t, "rita", rid) if answer == "offer" else t.as_(t.w.rita).http.post(f"/marketplace/requests/{rid}/reject", json={"reason": "No"}))
    assert _hours_pass(t, rid, 40) == {"placed": 0, "shared": 0, "late": 0, "moved": 0}


def test_what_the_trigger_missed_and_who_left_are_put_right(t: Flow) -> None:
    w = t.w
    live(t)
    rid = _new(t, **RICH)
    w.q("DELETE FROM marketplace.request_section WHERE request_id = %s", rid)
    assert rid not in _sees(t, "rita"), "not sent yet: with the default department, never open to all"
    assert rid in _sees(t, "sam")
    assert maintenance._run_sections()["placed"] == 1 and _where(t, rid)[0] == "private"
    who = str(_where(t, rid)[1])
    w.q("UPDATE institution.member SET active = false WHERE full_name = %s", who)
    assert maintenance._run_sections()["shared"] == 1
    assert _where(t, rid)[1] == ({"Rita", "Ravi"} - {who}).pop()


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


def test_results_for_those_who_lead(t: Flow) -> None:
    w = t.w
    live(t, {"late": {"hours": 4, "then": None}})
    first, second = _new(t, **RICH), _new(t, **RICH)
    _ok(_offer(t, "rita", first))
    _hours_pass(t, second, 5)
    [private] = _ok(t.as_(w.head).http.get(URL + "/results"))["departments"]
    got = private["requests"]
    assert private["steps"] is None and (got["received"], got["offered"], got["late"], got["waiting"]) == (2, 1, 1, 1)
    assert {p["name"]: p["offered"] for p in got["people"]} == {"Rita": 1, "Ravi": 0}
    assert t.as_(w.sam).http.get(URL + "/results").status_code == 403
    assert len(_ok(t.as_(w.maker).http.get(URL + "/results"))["departments"]) == 3


def test_the_bank_api_says_where_it_went(t: Flow) -> None:
    live(t)
    t.w.request = _new(t, **RICH)
    with eng.service_session() as s:
        row = eng.load_request(s, t.w.request, t.w.bank)
    assert row
    obj = request_object(row)
    assert obj["department"] == {"key": "private", "name": "Private banking", "owner": "Rita"} and obj["facts"]["department"] == "private"


def test_another_bank_reads_nothing(t: Flow) -> None:
    live(t)
    with t.role("authenticated", {"sub": str(uuid.uuid4()), "institution_id": str(uuid.uuid4()), "role": "authenticated"}) as s:
        for table in ("institution.department", "institution.department_member", "institution.work_policy", "marketplace.request_section", "marketplace.request_section_event", "institution.member_away"):
            assert s.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0


def test_the_approval_checks_again(t: Flow) -> None:
    set_up(t, *selling(t))
    asked = _ok(t.as_(t.w.maker).http.put(WORK, json={"policy": rules()}))
    add_on(t, "suspended")
    _refused(_approve(t, "checker", asked), 409, "not part of your package")


@pytest.mark.parametrize("admins", [True, False])
@pytest.mark.parametrize("see", ["bank", "department", "own"])
def test_the_walls_and_the_single_question_agree(t: Flow, see: str, admins: bool) -> None:
    """Lists ask row-level security (once per query), alerts and single steps ask member_sees_request."""
    w = t.w
    w.q("UPDATE marketplace.request SET metadata = %s WHERE id = %s", json.dumps(RICH), w.request)
    set_up(t, *selling(t, {"see": see}))
    send(t, rules(admins=admins))
    won(t, "rita")
    _new(t, **RICH)
    free = _new(t, **RICH)
    _ok(_step(t, "head", free, "put_back"))
    missed = _new(t)
    w.q("RESET ROLE")
    w.q("DELETE FROM marketplace.request_section WHERE request_id = %s", missed)
    w.q("UPDATE institution.department SET removed_at = now() WHERE key = 'office' AND institution_id = %s", w.bank)
    every = {str(r) for r in w.q("SELECT array_agg(id) FROM marketplace.request")}
    for who in ("head", "rita", "ravi", "sam", "cara", "office", "maker", "checker"):
        me = getattr(w, who)
        with t.role("authenticated", t.claims(me)) as s:
            listed = {str(r[0]) for r in s.execute(text("SELECT id FROM marketplace.request"))} & every
            deal = s.execute(text("SELECT count(*) FROM marketplace.loan_pipeline")).scalar()
        asked = {r for r in every if w.q("SELECT institution.member_sees_request(%s, %s)", me, r)}
        assert listed == asked, who
        assert (deal == 1) == (w.request in asked), who
