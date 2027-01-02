"""Nav badges in one request; fewer DB round trips per request."""
from __future__ import annotations

import ast
import inspect
import os
from contextlib import contextmanager
from typing import Any
from unittest.mock import Mock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")

from app import deps  # noqa: E402
from app.api import portal_badges  # noqa: E402
from app.deps import current_claims, tenant_conn  # noqa: E402
from app.main import app  # noqa: E402

INST = "31b3ee32-2864-4875-8920-cc5f27240971"


class _SP:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def commit(self) -> None:
        self.log.append("commit")

    def rollback(self) -> None:
        self.log.append("rollback")


class Conn:
    def __init__(self) -> None:
        self.sp: list[str] = []

    def begin_nested(self) -> _SP:
        return _SP(self.sp)


@contextmanager
def client(modules: list[str], **lists: Any):
    conn = Conn()

    async def claims() -> dict:
        return {"sub": "u1", "institution_id": INST, "user_role": "checker",
                "module_permissions": ["inst:pipeline"]}

    def tc():
        yield conn

    defaults = {
        "requests": [{"id": 1}, {"id": 2}],
        "bids": [{"status": "submitted"}, {"status": "accepted"}],
        "pipelines": {"active": [{"open_stages": [{"for_me": m, "waiting": None}]}
                                 for m in (True, False, False)],
                      "completed": [{"booked": True}, {"booked": False}]},
        "envelopes": [{"status": "sent"}, {"status": "completed"}],
        "pending": {"bids": [{"action_status": "pending", "can_decide": True}], "internal": []},
        "inbox": [{"my_vote": None}, {"my_vote": "approve"}],
        "threads": [{"request_id": "r1"}, {"request_id": "r2"}],
    }
    defaults.update(lists)

    def pipes(status: str, claims: Any, conn: Any) -> list:
        return defaults["pipelines"][status]

    def threads(waiting: bool, claims: Any, conn: Any) -> list:
        assert waiting is True  # the badge counts only clients waiting for an answer
        return defaults["threads"]

    def pend(scope: str, conn: Any, claims: Any) -> list:
        v = defaults["pending"]
        if isinstance(v, Exception):
            raise v
        return v[scope]

    app.dependency_overrides[current_claims] = claims
    app.dependency_overrides[tenant_conn] = tc
    try:
        with patch.object(deps, "_institution_modules", return_value=modules), \
             patch("app.api.portal_badges._institution_modules", return_value=modules), \
             patch("app.api.marketplace.list_requests",
                   Mock(return_value=defaults["requests"])), \
             patch("app.api.marketplace.list_my_bids", Mock(return_value=defaults["bids"])), \
             patch("app.api.request_chat.list_threads", threads), \
             patch("app.api.pipeline.list_pipelines", pipes), \
             patch("app.api.esign.list_envelopes", Mock(return_value=defaults["envelopes"])), \
             patch("app.api.approvals.list_pending_actions", pend), \
             patch("app.api.approval_engine.my_inbox", Mock(return_value=defaults["inbox"])), \
             patch("app.api.deal_tasks.my_open_tasks", Mock(return_value=[{"id": 1}])):
            yield TestClient(app, raise_server_exceptions=False), conn
    finally:
        app.dependency_overrides.clear()


def test_counts_match_the_list_screens_filters() -> None:
    with client(["pipeline"]) as (c, _):
        r = c.get("/portal/badges")
    assert r.status_code == 200, r.text
    assert r.json() == {
        "open_requests": 2, "client_messages": 2, "live_bids": 1, "active_deals": 3,
        "awaiting_booking": 1,
        "awaiting_signature": 1, "pending_bid_actions": 1, "pending_internal": 0,
        "awaiting_my_vote": 1, "my_tasks": 1, "my_steps": 1,
    }


def test_unlicensed_pipeline_gives_null_not_a_count() -> None:
    with client([]) as (c, _):
        body = c.get("/portal/badges").json()
    assert body["active_deals"] is None and body["awaiting_booking"] is None
    assert body["my_tasks"] is None
    assert body["open_requests"] == 2


def test_forbidden_queue_is_null_and_others_survive() -> None:
    with client(["pipeline"]) as (c, conn), \
         patch("app.api.esign.list_envelopes", Mock(side_effect=HTTPException(403))):
        body = c.get("/portal/badges").json()
    assert body["awaiting_signature"] is None
    assert body["live_bids"] == 1
    assert "rollback" in conn.sp


def test_broken_queue_rolls_back_its_savepoint_only() -> None:
    with client(["pipeline"], pending=RuntimeError("db down")) as (c, conn):
        body = c.get("/portal/badges").json()
    assert body["pending_bid_actions"] is None and body["pending_internal"] is None
    assert body["awaiting_my_vote"] == 1
    assert conn.sp.count("rollback") == 2


def test_module_licensing_is_cached() -> None:
    class S:
        calls = 0

        def execute(self, *_a: Any, **_k: Any) -> Any:
            S.calls += 1

            class R:
                def fetchone(self) -> Any:
                    return type("Row", (), {"modules": ["pipeline"]})()
            return R()

    @contextmanager
    def svc():
        yield S()

    with patch("app.deps.service_session", svc):
        for _ in range(5):
            assert deps._institution_modules(INST) == ["pipeline"]
    assert S.calls == 1


def test_own_pending_items_do_not_count_as_needing_me() -> None:
    mine = {"action_status": "pending", "is_mine": True, "can_decide": False}
    theirs = {"action_status": "pending", "is_mine": False, "can_decide": True}
    queues = {"bids": [mine, theirs, theirs], "internal": [mine]}
    with client(["pipeline"], pending=queues) as (c, _):
        body = c.get("/portal/badges").json()
    assert body["pending_bid_actions"] == 2 and body["pending_internal"] == 0


def test_every_list_gets_all_it_needs() -> None:
    """Called in-process, a list gets no value from FastAPI: what a badge leaves out arrives as a
    `Depends` or `Query` object, the count fails, and the badge is empty."""
    seen, missing = 0, []
    for call in ast.walk(ast.parse(inspect.getsource(portal_badges))):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)):
            continue
        module = getattr(portal_badges, call.func.value.id, None)
        if not (inspect.ismodule(module) and module.__name__.startswith("app.api.")):
            continue
        seen += 1
        params = [*inspect.signature(getattr(module, call.func.attr)).parameters.values()]
        given = {p.name for p in params[:len(call.args)]}
        given |= {k.arg for k in call.keywords}
        missing += [f"{call.func.attr}({p.name})" for p in params if p.name not in given
                    and type(p.default).__module__.startswith("fastapi")]
    assert seen >= 8 and missing == []
