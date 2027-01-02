# ruff: noqa: E501, F811 — SQL reads better on one line; `t` is the shared fixture
"""Who signs a credit decision (db/150), on a real database. Before, "checker" was one word for the whole bank, so
whoever checks offers in Sales decided on credit; and other roles on the list were ones nobody could have."""
from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from tests.one_bank import (  # noqa: F401
    DEALS_ONLY,
    RICH,
    _new,
    _notices,
    asks,
    chain,
    dept,
    rules,
    selling,
    send,
    set_up,
    t,
    won,
)
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import d  # noqa: F401
from tests.test_origination_controls_db import (  # noqa: F401
    _approve,
    _ok,
    _refused,
    _rule,
    _to,
    a,
    o,
)

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")
ENGINE = "/approval-engine"


@pytest.fixture
def k(t: Flow) -> Flow:
    """Retail sells (Sam, checked by Cara), Private banking too (Rita, led by Head). Ravi and Office check in Credit risk."""
    set_up(t, dept(t, "retail", "Retail", checks="cara", works="sam", see="bank"), dept(t, "private", "Private banking", head="head", works="rita", see="bank"),
           dept(t, "credit", "Credit risk", opens=[*DEALS_ONLY, "inst:approvals"], checks="ravi office", give="open", see="bank"))
    t.w.q("UPDATE institution.pipeline_stage_def SET decision_source = 'internal'")
    return t


def _asked(k: Flow, seller: str = "sam", rid: str | None = None) -> str:
    """A deal of this person that waits for its credit decision."""
    pid = won(k, seller, rid)
    stage = _to(k, pid, "board_approval")
    _ok(k.as_(k.w.maker).http.post(f"/pipelines/{pid}/stages/{stage['id']}/advance", json={}))
    return pid


def _inbox(k: Flow, who: str) -> list[dict[str, Any]]:
    got: list[dict[str, Any]] = _ok(k.as_(getattr(k.w, who)).http.get(f"{ENGINE}/inbox"))
    return got


def _signs(k: Flow, who: str, item: dict[str, Any], action: str = "approve") -> Any:
    return k.as_(getattr(k.w, who)).http.post(f"{ENGINE}/instances/{item['instance_id']}/actions", json={"stage_instance_id": item["stage_instance_id"], "action": action})


def _waits_for(k: Flow, pid: str) -> str:
    return str(_ok(k.as_(k.w.maker).http.get(f"/pipelines/{pid}/standing"))["headline"])


def test_a_checker_of_sales_cannot_decide_on_credit(k: Flow) -> None:
    _rule(k, 9999, "{}", chain(k, "Credit", "credit", "checks"))
    pid = _asked(k)
    assert _inbox(k, "cara") == [] and _inbox(k, "head") == [] and [len(_inbox(k, who)) for who in ("ravi", "office")] == [1, 1]
    [item] = _inbox(k, "ravi")
    r = _signs(k, "cara", item)
    assert r.status_code == 403 or (r.status_code == 409 and "eligible" in r.text.lower()), f"{r.status_code} {r.text}"
    assert "waiting for a checker of Credit risk since" in _waits_for(k, pid)
    said = _ok(k.as_(k.w.maker).http.get(f"/institution/deals/{pid}/offer-readiness"))["approval"]
    assert "is with Office or Ravi (a checker of Credit risk)" in said["message"]
    _ok(_signs(k, "ravi", item))
    assert _ok(k.as_(k.w.maker).http.get(f"/institution/deals/{pid}/offer-readiness"))["approval"]["state"] == "approved"


def test_each_step_has_its_own_department(k: Flow) -> None:
    """First the head of whoever made the offer, then credit risk."""
    _rule(k, 9999, "{}", chain(k, "Two steps", "@offer", "head", "credit", "checks"))
    _asked(k, "rita")
    assert _inbox(k, "ravi") == [], "not their turn yet"
    [item] = _inbox(k, "head")
    _ok(_signs(k, "head", item))
    assert _inbox(k, "head") == [] and len(_inbox(k, "ravi")) == 1


def test_an_offer_of_a_department_without_a_head_is_refused_in_words(k: Flow) -> None:
    _rule(k, 9999, "{}", chain(k, "Heads first", "@offer", "head"))
    pid = won(k, "sam")
    stage = _to(k, pid, "board_approval")
    _refused(k.as_(k.w.maker).http.post(f"/pipelines/{pid}/stages/{stage['id']}/advance", json={}), 409,
             'Step 1 "Step 1" needs 1 person other than the submitter: the head of Retail. 0 can act.')


def test_which_rule_applies_can_depend_on_who_made_the_offer(k: Flow) -> None:
    w = k.w
    _rule(k, 10, '{"departments": ["private"]}', chain(k, "Private credit", "credit", "checks"))
    _rule(k, 9999, "{}", chain(k, "Everything else", "credit", "checks"))
    used = "SELECT t.name, i.entity_snapshot FROM institution.approval_instance i JOIN institution.approval_template t ON t.id = i.template_id WHERE i.entity_id = %s"
    chain_of, seen = w.q(used, _asked(k, "rita"))
    assert chain_of == "Private credit" and seen["department"] == "Private banking"
    w.q("RESET ROLE")
    rule = {"entity_type": "facility", "priority": 11, "template_id": str(uuid.uuid4())}
    _refused(k.as_(w.maker).http.post(f"{ENGINE}/doa-rules", json={**rule, "conditions": {"departments": ["gone"]}}), 422, "Private banking, Retail")
    sim = _ok(k.http.post(f"{ENGINE}/doa-rules/simulate", json={"entity_type": "facility", "amount": 1, "department": "private"}))
    assert sim["template"]["name"] == "Private credit"


def test_a_chain_names_a_department_that_can_sign_it(k: Flow) -> None:
    w, http = k.w, k.as_(k.w.maker).http

    def ask(**stage: Any) -> Any:
        return k.as_(w.maker).http.post(f"{ENGINE}/templates", json={"name": f"C{uuid.uuid4().hex[:6]}", "entity_type": "facility", "stages": [{"seq": 1, "name": "Decide", "stage_type": "single", **stage}]})

    for role in ("officer", "credit_manager", "checker"):       # the old list, whoever still sends it
        assert ask(approver_role=role).status_code == 422
    assert 'Choose the department that signs' in ask().text
    made = _ok(ask(department_key="credit", department_role="head"))["id"]
    _refused(http.post(f"{ENGINE}/templates/{made}/activate"), 409, 'Credit approval "Decide" is signed by the head of Credit risk, and there is none.')
    made = _ok(ask(department_key="retail", department_role="checks", stage_type="dual"))["id"]
    _refused(http.post(f"{ENGINE}/templates/{made}/activate"), 409, "is signed by a checker of Retail, and there must be two.")
    made = _ok(ask(department_key="credit", department_role="checks", stage_type="dual"))["id"]
    assert _ok(k.as_(w.maker).http.post(f"{ENGINE}/templates/{made}/activate"))["status"] == "pending_activation"
    assert _ok(k.as_(w.checker).http.post(f"{ENGINE}/templates/{made}/activate"))["status"] == "active"
    [shown] = [x for x in _ok(k.as_(w.maker).http.get(f"{ENGINE}/templates")) if x["id"] == made]
    assert shown["stages"][0]["signers"] == "a checker of Credit risk"
    # A chain in force keeps its signers: taking the second one out is refused, in words.
    only_ravi = dept(k, "credit", "Credit risk", opens=[*DEALS_ONLY, "inst:approvals"], checks="ravi", works="office", give="open", see="bank")
    _refused(asks(k, only_ravi), 409, 'Credit approval "Decide" is signed by a checker of Credit risk, and there must be two.')


def test_nobody_signs_their_own(k: Flow) -> None:
    w = k.w
    _rule(k, 9999, "{}", chain(k, "Credit", "credit", "checks"))
    pid = won(k, "sam")
    stage = _to(k, pid, "board_approval")
    _ok(k.as_(w.ravi).http.post(f"/pipelines/{pid}/stages/{stage['id']}/advance", json={}))      # Ravi sends it
    assert _inbox(k, "ravi") == []
    [item] = _inbox(k, "office")
    assert _signs(k, "ravi", item).status_code in (403, 409)
    _ok(_signs(k, "office", item))


def test_a_chain_from_before_still_runs_its_course(k: Flow) -> None:
    """Under way when the bank moved to departments: whoever could sign then can now."""
    w = k.w
    w.q("ALTER TABLE institution.approval_stage_def DROP CONSTRAINT approval_stage_def_who")
    tid = chain(k, "Old", "credit", "checks")
    w.q("UPDATE institution.approval_stage_def SET department_key = NULL, department_role = NULL, approver_role = 'checker' WHERE template_id = %s", tid)
    _rule(k, 9999, "{}", tid)
    _asked(k)
    assert len(_inbox(k, "cara")) == 1 and len(_inbox(k, "ravi")) == 1 and _inbox(k, "rita") == []


def test_a_deal_moves_with_its_request_and_so_does_its_first_signer(t: Flow) -> None:
    """'@offer' follows the case: after it moved to Retail, Retail's checker signs, not the head of Private banking."""
    w = t.w
    set_up(t, *selling(t))
    send(t, rules())
    w.q("UPDATE institution.pipeline_stage_def SET decision_source = 'internal'")
    _rule(t, 9999, "{}", chain(t, "Seller first", "@offer", "checks"))
    w.request = _new(t, **RICH)
    pid = won(t, "rita")
    w.q("SELECT institution.move_request(%s, %s, 'retail', NULL, 'Moved')", w.bank, w.request)
    w.q("UPDATE institution.work_policy SET policy = policy || %s WHERE institution_id = %s AND is_live", json.dumps({"admins": True}), w.bank)
    stage = _to(t, pid, "board_approval")
    _ok(t.as_(w.maker).http.post(f"/pipelines/{pid}/stages/{stage['id']}/advance", json={}))
    assert len(_inbox(t, "cara")) == 1 and _inbox(t, "head") == []
