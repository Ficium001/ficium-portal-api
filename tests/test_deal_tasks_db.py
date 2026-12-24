# ruff: noqa: E501, F811 — SQL reads better on one line; `o` is the shared fixture
"""Asking a colleague, by name, to do something on a deal (db/124), on a real database.

  1. who can be asked, for what, and who is told
  2. done, passed on, cancelled: by whom, and what each person hears
  3. a task closes by itself with its stage, document or deal
  4. late once, by the bank's own calendar
  5. a personal notice is personal

Same harness as test_origination_controls_db.py: each person's access is read from the database.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import text

from app.api import deal_tasks, notifications, portal_badges
from app.core import approval_outbox, mail, realms
from app.core import deal_tasks as core
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import _win, d  # noqa: F401
from tests.test_origination_controls_db import (  # noqa: F401
    DEALS,
    _access,
    _admins,
    _ok,
    _refused,
    _stage,
    _to,
    o,
)

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
TODAY = dt.date.today


@pytest.fixture
def t(o: Flow, monkeypatch: pytest.MonkeyPatch) -> Iterator[Flow]:
    """Nam (maker) and Sha (checker) work on deals, Kis (outsider) does not. `t.sent` is the post."""
    from app.api import bids

    for m in (deal_tasks, notifications, core):
        monkeypatch.setattr(m, "service_session", bids.service_session)
    o.sent = []  # type: ignore[attr-defined]

    async def post(to: str, subject: str, html: str) -> None:
        o.sent.append((to, subject, html))  # type: ignore[attr-defined]

    monkeypatch.setattr(core, "send_email", post)
    o.w.q("UPDATE institution.institution SET portal_slug = 'test-bank' WHERE id = %s", o.w.bank)
    for who, name in ((o.w.maker, "Nam"), (o.w.checker, "Sha"), (o.w.outsider, "Kis")):
        o.w.q("UPDATE institution.member SET full_name = %s WHERE id = %s", name, who)
    o.pid = _win(o)  # type: ignore[attr-defined]
    yield o


def _ask(t: Any, who: str, to: list[str], what: str = "Get the valuation report", **more: Any) -> Any:
    return t.as_(who).http.post(f"/pipelines/{t.pid}/tasks", json={"what": what, "people": to, **more})


def _notices(t: Any, who: str) -> list[dict[str, Any]]:
    return [n for n in _ok(t.as_(who).http.get("/notifications")) if n["kind"].startswith("task_")]


def _document(t: Any, name: str = "Identity document") -> str:
    _ok(t.as_(t.w.maker).http.get(f"/pipelines/{t.pid}/documents"))
    return str(t.w.q("SELECT dd.id FROM marketplace.deal_document dd JOIN institution.doc_requirement r ON r.id = dd.requirement_id "
                     "WHERE dd.pipeline_id = %s AND r.name = %s", t.pid, name))


# ── 1. Asking ────────────────────────────────────────────────────────────────

def test_each_person_asked_has_a_task_a_notice_and_an_email(t: Any) -> None:
    w, due = t.w, TODAY() + dt.timedelta(days=4)
    _access(t, outsider=[DEALS])
    made = _ok(_ask(t, w.maker, [w.checker, w.outsider, w.checker], due_on=str(due)))
    assert {m["assignee_name"] for m in made} == {"Sha", "Kis"} and len(made) == 2     # named twice, asked once
    assert made[0] | {"status": "open", "about": "deal", "about_label": None, "late": False, "asked_by_name": "Nam",
                      "product_label": "Home Loan", "is_mine": False, "can_cancel": True, "can_finish": False} == made[0]
    for who in (w.checker, w.outsider):
        [n] = _notices(t, who)
        assert n["title"] == "Nam asked you: Get the valuation report" and n["kind"] == "task_assigned"
        assert n["body"].startswith("Home Loan, ref ") and core.day(due) in n["body"]
        assert n["link"] == f"/deals/{t.pid}" and n["read_at"] is None
    assert _notices(t, w.maker) == []
    # The email says who and by when, and nothing about the client or the work.
    to, subject, words = t.sent[0]
    assert len(t.sent) == 2 and to.endswith("@bank.test") and subject == "Nam asked you to do something in Ficium"
    assert core.day(due) in words and f'{realms.portal_url("test-bank")}/tasks' in words
    assert "valuation" not in subject + words and "Home Loan" not in words and made[0]["consumer_ref"] not in words
    assert w.q("SELECT count(*) FROM audit.event WHERE action = 'deal.task_asked' AND institution_id = %s", w.bank) == 2


def test_a_note_to_myself_tells_nobody(t: Any) -> None:
    [mine] = _ok(_ask(t, t.w.maker, [t.w.maker]))
    assert mine["is_mine"] and mine["can_finish"] and t.sent == [] and _notices(t, t.w.maker) == []
    _ok(t.http.post(f"/tasks/{mine['id']}/done", json={}))
    assert _notices(t, t.w.maker) == []


def test_only_people_who_can_work_on_deals_can_be_asked(t: Any) -> None:
    w = t.w

    def names() -> set[str]:
        return {p["name"] for p in _ok(t.as_(w.maker).http.get("/tasks/people"))}

    assert names() == {"Nam", "Sha"}
    refused = "One of these people can't work on deals"
    _refused(_ask(t, w.maker, [w.outsider]), 422, refused)
    _refused(_ask(t, w.maker, [str(uuid.uuid4())]), 422, refused)
    _access(t, outsider=[DEALS])
    assert names() == {"Nam", "Sha", "Kis"}
    w.q("UPDATE institution.member SET member_role = 'viewer' WHERE id = %s", w.outsider)
    assert names() == {"Nam", "Sha"}                                  # reads deals, never acts on one
    _refused(_ask(t, w.outsider, [w.checker]), 403, "view only")
    w.q("UPDATE institution.member SET member_role = 'checker', active = false WHERE id = %s", w.outsider)
    assert names() == {"Nam", "Sha"}
    _access(t, outsider=[])
    w.q("UPDATE institution.member SET active = true, is_primary_admin = true WHERE id = %s", w.outsider)
    assert names() == {"Nam", "Sha", "Kis"}                           # an administrator may always
    me = next(p for p in _ok(t.as_(w.maker).http.get("/tasks/people")) if p["is_me"])
    assert me["name"] == "Nam" and me["team"] == "G"


def test_what_cannot_be_asked(t: Any) -> None:
    w, one = t.w, [t.w.checker]
    assert _ask(t, w.maker, one, "   ").status_code == 422
    assert _ask(t, w.maker, one, "x" * 501).status_code == 422
    assert _ask(t, w.maker, []).status_code == 422
    _refused(_ask(t, w.maker, one, due_on=str(TODAY() - dt.timedelta(days=2))), 422, "Pick today or a later date")
    stage, doc = _stage(t, t.pid)["id"], _document(t)
    _refused(_ask(t, w.maker, one, stage_id=stage, document_id=doc), 422, "not both")
    _refused(_ask(t, w.maker, one, stage_id=str(uuid.uuid4())), 404, "Deal not found")
    _access(t, maker=["inst:marketplace"])
    _refused(_ask(t, w.maker, one), 403, "You need access to Deals")


def test_another_bank_sees_and_touches_nothing(t: Any) -> None:
    w = t.w
    [task] = _ok(_ask(t, w.maker, [w.checker]))
    # The same person, now at another bank.
    w.q("SET LOCAL session_replication_role = replica")
    other = w.q("INSERT INTO institution.institution (name, legal_name, institution_type, country, approved) "
                "VALUES ('Other', 'Other', 'commercial_bank', 'MUS', true) RETURNING id::text")
    w.q("INSERT INTO entitlements.institution_entitlement (institution_id, module_code) VALUES (%s, 'DEALS')", other)
    w.q("SET LOCAL session_replication_role = origin")
    w.q("UPDATE institution.member SET institution_id = %s, is_primary_admin = true WHERE id = %s", other, w.outsider)
    http = t.as_(w.outsider).http
    _refused(http.post(f"/pipelines/{t.pid}/tasks", json={"what": "x", "people": [w.outsider]}), 404, "Deal not found")
    assert _ok(http.get(f"/pipelines/{t.pid}/tasks")) == []
    for path, body in (("done", {}), ("cancel", {}), ("pass", {"to": w.outsider})):
        _refused(http.post(f"/tasks/{task['id']}/{path}", json=body), 404, "Task not found")
    with t.role("authenticated", t.claims(w.outsider)) as s:
        assert s.execute(text("SELECT count(*) FROM marketplace.deal_task")).scalar() == 0
        assert s.execute(text("SELECT count(*) FROM public.portal_notifications")).scalar() == 0


# ── 2. Answering, passing on, cancelling ─────────────────────────────────────

def test_done_with_an_answer(t: Any) -> None:
    w = t.w
    [task] = _ok(_ask(t, w.maker, [w.checker]))
    done = f"/tasks/{task['id']}/done"
    _refused(t.as_(w.maker).http.post(done, json={}), 403, "Only the person asked")
    said = _ok(t.as_(w.checker).http.post(done, json={"answer": "  Valued at 4.2 million. "}))
    assert said["status"] == "done" and said["answer"] == "Valued at 4.2 million." and said["closed_by_name"] == "Sha"
    _refused(t.http.post(done, json={}), 409, "already closed")
    [n] = _notices(t, w.maker)
    assert (n["kind"], n["title"], n["body"]) == ("task_done", "Done by Sha: Get the valuation report", "Valued at 4.2 million.")
    assert _notices(t, w.checker)[0]["read_at"] is not None              # nothing left to open


def test_passing_a_task_on(t: Any) -> None:
    w = t.w
    [task] = _ok(_ask(t, w.maker, [w.checker]))
    go = f"/tasks/{task['id']}/pass"
    _refused(t.as_(w.checker).http.post(go, json={"to": w.checker}), 409, "It is already with Sha.")
    _refused(t.http.post(go, json={"to": w.outsider}), 422, "can't work on deals")
    _access(t, outsider=[DEALS])
    _refused(t.as_(w.outsider).http.post(go, json={"to": w.outsider}), 403, "Only the two people")
    assert _ok(t.as_(w.checker).http.post(go, json={"to": w.outsider}))["assignee_name"] == "Kis"
    assert _notices(t, w.outsider)[0]["title"] == "Nam asked you: Get the valuation report"
    assert _notices(t, w.checker)[0]["read_at"] is not None              # no longer theirs
    assert _ok(t.as_(w.checker).http.get("/tasks")) == [] and len(_ok(t.as_(w.outsider).http.get("/tasks"))) == 1
    # Back to the person who asked: they are told, in their own words.
    _ok(t.http.post(go, json={"to": w.maker}))
    assert _notices(t, w.maker)[0]["title"] == "Back with you: Get the valuation report"
    assert t.sent[-1][1] == "A task came back to you in Ficium"


def test_who_can_cancel(t: Any) -> None:
    w = t.w
    [a], [b] = (_ok(_ask(t, w.maker, [w.checker], what)) for what in ("One", "Two"))
    _refused(t.as_(w.checker).http.post(f"/tasks/{a['id']}/cancel"), 403, "Only the person who asked")
    assert _ok(t.as_(w.maker).http.post(f"/tasks/{a['id']}/cancel"))["status"] == "cancelled"
    _admins(t, "outsider")
    assert _ok(t.as_(w.outsider).http.post(f"/tasks/{b['id']}/cancel"))["closed_by_name"] == "Outsider"
    assert all(n["read_at"] for n in _notices(t, w.checker))
    _refused(t.as_(w.checker).http.post(f"/tasks/{b['id']}/done", json={}), 409, "already closed")


def test_the_lists_the_badge_and_the_deals_page(t: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    w = t.w
    monkeypatch.setattr(portal_badges, "_institution_modules", lambda _: ["pipeline"])
    late, soon, whenever = (_ok(_ask(t, w.maker, [w.checker], what, **more))[0] for what, more in (
        ("Whenever", {}), ("Soon", {"due_on": str(TODAY() + dt.timedelta(days=2))}), ("Late", {})))
    w.q("UPDATE marketplace.deal_task SET due_on = %s WHERE what = 'Late'", TODAY() - dt.timedelta(days=5))
    assert late and soon and whenever
    http = t.as_(w.checker).http
    mine = _ok(http.get("/tasks"))
    assert [(m["what"], m["late"]) for m in mine] == [("Late", True), ("Soon", False), ("Whenever", False)]
    assert _ok(http.get("/portal/badges"))["my_tasks"] == 3
    assert [(p["tasked"], p["tasked_me"]) for p in _ok(http.get("/pipelines"))] == [(["Sha"], True)]
    _ok(http.post(f"/tasks/{mine[0]['id']}/done", json={"answer": "Yes"}))
    assert [m["what"] for m in _ok(http.get("/tasks", params={"state": "closed"}))] == ["Late"]
    http = t.as_(w.maker).http
    assert len(_ok(http.get("/tasks", params={"view": "asked"}))) == 2 and _ok(http.get("/tasks")) == []
    assert _ok(http.get("/portal/badges"))["my_tasks"] == 0
    assert [m["status"] for m in _ok(http.get(f"/pipelines/{t.pid}/tasks"))] == ["open", "open", "done"]
    assert [(p["tasked"], p["tasked_me"]) for p in _ok(http.get("/pipelines"))] == [(["Sha"], False)]
    # Somebody who lost Deals: no count, and whoever asked can see they can no longer do it.
    _access(t, checker=[])
    assert _ok(t.as_(w.checker).http.get("/portal/badges"))["my_tasks"] is None
    assert not _ok(t.as_(w.maker).http.get(f"/pipelines/{t.pid}/tasks"))[0]["assignee_can_act"]


# ── 3. Closed by itself ──────────────────────────────────────────────────────

def test_a_task_closes_with_its_stage_or_its_document(t: Any) -> None:
    w, stage, doc = t.w, _stage(t, t.pid), _document(t)
    [on_deal], [on_stage], [on_doc] = (_ok(_ask(t, w.maker, [w.checker], what, **more)) for what, more in (
        ("Deal", {}), ("Stage", {"stage_id": stage["id"]}), ("Document", {"document_id": doc})))
    assert (on_stage["about"], on_stage["about_label"]) == ("stage", stage["label"])
    assert (on_doc["about"], on_doc["about_label"]) == ("document", "Identity document")

    def states() -> dict[str, str]:
        return {m["what"]: m["status"] for m in _ok(t.as_(w.maker).http.get(f"/pipelines/{t.pid}/tasks"))}

    _ok(t.as_(w.checker).http.post(f"/pipelines/{t.pid}/documents/{doc}/waive", json={"note": "Not needed here"}))
    assert states() == {"Deal": "open", "Stage": "open", "Document": "closed"}
    _refused(_ask(t, w.maker, [w.checker], document_id=doc), 409, "already verified or waived")
    _to(t, t.pid, "board_approval")
    assert states() == {"Deal": "open", "Stage": "closed", "Document": "closed"}
    _refused(_ask(t, w.maker, [w.checker], stage_id=stage["id"]), 409, "This stage is already finished")
    assert {n["title"]: n["read_at"] is None for n in _notices(t, w.checker)} == {
        "Nam asked you: Deal": True, "Nam asked you: Stage": False, "Nam asked you: Document": False}


def test_a_declined_deal_closes_its_tasks_and_a_completed_one_does_not(t: Any) -> None:
    w = t.w
    _ok(_ask(t, w.maker, [w.checker], "Before"))
    w.q("UPDATE marketplace.loan_pipeline SET status = 'completed', completed_at = now() WHERE id = %s", t.pid)
    _ok(_ask(t, w.maker, [w.checker], "Record the booking"))              # work remains after the payout
    assert w.q("SELECT count(*) FROM marketplace.deal_task WHERE status = 'open'") == 2
    w.q("UPDATE marketplace.loan_pipeline SET status = 'active' WHERE id = %s", t.pid)
    _ok(t.as_(w.maker).http.post(f"/pipelines/{t.pid}/close", json={"outcome": "declined", "reason": "Income not confirmed"}))
    assert w.q("SELECT count(*) FROM marketplace.deal_task WHERE status = 'closed' AND closed_by IS NULL") == 2
    _refused(_ask(t, w.maker, [w.checker]), 409, "This deal is closed")


# ── 4. Late ──────────────────────────────────────────────────────────────────

def test_a_late_task_is_told_once_to_both_by_the_banks_own_day(t: Any) -> None:
    w = t.w
    [task] = _ok(_ask(t, w.maker, [w.checker]))
    t.sent.clear()

    def due(days: int, zone: str = "Etc/UTC") -> None:
        w.q("UPDATE institution.institution SET timezone = %s WHERE id = %s", zone, w.bank)
        w.q("UPDATE marketplace.deal_task SET due_on = (now() AT TIME ZONE %s)::date + %s", zone, days)

    for zone in ("Pacific/Kiritimati", "Indian/Mauritius", "Pacific/Pago_Pago"):      # 14 hours ahead to 11 behind
        due(0, zone)
        assert core.tell_late() == [], zone                             # the whole last day is theirs
    due(-1, "Pacific/Kiritimati")
    [email] = core.tell_late()
    assert core.tell_late() == []
    assert (email.subject, email.link) == ("A task of yours in Ficium is late", f"{realms.portal_url('test-bank')}/tasks")
    assert "valuation" not in email.words
    [theirs], [asker] = ([n for n in _notices(t, who) if n["kind"] == "task_late"] for who in (w.checker, w.maker))
    assert theirs["title"] == asker["title"] == "Late: Get the valuation report"
    assert theirs["body"].startswith("Nam asked for it by ") and asker["body"].startswith("With Sha, due ")
    _ok(t.as_(w.checker).http.post(f"/tasks/{task['id']}/done", json={}))
    assert {n["kind"]: n["read_at"] is None for n in _notices(t, w.maker)} == {"task_done": True, "task_late": False}


def test_somebody_who_left_is_not_written_to(t: Any) -> None:
    w = t.w
    _ok(_ask(t, w.maker, [w.checker]))
    w.q("UPDATE institution.member SET active = false WHERE id = %s", w.checker)
    w.q("UPDATE marketplace.deal_task SET due_on = %s", TODAY() - dt.timedelta(days=3))
    assert core.tell_late() == []
    [n] = _notices(t, w.maker)
    assert n["body"].startswith("With Sha, who can no longer work on deals, due ")
    assert w.q("SELECT count(*) FROM public.portal_notifications WHERE kind = 'task_late'") == 1


def test_the_loop_sends_the_late_ones_and_survives_a_failure(t: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*_: Any) -> None:
        raise mail.EmailNotSent("down")

    email = core.Email("a@bank.test", "Late", "Words <b>", None)
    monkeypatch.setattr(core, "tell_late", lambda: [email])
    asyncio.run(approval_outbox.tell_late_tasks())
    assert t.sent == [("a@bank.test", "Late", t.sent[0][2])] and "Words &lt;b&gt;" in t.sent[0][2]
    monkeypatch.setattr(core, "send_email", refuse)
    asyncio.run(approval_outbox.tell_late_tasks())                       # the mail is down: logged, no more

    def boom() -> list[core.Email]:
        raise RuntimeError("database away")

    monkeypatch.setattr(core, "tell_late", boom)
    asyncio.run(approval_outbox.tell_late_tasks())


# ── 5. Personal notices ──────────────────────────────────────────────────────

def test_a_personal_notice_is_only_for_that_person(t: Any) -> None:
    w = t.w
    w.q("DELETE FROM public.portal_notifications")
    _ok(_ask(t, w.maker, [w.checker]))
    w.q("INSERT INTO public.portal_notifications (institution_id, kind, title) VALUES (%s, 'system', 'For everyone')", w.bank)

    def unread(who: str) -> int:
        return _ok(t.as_(who).http.get("/notifications/unread-count"))["unread"]

    assert (unread(w.maker), unread(w.checker)) == (1, 2)
    theirs = _notices(t, w.checker)[0]["id"]
    _ok(t.as_(w.maker).http.post(f"/notifications/{theirs}/mark-read"))
    assert _ok(t.http.post("/notifications/mark-all-read"))["marked"] == 1
    assert (unread(w.maker), unread(w.checker)) == (0, 1)                # a colleague cannot clear mine
    # Row-level security says the same to a signed-in session.
    for who, sees in ((w.maker, {"For everyone"}), (w.checker, {"For everyone", "Nam asked you: Get the valuation report"})):
        with t.role("authenticated", t.claims(who)) as s:
            assert set(s.execute(text("SELECT title FROM public.portal_notifications")).scalars()) == sees
            s.execute(text("UPDATE public.portal_notifications SET read_at = now()"))
            s.commit()
        assert unread(w.checker) == (1 if who == w.maker else 0)
