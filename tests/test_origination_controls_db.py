# ruff: noqa: E501, F811 — SQL reads better on one line; `d` is the shared fixture
"""Who may act on a deal, who approves it, and what holds its payout (db/122), on a real database.

  1. a deal goes to the approvers its risk and security call for
  2. only people with Deals act on one, and a view-only member acts on nothing
  3. the conditions of a credit approval hold the payout
  4. two administrators change who approves credit
  5. a credit decision made in the bank's own system lets the offer letter out

Same harness as test_deals_db.py, and each person's access is read from the database, as live.
"""
from __future__ import annotations

import datetime as dt
import json
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app import deps
from app.api import approvals, booking, esign, offer_setup
from app.core import member_context
from app.main import app
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN
from tests.test_deals_db import _license, _win, d  # noqa: F401

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")

DEALS, CREDIT, SIGN, LETTERS = "inst:pipeline", "inst:approvals", "inst:esign", "inst:doctemplates"


@pytest.fixture
def o(d: Flow, monkeypatch: pytest.MonkeyPatch) -> Flow:
    from app.api import bids

    for m in (member_context, booking, esign, offer_setup):
        monkeypatch.setattr(m, "service_session", bids.service_session)
    monkeypatch.setattr(d, "claims", lambda who: member_context.member_claims({"sub": d.w.uid[who]}))
    _license(d)
    d.w.q("INSERT INTO entitlements.institution_entitlement (institution_id, module_code, valid_from) "
          "VALUES (%s, 'DOC_TEMPLATES', now() - interval '1 day')", d.w.bank)
    _access(d, maker=[DEALS, CREDIT, "inst:marketplace", "inst:bids"], checker=[DEALS, "inst:bid_approval"])
    return d


def _access(o: Flow, **groups: list[str]) -> None:
    for who, keys in groups.items():
        o.w.q('UPDATE institution."group" g SET module_permissions = %s FROM institution.member m '
              "WHERE m.id = %s AND g.id = m.custom_group_id", keys, getattr(o.w, who))


def _admins(o: Flow, *people: str) -> None:
    for who in people:
        o.w.q("UPDATE institution.member SET is_primary_admin = true, full_name = %s WHERE id = %s",
              who.capitalize(), getattr(o.w, who))


def _ok(r: Any) -> Any:
    assert r.status_code < 300, f"{r.request.method} {r.request.url.path}: {r.status_code} {r.text}"
    return r.json()


def _refused(r: Any, status: int, words: str) -> None:
    assert r.status_code == status and words in r.json()["detail"], f"{r.status_code} {r.text}"


def _stage(o: Flow, pid: str) -> dict[str, Any]:
    """The stage the deal waits at."""
    stages = _ok(o.as_(o.w.maker).http.get(f"/pipelines/{pid}"))["stages"]
    return next(s for s in stages if s["status"] in ("active", "awaiting_approval"))


def _to(o: Flow, pid: str, key: str) -> dict[str, Any]:
    """Work the deal forward to a stage: its papers in, and a second person where one is asked for."""
    while (s := _stage(o, pid))["stage_key"] != key:
        o.w.q("UPDATE marketplace.deal_document dd SET status = 'verified' FROM institution.doc_requirement r "
              "WHERE r.id = dd.requirement_id AND r.credit_decision_id IS NULL AND r.stage_def_id = "
              "(SELECT stage_def_id FROM marketplace.pipeline_stage_instance WHERE id = %s)", s["id"])
        go = f"/pipelines/{pid}/stages/{s['id']}/"
        if _ok(o.as_(o.w.maker).http.post(go + "advance", json={}))["status"] == "awaiting_approval":
            _ok(o.as_(o.w.checker).http.post(go + "approve", json={}))
    return s


def _decide(o: Flow, pid: str, outcome: str, **more: Any) -> dict[str, Any]:
    return _ok(o.as_(o.w.maker).http.post(f"/pipelines/{pid}/credit-decision", json={
        "outcome": outcome, "external_reference": "CR-7", **more}))


# ── 1. A deal goes to the approvers its risk and security call for ───────────

def _chain(o: Flow, name: str, *, status: str = "active", entity_type: str = "facility") -> str:
    """One approver, any role."""
    tid = o.w.q("INSERT INTO institution.approval_template (institution_id, name, entity_type, status, created_by) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id::text", o.w.bank, name, entity_type, status, o.w.uid[o.w.maker])
    o.w.q("INSERT INTO institution.approval_stage_def (template_id, seq, name, stage_type, approver_role) "
          "VALUES (%s, 1, 'Decide', 'single', 'checker')", tid)
    return str(tid)


def _rule(o: Flow, priority: int, when: str, chain: str, entity_type: str = "facility") -> None:
    o.w.q("INSERT INTO institution.doa_rule (institution_id, entity_type, priority, conditions, template_id, created_by) "
          "VALUES (%s, %s, %s, %s, %s, %s)", o.w.bank, entity_type, priority, when, chain, o.w.uid[o.w.maker])


@pytest.mark.parametrize(("product", "says", "tier", "goes_to"), [
    ("home_loan", {}, "A", "Secured"),                                             # secured by what it is
    ("personal_loan", {"collateral_type": "land"}, "B", "Secured"),
    ("personal_loan", {"collateral_type": "none"}, "B", "Unsecured"),
    ("business_loan", {"collateral_type": "business_asset"}, "B", "Unsecured"),    # the app writes this unasked
    ("personal_loan", {}, "C", "Weak risk"),
    ("personal_loan", {}, None, "Weak risk"),                                      # nobody knows: the careful way
    ("home_loan", {}, "D", "Weak risk"),
])
def test_a_deal_goes_where_the_simulator_says(o: Flow, product: str, says: dict, tier: str | None, goes_to: str) -> None:
    w = o.w
    w.q("UPDATE institution.pipeline_stage_def SET decision_source = 'internal'")
    w.q("UPDATE institution.member SET member_role = 'checker' WHERE id = %s", w.checker)
    for priority, name, when in ((10, "Weak risk", '{"risk_tiers": ["C", "D"]}'), (20, "Secured", '{"secured": true}'),
                                 (30, "Unsecured", '{"secured": false}'), (9999, "Everything else", "{}")):
        _rule(o, priority, when, _chain(o, name))
    pid = _win(o)
    credit = _to(o, pid, "board_approval")
    w.q("UPDATE catalog.product SET code = %s WHERE id = %s", product, w.product)
    w.q("UPDATE marketplace.request SET params = params || %s::jsonb, ficium_risk_tier = NULL, metadata = metadata || %s::jsonb "
        "WHERE id = %s", json.dumps(says), json.dumps({"risk_tier": tier} if tier else {}), w.request)

    sim = _ok(o.as_(w.maker).http.post("/approval-engine/doa-rules/simulate", json={
        "entity_type": "facility", "amount": 1000000, "risk_tier": tier, "secured": goes_to == "Secured" or product == "home_loan"}))
    assert sim["template"]["name"] == goes_to
    _ok(o.http.post(f"/pipelines/{pid}/stages/{credit['id']}/advance", json={}))
    chain, seen = w.q("SELECT t.name, i.entity_snapshot FROM institution.approval_instance i "
                      "JOIN institution.approval_template t ON t.id = i.template_id WHERE i.entity_id = %s", pid)
    assert chain == goes_to
    assert seen["risk_tier"] == tier, "the approver is told what is known, not what was assumed"
    assert seen["currency"] == "MUR" and isinstance(seen["secured"], bool)


@pytest.mark.parametrize("entity_type", ["facility", "offer_letter"])
def test_figures_typed_in_never_decide_who_approves_a_deal(o: Flow, entity_type: str) -> None:
    _rule(o, 9999, "{}", _chain(o, "Light", entity_type=entity_type), entity_type)
    pid = _win(o)
    r = o.as_(o.w.maker).http.post("/approval-engine/route", json={
        "entity_type": entity_type, "entity_id": pid, "params": {"entity_type": entity_type, "amount": 1}})
    _refused(r, 422, "from the deal itself")
    assert o.w.q("SELECT count(*) FROM institution.approval_instance") == 0


# ── 2. Who may act on a deal ─────────────────────────────────────────────────

READS = ["/pipelines", "/pipelines/{deal}", "/pipelines/{deal}/documents", "/pipelines/{deal}/documents/{doc}/file",
         "/pipelines/{deal}/booking", "/pipelines/{deal}/booking/requirements", "/marketplace/bids/{bid}/reveal",
         "/marketplace/requests/{request}/identity", "/institution/doc-templates/generations?entity_id={deal}",
         "/institution/doc-templates/generations/{doc}/download"]
WRITES = [
    ("post", "/pipelines/{deal}/stages/{stage}/advance", {}),
    ("post", "/pipelines/{deal}/stages/{stage}/approve", {}),
    ("post", "/pipelines/{deal}/close", {"outcome": "declined", "reason": "just because"}),
    ("post", "/pipelines/{deal}/credit-decision", {"outcome": "approved", "external_reference": "X"}),
    ("post", "/pipelines/{deal}/documents/{doc}/upload-url", {"mime_type": "application/pdf", "file_size": 9}),
    ("post", "/pipelines/{deal}/documents/{doc}/receive", {"storage_path": "x", "file_name": "x"}),
    ("post", "/pipelines/{deal}/documents/{doc}/verify", {}),
    ("post", "/pipelines/{deal}/documents/{doc}/reject", {"note": "no"}),
    ("post", "/pipelines/{deal}/documents/{doc}/waive", {"note": "not needed"}),
    ("post", "/pipelines/{deal}/booking", {"core_reference": "L1", "booked_on": "2026-12-23", "disbursed_amount": 1}),
    ("put", "/pipelines/{deal}/booking", {"core_reference": "L1", "booked_on": "2026-12-23", "disbursed_amount": 1}),
    ("post", "/pipelines/{deal}/booking/closure", {"closed_on": "2026-12-23", "reason": "repaid"}),
    ("post", "/institution/doc-templates/{doc}/generate", {"entity_type": "loan_pipeline", "entity_id": "{deal}"}),
    ("post", "/institution/deals/{deal}/send-offer", {"template_id": "{doc}"}),
    ("post", "/esign/envelopes", {"entity_type": "custom", "entity_id": "{deal}", "title": "T", "document_path": "x"}),
]


@pytest.fixture
def ids(o: Flow) -> dict[str, str]:
    deal = _win(o)
    q = o.w.q
    return {"deal": deal, "request": o.w.request, "stage": _stage(o, deal)["id"],
            "bid": q("SELECT bid_id::text FROM marketplace.loan_pipeline WHERE id = %s", deal),
            "doc": q("SELECT id::text FROM marketplace.deal_document WHERE pipeline_id = %s LIMIT 1", deal)}


def _state(o: Flow, deal: str) -> Any:
    return o.w.q("SELECT (SELECT to_jsonb(l) FROM marketplace.loan_pipeline l WHERE l.id = %s), "
                 "(SELECT jsonb_agg(to_jsonb(s) ORDER BY s.id) FROM marketplace.pipeline_stage_instance s), "
                 "(SELECT jsonb_agg(to_jsonb(x) ORDER BY x.id) FROM marketplace.deal_document x), "
                 "(SELECT count(*) FROM marketplace.credit_decision), (SELECT count(*) FROM marketplace.loan_booking)", deal)


def _call(o: Flow, ids: dict[str, str], method: str, path: str, body: Any = None) -> Any:
    fill = {k: (v.format(**ids) if isinstance(v, str) else v) for k, v in (body or {}).items()}
    kw = {} if method == "get" else {"json": fill}
    return getattr(o.http, method)(path.format(**ids), **kw)


def test_a_login_without_deals_reads_and_changes_nothing(o: Flow, ids: dict[str, str]) -> None:
    _access(o, outsider=["inst:dashboard", "inst:team"])
    before = _state(o, ids["deal"])
    o.as_(o.w.outsider)
    for path in READS:
        _refused(_call(o, ids, "get", path), 403, "You need access to")
    for method, path, body in WRITES:
        assert _call(o, ids, method, path, body).status_code == 403, path
    assert _state(o, ids["deal"]) == before


def test_a_view_only_member_reads_and_changes_nothing(o: Flow, ids: dict[str, str]) -> None:
    _access(o, outsider=[DEALS, CREDIT, SIGN, LETTERS, "inst:booking", "inst:bids"])
    o.w.q("UPDATE institution.member SET member_role = 'viewer' WHERE id = %s", o.w.outsider)
    before = _state(o, ids["deal"])
    o.as_(o.w.outsider)
    for path in READS:      # 404: nothing uploaded, booked or generated yet, and that is what they are told
        assert _call(o, ids, "get", path).status_code in (200, 404), path
    for method, path, body in WRITES:
        _refused(_call(o, ids, method, path, body), 403, "view only")
    assert _state(o, ids["deal"]) == before


def test_each_access_opens_its_own_part(o: Flow, ids: dict[str, str]) -> None:
    _access(o, outsider=[LETTERS])
    http = o.as_(o.w.outsider).http
    assert [x["id"] for x in _ok(http.get("/pipelines"))] == [ids["deal"]], "to choose the deal a letter is for"
    assert http.get(f"/pipelines/{ids['deal']}").status_code == 403
    _access(o, outsider=["inst:booking"])
    http = o.as_(o.w.outsider).http
    assert "requires" in _ok(http.get(f"/pipelines/{ids['deal']}/booking/requirements"))
    assert http.get("/pipelines").status_code == 403


class _Directory:
    """Keycloak, in memory."""

    def __init__(self) -> None:
        self.uid = str(uuid.uuid4())

    def create_user(self, *_: Any) -> tuple[str, bool]:
        return self.uid, True

    def send_setup_email(self, *_: Any, **__: Any) -> None:
        pass


def test_people_a_bank_adds_have_what_their_group_opens_and_no_more(bank: Any, api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    kc = _Directory()
    for name in ("directory", "directory_for"):
        monkeypatch.setattr(approvals, name, lambda *_: kc)
    monkeypatch.setattr(approvals, "realm_of_institution", lambda *_: None)
    group = bank.q("INSERT INTO institution.\"group\" (institution_id, slug, label, module_permissions, created_by) "
                   "SELECT institution_id, 'reading', 'Reading', '{inst:dashboard}', id FROM institution.member WHERE auth_user_id = %s "
                   "RETURNING id::text", bank.uid["ann"])
    sent = _ok(api("ann").post("/approvals/submit", json={
        "action_category": "user.create", "resource_type": "institution_members",
        "payload": {"first_name": "Nia", "last_name": "New", "email": "nia@bank.test", "username": "nia",
                    "custom_group_id": group, "member_role": "viewer"}}))
    _ok(api("bob").post(f"/approvals/{sent['action_id']}/approve", json={}))
    _ok(api("bob").post(f"/approvals/{sent['action_id']}/provision-user"))
    nia = member_context.member_claims({"sub": kc.uid})
    assert nia["user_role"] == "member", "she was an administrator, whatever group the bank chose"
    assert nia["module_permissions"] == ["inst:dashboard"] and nia["member_role"] == "viewer"


# ── 3. The conditions of a credit approval hold the payout ───────────────────

COVER, SALARY = "Life cover in place", "Salary paid into an account with us"


def _conditions(o: Flow, pid: str) -> dict[str, dict[str, Any]]:
    return {x["name"]: x for x in _ok(o.as_(o.w.maker).http.get(f"/pipelines/{pid}/documents")) if x["is_condition"]}


def _upload(o: Flow, pid: str, doc: str) -> Any:
    path = f"{o.w.bank}/deals/{pid}/{doc}/{uuid.uuid4()}.pdf"
    return o.as_(o.w.maker).http.post(f"/pipelines/{pid}/documents/{doc}/receive",
                                      json={"storage_path": path, "file_name": "proof.pdf", "mime_type": "application/pdf", "file_size": 9})


def test_conditions_hold_the_payout_until_each_is_met_or_waived_by_credit(o: Flow) -> None:
    w = o.w
    pid = _win(o)
    _to(o, pid, "board_approval")
    r = _decide(o, pid, "approved_with_conditions", conditions=[COVER, SALARY])
    assert r["deal_status"] == "active"
    asked = _conditions(o, pid)
    assert {(c["stage_label"], c["status"], c["mandatory"], c["provided_by"]) for c in asked.values()} == {
        ("Release of funds", "required", True, "bank")}
    assert asked[COVER]["description"] == "Condition of the credit approval, reference CR-7."

    payout = _to(o, pid, "disbursement")          # every other stage goes on meanwhile
    go = f"/pipelines/{pid}/stages/{payout['id']}/"
    assert (payout["documents_required"], payout["documents_done"]) == (2, 0)
    _refused(o.as_(w.maker).http.post(go + "advance", json={}), 409, f"Open conditions of the credit approval: {COVER}; {SALARY}.")

    waive = f"/pipelines/{pid}/documents/{asked[COVER]['id']}/waive"
    _refused(o.as_(w.checker).http.post(waive, json={"note": "seen"}), 403, "Credit decisions can waive it")
    _ok(o.as_(w.maker).http.post(waive, json={"note": "Cover not needed under 1m"}))
    _refused(o.http.post(go + "advance", json={}), 409, f"Open condition of the credit approval: {SALARY}.")

    proof = f"/pipelines/{pid}/documents/{asked[SALARY]['id']}/verify"
    _ok(_upload(o, pid, asked[SALARY]["id"]))
    _refused(o.http.post(proof, json={}), 403, "Someone other than")
    _ok(o.as_(w.checker).http.post(proof, json={}))
    assert _ok(o.as_(w.maker).http.post(go + "advance", json={}))["status"] == "awaiting_approval"

    # A paper reopened while the stage waits for its second person holds that person too.
    _ok(_upload(o, pid, asked[COVER]["id"]))
    _refused(o.as_(w.checker).http.post(go + "approve", json={}), 409, COVER)
    _ok(o.http.post(f"/pipelines/{pid}/documents/{asked[COVER]['id']}/verify", json={}))
    assert _ok(o.http.post(go + "approve", json={}))["status"] == "completed"


def test_the_banks_own_system_cannot_pay_out_past_a_condition(o: Flow) -> None:
    pid = _win(o)
    _to(o, pid, "board_approval")
    _decide(o, pid, "approved_with_conditions", conditions=[COVER])
    payout = _to(o, pid, "disbursement")

    async def key() -> dict[str, Any]:
        return {"institution_id": o.w.bank, "scopes": ["pipeline:write"], "key_id": None, "auth_method": "api_key"}

    app.dependency_overrides[deps.api_key_claims] = key
    r = o.http.put(f"/v1/pipeline/{pid}/stages/{payout['id']}/advance", json={})
    assert r.status_code == 409 and COVER in r.text, r.text
    o.w.refused(lambda: o.w.q("UPDATE marketplace.loan_pipeline SET status = 'completed' WHERE id = %s", pid), "DEAL_CONDITIONS_OPEN")


def test_a_deal_whose_last_stage_is_the_credit_decision_waits_for_its_conditions(o: Flow) -> None:
    w = o.w
    w.q("DELETE FROM institution.doc_requirement")
    w.q("DELETE FROM institution.pipeline_stage_def a USING institution.pipeline_stage_def c "
        "WHERE c.approval_route AND c.template_id = a.template_id AND a.position > c.position")
    w.q("INSERT INTO institution.webhook (institution_id, label, endpoint_url, event_types, signing_secret, mc_status, active) "
        "VALUES (%s, 'LOS', 'https://los.test/x', '[\"pipeline.stage_changed\"]', 'enc:v1:test', 'approved', true)", w.bank)
    pid = _win(o)
    _to(o, pid, "board_approval")
    assert _decide(o, pid, "approved_with_conditions", conditions=[COVER, SALARY])["deal_status"] == "active"
    status = "SELECT status::text FROM marketplace.loan_pipeline WHERE id = %s"
    done = [_ok(o.as_(w.maker).http.post(f"/pipelines/{pid}/documents/{c['id']}/waive", json={"note": "Met before"}))["deal_completed"]
            for c in _conditions(o, pid).values()]
    assert done == [False, True] and w.q(status, pid) == "completed"
    assert w.q("SELECT count(*) FROM institution.webhook_delivery WHERE (payload ->> 'pipeline_completed')::boolean") == 1


def test_an_approval_without_conditions_still_completes_a_deal(o: Flow) -> None:
    o.w.q("DELETE FROM institution.doc_requirement")
    o.w.q("DELETE FROM institution.pipeline_stage_def a USING institution.pipeline_stage_def c "
          "WHERE c.approval_route AND c.template_id = a.template_id AND a.position > c.position")
    pid = _win(o)
    _to(o, pid, "board_approval")
    assert _decide(o, pid, "approved")["deal_status"] == "completed"


def test_a_condition_stays_with_its_deal(o: Flow) -> None:
    w = o.w
    pid = _win(o)
    _to(o, pid, "board_approval")
    long = "Proof that " + "the shareholders agree, " * 15          # longer than a paper's name
    _decide(o, pid, "approved_with_conditions", conditions=[COVER, long])
    [name] = [n for n in _conditions(o, pid) if n != COVER]
    assert name.endswith("...") and _conditions(o, pid)[name]["description"] == long.strip()

    template = w.q("SELECT template_id::text FROM marketplace.loan_pipeline WHERE id = %s", pid)
    _admins(o, "maker")
    listed = _ok(o.as_(w.maker).http.get(f"/pipelines/templates/{template}/documents"))
    assert listed and COVER not in {x["name"] for x in listed}, "not the workflow's to edit"
    mine = w.q("SELECT id::text FROM institution.doc_requirement WHERE name = %s", COVER)
    _access(o, maker=[DEALS, CREDIT, "inst:settings", "inst:marketplace", "inst:bids"])
    http = o.as_(w.maker).http
    assert http.delete(f"/pipelines/templates/{template}/documents/{mine}").status_code == 404
    assert http.put(f"/pipelines/templates/{template}/documents/{mine}", json={"mandatory": False}).status_code == 404

    told = w.q("SELECT integration.build_deal_documents_payload(%s)", pid)["documents"]
    assert told and COVER not in {x["name"] for x in told}, "the client is not sent the bank's credit conditions"
    w.request = str(uuid.uuid4())
    w.new_request(w.request)
    assert _conditions(o, _win(o)) == {}, "another client's deal on the same workflow"


def test_conditions_recorded_before_this_change_are_caught_up_once(o: Flow) -> None:
    w = o.w
    pid = _win(o)
    credit = _to(o, pid, "board_approval")
    decision = w.q("INSERT INTO marketplace.credit_decision (pipeline_id, institution_id, stage_instance_id, source, outcome, conditions, external_reference) "
                   "VALUES (%s, %s, %s, 'portal', 'approved_with_conditions', '[\"Life cover in place\", \" \"]', 'CR-1') RETURNING id", pid, w.bank, credit["id"])
    assert [w.q("SELECT marketplace.hold_for_conditions(%s)", decision) for _ in range(2)] == [1, 0]
    assert list(_conditions(o, pid)) == [COVER]


# ── 4. Two administrators change who approves credit ─────────────────────────

@pytest.fixture
def a(o: Flow) -> Iterator[Flow]:
    _admins(o, "maker", "checker")
    o.w.q("UPDATE institution.member SET full_name = 'Outsider' WHERE id = %s", o.w.outsider)
    yield o


def _approve(o: Flow, who: str, asked: dict[str, Any]) -> Any:
    return o.as_(getattr(o.w, who)).http.post(f"/approvals/{asked['action_id']}/approve", json={})


def _shown(o: Flow, asked: dict[str, Any]) -> dict[str, tuple[Any, Any]]:
    """What the second administrator reads in the Inbox."""
    [item] = [x for x in _ok(o.as_(o.w.checker).http.get("/approvals/pending")) if x["id"] == asked["action_id"]]
    return {"": (None, item["resource_label"])} | {r["field"]: (r["before"], r["after"]) for r in item["change"]["rows"]}


def _committee(o: Flow, *seated: str, since: int = 30) -> str:
    cid = _ok(o.as_(o.w.maker).http.post("/approval-engine/committees", json={
        "name": "Retail Credit", "quorum_type": "count", "quorum_value": 1}))["id"]
    for who in seated:
        o.w.q("INSERT INTO institution.committee_member (committee_id, member_id, valid_from, created_by) "
              "VALUES (%s, %s, current_date - %s, %s)", cid, o.w.uid[getattr(o.w, who)], since, o.w.uid[o.w.maker])
    return cid


def _seats(o: Flow) -> list[dict[str, Any]]:
    [c] = _ok(o.as_(o.w.maker).http.get("/approval-engine/committees"))
    today = dt.date.today().isoformat()
    return [m for m in c["members"] if not m["valid_to"] or m["valid_to"] >= today]


def _audited(o: Flow, action: str) -> int:
    return o.w.q("SELECT count(*) FROM audit.event WHERE institution_id = %s AND action = %s", o.w.bank, action)


def test_two_administrators_seat_someone_on_a_committee(a: Flow) -> None:
    w = a.w
    cid = _committee(a, "checker")
    seat = {"member_id": w.uid[w.outsider], "role": "chair", "is_voting": True, "valid_from": dt.date.today().isoformat()}
    url = f"/approval-engine/committees/{cid}/members"
    asked = _ok(a.http.post(url, json=seat))
    assert asked["pending"] and asked["status"] == "pending_approval" and len(_seats(a)) == 1
    _refused(a.http.post(url, json=seat), 409, "already waiting for another administrator")

    shown = _shown(a, asked)
    assert shown[""] == (None, "Retail Credit: Outsider") and shown["Role"] == (None, "Chair")
    assert shown["People who vote"] == ("1", "2")

    assert _approve(a, "maker", asked).status_code >= 400, "never your own change"
    assert _approve(a, "outsider", asked).status_code == 403, "administrators only"
    _ok(_approve(a, "checker", asked))
    assert {(m["member_id"], m["role"]) for m in _seats(a)} == {(w.uid[w.checker], "member"), (w.uid[w.outsider], "chair")}
    _refused(a.as_(w.maker).http.post(url, json={**seat, "role": "member"}), 409, "Outsider is already on this committee.")
    assert _audited(a, "approval.committee_created") == _audited(a, "approval.member_add.requested") == _audited(a, "approval.member_add.approved") == 1


@pytest.mark.parametrize("since", [30, 0])
def test_someone_taken_off_a_committee_cannot_vote_that_afternoon(a: Flow, since: int) -> None:
    cid = _committee(a, "checker", "outsider", since=since)
    out = next(m for m in _seats(a) if m["member_id"] == a.w.uid[a.w.outsider])
    url = f"/approval-engine/committees/{cid}/members/{out['id']}"
    asked = _ok(a.http.delete(url))
    assert asked["pending"] and len(_seats(a)) == 2
    assert _shown(a, asked)["People who vote"] == ("2", "1")
    _ok(_approve(a, "checker", asked))
    assert [m["member_id"] for m in _seats(a)] == [a.w.uid[a.w.checker]]
    _refused(a.as_(a.w.maker).http.delete(url), 409, "no longer on the committee")


def test_two_administrators_add_an_approval_rule(a: Flow) -> None:
    w = a.w
    light, full = _chain(a, "One checker"), _chain(a, "Credit committee")
    _rule(a, 9999, "{}", full)
    http = a.as_(w.maker).http
    rule = {"entity_type": "facility", "priority": 10, "conditions": {"amount_max": 1000000, "secured": True, "risk_tiers": ["B", "A"]}, "template_id": light}
    asked = _ok(http.post("/approval-engine/doa-rules", json=rule))
    rules = lambda: [r["priority"] for r in _ok(a.as_(w.maker).http.get("/approval-engine/doa-rules?entity_type=facility"))]  # noqa: E731
    assert asked["pending"] and rules() == [9999]
    shown = _shown(a, asked)
    assert shown["When"] == (None, "amount up to 1,000,000; risk tier A or B; secured") and shown["Goes to"] == (None, "One checker")
    assert shown["Checked before"] == (None, "rule 9999, to Credit committee")
    _ok(_approve(a, "checker", asked))
    assert rules() == [10, 9999]

    http = a.as_(w.maker).http
    _refused(http.post("/approval-engine/doa-rules", json=rule), 409, "Another rule already has priority 10.")
    for change in ({"template_id": _chain(a, "Not live yet", status="draft")}, {"template_id": _chain(a, "For bids", entity_type="bid")}):
        _refused(http.post("/approval-engine/doa-rules", json={**rule, "priority": 11, **change}), 409, "Choose an active approval chain")
    # A condition the evaluator does not know would be ignored, and the rule would cover everything.
    for conditions in ({"amount_mx": 1000000}, {"risk_tiers": ["E"]}, {"amount_min": 5, "amount_max": 1}):
        assert http.post("/approval-engine/doa-rules", json={**rule, "priority": 12, "conditions": conditions}).status_code == 422


def test_what_changed_while_a_request_waited_is_checked_again(a: Flow) -> None:
    chain = _chain(a, "One checker")
    asked = _ok(a.as_(a.w.maker).http.post("/approval-engine/doa-rules", json={"entity_type": "facility", "priority": 10, "template_id": chain}))
    _rule(a, 10, "{}", chain)
    _refused(_approve(a, "checker", asked), 409, "Another rule already has priority 10.")
    _ok(a.http.post(f"/approvals/{asked['action_id']}/reject", json={"note": "Taken"}))


def test_two_administrators_let_someone_decide_for_a_colleague(a: Flow) -> None:
    w = a.w
    start = dt.datetime.now(dt.UTC)
    cover = {"from_member": w.uid[w.checker], "to_member": w.uid[w.outsider], "reason": "Annual leave",
             "valid_from": start.isoformat(), "valid_to": (start + dt.timedelta(days=5)).isoformat()}
    http = a.as_(w.maker).http
    asked = _ok(http.post("/approval-engine/delegations", json=cover))
    assert asked["pending"] and _ok(http.get("/approval-engine/delegations")) == []
    shown = _shown(a, asked)
    assert (shown["Decides"], shown["For"], shown["Reason"]) == ((None, "Outsider"), (None, "Checker"), (None, "Annual leave"))
    _ok(_approve(a, "checker", asked))
    [live] = _ok(a.as_(w.maker).http.get("/approval-engine/delegations"))
    assert live["approved_by"] == w.uid[w.checker], "the second person, not the one who asked"

    gone = {**cover, "valid_from": "2026-01-01T00:00:00Z", "valid_to": "2026-02-01T00:00:00Z"}
    _refused(a.http.post("/approval-engine/delegations", json=gone), 409, "over before it starts")
    # Ending cover only takes a right away: one administrator, at once, on the record.
    _ok(a.http.delete(f"/approval-engine/delegations/{live['id']}"))
    assert w.q("SELECT valid_to <= clock_timestamp() FROM institution.approval_delegation") and _audited(a, "approval.cover_ended") == 1


def test_a_bank_can_switch_the_second_person_off(a: Flow) -> None:
    w = a.w
    cid = _committee(a)
    w.four_eyes("approval.member_add", False)
    done = _ok(a.as_(w.maker).http.post(f"/approval-engine/committees/{cid}/members", json={"member_id": w.uid[w.outsider]}))
    assert done["status"] == "executed" and not done["pending"] and len(_seats(a)) == 1
    assert _audited(a, "approval.member_add.executed_single_control") == 1


def test_there_is_no_other_way_to_change_who_approves(a: Flow) -> None:
    w = a.w
    cid = _committee(a, "checker")
    chain = _chain(a, "One checker")
    r = a.as_(w.maker).http.post("/approvals/submit", json={"action_category": "approval.rule_add", "resource_type": "doa_rule",
                                                            "payload": {"priority": 1, "entity_type": "facility", "template_id": chain}})
    _refused(r, 422, "/approval-engine")
    assert a.as_(w.outsider).http.post("/approval-engine/doa-rules", json={"entity_type": "facility", "priority": 1, "template_id": chain}).status_code == 403
    w.as_member(w.outsider)
    w.refused(lambda: w.q("SELECT governance.submit('approval.member_end', 'approval_committee', NULL, %s::jsonb)", f'{{"committee_id": "{cid}"}}'),
              "Only an administrator can change who approves credit")
    for sql in ("INSERT INTO institution.doa_rule (institution_id, entity_type, priority, template_id, created_by) VALUES (:b, 'facility', 1, :t, :u)",
                "UPDATE institution.committee_member SET is_voting = false", "DELETE FROM institution.committee_member",
                "INSERT INTO institution.approval_delegation (institution_id, from_member, to_member, reason, valid_from, valid_to, approved_by) "
                "VALUES (:b, :u, :t, 'x', now(), now() + interval '1 day', :u)"):
        with a.role("authenticated", a.claims(w.maker)) as s, pytest.raises(DBAPIError, match="permission denied"), s.begin_nested():
            s.execute(text(sql), {"b": w.bank, "t": chain, "u": w.uid[w.maker]})


# ── 5. The offer letter and a credit decision made in the bank's own system ──

@pytest.fixture
def send(o: Flow, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Send the deal's letter for signature. Storage and email are not here."""
    monkeypatch.setattr(esign, "_storage_download", AsyncMock(return_value=b"%PDF"))
    monkeypatch.setattr(esign, "_send_email", AsyncMock())
    _access(o, maker=[DEALS, CREDIT, SIGN, "inst:marketplace", "inst:bids"])
    return lambda pid: o.as_(o.w.maker).http.post("/esign/envelopes", json={
        "entity_type": "offer_letter", "entity_id": pid, "title": "Facility letter", "document_path": "x.pdf",
        "borrower_name": "A B", "borrower_email": "a@b.test", "countersigner_name": "C", "countersigner_email": "c@bank.test",
        "countersigner_ref": o.w.checker})


def test_the_banks_own_credit_decision_lets_the_offer_letter_out(o: Flow, send: Any) -> None:
    w = o.w
    pid = _win(o)
    _to(o, pid, "board_approval")
    approval = lambda: _ok(o.as_(w.maker).http.get(f"/institution/deals/{pid}/offer-readiness"))["approval"]  # noqa: E731
    assert approval()["state"] == "none"
    _refused(send(pid), 409, "no credit decision yet. Record it on the deal's credit stage")
    _decide(o, pid, "referred_back", reason="Payslips are missing")
    _refused(send(pid), 409, 'referred back, reference CR-7: "Payslips are missing"')

    decision = _decide(o, pid, "approved_with_conditions", conditions=[COVER])
    w.q("UPDATE marketplace.credit_decision SET created_at = now() + interval '1 second' WHERE id = %s", decision["id"])  # one transaction here
    assert approval()["state"] == "approved"
    env = _ok(send(pid))["envelope_id"]
    kept = w.q("SELECT credit_decision_id::text, approval_instance_id, status FROM institution.esign_envelope WHERE id = %s", env)
    assert list(kept) == [decision["id"], None, "sent"], "the envelope says which decision let it out"


def test_nothing_is_sent_for_a_deal_that_fell_through(o: Flow, send: Any) -> None:
    pid = _win(o)
    _to(o, pid, "board_approval")
    _decide(o, pid, "approved")
    _ok(o.http.post(f"/pipelines/{pid}/close", json={"outcome": "withdrawn", "reason": "The client changed their mind"}))
    _refused(send(pid), 409, "This deal is withdrawn")
    o.w.refused(lambda: o.w.q("SELECT private.esign_create_envelope(%s, 'offer_letter', %s, NULL, 't', 'p', 'h', now() + interval '1 day', %s, '[]')",
                              o.w.bank, pid, o.w.uid[o.w.maker]), "ESIGN_APPROVAL_NOT_GRANTED")


def test_an_approval_in_ficium_still_opens_it(o: Flow, send: Any) -> None:
    w = o.w
    w.q("UPDATE institution.pipeline_stage_def SET decision_source = 'internal'")
    w.q("UPDATE institution.member SET member_role = 'checker' WHERE id = %s", w.checker)
    _rule(o, 9999, "{}", _chain(o, "One checker"))
    pid = _win(o)
    credit = _to(o, pid, "board_approval")
    _refused(send(pid), 409, "Submit it for credit approval")
    _ok(o.http.post(f"/pipelines/{pid}/stages/{credit['id']}/advance", json={}))
    _refused(send(pid), 409, "Waiting for credit approval")
    [vote] = _ok(o.as_(w.checker).http.get("/approval-engine/inbox"))
    _ok(o.http.post(f"/approval-engine/instances/{vote['instance_id']}/actions", json={"stage_instance_id": vote["stage_instance_id"], "action": "approve"}))
    env = _ok(send(pid))["envelope_id"]
    assert list(w.q("SELECT approval_instance_id::text, credit_decision_id FROM institution.esign_envelope WHERE id = %s", env)) == [vote["instance_id"], None]
