# ruff: noqa: E501, F811 — SQL reads better on one line; `a` is the shared fixture
"""A bank with its departments (db/150), set up the way a bank does it: asked by one administrator and
approved by another. Shared by the tests of new requests, deal steps, passing cases on and credit.

maker and checker are its administrators. Head leads; Rita, Ravi, Sam and Office do the work; Cara checks."""
from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from app import deps, maintenance
from app.api import (
    approval_engine,
    autobid,
    client_tiers,
    deal_documents,
    deal_report,
    departments,
    marketplace,
    members,
    notifications,
    pipeline,
    pipeline_templates,
    work,
)
from app.core import autobid_engine as eng
from app.core import entitlements, offer_gate
from tests.test_bid_flow_db import Flow, _terms
from tests.test_origination_controls_db import _approve, _ok

URL, WORK, FLOWS = "/institution/departments", "/institution/work", "/pipelines/templates"
OFFERS = ["inst:bids", "inst:marketplace", "inst:pipeline"]
DEALS_ONLY = ["inst:pipeline"]
PEOPLE = ("head", "rita", "ravi", "sam", "cara", "office")
RICH = {"gross_monthly_income": 300000}


@pytest.fixture
def t(a: Flow, monkeypatch: pytest.MonkeyPatch) -> Flow:
    """Everybody is in the bank, and nobody is in a department yet. The add-on that shares out work is on."""
    from app.api import bids

    for m in (approval_engine, autobid, client_tiers, deal_documents, deal_report, departments, deps, eng, maintenance, marketplace, members, notifications, offer_gate, pipeline, pipeline_templates, work):
        monkeypatch.setattr(m, "service_session", bids.service_session)
    monkeypatch.setattr(entitlements, "resolve_entitlement", lambda iid, module: None)
    w = a.w
    w.q("DELETE FROM institution.department WHERE institution_id = %s", w.bank)
    w.q("UPDATE institution.member SET active = false WHERE id = %s", w.outsider)
    w.q("SET session_replication_role = replica")
    for name in PEOPLE:
        who = str(uuid.uuid4())
        setattr(w, name, who)
        w.uid[who] = str(uuid.uuid4())
        w.q("INSERT INTO institution.member (id, institution_id, auth_user_id, email, full_name) VALUES (%s, %s, %s, %s, %s)", who, w.bank, w.uid[who], f"{name}@bank.test", name.capitalize())
    w.q("SET session_replication_role = origin")
    add_on(a)
    return a


def add_on(t: Flow, status: str = "active") -> None:
    """The bank's package shares out work, or not any more."""
    t.w.q("RESET ROLE")
    t.w.q("INSERT INTO entitlements.institution_entitlement (institution_id, module_code, status) VALUES (%s, 'DEPARTMENTS', %s) "
          "ON CONFLICT (institution_id, module_code) DO UPDATE SET status = excluded.status", t.w.bank, status)
    deps._modules_cache.clear()


def dept(t: Flow, key: str, name: str, *, opens: list[str] = OFFERS, head: str = "", checks: str = "", works: str = "", looks: str = "", **over: Any) -> dict[str, Any]:
    """One department as the screen sends it. Its people by name: works="rita ravi"."""
    people = [{"id": getattr(t.w, who), "role": role} for role, names in (("head", head), ("checks", checks), ("works", works), ("looks", looks)) for who in names.split()]
    return {"key": key, "name": name, "about": "", "opens": opens, "products": None, "people": people,
            "give": "turn", "see": "department", "offer": "anyone", "tell": "owner", "auto": True, "late": None, **over}


def asks(t: Flow, *save: dict[str, Any], remove: tuple[dict[str, Any], ...] = (), who: str = "maker", **more: Any) -> Any:
    return t.as_(getattr(t.w, who)).http.put(URL, json={"save": list(save), "remove": list(remove), **more})


def both(t: Flow, asked: Any) -> dict[str, Any]:
    """The second administrator says yes."""
    said: dict[str, Any] = _ok(asked)
    _ok(_approve(t, "checker", said))
    t.w.q("RESET ROLE")
    return said


def set_up(t: Flow, *save: dict[str, Any], **more: Any) -> dict[str, Any]:
    return both(t, asks(t, *save, **more))


def selling(t: Flow, private: dict[str, Any] | None = None, retail: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Private banking: Rita and Ravi, led by Head. Retail: Sam, checked by Cara. Office only works on deals."""
    return [dept(t, "private", "Private banking", **{"head": "head", "works": "rita ravi", **(private or {})}),
            dept(t, "retail", "Retail", **{"checks": "cara", "works": "sam", **(retail or {})}),
            dept(t, "office", "Back office", opens=DEALS_ONLY, works="office", see="bank")]


def _c(field: str, op: str, value: Any) -> dict[str, Any]:
    return {"field": field, "op": op, "value": value}


def rules(**over: Any) -> dict[str, Any]:
    """Incomes from 150,000 go to Private banking and the rest to Retail. Administrators see a case only through a department."""
    return {"requests": {"rules": [{"department": "private", "when": [_c("gross_monthly_income", "gte", 150000)]}], "default": "retail", "hours": False},
            "holders": True, "admins": False, **over}


def send(t: Flow, policy: dict[str, Any]) -> dict[str, Any]:
    return both(t, t.as_(t.w.maker).http.put(WORK, json={"policy": policy}))


def live(t: Flow, private: dict[str, Any] | None = None, **over: Any) -> None:
    """Both departments, and new requests sent to them."""
    set_up(t, *selling(t, private))
    send(t, rules(**over))


def _new(t: Flow, **facts: Any) -> str:
    """A request that arrives now."""
    w, rid = t.w, str(uuid.uuid4())
    w.q("RESET ROLE")
    w.q("""INSERT INTO marketplace.request (id, consumer_id, consumer_ref, product_id, country, currency, amount, term_months, params, metadata, status,
             bid_window_opens_at, bid_window_closes_at, idempotency_key, source)
           VALUES (%s, %s, 'C-9', %s, 'MU', 'MUR', 2000000, 240, '{}', %s, 'bidding', now() - interval '1 minute', now() + interval '5 days', %s, 'app')""",
        rid, w.consumer, w.product, json.dumps(facts), rid)
    return rid


def _where(t: Flow, rid: str) -> tuple[str, str | None]:
    """(department, the name of who has it)"""
    t.w.q("RESET ROLE")
    key, who = t.w.q("SELECT q.section_key, m.full_name FROM marketplace.request_section q LEFT JOIN institution.member m ON m.id = q.owner_id WHERE q.request_id = %s AND q.institution_id = %s", rid, t.w.bank)
    return key, who


def _row(t: Flow, who: str, rid: str) -> dict[str, Any] | None:
    return next((r for r in _ok(t.as_(getattr(t.w, who)).http.get("/marketplace/requests")) if str(r["id"]) == rid), None)


def _sees(t: Flow, who: str) -> set[str]:
    return {str(r["id"]) for r in _ok(t.as_(getattr(t.w, who)).http.get("/marketplace/requests"))}


def _step(t: Flow, who: str, rid: str, what: str, **more: Any) -> Any:
    return t.as_(getattr(t.w, who)).http.post(f"{URL}/requests/{rid}", json={"what": what, **more})


def _notices(t: Flow, who: str) -> list[str]:
    return [n["title"] for n in _ok(t.as_(getattr(t.w, who)).http.get("/notifications"))]


def _offer(t: Flow, who: str, rid: str) -> Any:
    return t.as_(getattr(t.w, who)).http.post("/marketplace/bids", json={**_terms(t), "request_id": rid})


def won(t: Flow, who: str, rid: str | None = None) -> str:
    """This person's offer, accepted: the deal."""
    w = t.w
    w.q("RESET ROLE")
    w.four_eyes("bid.submit", False)
    action = w.submit(w.payload(request_id=rid or w.request), member=getattr(w, who))
    bid = w.q("SELECT id FROM marketplace.bid WHERE via_action_id = %s", action)
    was, w.request = w.request, rid or w.request
    w.accept(bid)
    w.request = was
    return str(w.q("SELECT id FROM marketplace.loan_pipeline WHERE bid_id = %s", bid))


def chain(t: Flow, name: str, *stages: str, **more: Any) -> str:
    """A credit approval chain in force. stages: department, role, department, role: each signed by one person."""
    w = t.w
    w.q("RESET ROLE")
    tid = str(w.q("INSERT INTO institution.approval_template (institution_id, name, entity_type, status, created_by) VALUES (%s, %s, 'facility', 'active', %s) RETURNING id::text", w.bank, name, w.uid[w.maker]))
    for n, (department, role) in enumerate(zip(stages[::2], stages[1::2], strict=True), 1):
        w.q("INSERT INTO institution.approval_stage_def (template_id, seq, name, stage_type, department_key, department_role, sla_hours) VALUES (%s, %s, %s, 'single', %s, %s, %s)",
            tid, n, f"Step {n}", department, role, more.get("sla_hours"))
    return tid
