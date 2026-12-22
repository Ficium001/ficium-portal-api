"""Institution chat through the contract (1.9.1, 1.12): the API layer.

Templates and rendering come from the contract; rules and threads live on this side; no
borrower-database access. What the database decides is in tests/test_chat_rules_db.py."""

from __future__ import annotations

import inspect
import os
from contextlib import contextmanager
from types import SimpleNamespace as NS
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")

from app.api import request_chat as rc  # noqa: E402
from app.core import live  # noqa: E402
from app.deps import current_claims, tenant_conn  # noqa: E402
from app.main import app  # noqa: E402

RID = "00000000-0000-4000-8000-000000000001"
INST = "00000000-0000-4000-8000-000000000060"
ROW = {
    "id": "m1",
    "request_id": RID,
    "sender_side": "institution",
    "body": "x",
    "kind": "structured",
    "template_code": "a.rate_final",
    "params": {},
    "created_at": "2026-10-18T09:00:00Z",
    "member_id": "subject-1",
    "sender_name": None,
}
OPEN = {
    "is_open": True,
    "is_winner": False,
    "closed_reason": None,
    "disclosed": False,
    "currency": "MUR",
}


class _R:
    def __init__(self, row: Any = None, rows: list | None = None, scalar: Any = None) -> None:
        self.row, self.rows, self.value = row, rows or [], scalar

    def one(self) -> Any:
        return self.row

    def first(self) -> Any:
        return self.row

    def scalar(self) -> Any:
        return self.value

    def fetchall(self) -> list:
        return self.rows

    def mappings(self) -> _R:
        return self

    def all(self) -> list:
        return self.rows


class Conn:
    def __init__(
        self,
        error: str | None,
        state: dict,
        member: tuple[bool, bool],
        rows: list,
        product: str | None,
    ) -> None:
        self.error, self.state, self.member, self.rows, self.product = (
            error,
            state,
            member,
            rows,
            product,
        )
        self.calls: list[tuple[str, Any]] = []

    def execute(self, stmt: Any, params: Any = None) -> _R:
        q = str(stmt)
        self.calls.append((q, params))
        if "send_institution_message" in q:
            if self.error:
                raise DBAPIError("SELECT", {}, Exception(f"ERROR: {self.error}"))
            return _R(NS(_mapping={**ROW, "body": params["body"], "template_code": params["tpl"]}))
        if "chat_thread_state" in q:
            return _R(NS(**self.state))
        if "current_member_ctx_v2" in q:
            return _R(NS(writes=self.member[0], in_scope=self.member[1]))
        if "my_chat_threads" in q:
            return _R(
                rows=[
                    {
                        "request_id": RID,
                        "client_ref": "C-1",
                        "waiting_since": "2026-12-22T10:00:00Z",
                    }
                ]
            )
        if "app_type_for_product" in q:
            return _R(scalar=self.product)
        return _R(rows=[NS(_mapping=r) for r in self.rows])


@contextmanager
def client(
    error: str | None = None,
    state: dict | None = None,
    member: tuple[bool, bool] = (True, True),
    rows: list | None = None,
    product: str | None = None,
    **claim: Any,
):
    conn = Conn(
        error,
        {**OPEN, **(state or {})},
        member,
        rows if rows is not None else [{**ROW, "sender_side": "borrower", "member_id": None}],
        product,
    )

    async def claims() -> dict:
        return {
            "sub": "subject-1",
            "institution_id": INST,
            "user_role": "member",
            "module_permissions": ["inst:marketplace"],
            **claim,
        }

    @contextmanager
    def svc():
        yield conn

    app.dependency_overrides[current_claims] = claims
    app.dependency_overrides[tenant_conn] = lambda: conn
    app.dependency_overrides[live.require_live] = lambda: None
    try:
        with patch.object(rc, "service_session", svc):
            yield TestClient(app, raise_server_exceptions=False), conn
    finally:
        app.dependency_overrides.clear()


def _post(c: TestClient, **payload: Any) -> Any:
    return c.post(
        f"/marketplace/requests/{RID}/messages",
        json={"kind": "structured", "template_code": "a.rate_final", **payload},
    )


def test_templates_come_from_the_contract():
    with client() as (c, _):
        r = c.get("/marketplace/requests/message-templates")
    codes = [t["code"] for t in r.json()]
    assert r.status_code == 200 and len(codes) == 11 and all(x.startswith("a.") for x in codes)


def test_a_savings_request_gets_no_loan_answers():
    with client(product="savings_plan") as (c, _):
        r = c.get(f"/marketplace/requests/message-templates?request_id={RID}")
    codes = {t["code"] for t in r.json()}
    assert codes == {
        "a.docs_list",
        "a.rate_final",
        "a.rate_negotiable",
        "a.fees_breakdown",
        "a.conditions_note",
    }


def test_structured_message_is_rendered_by_the_contract_not_the_caller():
    with client() as (c, conn):
        r = _post(c, template_code="a.processing_days", params={"days": "7"}, body="ignored")
    assert r.status_code == 201, r.text
    sent = next(p for q, p in conn.calls if "send_institution_message" in q)
    assert sent["body"] == "Approval typically takes 7 business days."
    assert sent["iid"] == INST and sent["mid"] == "subject-1"
    assert r.json()["sender_label"] == "You"


def test_a_condition_reads_as_a_sentence():
    with client() as (c, conn):
        assert (
            _post(
                c, template_code="a.conditions_note", params={"note": "salary_domiciliation"}
            ).status_code
            == 201
        )
    sent = next(p for q, p in conn.calls if "send_institution_message" in q)
    assert (
        sent["body"]
        == "Clarification on conditions: your salary must be paid into an account with us."
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"kind": "structured", "template_code": "q.insurance"},  # a client template
        {"kind": "structured", "template_code": "a.early_rep_fee", "params": {"percent": 99999}},
        {"kind": "structured", "template_code": "a.processing_days"},  # missing param
    ],
)
def test_contract_violations_are_422(payload):
    with client() as (c, conn):
        r = c.post(f"/marketplace/requests/{RID}/messages", json=payload)
    assert r.status_code == 422
    assert not any("send_institution_message" in q for q, _ in conn.calls)


@pytest.mark.parametrize(
    ("code", "text_"),
    [
        ("CHAT_CLOSED", "accepted another bank's offer"),
        ("CHAT_OFFER_ENDED", "no longer live"),
        ("CHAT_NO_OFFER", "once your offer is live"),
        ("CHAT_FREE_TEXT_NOT_ALLOWED", "once the client accepts your offer"),
    ],
)
def test_rules_are_409(code, text_):
    with client(error=code) as (c, _):
        r = c.post(f"/marketplace/requests/{RID}/messages", json={"kind": "free", "body": "hello"})
    assert r.status_code == 409 and text_ in r.json()["detail"]


# ── who may read and write ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "/marketplace/messages",
        f"/marketplace/requests/{RID}/messages",
        "/marketplace/requests/message-templates",
    ],
)
def test_reading_needs_marketplace_access(path):
    with client(module_permissions=["inst:pipeline"]) as (c, conn):
        assert c.get(path).status_code == 403
    assert conn.calls == []


def test_writing_needs_marketplace_access():
    with client(module_permissions=[]) as (c, conn):
        assert _post(c).status_code == 403
    assert conn.calls == []


def test_a_bank_admin_needs_no_module():
    with client(module_permissions=[], user_role="institution_admin") as (c, _):
        assert _post(c).status_code == 201


def test_a_viewer_reads_but_does_not_write():
    with client(member=(False, True)) as (c, conn):
        thread = c.get(f"/marketplace/requests/{RID}/messages").json()
        assert thread["messages"] and thread["is_open"] and not thread["can_send"]
        assert _post(c).status_code == 403
    assert not any("send_institution_message" in q for q, _ in conn.calls)


def test_a_request_outside_the_members_products_is_not_found():
    with client(member=(True, False)) as (c, conn):
        assert c.get(f"/marketplace/requests/{RID}/messages").status_code == 404
        assert _post(c).status_code == 404
    assert not any("send_institution_message" in q for q, _ in conn.calls)


# ── the thread ───────────────────────────────────────────────────────────────


def test_thread_is_masked_and_scoped_to_the_caller():
    with client() as (c, conn):
        body = c.get(f"/marketplace/requests/{RID}/messages").json()
    assert (
        body["messages"][0]["sender_type"] == "client"
        and body["messages"][0]["sender_label"] == "Client"
    )
    assert "member_id" not in body["messages"][0] and "sender_id" not in body["messages"][0]
    listed = next(p for q, p in conn.calls if "FROM marketplace.request_message" in q)
    assert listed["iid"] == INST


def test_a_colleagues_message_carries_their_name_not_you():
    rows = [
        ROW,
        {**ROW, "id": "m2", "member_id": "subject-2", "sender_name": "Asha Patel"},
        {**ROW, "id": "m3", "member_id": None},
    ]
    with client(rows=rows) as (c, _):
        labels = [
            m["sender_label"]
            for m in c.get(f"/marketplace/requests/{RID}/messages").json()["messages"]
        ]
    assert labels == ["You", "Asha Patel", "Your bank"]


def test_before_an_offer_the_thread_is_empty_and_says_why():
    with client(member=(True, False), state={"is_open": False, "closed_reason": "no_offer"}) as (
        c,
        _,
    ):
        r = c.get(f"/marketplace/requests/{RID}/messages")
    assert r.status_code == 200
    assert r.json() | {"messages": []} == r.json()
    assert (r.json()["closed_reason"], r.json()["can_send"]) == ("no_offer", False)


@pytest.mark.parametrize(
    ("state", "known"),
    [({}, False), ({"disclosed": True}, True), ({"is_winner": True}, True)],
)
def test_the_screen_is_told_whether_the_bank_knows_the_client(state, known):
    with client(state=state) as (c, _):
        assert c.get(f"/marketplace/requests/{RID}/messages").json()["knows_client"] is known


def test_threads_waiting_only():
    with client() as (c, conn):
        r = c.get("/marketplace/messages?waiting=true")
    assert r.status_code == 200 and r.json()[0]["request_id"] == RID
    assert next(p for q, p in conn.calls if "my_chat_threads" in q) == {"w": True}


def test_module_has_no_borrower_database_access():
    src = inspect.getsource(rc)
    assert "app_service_session" not in src  # no session to the borrower database
    assert "FROM public." not in src and "INTO public." not in src
