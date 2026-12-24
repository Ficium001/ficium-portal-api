# ruff: noqa: E501 — SQL reads better on one line
"""Changing a deal workflow takes two administrators (db/126), on a real database. Same harness as
test_deals_db and test_origination_controls_db; nothing is kept."""

from __future__ import annotations

import copy
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.api import pipeline_templates
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import _win, d  # noqa: F401
from tests.test_origination_controls_db import _approve, _audited, _ok, _refused, _shown, a, o  # noqa: F401

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
URL = "/pipelines/templates"


@pytest.fixture
def wf(a: Flow, monkeypatch: pytest.MonkeyPatch) -> Flow:  # noqa: F811
    from app.api import bids

    monkeypatch.setattr(pipeline_templates, "service_session", bids.service_session)
    return a


def _list(x: Flow, who: str = "maker") -> dict[str, Any]:
    return _ok(x.as_(getattr(x.w, who)).http.get(URL))


def _open(x: Flow) -> tuple[str, dict[str, Any]]:
    """The home loan workflow, as the edit screen loads it."""
    tid = _list(x)["workflows"][0]["id"]
    flow = _ok(x.as_(x.w.maker).http.get(f"{URL}/{tid}"))
    return tid, {k: v for k, v in flow.items() if k not in ("id", "product_code", "product_label", "is_default")}


def _send(x: Flow, tid: str, body: dict[str, Any], who: str = "maker") -> Any:
    return x.as_(getattr(x.w, who)).http.put(f"{URL}/{tid}", json=body)


def _edited(body: dict[str, Any], *edits: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    out = copy.deepcopy(body)
    for e in edits:
        e(out)
    return out


def test_a_change_waits_for_a_second_administrator_who_sees_all_of_it(wf: Flow) -> None:
    tid, was = _open(wf)
    docs = was["stages"][0]["documents"]

    def edit(b: dict[str, Any]) -> None:
        s = b["stages"]
        s[0]["sla_hours"] = 72
        s[0]["documents"][2]["max_age_days"] = 30                          # payslips, last three months
        del s[0]["documents"][4]                                           # employment letter
        s[5]["requires_maker_checker"] = False                             # one person pays out
        s[1], s[2] = s[2], s[1]                                            # credit before the valuation
        s.insert(1, {"label": "Site visit", "sla_hours": 24, "documents": [{"name": "Visit report", "provided_by": "bank"}]})
        b["documents"].append({"name": "Data consent", "mandatory": False})

    asked = _ok(_send(wf, tid, _edited(was, edit)))
    assert asked["pending"] and _open(wf)[1] == was, "nothing changes until it is approved"
    row = _list(wf, "checker")["workflows"][0]
    assert row["waiting_id"] == asked["action_id"] and row["asked_by"] == "Maker" and not row["asked_by_me"]

    shown = _shown(wf, asked)
    assert shown.pop("") == (None, "Home Loan")
    assert shown['Stage "Client documents"'] == ("5 days", "3 days")
    assert shown['Stage "Release of funds"'] == ("second person signs off", "one person finishes it")
    assert shown["Stage added"][1].startswith("Site visit · 1 day")
    before, after = shown["Order of stages"]
    assert before.index("Valuation") < before.index("Credit decision") and after.index("Credit decision") < after.index("Valuation")
    assert shown['Document "Last 3 payslips"'] == ("no older than 90 days", "no older than 30 days")
    assert shown["Document removed"][0].startswith("Employment letter") and "Document added" in shown
    assert not {k for k in shown if "Identity" in k}, "what stays the same is not listed"

    assert _approve(wf, "maker", asked).status_code >= 400, "not your own"
    _ok(_approve(wf, "checker", asked))
    now = _open(wf)[1]
    assert [s["label"] for s in now["stages"]] == ["Client documents", "Site visit", "Credit decision", "Valuation and title search",
                                                   "Facility letter signed", "Security and insurance", "Release of funds"]
    assert [x["id"] for x in now["stages"][0]["documents"]] == [x["id"] for x in docs if x["name"] != "Employment letter"]
    assert now["stages"][1]["documents"][0]["name"] == "Visit report" and now["documents"][0]["name"] == "Data consent"
    assert [x["name"] for x in now["stages"][3]["documents"]] == [x["name"] for x in was["stages"][1]["documents"]]
    row = _list(wf)["workflows"][0]
    assert (row["waiting_id"], row["last_changed_by"], row["last_approved_by"]) == (None, "Maker", "Checker")
    assert _audited(wf, "workflow.change.approved") == 1
    # A deal won now follows it.
    pid = _win(wf)
    assert [s["label"] for s in _ok(wf.as_(wf.w.maker).http.get(f"/pipelines/{pid}"))["stages"]] == [s["label"] for s in now["stages"]]


def test_taking_credit_out_or_stopping_offers_is_said_plainly(wf: Flow) -> None:
    tid, was = _open(wf)

    def edit(b: dict[str, Any]) -> None:
        del b["stages"][2]
        b["is_active"] = False
    shown = _shown(wf, _ok(_send(wf, tid, _edited(was, edit))))
    assert shown["Credit decision"] == ('At "Credit decision"', "None: deals reach payout without a credit decision")
    assert shown["Offers on Home Loan"] == ("Allowed", "Stopped until another workflow covers it")
    assert shown["In use"] == ("Yes", "No") and shown["Stage removed"][1] == "Removed"


def test_open_deals_keep_their_stages_and_get_the_new_documents(wf: Flow) -> None:
    pid = _win(wf)
    tid, was = _open(wf)
    _refused(_send(wf, tid, _edited(was, lambda b: b["stages"].pop(1))), 409, 'Deals already use the stage "Valuation and title search"')
    asked = _ok(_send(wf, tid, _edited(was, lambda b: b["stages"][0]["documents"].append({"name": "Marriage certificate"}),
                                       lambda b: b["stages"].append({"label": "Archive"}), lambda b: b["stages"][0].update(label="Papers"))))
    assert _shown(wf, asked)["Open deals"][1].startswith("1 deal follows this workflow")
    _ok(_approve(wf, "checker", asked))
    http = wf.as_(wf.w.maker).http
    deal = _ok(http.get(f"/pipelines/{pid}"))
    assert [s["label"] for s in deal["stages"]][0] == "Papers" and len(deal["stages"]) == 6
    assert "Marriage certificate" in {x["name"] for x in _ok(http.get(f"/pipelines/{pid}/documents"))}


def test_a_change_made_on_an_old_copy_is_refused(wf: Flow) -> None:
    w = wf.w
    tid, was = _open(wf)
    _refused(_send(wf, tid, was), 409, "Nothing has changed")
    asked = _ok(_send(wf, tid, _edited(was, lambda b: b.update(name="Mortgage"))))
    _refused(_send(wf, tid, _edited(was, lambda b: b.update(name="Other")), "checker"), 409, "already waiting for another administrator")
    # It changes some other way while the request waits: the approver is told, nothing is overwritten.
    w.q("UPDATE institution.pipeline_stage_def SET sla_hours = 1 WHERE template_id = %s AND position = 1", tid)
    _refused(_approve(wf, "checker", asked), 409, "changed after the request was made")
    _ok(wf.as_(w.checker).http.post(f"/approvals/{asked['action_id']}/reject", json={"note": "Out of date"}))
    _refused(_send(wf, tid, _edited(was, lambda b: b.update(name="Mortgage"))), 409, "changed since you opened it")


def test_a_new_workflow(wf: Flow) -> None:
    body = {"name": "Everything else", "product_code": None, "is_active": True, "stages": [{"label": "Check"}], "documents": []}
    http = wf.as_(wf.w.maker).http
    _refused(http.post(URL, json={**body, "stages": []}), 409, "Add at least one stage")
    _refused(http.post(URL, json={**body, "name": "home loan "}), 409, 'already called "home loan"')
    _refused(http.post(URL, json={**body, "product_code": "home_loan"}), 409, '"Home Loan" is already in use for the same product')
    _refused(http.post(URL, json={**body, "product_code": "nope"}), 409, "This product does not exist")
    asked = _ok(http.post(URL, json=body))
    assert _shown(wf, asked)["Credit decision"][1].startswith("None: deals reach payout")
    assert [x["name"] for x in _list(wf)["waiting_new"]] == ["Everything else"] and len(_list(wf)["workflows"]) == 1
    _ok(_approve(wf, "checker", asked))
    got = _list(wf)
    assert not got["waiting_new"] and got["workflows"][0]["is_default"] and got["workflows"][0]["last_changed_by"] == "Maker"


def test_a_bank_can_switch_the_second_person_off(wf: Flow) -> None:
    wf.w.four_eyes("workflow.change", False)
    tid, was = _open(wf)
    assert not _ok(_send(wf, tid, _edited(was, lambda b: b["stages"].reverse())))["pending"]
    assert [s["label"] for s in _open(wf)[1]["stages"]] == [s["label"] for s in reversed(was["stages"])]
    assert _audited(wf, "workflow.change.executed_single_control") == 1


def test_there_is_no_other_way_in(wf: Flow) -> None:
    w = wf.w
    tid, was = _open(wf)
    named = _edited(was, lambda b: b.update(name="Mortgage"))
    assert _send(wf, tid, named, "outsider").status_code == 403
    _refused(wf.as_(w.maker).http.post("/approvals/submit", json={"action_category": "workflow.change", "resource_type": "workflow",
                                                                   "payload": named}), 422, "/pipelines/templates")
    assert _send(wf, tid, {**named, "note_to_self": "hidden"}).status_code == 422, "nothing the approver would not see"
    foreign = _edited(was, lambda b: b["stages"][0].update(id=str(uuid.uuid4())))
    _refused(_send(wf, tid, foreign), 409, "not part of this workflow")
    twice = _edited(was, lambda b: b["stages"].append(copy.deepcopy(b["stages"][0])))
    _refused(_send(wf, tid, twice), 409, "not part of this workflow")
    assert _send(wf, str(uuid.uuid4()), named).status_code == 409
    for sql in ("UPDATE institution.pipeline_stage_def SET approval_route = false", "DELETE FROM institution.pipeline_template",
                "UPDATE institution.doc_requirement SET mandatory = false"):
        with wf.role("authenticated", wf.claims(w.maker)) as s, pytest.raises(DBAPIError, match="permission denied"), s.begin_nested():
            s.execute(text(sql))
