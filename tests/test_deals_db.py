# ruff: noqa: E501 — SQL reads better on one line
"""Deals on a real database: a bank is ready from the moment a product is on, and a won
offer runs from documents to payout. Same harness as test_bid_flow_db (nothing is kept)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app import deps
from app.api import approval_engine, deal_documents, pipeline, pipeline_templates
from tests.test_bid_flow_db import Flow, f  # noqa: F401
from tests.test_bid_rules_db import DSN

pytestmark = pytest.mark.skipif(not DSN, reason="BID_RULES_DSN not set")


@pytest.fixture
def d(f: Flow, monkeypatch: pytest.MonkeyPatch) -> Flow:  # noqa: F811
    from app.api import bids

    for m in (approval_engine, pipeline, pipeline_templates, deal_documents, deps):
        monkeypatch.setattr(m, "service_session", bids.service_session)
    monkeypatch.setattr(deps, "_modules_cache", {})
    # The World seeds with triggers off; switch the product off and on, as staff would.
    f.w.q("UPDATE institution.product_config SET enabled = false")
    f.w.q("UPDATE institution.product_config SET enabled = true")
    return f


def _license(f: Flow, until: str = "NULL") -> None:  # noqa: F811
    f.w.q("INSERT INTO entitlements.institution_entitlement (institution_id, module_code, valid_from, valid_to) "
          f"VALUES (%s, 'DEALS', now() - interval '2 days', {until})", f.w.bank)


def _win(f: Flow) -> str:  # noqa: F811
    bid = f.w.place()
    f.w.accept(bid)
    return str(f.w.q("SELECT id FROM marketplace.loan_pipeline WHERE bid_id = %s", bid))


def test_switching_a_product_on_gives_a_standard_workflow_once(d: Flow) -> None:
    w = d.w
    count = "SELECT count(*) FROM institution.pipeline_template WHERE institution_id = %s"
    assert w.q(count, w.bank) == 1
    assert w.q("SELECT count(*) FROM institution.pipeline_stage_def WHERE institution_id = %s", w.bank) == 6
    # A bank's own choice is never replaced, even a workflow it switched off.
    w.q("UPDATE institution.pipeline_template SET is_active = false WHERE institution_id = %s", w.bank)
    w.q("UPDATE institution.product_config SET enabled = true")
    assert w.q(count, w.bank) == 1
    # Licensed for deals with no workflow in use: told while pricing, not at approval.
    _license(d)
    d.w.refused(lambda: w.submit(w.payload()), "no deal workflow for Home Loan")


@pytest.mark.parametrize(("pricing", "stages"), [("instalment_loan", 4), ("revolving", 4), ("pays_customer", 3)])
def test_every_kind_of_product_has_a_standard_workflow(d: Flow, pricing: str, stages: int) -> None:
    w, pid = d.w, str(uuid.uuid4())
    w.q("INSERT INTO catalog.product (id, family_id, code, label, pricing) "
        "SELECT %s, family_id, 'test_kind', 'Test Kind', %s FROM catalog.product LIMIT 1", pid, pricing)
    w.q("INSERT INTO institution.product_config (institution_id, product_id) VALUES (%s, %s)", w.bank, pid)
    assert w.q("SELECT count(*) FROM institution.pipeline_stage_def s JOIN institution.pipeline_template t "
               "ON t.id = s.template_id WHERE t.product_code = 'test_kind'") == stages


def test_a_bank_user_gets_into_the_portal(d: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    # GET /institutions/me decides whether anyone gets past sign-in. It runs as the bank user,
    # who may not call institution.licensed_modules: since db/115 it answered 500 to everybody.
    from app.core import db

    monkeypatch.setattr(db, "tenant_session", lambda claims: d.role("authenticated", claims))
    _license(d)
    r = d.as_(d.w.maker).http.get("/institutions/me")
    assert r.status_code == 200, r.text
    assert "pipeline" in r.json()["modules"]


def test_licence_dates_are_respected(d: Flow) -> None:
    w = d.w
    assert _win(d) == "None", "not licensed: the offer is won, no deal is opened"
    _license(d, "now() - interval '1 day'")
    assert "pipeline" not in w.q("SELECT institution.licensed_modules(%s)", w.bank)
    w.as_member(w.maker)
    assert w.q("SELECT institution.has_module('pipeline')") is False
    w.q("UPDATE entitlements.institution_entitlement SET valid_to = NULL")
    assert "pipeline" in w.q("SELECT institution.licensed_modules(%s)", w.bank)
    assert w.q("SELECT institution.has_module('pipeline')") is True


def _credit_approval_in_the_portal(w: Any) -> None:
    """Credit is decided by one checker in Ficium, not in the bank's own system."""
    w.q("UPDATE institution.pipeline_stage_def SET decision_source = 'internal'")
    w.q("UPDATE institution.member SET member_role = 'checker' WHERE id = %s", w.checker)
    chain = w.q("INSERT INTO institution.approval_template (institution_id, name, entity_type, status, created_by) "
                "VALUES (%s, 'Credit', 'facility', 'active', %s) RETURNING id", w.bank, w.uid[w.maker])
    w.q("INSERT INTO institution.approval_stage_def (template_id, seq, name, stage_type, approver_role, on_sla_breach) "
        "VALUES (%s, 1, 'Credit approval', 'single', 'checker', 'notify')", chain)
    w.q("INSERT INTO institution.doa_rule (institution_id, entity_type, priority, conditions, template_id, created_by) "
        "VALUES (%s, 'facility', 9999, '{}', %s, %s)", w.bank, chain, w.uid[w.maker])


@pytest.mark.parametrize("credit", ["in the bank's system", "in the portal"])
def test_a_won_home_loan_runs_to_payout(d: Flow, credit: str) -> None:
    w = d.w
    _license(d)
    if credit == "in the portal":
        _credit_approval_in_the_portal(w)
    for m, mods in ((w.maker, ["inst:pipeline", "inst:marketplace", "inst:bids", "inst:approvals"]),
                    (w.checker, ["inst:pipeline", "inst:bid_approval"])):
        w.q('UPDATE institution."group" g SET module_permissions = %s FROM institution.member m '
            "WHERE m.id = %s AND g.id = m.custom_group_id", mods, m)
        d.modules[m] = mods
    pid = _win(d)

    def deal() -> dict[str, Any]:
        r = d.as_(w.maker).http.get(f"/pipelines/{pid}")
        assert r.status_code == 200, r.text
        return r.json()

    w.q("INSERT INTO institution.webhook (institution_id, label, endpoint_url, event_types, signing_secret, mc_status, active) "
        "VALUES (%s, 'LOS', 'https://los.test/x', '[\"pipeline.stage_changed\", \"deal.credit_decided\"]', 'enc:v1:test', 'approved', true)", w.bank)
    first = deal()
    due = [s["sla_due_at"] for s in first["stages"]]
    assert due == sorted(due) and len(set(due)) == 6, "each stage is planned after the one before"
    assert first["stages"][0]["documents_required"] == 6

    for n in range(6):
        s = deal()["stages"][n]
        assert s["status"] == "active"
        # Later than planned: the deadline must count from now, not from the acceptance.
        assert w.q("SELECT sla_due_at = now() + make_interval(hours => %s) FROM marketplace.pipeline_stage_instance WHERE id = %s",
                   s["sla_hours"], s["id"])
        go = f"/pipelines/{pid}/stages/{s['id']}/advance"
        if s["documents_required"]:
            blocked = d.as_(w.maker).http.post(go, json={})
            assert blocked.status_code == 409 and "not verified" in blocked.json()["detail"]
            w.q("UPDATE marketplace.deal_document dd SET status = 'verified' FROM institution.doc_requirement r "
                "WHERE r.id = dd.requirement_id AND r.stage_def_id = "
                "(SELECT stage_def_id FROM marketplace.pipeline_stage_instance WHERE id = %s)", s["id"])
        if s["approval_route"] and credit == "in the portal":
            sent = d.as_(w.maker).http.post(go, json={})
            assert sent.status_code == 200 and sent.json()["status"] == "awaiting_approval", sent.text
            [vote] = d.as_(w.checker).http.get("/approval-engine/inbox").json()
            r = d.http.post(f"/approval-engine/instances/{vote['instance_id']}/actions",
                            json={"stage_instance_id": vote["stage_instance_id"], "action": "approve"})
            assert r.status_code == 200, r.text
            continue
        if s["approval_route"]:
            r = d.as_(w.maker).http.post(f"/pipelines/{pid}/credit-decision",
                                         json={"outcome": "approved", "external_reference": "CR-2026-1"})
            assert r.status_code in (200, 201), r.text
            continue
        r = d.as_(w.maker).http.post(go, json={})
        assert r.status_code == 200, r.text
        if s["requires_maker_checker"]:
            assert r.json()["status"] == "awaiting_approval"
            assert d.http.post(go.replace("advance", "approve"), json={}).status_code == 403, "not your own work"
            r = d.as_(w.checker).http.post(go.replace("advance", "approve"), json={})
            assert r.status_code == 200, r.text
    assert deal()["status"] == "completed"
    # The bank's systems hear of every move made in the portal, not only of their own.
    heard = w.q("SELECT jsonb_object_agg(k, n) FROM (SELECT coalesce(payload ->> 'new_status', event_type) k, count(*) n "
                "FROM institution.webhook_delivery GROUP BY 1) x")
    two_person = sum(1 for s in first["stages"] if s["requires_maker_checker"] and not s["approval_route"])
    assert heard == ({"completed": 6, "awaiting_approval": two_person + 1} if credit == "in the portal"
                     else {"completed": 5, "awaiting_approval": two_person, "deal.credit_decided": 1})


def test_the_first_event_lets_a_banks_system_work_the_deal(d: Flow) -> None:
    from app.core.acceptance_effects import after_acceptance

    w = d.w
    _license(d)
    w.q("INSERT INTO institution.webhook (institution_id, label, endpoint_url, event_types, signing_secret, mc_status, active) "
        "VALUES (%s, 'LOS', 'https://los.test/x', '[\"bid.accepted\"]', 'enc:v1:test', 'approved', true)", w.bank)
    w.q("DELETE FROM institution.doc_requirement")
    bid = str(w.place())
    result = w.accept(bid)
    with d.role("portal_service", None) as s:
        after_acceptance(s, result, w.request, bid)
        s.commit()
    event = w.q("SELECT payload FROM institution.webhook_delivery")
    assert event["bid_id"] == bid and event["deal_rate"] == result["rate"]
    d.http.app.dependency_overrides[deps.api_key_claims] = lambda: {  # type: ignore[attr-defined]
        "institution_id": w.bank, "scopes": ["pipeline:write"], "key_id": "k"}
    moved = d.http.put(f"/v1/pipeline/{event['loan_id']}/stages/{event['stage_id']}/advance", json={"note": "Checked"})
    assert moved.status_code == 200, moved.text
    assert moved.json()["status"] in ("completed", "awaiting_approval")


def test_an_admin_can_edit_the_workflow(d: Flow) -> None:
    w = d.w
    _license(d)
    plain = d.claims
    d.claims = lambda m: {**plain(m), "user_role": "institution_admin"}  # type: ignore[method-assign]
    http = d.as_(w.maker).http
    t = http.get("/pipelines/templates").json()[0]
    url = f"/pipelines/templates/{t['id']}/stages"
    added = http.post(url, json={"stage_key": "custom", "label": "Site visit", "sla_hours": 24})
    assert added.status_code == 201, added.text
    second = http.get(f"/pipelines/templates/{t['id']}").json()["stages"][1]["id"]
    assert http.delete(f"{url}/{second}").status_code == 204
    left = http.get(f"/pipelines/templates/{t['id']}").json()["stages"]
    assert [s["position"] for s in left] == [1, 2, 3, 4, 5, 6] and left[-1]["label"] == "Site visit"
    _win(d)
    used = http.delete(f"{url}/{left[0]['id']}")
    assert used.status_code == 409 and "Deals already use this stage" in used.json()["detail"]
