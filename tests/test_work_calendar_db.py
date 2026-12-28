# ruff: noqa: E501, F811 — SQL reads better on one line; `x` is the shared fixture
"""Working hours (db/145), on a real database: a deadline counts only the time the bank is open, everywhere one is set.
now() can't be moved, so what depends on today is compared with the calendar's own count; the counting has fixed dates."""
from __future__ import annotations

import json
from typing import Any

import pytest

from app.api import work_calendar
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import _win, d  # noqa: F401
from tests.test_departments_db import _deal, _do, _live, _policy, _s, _steps, t, x  # noqa: F401
from tests.test_origination_controls_db import _approve, _chain, _ok, _refused, _rule, a, o  # noqa: F401
from tests.test_sections_db import _live as _sections
from tests.test_sections_db import _policy as _section_policy
from tests.test_waiting_db import _review, _sent, c  # noqa: F401

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
URL = "/institution/work-calendar"
WEEK: dict[str, Any] = {"days": [1, 2, 3, 4, 5], "from": "08:30", "to": "16:30", "closed": {"2027-02-06": "Chinese New Year", "2027-03-12": "National Day", "12-25": "Christmas"}}


@pytest.fixture(autouse=True)
def _same_database(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api import bids

    if "x" in request.fixturenames or "c" in request.fixturenames:
        request.getfixturevalue("x")
        monkeypatch.setattr(work_calendar, "service_session", bids.service_session)


def _ask(x: Flow, calendar: dict[str, Any] | None) -> str:
    _ok(x.as_(x.w.maker).http.put(URL, json={"calendar": calendar}))
    x.w.q("RESET ROLE")
    return str(x.w.q("SELECT id FROM governance.action WHERE category = 'bank.work_calendar' AND status = 'pending'"))


def _set(x: Flow, calendar: dict[str, Any] | None) -> None:
    _ok(_approve(x, "checker", {"action_id": _ask(x, calendar)}))
    x.w.q("RESET ROLE")


def _due(x: Flow, pid: str) -> Any:
    x.w.q("RESET ROLE")
    return x.w.q("SELECT sla_due_at FROM marketplace.pipeline_stage_instance WHERE pipeline_id = %s AND status = 'active' ORDER BY position LIMIT 1", pid)


def _counted(x: Flow, pid: str, cal: dict[str, Any] | None, hours: float) -> Any:
    return x.w.q("SELECT institution.after_work_hours(started_at, %s, %s, 'Indian/Mauritius') FROM marketplace.pipeline_stage_instance WHERE pipeline_id = %s AND status = 'active' ORDER BY position LIMIT 1",
                 hours, json.dumps(cal), pid)


# ── Counting ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("start", "allowed", "due"), [
    ("2027-01-08 14:00", 24, "2027-01-11 14:00"),     # one day from Friday afternoon: Monday afternoon
    ("2027-01-08 14:00", 48, "2027-01-12 14:00"),
    ("2027-01-08 14:00", 4, "2027-01-11 10:00"),      # four working hours
    ("2027-01-08 14:00", 28, "2027-01-12 10:00"),     # a day and four hours
    ("2027-01-09 11:00", 24, "2027-01-11 16:30"),     # started on a Saturday
    ("2027-03-11 09:00", 24, "2027-03-15 09:00"),     # Friday 12 March is off, then the weekend
    ("2026-12-24 08:30", 48, "2026-12-28 16:30"),     # Christmas, every year
    ("2028-12-22 08:30", 48, "2028-12-26 16:30"),
])
def test_a_day_allowed_is_a_working_day(x: Flow, start: str, allowed: int, due: str) -> None:
    _set(x, WEEK)
    got = x.w.q("SELECT to_char(institution.work_due(%s, %s::timestamp AT TIME ZONE 'Indian/Mauritius', %s) AT TIME ZONE 'Indian/Mauritius', 'YYYY-MM-DD HH24:MI')", x.w.bank, start, allowed)
    assert got == due


@pytest.mark.parametrize(("start", "end", "hours"), [
    ("2027-01-08 14:00", "2027-01-11 10:00", 4.0), ("2027-01-09 10:00", "2027-01-10 18:00", 0.0), ("2027-01-08 09:00", "2027-01-08 09:30", 0.5),
    ("2027-03-11 08:30", "2027-03-15 16:30", 16.0), ("2027-01-11 10:00", "2027-01-08 14:00", 0.0),
])
def test_time_between_two_moments_is_working_time(x: Flow, start: str, end: str, hours: float) -> None:
    _set(x, WEEK)
    assert float(x.w.q("SELECT extract(epoch FROM institution.work_between(%s, %s::timestamp AT TIME ZONE 'Indian/Mauritius', %s::timestamp AT TIME ZONE 'Indian/Mauritius')) / 3600", x.w.bank, start, end)) == hours


def test_a_year_in_a_bank_open_one_day_a_week_is_counted_to_the_end(x: Flow) -> None:
    _set(x, {**WEEK, "days": [3], "closed": {}})
    got = x.w.q("SELECT (institution.work_due(%s, '2027-01-06 08:30+04', 8760) AT TIME ZONE 'Indian/Mauritius')::date - '2027-01-06'::date", x.w.bank)
    assert got == 364 * 7


# ── Setting it ───────────────────────────────────────────────────────────────


def test_a_second_person_approves_and_reads_what_changes(x: Flow) -> None:
    assert _ok(x.as_(x.w.maker).http.get(URL)) == {"calendar": None, "timezone": "Indian/Mauritius", "pending": None}
    action = _ask(x, WEEK)
    now = _ok(x.as_(x.w.maker).http.get(URL))
    assert now["calendar"] is None and now["pending"] == {"calendar": WEEK}
    _refused(x.http.put(URL, json={"calendar": None}), 409, "already waits")
    x.w.q("RESET ROLE")
    rows = x.w.q("SELECT change -> 'rows' FROM governance.action WHERE id = %s", action)
    assert "Mon, Tue, Wed, Thu, Fri, 08:30 to 16:30" in json.dumps(rows) and "Christmas, 25 Dec every year" in json.dumps(rows) and "National Day, 12 Mar 2027" in json.dumps(rows)
    _ok(_approve(x, "checker", {"action_id": action}))
    _refused(x.as_(x.w.maker).http.put(URL, json={"calendar": WEEK}), 409, "Nothing changed")
    x.w.q("RESET ROLE")
    rows = json.dumps(x.w.q("SELECT governance.describe_change('bank.work_calendar', %s, %s) -> 'rows'", x.w.bank, json.dumps({"calendar": {**WEEK, "closed": {"12-25": "Christmas"}}})))
    assert "Days off removed" in rows and "National Day" in rows and "Christmas" not in rows and "When deadlines count" not in rows


def test_only_an_administrator_sets_it_and_everyone_reads_it(x: Flow) -> None:
    assert _ok(x.as_(x.w.sam).http.get(URL))["calendar"] is None
    _refused(x.http.put(URL, json={"calendar": WEEK}), 403, "admin")


@pytest.mark.parametrize(("change", "why"), [
    ({"days": []}, "days you work"), ({"days": [8]}, "days you work"), ({"from": "8h30"}, "look like 08:30"), ({"from": "16:00", "to": "08:00"}, "an hour or more"),
    ({"closed": {"2027-02-30": "x"}}, "not a date"), ({"closed": {"13-01": "x"}}, "not a date"), ({"closed": {"Christmas": "x"}}, "Days off look like"), ({"closed": {"12-25": " "}}, "a name"),
])
def test_a_calendar_that_cannot_work_is_refused_in_words(x: Flow, change: dict[str, Any], why: str) -> None:
    _refused(x.as_(x.w.maker).http.put(URL, json={"calendar": {**WEEK, **change}}), 422, why)


# ── Everything that has a deadline ───────────────────────────────────────────


def test_the_steps_of_a_deal_count_in_it(x: Flow) -> None:
    _set(x, WEEK)
    _live(x, _policy(x))
    _steps(x, [_s("File", "sales", sla_hours=48), _s("Contract", "legal", sla_hours=6), _s("Pay out", "operations")])
    pid = _win(x)
    assert _due(x, pid) == _counted(x, pid, WEEK, 16)
    _ok(_do(x, "sam", pid, "File", "advance"))
    assert _due(x, pid) == _counted(x, pid, WEEK, 6)
    contract = next(s for s in _deal(x, pid)["stages"] if s["label"] == "Contract")
    back = next(s for s in _deal(x, pid)["stages"] if s["label"] == "File")
    x.w.q("SELECT marketplace.send_back(%s, %s, %s, 'Wrong name')", x.w.head, contract["id"], back["id"])
    assert _due(x, pid) == _counted(x, pid, WEEK, 16), "sent back: its time starts again"


def test_a_new_calendar_moves_the_deals_under_way(x: Flow) -> None:
    _live(x, _policy(x))
    _steps(x, [_s("File", "sales", sla_hours=48), _s("Pay out", "operations")])
    pid = _win(x)
    assert _due(x, pid) == _counted(x, pid, None, 48)
    x.w.q("UPDATE marketplace.pipeline_stage_instance SET started_at = now() - interval '49 hours', sla_due_at = now() - interval '1 hour', late_told_at = now() WHERE pipeline_id = %s AND status = 'active'", pid)
    slow = {**WEEK, "days": [int(x.w.q("SELECT extract(isodow FROM now() AT TIME ZONE 'Indian/Mauritius')::int")) % 7 + 1], "closed": {}}   # open only tomorrow
    _set(x, slow)
    assert _due(x, pid) == _counted(x, pid, slow, 16)
    assert x.w.q("SELECT late_told_at FROM marketplace.pipeline_stage_instance WHERE pipeline_id = %s AND status = 'active'", pid) is None, "late no more, so it can be told again"
    _set(x, None)
    assert _due(x, pid) == _counted(x, pid, None, 48)


def test_the_clients_stop_keeps_the_working_time_that_was_left(c: tuple[Flow, str]) -> None:
    x, pid = c
    _set(x, WEEK)
    q = "SELECT institution.work_between(%s, now(), marketplace.due_now(sla_due_at, client_since, client_paused, %s)) FROM marketplace.pipeline_stage_instance WHERE pipeline_id = %s AND status = 'active'"
    x.w.q("UPDATE marketplace.pipeline_stage_instance SET started_at = started_at - interval '9 days', client_since = client_since - interval '9 days' WHERE pipeline_id = %s AND status = 'active'", pid)
    x.w.q("UPDATE marketplace.pipeline_stage_instance SET sla_due_at = institution.work_due(%s, started_at, 24) WHERE pipeline_id = %s AND status = 'active'", x.w.bank, pid)
    assert abs(x.w.q(q, x.w.bank, x.w.bank, pid).total_seconds() - 8 * 3600) < 2, "a whole working day is still left"
    for name in ("Payslips", "Bank statement"):
        _sent(x, pid, name)
    assert abs(x.w.q(q, x.w.bank, x.w.bank, pid).total_seconds() - 8 * 3600) < 2
    with_client = x.w.q("SELECT client_time = institution.work_between(%s, started_at, now()) FROM marketplace.pipeline_stage_instance WHERE pipeline_id = %s AND status = 'active'", x.w.bank, pid)
    assert with_client, "their time is working time too"
    for name in ("Payslips", "Bank statement"):
        _review(x, pid, name, "verify")
    _ok(_do(x, "sam", pid, "Client file", "advance"))
    sales = next(k for k in _ok(x.as_(x.w.head).http.get("/institution/departments/results"))["departments"] if k["key"] == "sales")
    assert float(sales["hours"]) == 0.0 and sales["late"] == 0


def test_a_new_calendar_keeps_the_clients_days(c: tuple[Flow, str]) -> None:
    x, pid = c
    x.w.q("UPDATE marketplace.pipeline_stage_instance SET client_since = NULL, client_time = '2 days', client_paused = true WHERE pipeline_id = %s AND status = 'active'", pid)
    _set(x, WEEK)
    x.w.q("RESET ROLE")
    assert x.w.q("SELECT client_time::text FROM marketplace.pipeline_stage_instance WHERE pipeline_id = %s AND status = 'active'", pid) == "16:00:00"
    assert _due(x, pid) == _counted(x, pid, WEEK, 8 + 16)


def test_a_section_counts_in_it_if_it_says_so(x: Flow) -> None:
    _set(x, WEEK)
    late = {"hours": 5, "then": None}
    for hours, cal in ((True, WEEK), (None, None)):
        _sections(x, _section_policy(x, {"late": late}, hours=hours))
        rid = x.w.q("SELECT request_id FROM marketplace.request_section WHERE institution_id = %s LIMIT 1", x.w.bank)
        if rid is None:
            pytest.skip("no request was sorted")
        x.w.q("UPDATE marketplace.request_section SET section_key = 'private' WHERE request_id = %s", rid)
        x.w.q("SELECT institution.settle_request(%s, %s, true)", x.w.bank, rid)
        assert x.w.q("SELECT due_at = institution.after_work_hours(now(), 5, %s, 'Indian/Mauritius') FROM marketplace.request_section WHERE request_id = %s", json.dumps(cal), rid)
    _refused(x.as_(x.w.maker).http.put("/institution/sections", json={"policy": _section_policy(x, hours={"days": [1], "from": "08:00", "to": "16:00"})}), 422, "")


def test_the_stages_of_a_credit_approval_count_in_it(x: Flow) -> None:
    w = x.w
    w.q("UPDATE institution.member SET member_role = 'checker' WHERE id = %s", w.checker)
    chain = _chain(x, "Decide")
    _rule(x, 10, "{}", chain)
    w.q("RESET ROLE")
    w.q("UPDATE institution.approval_stage_def SET sla_hours = 48 WHERE template_id = %s", chain)
    _set(x, WEEK)
    asked = w.q("SELECT private.approvals_route(%s, 'facility', gen_random_uuid(), %s, '{}', %s, (SELECT id FROM institution.doa_rule WHERE template_id = %s))", w.bank, w.uid[w.maker], chain, chain)
    counted = "SELECT due_at = institution.after_work_hours(started_at, %s, %s, 'Indian/Mauritius') FROM institution.approval_stage_instance WHERE instance_id = %s AND seq = 1"
    assert w.q(counted, 16, json.dumps(WEEK), asked)
    _set(x, None)
    assert w.q(counted, 48, "null", asked), "a new calendar moves it"
    _set(x, WEEK)
    w.q("SELECT institution.approvals_advance(%s, 0)", asked)     # how the next stage starts
    assert w.q(counted, 16, json.dumps(WEEK), asked)
