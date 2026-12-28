# ruff: noqa: E501, F811 — SQL reads better on one line; `x` is the shared fixture
"""What a step waits for (db/144), on a real database: the client's papers, or a colleague's answer. The client's
time is counted apart and can stop the bank's clock; questions go back and forth. Loans and investments alike."""
from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import text

from app import maintenance
from app.api import client_wait, deal_tasks, portal_badges
from app.core import bank_emails, deal_report
from app.core import deal_tasks as core
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import _win, d  # noqa: F401
from tests.test_departments_db import (  # noqa: F401
    _at,
    _deal,
    _do,
    _id,
    _live,
    _policy,
    _s,
    _steps,
    t,
    x,
)
from tests.test_origination_controls_db import _approve, _ok, _refused, _shown, a, o  # noqa: F401
from tests.test_sections_db import _notices

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
WAIT = "/institution/client-wait"
SHAPE = {"pause": True, "tell_days": 3, "remind_days": None, "remind_times": 2}


@pytest.fixture
def c(x: Flow, monkeypatch: pytest.MonkeyPatch) -> tuple[Flow, str]:
    """A deal whose first step needs two papers from the client."""
    from app.api import bids

    for m in (client_wait, deal_tasks, core):
        monkeypatch.setattr(m, "service_session", bids.service_session)

    async def post(*_: Any) -> None: ...
    monkeypatch.setattr(core, "send_email", post)
    _live(x, _policy(x))
    _steps(x, [_s("Client file", "sales", documents=[{"name": "Payslips"}, {"name": "Bank statement"}, {"name": "Photo", "mandatory": False}]), _s("Contract", "legal"), _s("Pay out", "operations")])
    pid = _win(x)
    x.w.q("SELECT marketplace.ensure_deal_documents(%s)", pid)
    return x, pid


def _doc(x: Flow, pid: str, name: str) -> str:
    x.w.q("RESET ROLE")
    return str(x.w.q("SELECT dd.id FROM marketplace.deal_document dd JOIN institution.doc_requirement r ON r.id = dd.requirement_id WHERE dd.pipeline_id = %s AND r.name = %s", pid, name))


def _sent(x: Flow, pid: str, name: str) -> None:
    """As when the client sends it from the app: nobody at the bank is named."""
    x.w.q("SELECT marketplace.deal_document_act(%s, %s, 'receive', NULL, NULL, 'p/x.pdf', 'x.pdf', 'application/pdf', 10)", _doc(x, pid, name), x.w.bank)


def _review(x: Flow, pid: str, name: str, action: str, note: str | None = None) -> None:
    x.w.q("SELECT marketplace.deal_document_act(%s, %s, %s, %s, %s)", _doc(x, pid, name), x.w.bank, action, x.w.uid[x.w.head], note)


def _step(x: Flow, pid: str, label: str = "Client file", who: str = "head") -> dict[str, Any]:
    return next(s for s in _deal(x, pid, who)["stages"] if s["label"] == label)


def _days_pass(x: Flow, pid: str, days: float) -> None:
    x.w.q("RESET ROLE")
    x.w.q("UPDATE marketplace.pipeline_stage_instance SET client_since = client_since - make_interval(secs => %s), started_at = started_at - make_interval(secs => %s), sla_due_at = sla_due_at - make_interval(secs => %s), "
          "client_reminded_at = client_reminded_at - make_interval(secs => %s) WHERE pipeline_id = %s AND status = 'active'", *[days * 86400] * 4, pid)


def _choose(x: Flow, **over: Any) -> dict[str, Any]:
    asked = _ok(x.as_(x.w.maker).http.put(WAIT, json={**SHAPE, **over}))
    x.w.q("RESET ROLE")
    action = x.w.q("SELECT id::text FROM governance.action WHERE category = 'deals.client_wait' AND status = 'pending'")
    _ok(_approve(x, "checker", {"action_id": action}))
    x.w.q("RESET ROLE")
    return {**asked, "action_id": action}


# ── With the client ──────────────────────────────────────────────────────────


def test_a_step_is_with_the_client_until_the_bank_has_something_to_do(c: tuple[Flow, str]) -> None:
    x, pid = c
    s = _step(x, pid)
    assert s["waiting"]["client"]["papers"] == ["Payslips", "Bank statement"] and s["work"]["owner"] == "Sam", "Sam keeps it"
    row = _ok(x.as_(x.w.sam).http.get("/pipelines"))[0]["open_stages"][0]
    assert row["for_me"] and row["waiting"]["client"]
    _sent(x, pid, "Payslips")
    assert _step(x, pid)["waiting"] is None, "there is a paper to check"
    _review(x, pid, "Payslips", "verify")
    assert _step(x, pid)["waiting"]["client"]["papers"] == ["Bank statement"]
    _sent(x, pid, "Bank statement")
    _review(x, pid, "Bank statement", "reject", "Cut off")
    assert _step(x, pid)["waiting"]["client"]["papers"] == ["Bank statement"], "sent back to the client"
    _review(x, pid, "Bank statement", "waive", "Known client")
    assert _step(x, pid)["waiting"] is None
    _ok(_do(x, "sam", pid, "Client file", "advance"))
    assert _step(x, pid, "Contract")["waiting"] is None
    assert [h["what"] for h in reversed(_deal(x, pid)["history"]) if h["stage"] == "Client file"] == [
        "started", "given", "with_client", "from_client", "with_client", "from_client", "with_client", "from_client", "done"]


def test_a_paper_the_bank_or_somebody_else_brings_is_not_the_clients_wait(x: Flow) -> None:
    _live(x, _policy(x))
    _steps(x, [_s("File", "sales", documents=[{"name": "Payslips"}, {"name": "Valuation", "provided_by": "third_party"}]), _s("Pay out", "operations")])
    pid = _win(x)
    x.w.q("SELECT marketplace.ensure_deal_documents(%s)", pid)
    assert _step(x, pid, "File")["waiting"] is None


@pytest.mark.parametrize("pause", [True, False])
def test_the_banks_clock_stops_if_the_bank_says_so(c: tuple[Flow, str], pause: bool) -> None:
    x, pid = c
    if not pause:
        _choose(x, pause=False)
        x.w.q("UPDATE marketplace.pipeline_stage_instance SET client_paused = false")   # the choice holds from the next wait on
    _days_pass(x, pid, 2)    # the step has one day
    s = _step(x, pid)
    assert s["sla_breached"] is not pause and s["waiting"]["client"]["paused"] is pause
    assert maintenance._run_steps()["late"] == (0 if pause else 1)
    _sent(x, pid, "Payslips")
    assert _step(x, pid)["sla_breached"] is not pause
    left = x.w.q("SELECT extract(epoch FROM sla_due_at - now())::int FROM marketplace.pipeline_stage_instance WHERE pipeline_id = %s AND status = 'active'", pid)
    assert abs(left - (86400 if pause else -86400)) < 120
    took = next(k for k in _ok(x.as_(x.w.head).http.get("/institution/departments/results"))["departments"] if k["key"] == "sales")
    assert float(took["client_hours"]) == 48.0 and took["late"] == (0 if pause else 1)


def test_time_with_the_client_is_not_the_departments(c: tuple[Flow, str]) -> None:
    x, pid = c
    _days_pass(x, pid, 2)
    for name in ("Payslips", "Bank statement"):
        _sent(x, pid, name)
        _review(x, pid, name, "verify")
    x.w.q("UPDATE marketplace.pipeline_stage_instance SET started_at = started_at - interval '5 hours' WHERE pipeline_id = %s AND status = 'active'", pid)
    _ok(_do(x, "sam", pid, "Client file", "advance"))
    sales = next(k for k in _ok(x.as_(x.w.head).http.get("/institution/departments/results"))["departments"] if k["key"] == "sales")
    assert (float(sales["hours"]), float(sales["client_hours"])) == (5.0, 48.0)


def test_sent_back_and_started_again_the_clocks_are_new(c: tuple[Flow, str]) -> None:
    x, pid = c
    _days_pass(x, pid, 4)
    for name in ("Payslips", "Bank statement"):
        _sent(x, pid, name)
        _review(x, pid, name, "verify")
    _ok(_do(x, "sam", pid, "Client file", "advance"))
    has = _at(x, pid)["Contract"][1].lower()
    _ok(_do(x, has, pid, "Contract", "send-back", to=_id(x, pid, "Client file"), reason="Wrong month"))
    x.w.q("RESET ROLE")
    assert x.w.q("SELECT client_time = '0' AND client_since IS NULL FROM marketplace.pipeline_stage_instance WHERE id = %s", _id(x, pid, "Client file")) is True
    _review_again = _doc(x, pid, "Payslips")
    x.w.q("UPDATE marketplace.deal_document SET status = 'rejected' WHERE id = %s", _review_again)
    assert _step(x, pid)["waiting"]["client"]["papers"] == ["Payslips"]


# ── Telling the bank, reminding the client ───────────────────────────────────


def test_whoever_has_it_hears_what_the_client_sent(c: tuple[Flow, str]) -> None:
    x, pid = c
    _sent(x, pid, "Payslips")
    assert "The client sent Payslips" in _notices(x, "sam") and "The client sent Payslips" not in _notices(x, "rita")
    _sent(x, pid, "Bank statement")
    told = _notices(x, "sam")
    assert "The client sent everything: check it" in told and "The client sent Payslips" not in told, "one notice, not one per paper"
    x.w.q("RESET ROLE")
    assert x.w.q("SELECT array_agg(alert ORDER BY alert) FROM public.portal_email WHERE alert LIKE 'client%%'") == ["client_done"]
    subject, *_ = bank_emails.compose({"alert": "client_slow", "product": "Growth Fund", "answer_due_at": None, "bid_id": None})
    assert subject == "A client is slow: growth fund"


def test_a_slow_client_is_told_to_the_bank_once(c: tuple[Flow, str]) -> None:
    x, pid = c
    assert maintenance._run_client_waits() == {"slow": 0, "reminded": 0, "fixed": 0}
    _days_pass(x, pid, 4)
    assert maintenance._run_client_waits()["slow"] == 1 and maintenance._run_client_waits()["slow"] == 0
    assert "The client is slow: 4 days" in _notices(x, "sam")


def _messages(x: Flow) -> list[str]:
    x.w.q("RESET ROLE")
    return list(x.w.q("SELECT coalesce(array_agg(body ORDER BY created_at), '{}') FROM marketplace.request_message WHERE sender_side = 'institution'"))


def test_one_press_reminds_the_client_in_the_chat_once_a_day(c: tuple[Flow, str]) -> None:
    x, pid = c
    _refused(_do(x, "rita", pid, "Client file", "remind"), 403, "Only the person who has this step")
    _ok(_do(x, "sam", pid, "Client file", "remind"))
    [said] = _messages(x)
    assert "we still need from you: Payslips, Bank statement" in said and "Sam" not in said
    assert x.w.q("SELECT count(*) FROM integration.outbox WHERE type = 'chat.message'") == 1, "the client's app tells them"
    assert _step(x, pid)["waiting"]["client"]["reminders"] == 1
    _refused(_do(x, "head", pid, "Client file", "remind"), 409, "already reminded in the last day")
    _sent(x, pid, "Payslips")
    _refused(_do(x, "sam", pid, "Client file", "remind"), 409, "not waiting for the client")


def test_clients_are_reminded_by_themselves_only_where_the_bank_wants_it(c: tuple[Flow, str]) -> None:
    x, pid = c
    noon = "UPDATE institution.institution SET timezone = (SELECT name FROM pg_timezone_names WHERE extract(hour FROM now() AT TIME ZONE name) = %s AND name LIKE 'Etc/GMT%%' LIMIT 1) WHERE id = %s"
    x.w.q(noon, 12, x.w.bank)
    _days_pass(x, pid, 3)
    maintenance._run_client_waits()
    assert _messages(x) == []
    _choose(x, remind_days=2, remind_times=2)
    x.w.q(noon, 3, x.w.bank)
    assert maintenance._run_client_waits()["reminded"] == 0, "not at night"
    x.w.q(noon, 12, x.w.bank)
    for wanted in (1, 0):
        assert maintenance._run_client_waits()["reminded"] == wanted
    _days_pass(x, pid, 3)
    assert maintenance._run_client_waits()["reminded"] == 1
    _days_pass(x, pid, 9)
    assert maintenance._run_client_waits()["reminded"] == 0 and len(_messages(x)) == 2, "at most twice"


def test_the_bank_chooses_with_two_people(x: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api import bids

    monkeypatch.setattr(client_wait, "service_session", bids.service_session)
    w = x.w
    assert _ok(x.as_(w.rita).http.get(WAIT)) == {"now": SHAPE, "pending": None}
    assert x.as_(w.rita).http.put(WAIT, json=SHAPE).status_code == 403
    _refused(x.as_(w.maker).http.put(WAIT, json=SHAPE), 409, "Nothing changed")
    assert x.as_(w.maker).http.put(WAIT, json={**SHAPE, "tell_days": 0}).status_code == 422
    new = {**SHAPE, "pause": False, "remind_days": 4}
    assert _ok(x.as_(w.maker).http.put(WAIT, json=new))["pending"] == new
    _refused(x.as_(w.checker).http.put(WAIT, json=new), 409, "already waits")
    w.q("RESET ROLE")
    asked = {"action_id": w.q("SELECT id::text FROM governance.action WHERE category = 'deals.client_wait'")}
    assert {k: v for k, v in _shown(x, asked).items() if k} == {"While a step waits for the client": ("Its deadline stops", "Its deadline goes on"), "Reminding the client": ("Only when someone at the bank does it", "By itself every 4 days, at most 2 times")}
    _ok(_approve(x, "checker", asked))
    assert _ok(x.as_(w.maker).http.get(WAIT)) == {"now": new, "pending": None}


# ── Questions ────────────────────────────────────────────────────────────────


def _question(x: Flow, pid: str, who: str, to: str, **more: Any) -> dict[str, Any]:
    return _ok(x.as_(getattr(x.w, who)).http.post(f"/pipelines/{pid}/tasks", json={"what": "Is the salary letter signed?", "people": [getattr(x.w, to)], "question": True, **more}))[0]


def _reply(x: Flow, who: str, q: dict[str, Any], body: str) -> Any:
    return x.as_(getattr(x.w, who)).http.post(f"/tasks/{q['id']}/reply", json={"body": body})


def test_a_question_goes_back_and_forth_until_who_asked_is_satisfied(c: tuple[Flow, str]) -> None:
    x, pid = c
    q = _question(x, pid, "sam", "office", stage_id=_id(x, pid, "Client file"))
    assert _step(x, pid)["waiting"]["question"]["who"] == "Office" and _step(x, pid)["work"]["owner"] == "Sam", "the step stays with its owner"

    def waiting(who: str) -> tuple[int, int]:
        http = x.as_(getattr(x.w, who)).http
        return len(_ok(http.get("/tasks"))), len(_ok(http.get("/tasks?view=asked")))

    assert waiting("office") == (1, 0) and waiting("sam") == (0, 1)
    _refused(_reply(x, "rita", q, "Yes"), 403, "Only the two people")
    _refused(x.as_(x.w.office).http.post(f"/tasks/{q['id']}/done", json={}), 403, "closed by who asked it")
    got = _ok(_reply(x, "office", q, "Which month?"))
    assert [(m["by"], m["body"]) for m in got["messages"]] == [("Office", "Which month?")]
    assert waiting("office") == (0, 0) and waiting("sam") == (1, 0) and "question" not in (_step(x, pid)["waiting"] or {})
    assert "Office replied: Which month?" in _notices(x, "sam")
    _ok(_reply(x, "sam", q, "November"))
    assert waiting("office") == (1, 0) and _step(x, pid)["waiting"]["question"]
    _ok(_reply(x, "office", q, "Signed"))
    done = _ok(x.as_(x.w.sam).http.post(f"/tasks/{q['id']}/done", json={}))
    assert done["status"] == "done" and len(done["messages"]) == 3
    _refused(_reply(x, "sam", q, "Thanks"), 409, "already closed")


def test_a_question_never_stops_the_clock_and_moves_with_who_takes_it_over(c: tuple[Flow, str]) -> None:
    x, pid = c
    _refused(x.as_(x.w.sam).http.post(f"/pipelines/{pid}/tasks", json={"what": "?", "people": [x.w.sam], "question": True}), 422, "Ask someone else")
    q = _question(x, pid, "sam", "office", document_id=_doc(x, pid, "Payslips"))
    assert _step(x, pid)["waiting"]["question"]["who"] == "Office", "about a paper of the step"
    _ok(_reply(x, "office", q, "Ask Rita"))
    _ok(x.as_(x.w.office).http.post(f"/tasks/{q['id']}/pass", json={"to": x.w.rita}))
    assert _step(x, pid)["waiting"]["question"]["who"] == "Rita"
    _refused(x.as_(x.w.rita).http.post(f"/tasks/{q['id']}/pass", json={"to": x.w.sam}), 422, "Reply instead")


def test_only_the_bank_reads_the_replies(c: tuple[Flow, str]) -> None:
    x, pid = c
    q = _question(x, pid, "sam", "office")
    _ok(_reply(x, "office", q, "Yes"))
    assert "Yes" not in json.dumps(x.w.q("SELECT integration.build_deal_progress_payload(%s)", pid))
    for claims, n in ((x.claims(x.w.sam), 1), ({**x.claims(x.w.sam), "sub": str(uuid.uuid4()), "institution_id": str(uuid.uuid4())}, 0)):
        with x.role("authenticated", claims) as s:
            assert s.execute(text("SELECT count(*) FROM marketplace.deal_task_message")).scalar() == n


def test_the_badge_and_the_report_say_whose_move_it_is(c: tuple[Flow, str], monkeypatch: pytest.MonkeyPatch) -> None:
    x, pid = c
    monkeypatch.setattr(portal_badges, "_institution_modules", lambda _: {"pipeline"})
    assert _ok(x.as_(x.w.sam).http.get("/portal/badges"))["my_steps"] == 0
    with x.role("postgres", None) as s:
        said = deal_report.standing(deal_report.read(s, x.w.bank, pid))
    assert said.waiting_for == "the client" and said.due is None and "The deadline has stopped" in said.headline
    q = _question(x, pid, "sam", "office", stage_id=_id(x, pid, "Client file"))
    for who in ("the client, and Office", "the client"):
        with x.role("postgres", None) as s:
            assert deal_report.standing(deal_report.read(s, x.w.bank, pid)).waiting_for == who
        if who != "the client":
            _ok(_reply(x, "office", q, "Yes"))
    _sent(x, pid, "Payslips")
    assert _ok(x.as_(x.w.sam).http.get("/portal/badges"))["my_steps"] == 1
