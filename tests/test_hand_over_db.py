# ruff: noqa: E501, F811 — SQL reads better on one line; `t` is the shared fixture
"""Everything one person has goes to one colleague (db/150), on a real database: who may do it, what moves, what
can't and why, and that no deadline starts again."""
from __future__ import annotations

import json
from typing import Any

import pytest

from app.api import deal_tasks
from app.core import deal_tasks as core
from tests.one_bank import (  # noqa: F401
    DEALS_ONLY,
    RICH,
    URL,
    _new,
    _notices,
    _where,
    dept,
    live,
    rules,
    selling,
    send,
    set_up,
    t,
    won,
)
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deal_steps_db import _at, _deal, _do, _s, _steps
from tests.test_deals_db import d  # noqa: F401
from tests.test_origination_controls_db import _ok, _refused, a, o  # noqa: F401

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")


def _cases(t: Flow, who: str, of: str) -> Any:
    return t.as_(getattr(t.w, who)).http.get(f"/members/{getattr(t.w, of)}/cases")


def _hand(t: Flow, who: str, of: str, to: str | None, **more: Any) -> Any:
    return t.as_(getattr(t.w, who)).http.post(f"/members/{getattr(t.w, of)}/hand-over", json={"to": to and getattr(t.w, to), **more})


@pytest.fixture
def busy(t: Flow, monkeypatch: pytest.MonkeyPatch) -> tuple[Flow, str, str]:
    """Rita has a request to answer, a deal under way, a step of it, and a question. Ravi works beside her."""
    from app.api import bids

    for m in (deal_tasks, core):
        monkeypatch.setattr(m, "service_session", bids.service_session)

    async def post(*_: Any) -> None: ...
    monkeypatch.setattr(core, "send_email", post)
    live(t)
    w = t.w
    set_up(t, *selling(t)[:2], dept(t, "office", "Back office", opens=DEALS_ONLY, head="cara", works="office", see="bank", give="open"))
    _steps(t, [_s("Client file", "@offer"), _s("Contract", "@offer"), _s("Pay out", "office")])
    w.q("UPDATE marketplace.request SET metadata = %s WHERE id = %s", json.dumps(RICH), w.request)
    w.q("UPDATE marketplace.request_section SET section_key = 'private', section_name = 'Private banking', owner_id = %s WHERE request_id = %s", w.rita, w.request)
    pid = won(t, "rita")
    rid = _new(t, **RICH)
    if _where(t, rid)[1] != "Rita":
        w.q("UPDATE marketplace.request_section SET owner_id = %s WHERE request_id = %s", w.rita, rid)
    _ok(t.as_(w.head).http.post(f"/pipelines/{pid}/tasks", json={"what": "Is the salary letter signed?", "people": [w.rita]}))
    w.q("RESET ROLE")
    return t, pid, rid


def test_a_head_hands_over_everything_one_person_has(busy: tuple[Flow, str, str]) -> None:
    t, pid, rid = busy
    w = t.w
    have = _ok(_cases(t, "head", "rita"))
    assert (have["requests"], have["deals"], have["tasks"], have["can_hand_over"]) == (1, 1, 1, True)
    assert {c["name"] for c in have["colleagues"]} == {"Head", "Ravi"}, "who share a department with her"
    due = "SELECT (SELECT sla_due_at FROM marketplace.pipeline_stage_instance WHERE pipeline_id = %s AND status = 'active'), (SELECT due_at FROM marketplace.request_section WHERE request_id = %s)"
    before = w.q(due, pid, rid)
    tried = _ok(_hand(t, "head", "rita", "ravi", only_check=True))
    assert tried == {"cases": 2, "tasks": 1, "left": []} and _where(t, rid)[1] == "Rita", "only asked"
    assert _ok(_hand(t, "head", "rita", "ravi", reason="On leave for a month")) == tried
    assert _where(t, rid) == ("private", "Ravi") and _at(t, pid)["Client file"] == ("active", "Ravi")
    w.q("RESET ROLE")
    assert w.q("SELECT assignee_id::text FROM marketplace.deal_task WHERE pipeline_id = %s", pid) == w.ravi
    assert w.q(due, pid, rid) == before, "no deadline starts again"
    assert "Rita's work is now yours" in _notices(t, "ravi") and "Your work went to Ravi" in _notices(t, "rita")
    assert _ok(_cases(t, "head", "rita")) | {"colleagues": []} == {"requests": 0, "deals": 0, "tasks": 0, "colleagues": [], "can_hand_over": True}
    # The next step of that deal stays with the person who has the client now.
    _ok(_do(t, "ravi", pid, "Client file", "advance"))
    assert _at(t, pid)["Contract"] == ("active", "Ravi")
    told = [(h["what"], h["owner"], h["by"], h["reason"]) for h in _deal(t, pid)["history"] if h["what"] == "handed_over"]
    assert told == [("handed_over", "Ravi", "Head", "On leave for a month")]


def test_back_to_the_department_to_share_out(busy: tuple[Flow, str, str]) -> None:
    t, pid, rid = busy
    done = _ok(_hand(t, "head", "rita", None))
    assert done["cases"] == 2 and done["tasks"] == 0 and done["left"] == [{"why": "A task needs a person. Choose a colleague for it.", "count": 1}]
    assert _where(t, rid)[1] == "Ravi" and _at(t, pid)["Client file"] == ("active", "Ravi")


def test_what_a_colleague_cannot_take_stays_and_says_why(busy: tuple[Flow, str, str]) -> None:
    t, _, rid = busy
    done = _ok(_hand(t, "maker", "rita", "sam"))
    assert done["cases"] == 0 and {"why": "Sam doesn't work in Private banking.", "count": 2} in done["left"]
    assert _where(t, rid)[1] == "Rita"


def test_who_may(busy: tuple[Flow, str, str]) -> None:
    t, _, _ = busy
    w = t.w
    for who in ("ravi", "cara", "sam"):         # a colleague, and the checker of another department
        assert _cases(t, who, "rita").status_code == 403
        _refused(_hand(t, who, "rita", "ravi"), 409, "Only their head or an administrator")
    w.q("INSERT INTO institution.member_away (member_id, institution_id) VALUES (%s, %s)", w.ravi, w.bank)
    _refused(_hand(t, "head", "rita", "ravi"), 409, "Ravi is away.")
    w.q("RESET ROLE")
    w.q("DELETE FROM institution.member_away WHERE member_id = %s", w.ravi)
    _refused(_hand(t, "head", "rita", "rita"), 409, "Choose a colleague who can take it")
    assert _ok(_hand(t, "rita", "rita", "ravi"))["cases"] == 2, "she herself, as this bank lets people pass their cases on"
    assert "Rita's work went to Ravi" in _notices(t, "head")


def test_a_bank_can_keep_it_to_heads(busy: tuple[Flow, str, str]) -> None:
    t, _, _ = busy
    send(t, rules(holders=False))
    assert _ok(_cases(t, "rita", "rita"))["can_hand_over"] is False
    _refused(_hand(t, "rita", "rita", "ravi"), 409, "Only their head or an administrator")


def test_a_step_sent_back_later_goes_to_who_took_the_work_over(busy: tuple[Flow, str, str]) -> None:
    """Rita finished the file, then her work went to Ravi: when Operations sends the file back, he has it."""
    t, pid, _ = busy
    _ok(_do(t, "rita", pid, "Client file", "advance"))
    _ok(_do(t, "rita", pid, "Contract", "advance"))
    _ok(_hand(t, "head", "rita", "ravi"))
    _ok(_do(t, "office", pid, "Pay out", "owner", what="take"))
    first = next(s["id"] for s in _deal(t, pid)["stages"] if s["label"] == "Client file")
    _ok(_do(t, "office", pid, "Pay out", "send-back", to=first, reason="The address is wrong"))
    assert _at(t, pid)["Client file"] == ("active", "Ravi")
    assert _ok(t.as_(t.w.ravi).http.get(URL + "/mine"))["departments"][0]["role"] == "works"
