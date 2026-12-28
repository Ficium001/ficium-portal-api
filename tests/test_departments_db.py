# ruff: noqa: E501, F811 — SQL reads better on one line; `t` is the shared fixture
"""Departments (db/143), on a real database: a deal goes from sales to payout, each step with one person and
checked by another; steps that run together, steps left out, sending back, and who sees what. A loan and an
investment run on the same engine."""
from __future__ import annotations

import copy
import json
import uuid
from typing import Any

import pytest
from sqlalchemy import text

from app import deps, maintenance
from app.api import deal_documents, departments, pipeline_templates
from app.core import bank_emails, deal_report, offer_gate
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import _win, d  # noqa: F401
from tests.test_origination_controls_db import _approve, _ok, _refused, _shown, a, o  # noqa: F401
from tests.test_sections_db import _c, _licence, _notices, t  # noqa: F401
from tests.test_sections_db import _live as _sections_live
from tests.test_sections_db import _policy as _sections

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
URL, FLOWS = "/institution/departments", "/pipelines/templates"


@pytest.fixture
def x(t: Flow, monkeypatch: pytest.MonkeyPatch) -> Flow:
    """rita and ravi are Legal, sam is Sales, head leads all, office does Operations. maker and checker are administrators."""
    from app.api import bids

    for m in (departments, pipeline_templates, deal_documents):
        monkeypatch.setattr(m, "service_session", bids.service_session)
    _add_on(t)
    return t


def _add_on(x: Flow, status: str = "active") -> None:
    x.w.q("RESET ROLE")
    x.w.q("INSERT INTO entitlements.institution_entitlement (institution_id, module_code, status) VALUES (%s, 'DEPARTMENTS', %s) "
          "ON CONFLICT (institution_id, module_code) DO UPDATE SET status = excluded.status", x.w.bank, status)
    deps._modules_cache.clear()


def _dept(key: str, name: str, staff: list[str], heads: list[str], **over: Any) -> dict[str, Any]:
    return {"key": key, "name": name, "people": staff, "checkers": [], "heads": heads, "give": "turn", **over}


def _policy(x: Flow, legal: dict[str, Any] | None = None, **over: Any) -> dict[str, Any]:
    w = x.w
    return {"departments": [
        _dept("sales", "Sales", [w.sam], [w.head]), _dept("legal", "Legal", [w.rita, w.ravi], [w.head], **(legal or {})),
        _dept("operations", "Operations", [w.office], [w.head], give="open")], "reassign": "heads", "see": "all", **over}


def _live(x: Flow, policy: Any) -> dict[str, Any]:
    asked = _ok(x.as_(x.w.maker).http.put(URL, json={"policy": policy}))
    _ok(_approve(x, "checker", asked))
    x.w.q("RESET ROLE")
    return asked


def _s(label: str, department: str | None = None, **more: Any) -> dict[str, Any]:
    return {"label": label, "department": department, "sla_hours": 24, **more}


LOAN = [_s("Client file", "sales"),
        _s("Credit decision", approval_route=True, decision_source="external"),
        _s("Offer letter", "legal", requires_maker_checker=True, stage_key="offer_letter", borrower_label="Your offer"),
        _s("Mortgage deed", "legal", alongside=True, only_when=[_c("secured", "eq", True)]),
        _s("Large deals", "operations", only_when=[_c("amount", "gte", 50_000_000)]),
        _s("Pay out", "operations", stage_key="disbursement")]


def _flow(x: Flow, stages: list[dict[str, Any]], product: str = "home_loan") -> Any:
    """What the server answers to this workflow for the product."""
    http = x.as_(x.w.maker).http
    old = next((k for k in _ok(http.get(FLOWS))["workflows"] if k["product_code"] == product), None)
    body = {"name": f"Steps {product}", "is_active": True, "stages": stages, "documents": []}
    if old is None:
        return http.post(FLOWS, json={**body, "product_code": product})
    return http.put(f"{FLOWS}/{old['id']}", json={**body, "version": _ok(http.get(f"{FLOWS}/{old['id']}"))["version"]})


def _steps(x: Flow, stages: list[dict[str, Any]], product: str = "home_loan") -> dict[str, Any]:
    asked = _ok(_flow(x, stages, product))
    _ok(_approve(x, "checker", asked))
    x.w.q("RESET ROLE")
    return asked


def _deal(x: Flow, pid: str, who: str = "head") -> dict[str, Any]:
    return _ok(x.as_(getattr(x.w, who)).http.get(f"/pipelines/{pid}"))


def _at(x: Flow, pid: str) -> dict[str, tuple[str, str | None]]:
    """Every step: where it stands, and who has it."""
    return {s["label"]: ("left out" if s["left_out"] else s["status"], s["work"]["owner"]) for s in _deal(x, pid)["stages"]}


def _do(x: Flow, who: str, pid: str, label: str, action: str, **body: Any) -> Any:
    sid = next(s["id"] for s in _deal(x, pid)["stages"] if s["label"] == label)
    return x.as_(getattr(x.w, who)).http.post(f"/pipelines/{pid}/stages/{sid}/{action}", json=body)


def _credit(x: Flow, pid: str, reference: str = "CR-1", outcome: str = "approved", **more: Any) -> Any:
    return x.as_(x.w.checker).http.post(f"/pipelines/{pid}/credit-decision", json={"outcome": outcome, "external_reference": reference, **more})


def _id(x: Flow, pid: str, label: str) -> str:
    return str(next(s["id"] for s in _deal(x, pid)["stages"] if s["label"] == label))


@pytest.fixture
def loan(x: Flow) -> tuple[Flow, str]:
    """A home loan just won, on the workflow above."""
    _live(x, _policy(x))
    _steps(x, LOAN)
    return x, _win(x)


# ── Setting up ───────────────────────────────────────────────────────────────


def test_two_people_set_departments_up_and_read_all_of_it(x: Flow) -> None:
    w = x.w
    start = _ok(x.as_(w.maker).http.get(URL))
    assert start["live"] is None and [k["name"] for k in start["starter"]["departments"]][:2] == ["Sales", "Credit risk"]
    asked = _ok(x.as_(w.maker).http.put(URL, json={"policy": _policy(x)}))
    assert _shown(x, asked)["Legal"][1] == "Legal. Heads: Head. People: Ravi, Rita. Given in turn"
    _refused(x.as_(w.checker).http.put(URL, json={"policy": _policy(x)}), 409, "already waits")
    assert _ok(x.as_(w.rita).http.get(URL + "/mine"))["on"] is False
    _ok(_approve(x, "checker", asked))
    mine = _ok(x.as_(w.rita).http.get(URL + "/mine"))
    assert [(k["name"], k["head"], k["people"]) for k in mine["departments"]] == [("Legal", False, [])] and mine["me"] == {"away": False, "until": None}
    assert len(_ok(x.as_(w.head).http.get(URL + "/mine"))["departments"]) == 3
    _refused(x.as_(w.maker).http.put(URL, json={"policy": _policy(x)}), 409, "Nothing changed")
    assert _ok(x.as_(w.maker).http.get(URL + "/history"))[0]["approved_by"] == "Checker"
    for path in (URL, URL + "/history"):
        assert x.as_(w.rita).http.get(path).status_code == 403
    assert x.as_(w.rita).http.put(URL, json={"policy": None}).status_code == 403


@pytest.mark.parametrize(("change", "why"), [
    (lambda p: p["departments"][0].update(heads=[]), "Sales: add a head"),
    (lambda p: p["departments"][0].update(name=" LEGAL "), "Two departments are called"),
    (lambda p: p["departments"][0].update(key="legal"), "key of its own"),
    (lambda p: p["departments"][0].update(people=[str(uuid.uuid4())]), "not in your bank"),
    (lambda p: p["departments"][0].update(people=[]), "add the people who share"),
    (lambda p: p["departments"][0].update(give="lottery"), "choose how its work is shared"),
    (lambda p: p["departments"][0].update(name=" "), "a name"),
])
def test_a_set_up_that_cannot_work_is_refused_in_words(x: Flow, change: Any, why: str) -> None:
    p = copy.deepcopy(_policy(x))
    change(p)
    _refused(x.as_(x.w.maker).http.put(URL, json={"policy": p}), 422, why)


def test_without_the_add_on_there_is_nothing_to_set(x: Flow) -> None:
    w = x.w
    asked = _ok(x.as_(w.maker).http.put(URL, json={"policy": _policy(x)}))
    _add_on(x, "suspended")
    _refused(_approve(x, "checker", asked), 409, "not part of your package")
    for call in (x.as_(w.maker).http.get(URL), x.as_(w.maker).http.put(URL, json={"policy": _policy(x)}), x.as_(w.maker).http.get(URL + "/history")):
        assert call.status_code == 403
    assert _ok(x.as_(w.maker).http.get(URL + "/mine"))["on"] is False


def test_the_sections_add_on_is_not_needed(x: Flow) -> None:
    _licence(x, "suspended")
    _live(x, _policy(x))


def test_when_the_add_on_ends_deals_go_on_and_the_head_gives_out_the_work(loan: tuple[Flow, str]) -> None:
    x, pid = loan
    _add_on(x, "suspended")
    _refused(_do(x, "rita", pid, "Client file", "advance"), 403, "Sam in Sales has this step")
    _ok(_do(x, "sam", pid, "Client file", "advance"))
    _ok(_credit(x, pid))
    assert _at(x, pid)["Offer letter"] == ("active", None), "not shared by itself any more"
    _ok(_do(x, "head", pid, "Offer letter", "owner", what="give", member_id=x.w.rita))


@pytest.mark.parametrize(("change", "why"), [
    (lambda s: s[0].update(department="nope"), "choose one of your departments"),
    (lambda s: s[0].update(alongside=True), "no step before it"),
    (lambda s: s[1].update(only_when=[_c("amount", "gte", 1)]), "credit is always decided"),
    (lambda s: s[3].update(only_when=[_c("horoscope", "eq", True)]), "Mortgage deed"),
    (lambda s: s[3].update(only_when=[]), "1 to 12 conditions"),
    (lambda s: [k.update(only_when=[_c("amount", "gte", 1)]) for k in s if not k.get("approval_route")] and s.pop(1), "always be needed"),
])
def test_steps_that_cannot_work_are_refused_in_words(x: Flow, change: Any, why: str) -> None:
    _live(x, _policy(x))
    stages = copy.deepcopy(LOAN)
    change(stages)
    _refused(_flow(x, stages), 409, why)


def test_a_step_two_people_sign_needs_two_people(x: Flow) -> None:
    w = x.w
    one = _policy(x, {"people": [w.head], "give": "head"})
    _live(x, one)
    _refused(_flow(x, LOAN), 409, "Legal has one person")
    _live(x, _policy(x))
    _steps(x, LOAN)
    _refused(x.as_(w.maker).http.put(URL, json={"policy": one}), 422, "Legal has one person")
    without = _policy(x)
    without["departments"].pop(1)
    _refused(x.as_(w.maker).http.put(URL, json={"policy": without}), 422, '"Mortgage deed", "Offer letter"')
    _refused(x.as_(w.maker).http.put(URL, json={"policy": None}), 422, "Still used by these steps")


def test_the_approver_reads_the_department_and_when_a_step_is_needed(x: Flow) -> None:
    _live(x, _policy(x))
    asked = _ok(_flow(x, LOAN))
    x.w.q("RESET ROLE")
    said = json.dumps(x.w.q("SELECT change -> 'rows' FROM governance.action WHERE id = %s", asked["action_id"]), ensure_ascii=False)
    for words in ("department: Legal", "at the same time as the step before it", "only when: Has security: yes", "at least 50,000,000"):
        assert words in said, said
    choices = _ok(x.as_(x.w.maker).http.get(FLOWS + "/choices"))
    assert [k["name"] for k in choices["departments"]] == ["Sales", "Legal", "Operations"] and "secured" in {k["field"] for k in choices["fields"]}


# ── A loan, from sales to payout ─────────────────────────────────────────────


def test_a_loan_from_sales_to_payout(loan: tuple[Flow, str]) -> None:
    x, pid = loan
    assert _at(x, pid) == {"Client file": ("active", "Sam"), "Credit decision": ("pending", None), "Offer letter": ("pending", None),
                           "Mortgage deed": ("pending", None), "Large deals": ("left out", None), "Pay out": ("pending", None)}
    assert "A deal step for you" in _notices(x, "sam")
    _refused(_do(x, "rita", pid, "Client file", "advance"), 403, "Sam in Sales has this step")
    row = _ok(x.as_(x.w.sam).http.get("/pipelines"))[0]
    assert (row["stages_total"], [(k["department"], k["owner"], k["for_me"]) for k in row["open_stages"]]) == (5, [("Sales", "Sam", True)])
    assert _ok(_do(x, "sam", pid, "Client file", "advance"))["status"] == "advanced"
    _ok(_credit(x, pid))
    # Two steps at once, each with its own person: the two of Legal share them.
    at = _at(x, pid)
    assert at["Offer letter"][0] == at["Mortgage deed"][0] == "active" and at["Offer letter"][1] == at["Mortgage deed"][1] or {at["Offer letter"][1], at["Mortgage deed"][1]} == {"Rita", "Ravi"}
    one, two = at["Offer letter"][1].lower(), at["Mortgage deed"][1].lower()
    _ok(_do(x, two, pid, "Mortgage deed", "advance"))
    assert _at(x, pid)["Pay out"][0] == "pending", "it waits for the other one"
    assert _ok(_do(x, one, pid, "Offer letter", "advance"))["status"] == "awaiting_approval"
    assert [n for n in _notices(x, "head") if n.startswith("A step to check in Legal")]
    _refused(_do(x, one, pid, "Offer letter", "approve"), 403, "Only a checker or head of Legal")
    _refused(_do(x, "sam", pid, "Offer letter", "approve"), 403, "Only a checker or head of Legal")
    assert _ok(x.as_(x.w.head).http.get("/pipelines"))[0]["open_stages"][0]["for_me"] is True
    _ok(_do(x, "head", pid, "Offer letter", "approve"))
    # Operations takes its own work.
    assert _at(x, pid)["Pay out"] == ("active", None) and "Nobody has this yet in Operations" in _notices(x, "office")
    _refused(_do(x, "rita", pid, "Pay out", "advance"), 403, "Only people in Operations")
    _ok(_do(x, "office", pid, "Pay out", "advance"))
    done = _deal(x, pid)
    assert done["status"] == "completed" and _at(x, pid)["Pay out"] == ("completed", "Office")
    told = [(h["stage"], h["what"], h["owner"], h["by"]) for h in reversed(done["history"]) if h["stage"] == "Offer letter"]
    assert [k[1] for k in told] == ["started", "given", "submitted", "done"] and told[-1][3] == "Head"
    r = _ok(x.as_(x.w.head).http.get(URL + "/results"))
    legal = next(k for k in r["departments"] if k["key"] == "legal")
    assert (legal["started"], legal["done"], legal["late"], legal["sent_back"]) == (2, 2, 0, 0)
    assert x.as_(x.w.rita).http.get(URL + "/results").status_code == 403


def test_the_client_sees_no_name_no_department_and_no_step_that_will_not_come(loan: tuple[Flow, str]) -> None:
    x, pid = loan
    sent = x.w.q("SELECT integration.build_deal_progress_payload(%s)", pid)
    assert [k["label"] for k in sent["stages"]] == ["Client file", "Credit decision", "Your offer", "Mortgage deed", "Pay out"]
    assert not any(word in json.dumps(sent) for word in ("Sam", "Sales", "Legal"))


def test_the_client_is_not_asked_for_the_papers_of_a_step_that_is_left_out(x: Flow) -> None:
    stages = copy.deepcopy(LOAN)
    stages[4]["documents"] = [{"name": "Board minutes"}]
    stages[3]["documents"] = [{"name": "Title deed"}]
    _live(x, _policy(x))
    _steps(x, stages)
    pid = _win(x)
    x.w.q("SELECT marketplace.ensure_deal_documents(%s)", pid)
    asked = [k["name"] for k in x.w.q("SELECT integration.build_deal_documents_payload(%s)", pid)["documents"]]
    assert asked == ["Title deed"]


def test_what_nobody_knows_never_skips_a_step(x: Flow) -> None:
    w = x.w
    facts = {"secured": True, "amount": 5}
    ask = "SELECT marketplace.not_needed(%s, %s) IS NOT NULL"
    for when, known, skipped in ((_c("secured", "eq", True), {}, False), (_c("secured", "eq", True), {"secured": False}, True), (_c("amount", "gte", 6), facts, True),
                                 (_c("amount", "gte", 5), facts, False)):
        assert w.q(ask, json.dumps([when]), json.dumps(known)) is skipped, (when, known)


# ── An investment runs on the same steps ─────────────────────────────────────


def test_an_investment_has_its_own_steps_and_no_credit(x: Flow) -> None:
    w, product = x.w, str(uuid.uuid4())
    w.q("INSERT INTO catalog.product (id, family_id, code, label, pricing) SELECT %s, family_id, 'test_fund', 'Growth Fund', 'pays_customer' FROM catalog.product LIMIT 1", product)
    _live(x, _policy(x))
    _steps(x, [_s("Suitability", "sales", requires_maker_checker=True), _s("Source of funds", "legal", alongside=True),
               _s("Large investment", "legal", only_when=[_c("amount", "gte", 50_000_000)]), _s("Place the money", "operations")], "test_fund")
    bid = w.place()
    w.q("UPDATE marketplace.request SET product_id = %s, params = '{}' WHERE id = %s", product, w.request)
    w.accept(bid)
    pid = str(w.q("SELECT id FROM marketplace.loan_pipeline WHERE bid_id = %s", bid))
    at = _at(x, pid)
    assert at["Suitability"] == ("active", "Sam") and at["Source of funds"][0] == "active" and at["Large investment"][0] == "left out"
    _ok(_do(x, "sam", pid, "Suitability", "advance"))
    _refused(_do(x, "sam", pid, "Suitability", "approve"), 403, "Only a checker or head of Sales")
    _ok(_do(x, "head", pid, "Suitability", "approve"))
    _ok(_do(x, at["Source of funds"][1].lower(), pid, "Source of funds", "advance"))
    assert _at(x, pid)["Place the money"][0] == "active"
    # Found out late: back to suitability only. Nothing else is done again, and there is no credit to ask.
    _ok(_do(x, "office", pid, "Place the money", "owner", what="take"))
    assert _ok(_do(x, "office", pid, "Place the money", "send-back", to=_id(x, pid, "Suitability"), reason="The risk profile is out of date"))["again"] == 0
    assert _at(x, pid)["Suitability"] == ("active", "Sam") and _at(x, pid)["Source of funds"][0] == "completed"
    _ok(_do(x, "sam", pid, "Suitability", "advance"))
    _ok(_do(x, "head", pid, "Suitability", "approve"))
    assert _at(x, pid)["Place the money"] == ("active", "Office"), "it comes back to who had it"
    _ok(_do(x, "office", pid, "Place the money", "advance"))
    assert _deal(x, pid)["status"] == "completed"


# ── Who has it ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("who_can", ["heads", "checkers"])
def test_reassigning_belongs_to_the_head_or_to_checkers_too(x: Flow, who_can: str) -> None:
    w = x.w
    _live(x, _policy(x, {"checkers": [w.checker]}, reassign=who_can))
    _steps(x, [_s("Contract", "legal", requires_maker_checker=True)])
    w.q("UPDATE institution.member SET is_primary_admin = false, group_id = NULL WHERE id = %s", w.checker)
    pid = _win(x)
    has = _at(x, pid)["Contract"][1].lower()
    other = "ravi" if has == "rita" else "rita"
    _refused(_do(x, other, pid, "Contract", "owner", what="take"), 409, f"{has.capitalize()} already has it")
    _refused(_do(x, other, pid, "Contract", "owner", what="give", member_id=getattr(w, other)), 409, "Only a head of Legal")
    got = _do(x, "checker", pid, "Contract", "owner", what="give", member_id=getattr(w, other), reason="On leave tomorrow")
    if who_can == "heads":
        _refused(got, 409, "Only a head of Legal")
        _ok(_do(x, "head", pid, "Contract", "owner", what="give", member_id=getattr(w, other)))
    else:
        _ok(got)
    assert _at(x, pid)["Contract"][1].lower() == other and "A deal step for you" in _notices(x, other)
    _refused(_do(x, "head", pid, "Contract", "owner", what="give", member_id=w.sam), 409, "Choose someone in Legal")
    # Whoever worked on it can't check it, even as a checker, even after it went to someone else.
    _ok(_do(x, "head", pid, "Contract", "owner", what="give", member_id=w.checker))
    _ok(_do(x, "checker", pid, "Contract", "advance"))
    _refused(_do(x, "checker", pid, "Contract", "approve"), 403, "different users")
    _ok(_do(x, "head", pid, "Contract", "send-back", reason="Clause 4 is missing"))
    assert _at(x, pid)["Contract"] == ("active", "Checker") and "Sent back to you" in _notices(x, "checker")
    _ok(_do(x, "head", pid, "Contract", "owner", what="give", member_id=getattr(w, other)))
    _ok(_do(x, other, pid, "Contract", "advance"))
    _refused(_do(x, "checker", pid, "Contract", "approve"), 403, "different users")
    _ok(_do(x, "head", pid, "Contract", "approve"))


def test_putting_back_being_away_and_leaving(loan: tuple[Flow, str]) -> None:
    x, pid = loan
    w = x.w
    _ok(_do(x, "sam", pid, "Client file", "advance"))
    _ok(_credit(x, pid))
    has = _at(x, pid)["Offer letter"][1].lower()
    other = "ravi" if has == "rita" else "rita"
    _ok(_do(x, has, pid, "Offer letter", "owner", what="put_back", reason="I know the client"))
    assert _at(x, pid)["Offer letter"][1].lower() == other
    # Away, and what they had goes to a colleague.
    said = _ok(x.as_(getattr(w, other)).http.put("/institution/sections/away", json={"away": True, "pass_on": True}))
    assert said["passed_on"] >= 1 and _at(x, pid)["Offer letter"][1].lower() == has
    _refused(_do(x, "head", pid, "Offer letter", "owner", what="give", member_id=getattr(w, other)), 409, "They are away")
    who = {k["name"]: k for k in _ok(x.as_(w.head).http.get(f"/pipelines/{pid}/stages/{_id(x, pid, 'Offer letter')}/people"))}
    assert set(who) == {"Head", "Rita", "Ravi"} and who[other.capitalize()]["away"] and who[has.capitalize()]["has_it"]
    # Gone for good: nobody is left to share with, so the head hears it.
    w.q("RESET ROLE")
    w.q("UPDATE institution.member SET active = false WHERE id = %s", getattr(w, has))
    assert maintenance._run_steps()["shared"] >= 1
    assert _at(x, pid)["Offer letter"] == ("active", None) and "Nobody has this yet in Legal" in _notices(x, "head")
    assert maintenance._run_steps()["shared"] == 0, "told once"


def test_people_get_an_email_that_names_no_client(loan: tuple[Flow, str]) -> None:
    x, pid = loan
    w = x.w
    _ok(_do(x, "sam", pid, "Client file", "advance"))
    _ok(_credit(x, pid))
    _ok(_do(x, _at(x, pid)["Offer letter"][1].lower(), pid, "Offer letter", "advance"))
    w.q("RESET ROLE")
    got = w.q("SELECT array_agg(DISTINCT e.alert || ' ' || m.full_name ORDER BY e.alert || ' ' || m.full_name) FROM public.portal_email e JOIN institution.member m ON m.id = e.member_id WHERE e.alert LIKE 'step%%'")
    assert "step_given Sam" in got and "step_to_check Head" in got
    for alert in ("step_given", "step_to_check", "step_back", "step_late"):
        subject, words, _, page = bank_emails.compose({"alert": alert, "product": "Home Loan", "answer_due_at": None, "bid_id": None})
        assert "home loan" in subject and words and page in ("/tasks", "/deals")


def test_credit_itself_can_be_asked_again(loan: tuple[Flow, str]) -> None:
    x, pid = loan
    _ok(_do(x, "sam", pid, "Client file", "advance"))
    _ok(_credit(x, pid))
    has = _at(x, pid)["Offer letter"][1].lower()
    _ok(_do(x, has, pid, "Offer letter", "send-back", to=_id(x, pid, "Credit decision"), reason="The rate changed"))
    at = _at(x, pid)
    assert at["Credit decision"][0] == "active" and at["Client file"][0] == "completed" and at["Offer letter"][0] == "pending"
    _refused(_do(x, "head", pid, "Offer letter", "owner", what="give", member_id=x.w.rita), 409, "not open")
    _ok(_credit(x, pid, "CR-2"))
    assert _at(x, pid)["Offer letter"][0] == "active"


def test_a_late_step_is_told_once(loan: tuple[Flow, str]) -> None:
    x, pid = loan
    x.w.q("UPDATE marketplace.pipeline_stage_instance SET sla_due_at = now() - interval '1 hour' WHERE pipeline_id = %s AND status = 'active'", pid)
    assert maintenance._run_steps() == {"late": 1, "shared": 0} and maintenance._run_steps() == {"late": 0, "shared": 0}
    assert _notices(x, "sam").count("A deal step is late") == _notices(x, "head").count("A deal step is late") == 1
    assert _ok(x.as_(x.w.sam).http.get("/pipelines"))[0]["open_stages"][0]["late"] is True


def test_the_one_with_fewest_gets_the_next(x: Flow) -> None:
    w = x.w
    _live(x, _policy(x, {"give": "least"}))
    _steps(x, [_s("Contract", "legal"), _s("Deed", "legal", alongside=True)])
    pid = _win(x)
    first = _at(x, pid)["Contract"][1]
    deed = _id(x, pid, "Deed")
    assert _at(x, pid)["Deed"][1] == first, "the same deal stays with the person who knows it"
    w.q("RESET ROLE")
    # As if the first step were another deal's.
    w.q("SELECT marketplace.step_act(%s, %s, 'put_back')", w.head, deed)
    assert _at(x, pid)["Deed"][1] != first


# ── Sending back ─────────────────────────────────────────────────────────────


def test_back_before_credit_means_credit_decides_again(loan: tuple[Flow, str]) -> None:
    x, pid = loan
    w = x.w
    _ok(_do(x, "sam", pid, "Client file", "advance"))
    _ok(_credit(x, pid, outcome="approved_with_conditions", conditions=["Life cover in place"]))
    with x.role("postgres", None) as s:
        assert offer_gate.deal_approval(s, w.bank, pid).approved
    has = _at(x, pid)["Offer letter"][1].lower()
    back = {"to": _id(x, pid, "Client file"), "reason": "The amount changed"}
    _refused(_do(x, "sam", pid, "Offer letter", "send-back", **back), 409, "Only the people who have this step")
    _refused(_do(x, has, pid, "Offer letter", "send-back", to=back["to"], reason=" "), 409, "Say why")
    _refused(_do(x, has, pid, "Offer letter", "send-back", to=_id(x, pid, "Pay out"), reason="Later"), 409, "earlier step that is finished")
    # The client already has a letter: not any more.
    w.q("RESET ROLE")
    w.q("SET session_replication_role = replica")
    env = w.q("INSERT INTO institution.esign_envelope (institution_id, entity_type, entity_id, title, document_path, document_sha256, status, created_by, expires_at) VALUES (%s, 'offer_letter', %s, 'Offer', 'x', repeat('a', 64), 'sent', %s, now() + interval '9 days') RETURNING id", w.bank, pid, w.uid[w.maker])
    w.q("SET session_replication_role = origin")
    _refused(_do(x, has, pid, "Offer letter", "send-back", **back), 409, "already has a letter to sign")
    w.q("RESET ROLE")
    w.q("UPDATE institution.esign_envelope SET status = 'voided' WHERE id = %s", env)
    assert _ok(_do(x, has, pid, "Offer letter", "send-back", **back))["again"] == 1
    at = _at(x, pid)
    assert at["Client file"] == ("active", "Sam") and at["Credit decision"][0] == at["Offer letter"][0] == at["Mortgage deed"][0] == "pending"
    assert _deal(x, pid)["stages"][0]["rejection_reason"] == "The amount changed" and "Sent back to you" in _notices(x, "sam")
    with x.role("postgres", None) as s:
        gate = offer_gate.deal_approval(s, w.bank, pid)
        report = deal_report.build(deal_report.read(s, w.bank, pid), "Maker")
    assert (gate.state, gate.approved) == ("none", False)
    assert "Sam" in str(report.standing.waiting_for) and "Replaced" in str(report.sections)
    # The old condition is gone with the old decision, and the new one counts, in the bank's own words again.
    _ok(_do(x, "sam", pid, "Client file", "advance"))
    _ok(_credit(x, pid, "CR-1", outcome="approved_with_conditions", conditions=["Life cover in place"]))
    assert _at(x, pid)["Offer letter"] == ("active", has.capitalize())
    assert w.q("SELECT marketplace.open_conditions(%s)", pid) == 1
    kept = _deal(x, pid)["credit_decisions"]
    assert sorted(bool(k["superseded_at"]) for k in kept) == [False, True]


def test_the_steps_in_between_stay_done_unless_asked(x: Flow) -> None:
    _live(x, _policy(x))
    _steps(x, [_s("One", "sales"), _s("Two", "sales"), _s("Three", "sales")])
    pid = _win(x)
    for label in ("One", "Two"):
        _ok(_do(x, "sam", pid, label, "advance"))
    _ok(_do(x, "sam", pid, "Three", "send-back", to=_id(x, pid, "One"), reason="Wrong address"))
    _ok(_do(x, "sam", pid, "One", "advance"))
    assert _at(x, pid)["Three"][0] == "active", "Two was done already"
    assert _ok(_do(x, "sam", pid, "Three", "send-back", to=_id(x, pid, "One"), reason="Wrong again", redo_all=True))["again"] == 1
    _ok(_do(x, "sam", pid, "One", "advance"))
    assert _at(x, pid)["Two"][0] == "active"


def test_a_refused_credit_closes_every_step_that_ran(x: Flow) -> None:
    _live(x, _policy(x))
    _steps(x, [_s("Valuation", "sales"), _s("Credit", approval_route=True, decision_source="external", alongside=True), _s("Pay out", "operations")])
    pid = _win(x)
    _ok(_credit(x, pid, outcome="declined", reason="Income not confirmed"))
    assert {k: v[0] for k, v in _at(x, pid).items()} == {"Valuation": "skipped", "Credit": "blocked", "Pay out": "skipped"}


# ── The bank's own system ────────────────────────────────────────────────────


def test_the_banks_system_moves_the_same_steps(loan: tuple[Flow, str], monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api import bids
    from app.api.v1 import deals as v1_deals
    from app.api.v1 import marketplace as v1
    from app.deps import api_key_claims
    from app.main import app

    x, pid = loan
    w = x.w
    monkeypatch.setattr(v1, "_svc", bids.service_session)
    monkeypatch.setattr(v1_deals, "_svc", bids.service_session)
    key = {"institution_id": w.bank, "scopes": ["pipeline:write", "pipeline:read"], "key_id": str(uuid.uuid4()), "environment": "live"}
    monkeypatch.setitem(app.dependency_overrides, api_key_claims, lambda: key)
    ids = {k["label"]: str(k["id"]) for k in _deal(x, pid)["stages"]}

    def send(label: str) -> Any:
        return x.http.put(f"/v1/pipeline/{pid}/stages/{ids[label]}/advance", json={})

    first = _ok(send("Client file"))
    assert first["next_stage_id"] == ids["Credit decision"] and _ok(send("Client file")) == first, "sent twice"
    _ok(_credit(x, pid))
    x.as_(w.maker)
    assert _ok(send("Mortgage deed")) | {} == {"loan_id": pid, "stage_id": ids["Mortgage deed"], "stage_key": "custom", "status": "completed", "pipeline_completed": False, "next_stage_id": ids["Offer letter"]}
    assert _ok(send("Offer letter"))["status"] == "awaiting_approval"
    _ok(_do(x, "head", pid, "Offer letter", "approve"))
    got = _ok(x.http.get(f"/v1/pipeline/{pid}"))
    assert {s["label"]: (s["status"], s["department"]) for s in got["stages"]}["Large deals"] == ("skipped", "Operations")
    assert _ok(send("Pay out"))["pipeline_completed"] is True and _ok(send("Pay out"))["pipeline_completed"] is True


# ── Who sees it ──────────────────────────────────────────────────────────────


def test_a_department_sees_a_deal_once_it_reaches_it(x: Flow) -> None:
    w = x.w
    _live(x, _policy(x, see="theirs"))
    _steps(x, LOAN)
    pid = _win(x)
    assert x.as_(w.rita).http.get(f"/pipelines/{pid}").status_code == 404 and _ok(x.as_(w.rita).http.get("/pipelines")) == []
    _ok(x.as_(w.sam).http.get(f"/pipelines/{pid}"))
    _ok(_do(x, "sam", pid, "Client file", "advance"))
    _ok(_credit(x, pid))
    _ok(x.as_(w.ravi).http.get(f"/pipelines/{pid}"))
    assert len(_ok(x.as_(w.rita).http.get("/pipelines"))) == 1 and _ok(x.as_(w.office).http.get("/pipelines")) == []


@pytest.mark.parametrize("sections", [None, "all", "section"])
@pytest.mark.parametrize("see", ["all", "theirs"])
def test_the_walls_and_the_single_question_agree(x: Flow, see: str, sections: str | None) -> None:
    w = x.w
    _live(x, _policy(x, see=see))
    _steps(x, [_s("Contract", "legal"), _s("Pay out", "operations")])
    pid = _win(x)
    if sections:
        _sections_live(x, _sections(x, deals=sections))
    for who in ("maker", "checker", "head", "rita", "ravi", "sam", "office"):
        me = getattr(w, who)
        with x.role("authenticated", x.claims(me)) as s:
            listed = s.execute(text("SELECT count(*) FROM marketplace.request WHERE id = :r"), {"r": w.request}).scalar() == 1
            deal = s.execute(text("SELECT count(*) FROM marketplace.loan_pipeline WHERE id = :p"), {"p": pid}).scalar() == 1
            events = (s.execute(text("SELECT count(*) FROM marketplace.step_event")).scalar() or 0) > 0
        w.q("RESET ROLE")
        asked = w.q("SELECT institution.member_sees_request(%s, %s)", me, w.request)
        assert listed == deal == events == asked, who


def test_another_bank_reads_nothing(loan: tuple[Flow, str]) -> None:
    x, pid = loan
    w = x.w
    with x.role("authenticated", {**x.claims(w.maker), "sub": str(uuid.uuid4()), "institution_id": str(uuid.uuid4())}) as s:
        for table in ("institution.department_policy", "marketplace.step_event"):
            assert s.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0  # nosemgrep
