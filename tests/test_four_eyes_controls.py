"""Setup › Controls, complete (db/109): module checks follow the bank's switch, several
controls switch off in one request, and Ficium can lock a control on for one bank."""
from __future__ import annotations

import json
import os
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")

from app.api import autobid as ab  # noqa: E402
from app.api import internal_admin as ia  # noqa: E402
from app.core import four_eyes  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.deps import current_claims, tenant_conn  # noqa: E402
from app.main import app  # noqa: E402

INST = "33333333-3333-3333-3333-333333333333"
ME = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


class _Res:
    def __init__(self, rows: list[Any] | None = None, scalar: Any = None) -> None:
        self.rows, self._scalar = rows or [], scalar

    def scalar(self) -> Any:
        return self._scalar

    def first(self) -> Any:
        return self.rows[0] if self.rows else None

    def fetchone(self) -> Any:
        return self.first()

    def fetchall(self) -> list[Any]:
        return self.rows

    def all(self) -> list[Any]:
        return self.rows

    def mappings(self) -> _Res:
        return self


# ── the helper ─────────────────────────────────────────────────────────────────


def _svc(answer: Any):
    seen: list[tuple[str, dict]] = []

    class C:
        def execute(self, stmt: Any, params: dict | None = None) -> _Res:
            seen.append((str(stmt), params or {}))
            if isinstance(answer, Exception):
                raise answer
            return _Res(scalar=answer)

        def commit(self) -> None: ...

    @contextmanager
    def svc():
        yield C()

    return svc, seen


@pytest.mark.parametrize("db_says,allowed", [(True, False), (False, True), (None, False)])
def test_self_approval_follows_the_switch(db_says: Any, allowed: bool) -> None:
    svc, seen = _svc(db_says)
    with patch.object(four_eyes, "service_session", svc):
        assert four_eyes.allow_self_approval(INST, "deal.stage_approve") is allowed
    assert "governance.four_eyes_required" in seen[0][0]
    assert seen[0][1] == {"iid": INST, "c": "deal.stage_approve"}


def test_a_switch_we_cannot_read_counts_as_on() -> None:
    svc, _ = _svc(RuntimeError("db down"))
    with patch.object(four_eyes, "service_session", svc):
        assert four_eyes.allow_self_approval(INST, "autobid.rule_approve") is False


def test_inside_an_open_session_no_second_one_is_opened() -> None:
    svc, seen = _svc(False)
    second = patch.object(four_eyes, "service_session", lambda: pytest.fail("a second connection"))
    with second, svc() as conn:
        assert four_eyes.allow_self_approval(INST, "deal.stage_approve", conn) is True
        four_eyes.record_single_control(INST, "deal.stage_approve", "pipeline_stage",
                                        str(uuid.uuid4()), ME, conn=conn)
    assert len(seen) == 2


def test_unknown_category_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        four_eyes.required(INST, "bid.submit")   # governance.submit's own, not a module check


def test_single_control_is_audited() -> None:
    svc, seen = _svc(None)
    with patch.object(four_eyes, "service_session", svc):
        four_eyes.record_single_control(INST, "deal.stage_approve", "pipeline_stage",
                                        str(uuid.uuid4()), ME, "checker", {"pipeline_id": "p"})
    q, p = seen[0]
    assert "INSERT INTO audit.event" in q
    assert p["action"] == "deal.stage_approve.executed_single_control"
    assert json.loads(p["meta"]) == {"control": "single", "pipeline_id": "p"}


# ── one module: autobid's approver check ──────────────────────────────────────


def _member(checks: bool = True) -> ab.Member:
    row = SimpleNamespace(member_id=ME, institution_id=INST, is_admin=False, checks=checks,
                          modules=["inst:autobid"])
    return ab.Member(row, {"sub": ME})


def test_autobid_own_rule_refused_while_control_is_on() -> None:
    with patch.object(four_eyes, "allow_self_approval", lambda *a: False):
        with pytest.raises(HTTPException) as e:
            ab._approver(_member(), ME, "autobid.rule_approve")
    assert e.value.status_code == 403


def test_autobid_own_rule_allowed_and_flagged_when_switched_off() -> None:
    asked: list[str] = []

    def allow(iid: str, c: str, conn: Any = None) -> bool:
        asked.append(c)
        return True

    with patch.object(four_eyes, "allow_self_approval", allow):
        assert ab._approver(_member(), ME, "autobid.settings_change") is True
    assert asked == ["autobid.settings_change"]


def test_autobid_someone_else_never_asks_the_switch() -> None:
    with patch.object(four_eyes, "allow_self_approval", lambda *a: pytest.fail("asked")):
        assert ab._approver(_member(), str(uuid.uuid4()), "autobid.rule_approve") is False


def test_autobid_needs_a_checker_of_a_department_that_opens_it() -> None:
    with pytest.raises(HTTPException) as e:
        ab._approver(_member(checks=False), ME, "autobid.rule_approve")
    assert e.value.status_code == 403


# ── Setup › Controls API ───────────────────────────────────────────────────────


class CtlConn:
    def __init__(self, off: list[str] | None = None) -> None:
        self.off = off or []
        self.sql: list[tuple[str, dict]] = []
        self.committed = False

    def execute(self, stmt: Any, params: dict | None = None) -> _Res:
        q, p = str(stmt), params or {}
        self.sql.append((q, p))
        if "NOT governance.four_eyes_required" in q:
            return _Res([SimpleNamespace(category=c) for c in self.off])
        if "submit_for_approval" in q:
            return _Res([SimpleNamespace(id="act-1")])
        return _Res()

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None: ...


@contextmanager
def ctl(role: str, conn: CtlConn):
    async def claims() -> dict:
        return {"sub": ME, "institution_id": INST, "user_role": role}

    app.dependency_overrides[current_claims] = claims
    app.dependency_overrides[tenant_conn] = lambda: conn
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.clear()


def test_enable_all_turns_on_only_what_is_off() -> None:
    conn = CtlConn(off=["bid.withdraw", "deal.stage_approve"])
    with ctl("institution_admin", conn) as c:
        r = c.post("/controls/four-eyes/enable-all")
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] == ["bid.withdraw", "deal.stage_approve"]
    turned = [p["c"] for q, p in conn.sql if "enable_four_eyes" in q]
    assert turned == ["bid.withdraw", "deal.stage_approve"] and conn.committed


def test_switch_off_many_is_one_request() -> None:
    conn = CtlConn()
    with ctl("institution_admin", conn) as c:
        r = c.post("/controls/four-eyes/disable",
                   json={"categories": ["bid.withdraw", "deal.stage_approve"]})
    assert r.status_code == 200, r.text
    subs = [p for q, p in conn.sql if "submit_for_approval" in q]
    assert len(subs) == 1
    assert json.loads(subs[0]["p"]) == {"categories": ["bid.withdraw", "deal.stage_approve"]}
    assert r.json()["status"] == "pending_approval"


def test_switch_off_one_keeps_the_old_shape() -> None:
    conn = CtlConn()
    with ctl("institution_admin", conn) as c:
        c.post("/controls/four-eyes/disable", json={"categories": ["bid.withdraw"]})
    p = next(p for q, p in conn.sql if "submit_for_approval" in q)
    assert json.loads(p["p"]) == {"category": "bid.withdraw"}


@pytest.mark.parametrize("body,code", [
    ({"categories": []}, 422),
    ({"categories": ["bid.withdraw", "bid.withdraw"]}, 422),
    ({"categories": ["DROP TABLE"]}, 404),
])
def test_switch_off_many_validation(body: dict, code: int) -> None:
    conn = CtlConn()
    with ctl("institution_admin", conn) as c:
        r = c.post("/controls/four-eyes/disable", json=body)
    assert r.status_code == code, r.text
    assert not any("submit_for_approval" in q for q, _ in conn.sql)


@pytest.mark.parametrize("path,body", [
    ("/controls/four-eyes/enable-all", None),
    ("/controls/four-eyes/disable", {"categories": ["bid.withdraw"]}),
])
def test_bulk_needs_admin(path: str, body: dict | None) -> None:
    conn = CtlConn(off=["bid.withdraw"])
    with ctl("maker", conn) as c:
        r = c.post(path, json=body)
    assert r.status_code == 403 and not conn.sql


def test_list_reads_bank_locks_and_multi_control_requests() -> None:
    import inspect

    from app.api import controls
    src = inspect.getsource(controls.list_four_eyes)
    assert "governance.four_eyes_locked" in src and "four_eyes_bank_lock" in src
    assert "four_eyes_targets(a.payload)" in src


# ── Ficium staff lock a control for one bank ──────────────────────────────────

KEY = b"test-admin-signing-key"
CHECKER = "11111111-1111-1111-1111-111111111111"
MAKER = "22222222-2222-2222-2222-222222222222"


class LockConn:
    def __init__(self, platform_locked: bool = False, already: bool = False) -> None:
        self.platform_locked, self.locked = platform_locked, already
        self.sql: list[tuple[str, dict]] = []
        self.log: dict[str, Any] = {}

    def begin_nested(self) -> Any:
        conn = self

        class N:
            def commit(self) -> None: ...

            def rollback(self) -> None:
                conn.sql.append(("ROLLBACK", {}))

        return N()

    def execute(self, stmt: Any, params: dict | None = None) -> _Res:
        q, p = str(stmt), params or {}
        self.sql.append((q, p))
        if "FROM integration.admin_command_log" in q:
            return _Res([self.log[p["k"]]] if p["k"] in self.log else [])
        if "INSERT INTO integration.admin_command_log" in q:
            self.log[p["k"]] = SimpleNamespace(body_sha256=p["h"], status_code=p["s"],
                                               response=json.loads(p["r"]))
            return _Res()
        if "FROM governance.four_eyes_catalog WHERE category" in q:
            if p["c"] != "bid.submit":
                return _Res()
            return _Res([{"category": "bid.submit", "label": "Submit a bid",
                          "locked": self.platform_locked}])
        if "FROM institution.institution WHERE id" in q:
            return _Res([SimpleNamespace(x=1)])
        if "INSERT INTO governance.four_eyes_bank_lock" in q:
            if self.locked:
                return _Res()
            self.locked = True
            return _Res([SimpleNamespace(category=p["c"])])
        if "DELETE FROM governance.four_eyes_bank_lock" in q:
            if not self.locked:
                return _Res()
            self.locked = False
            return _Res([SimpleNamespace(reason="pilot")])
        if "UPDATE governance.action SET status = 'cancelled'" in q:
            return _Res([SimpleNamespace(id="act-9")])
        return _Res()

    def actions(self) -> list[str]:
        return [p.get("action") for q, p in self.sql if "INSERT INTO audit.event" in q]


@contextmanager
def staff_channel(conn: LockConn):
    @contextmanager
    def svc():
        yield conn

    staff = {"idp": "keycloak-staff", "sub": CHECKER, "azp": "ficium-admin-portal",
             "email": "kj@ficium.net", "email_verified": True, "amr": ["hwk"]}
    with (
        patch.object(settings, "admin_command_verify_keys", KEY.decode()),
        patch.object(ia, "service_session", svc),
        patch.object(ia, "verify_token", AsyncMock(return_value=staff)),
    ):
        yield TestClient(app, raise_server_exceptions=False)


def _call(c: TestClient, op: str, args: dict, maker: str = MAKER):
    import ficium_contract as fc

    body = json.dumps({"op": op, "command_id": str(uuid.uuid4()), "maker_sub": maker,
                       "args": args}).encode()
    return c.post("/internal/admin/v1/commands", content=body,
                  headers={"Content-Type": "application/json",
                           fc.SIGNATURE_HEADER: fc.sign(body, KEY), ia.ACTOR_HEADER: "tok"})


LOCK = {"institution_id": INST, "category": "bid.submit",
        "reason": "Pilot terms require two people"}


def test_lock_is_four_eyes() -> None:
    conn = LockConn()
    with staff_channel(conn) as c:
        r = _call(c, "four_eyes.lock", LOCK, maker=CHECKER)
    assert r.status_code == 403 and r.json()["error"] == "four_eyes"
    assert not conn.locked


def test_lock_forces_the_switch_on_and_withdraws_pending_requests() -> None:
    conn = LockConn()
    with staff_channel(conn) as c:
        r = _call(c, "four_eyes.lock", LOCK)
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"institution_id": INST, "category": "bid.submit",
                                "ficium_locked": True, "enabled": True, "withdrawn_requests": 1}
    assert any("INSERT INTO governance.four_eyes_policy" in q and "enabled = true" in q
               for q, _ in conn.sql)
    assert conn.actions() == ["four_eyes.locked_by_ficium"]


@pytest.mark.parametrize("conn,args,code", [
    (LockConn(platform_locked=True), LOCK, 409),          # already locked for every bank
    (LockConn(already=True), LOCK, 409),                  # already locked for this bank
    (LockConn(), {**LOCK, "category": "four_eyes.disable"}, 422),
    (LockConn(), {**LOCK, "category": "nope.nope"}, 404),
    (LockConn(), {**LOCK, "reason": "short"}, 422),
])
def test_lock_validation(conn: LockConn, args: dict, code: int) -> None:
    with staff_channel(conn) as c:
        r = _call(c, "four_eyes.lock", args)
    assert r.status_code == code, r.text


def test_unlock_lifts_the_lock_only() -> None:
    conn = LockConn(already=True)
    with staff_channel(conn) as c:
        r = _call(c, "four_eyes.unlock", LOCK)
        again = _call(c, "four_eyes.unlock", LOCK)
    assert r.status_code == 200 and r.json()["data"]["ficium_locked"] is False
    assert not any("four_eyes_policy" in q for q, _ in conn.sql)   # the switch stays on
    assert again.status_code == 409
    assert conn.actions() == ["four_eyes.unlocked_by_ficium"]


def test_lock_ops_are_four_eyes_ops() -> None:
    assert {"four_eyes.lock", "four_eyes.unlock"} <= ia.FOUR_EYES_OPS
    assert "four_eyes.controls" in ia.SYNC_QUERIES
