"""Admin command channel: signature AND staff MFA token, four-eyes, idempotency, audit."""

from __future__ import annotations

import json
import os
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")

import ficium_contract as fc  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.api import internal_admin  # noqa: E402
from app.api import internal_admin as ia  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.security import TokenError  # noqa: E402
from app.main import app  # noqa: E402

KEY = b"test-admin-signing-key"
PLATFORM = "00000000-0000-0000-0000-000000000001"
CHECKER = "11111111-1111-1111-1111-111111111111"
MAKER = "22222222-2222-2222-2222-222222222222"
INST = "33333333-3333-3333-3333-333333333333"
DOC = "44444444-4444-4444-4444-444444444444"


def staff(**over: Any) -> dict:
    c = {   # a Keycloak staff-realm actor (the only kind since ficium-auth retired)
        "idp": "keycloak-staff",
        "sub": CHECKER,
        "azp": "ficium-admin-portal",
        "email": "kj@ficium.net",
        "email_verified": True,
        "amr": ["hwk"],
    }
    c.update(over)
    return c


class _Res:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def fetchone(self) -> Any:
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[Any]:
        return self.rows


class _Nested:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        self.conn.rolled_back += 1


class FakeConn:
    """Answers by keyword; remembers the command log so replays can be tested."""

    def __init__(self) -> None:
        self.sql: list[tuple[str, dict]] = []
        self.log: dict[str, SimpleNamespace] = {}
        self.rolled_back = 0
        self.doc_exists = True

    def begin_nested(self) -> _Nested:
        return _Nested(self)

    def execute(self, stmt: Any, params: dict | None = None) -> _Res:
        q, p = str(stmt), params or {}
        self.sql.append((q, p))
        if "FROM integration.admin_command_log" in q:
            hit = self.log.get(p["k"])
            return _Res([hit] if hit else [])
        if "INSERT INTO integration.admin_command_log" in q:
            self.log[p["k"]] = SimpleNamespace(
                body_sha256=p["h"], status_code=p["s"], response=json.loads(p["r"])
            )
            return _Res([])
        if "FROM institution.compliance c WHERE" in q:
            return _Res(
                [
                    SimpleNamespace(
                        _mapping={
                            "institution_id": p["iid"],
                            "can_bid": True,
                            "missing_docs": [],
                            "waived_until": None,
                        }
                    )
                ]
            )
        if "UPDATE institution.doc" in q:
            if not self.doc_exists:
                return _Res([])
            return _Res(
                [
                    SimpleNamespace(
                        _mapping={
                            "id": p["id"],
                            "institution_id": INST,
                            "status": p["status"],
                            "rejection_reason": p["reason"],
                            "expiry_date": None,
                            "reviewed_at": datetime.now(UTC),
                        }
                    )
                ]
            )
        if "UPDATE institution.compliance_waiver" in q:
            return _Res([SimpleNamespace(institution_id=p["iid"])])
        return _Res([])

    def actions(self) -> list[str]:
        return [p.get("action") for q, p in self.sql if "INSERT INTO audit.event" in q]


@contextmanager
def channel(claims: dict | Exception | None = None, keys: str = KEY.decode()):
    conn = FakeConn()

    @contextmanager
    def svc():
        yield conn

    verify = (
        AsyncMock(side_effect=claims)
        if isinstance(claims, Exception)
        else AsyncMock(return_value=claims or staff())
    )
    with (
        patch.object(settings, "admin_command_verify_keys", keys),
        patch.object(internal_admin, "service_session", svc),
        patch.object(internal_admin, "verify_token", verify),
    ):
        yield TestClient(app, raise_server_exceptions=False), conn


def call(
    c: TestClient,
    path: str,
    body: dict,
    *,
    key: bytes = KEY,
    actor: str | None = "tok",
    raw: bytes | None = None,
):
    data = raw if raw is not None else json.dumps(body).encode()
    headers = {fc.SIGNATURE_HEADER: fc.sign(data, key), "Content-Type": "application/json"}
    if actor is not None:
        headers[internal_admin.ACTOR_HEADER] = actor
    return c.post(f"/internal/admin/v1/{path}", content=data, headers=headers)


def grant(command_id: str | None = None, maker: str = MAKER, days: int = 30) -> dict:
    until = (datetime.now(UTC) + timedelta(days=days)).isoformat()
    return {
        "op": "waiver.grant",
        "command_id": command_id or str(uuid.uuid4()),
        "maker_sub": maker,
        "args": {
            "institution_id": INST,
            "waived_until": until,
            "reason": "MCB documents in legal review",
        },
    }


# ── authentication ────────────────────────────────────────────────────────────


def test_channel_off_without_keys() -> None:
    with channel(keys="") as (c, _):
        assert call(c, "query", {"op": "compliance.overview"}).status_code == 503


def test_wrong_key_is_refused() -> None:
    with channel() as (c, conn):
        r = call(c, "commands", grant(), key=b"someone-else")
    assert r.status_code == 401 and r.json()["error"] == "bad_signature"
    assert conn.sql == []


def test_signature_alone_is_not_enough() -> None:
    with channel() as (c, _):
        assert call(c, "commands", grant(), actor=None).json()["error"] == "actor_required"
    with channel(TokenError("expired")) as (c, _):
        assert call(c, "commands", grant()).json()["error"] == "bad_actor"


@pytest.mark.parametrize(
    "claims,code",
    [
        (staff(idp="keycloak"), "not_staff"),           # a bank user's token
        ({"sub": CHECKER, "institution_id": PLATFORM,     # an old ficium-auth staff token
          "user_role": "super_admin", "amr": ["pwd", "mfa"]}, "not_staff"),
        (staff(amr=["pwd"]), "passkey_required"),
    ],
)
def test_only_platform_staff_with_mfa(claims: dict, code: str) -> None:
    with channel(claims) as (c, conn):
        r = call(c, "commands", grant())
    assert r.status_code == 403 and r.json()["error"] == code
    assert conn.sql == []


def test_tampered_body_fails_signature() -> None:
    body = json.dumps(grant()).encode()
    with channel() as (c, _):
        headers = {fc.SIGNATURE_HEADER: fc.sign(body, KEY), internal_admin.ACTOR_HEADER: "tok"}
        tampered = body.replace(b"waiver.grant", b"waiver.revoke")
        r = c.post("/internal/admin/v1/commands", content=tampered, headers=headers)
    assert r.status_code == 401


# ── commands ──────────────────────────────────────────────────────────────────


def test_four_eyes_approver_cannot_be_maker() -> None:
    with channel() as (c, conn):
        r = call(c, "commands", grant(maker=CHECKER))
    assert r.status_code == 403 and r.json()["error"] == "four_eyes"
    assert not any("compliance_waiver" in q for q, _ in conn.sql)


def test_waiver_grant_is_audited_and_logged() -> None:
    body = grant()
    with channel() as (c, conn):
        r = call(c, "commands", body)
    assert r.status_code == 200, r.text
    assert conn.actions() == ["compliance.waiver_granted"]
    assert conn.log[body["command_id"]].status_code == 200


def test_replay_returns_stored_result_and_changes_nothing() -> None:
    body = grant()
    with channel() as (c, conn):
        first = call(c, "commands", body)
        writes_after_first = sum("compliance_waiver" in q for q, _ in conn.sql)
        second = call(c, "commands", body)
    assert first.json() == second.json()
    assert sum("compliance_waiver" in q for q, _ in conn.sql) == writes_after_first


def test_reused_command_id_with_other_body_is_refused() -> None:
    cid = str(uuid.uuid4())
    with channel() as (c, _):
        call(c, "commands", grant(cid))
        r = call(c, "commands", grant(cid, days=60))
    assert r.status_code == 409


def test_waiver_over_180_days_is_refused_and_recorded() -> None:
    body = grant(days=200)
    with channel() as (c, conn):
        r = call(c, "commands", body)
    assert r.status_code == 422
    assert conn.rolled_back == 1 and conn.log[body["command_id"]].status_code == 422
    assert conn.actions() == []


def test_document_review_is_single_control_and_records_reviewer() -> None:
    body = {
        "op": "document.review",
        "command_id": str(uuid.uuid4()),
        "maker_sub": CHECKER,
        "args": {"doc_id": DOC, "decision": "approve"},
    }
    with channel() as (c, conn):
        r = call(c, "commands", body)
    assert r.status_code == 200, r.text
    upd = next(p for q, p in conn.sql if "UPDATE institution.doc" in q)
    assert upd["by"] == CHECKER and upd["status"] == "approved"
    assert conn.actions() == ["compliance.document_approved"]


def test_reject_needs_a_reason() -> None:
    body = {
        "op": "document.review",
        "command_id": str(uuid.uuid4()),
        "maker_sub": CHECKER,
        "args": {"doc_id": DOC, "decision": "reject"},
    }
    with channel() as (c, _):
        assert call(c, "commands", body).status_code == 422


def test_unknown_op() -> None:
    with channel() as (c, _):
        assert (
            call(
                c,
                "commands",
                {"op": "institution.delete", "command_id": str(uuid.uuid4()), "maker_sub": CHECKER},
            ).status_code
            == 404
        )
        assert call(c, "query", {"op": "members.export"}).status_code == 404


# ── queries ───────────────────────────────────────────────────────────────────


def test_document_download_is_audited() -> None:
    with channel() as (c, conn):
        orig = conn.execute

        def ex(stmt: Any, params: dict | None = None) -> _Res:
            if "SELECT institution_id, storage_path" in str(stmt):
                conn.sql.append((str(stmt), params or {}))
                return _Res(
                    [
                        SimpleNamespace(
                            institution_id=INST, storage_path="docs/x.pdf", file_name="x.pdf"
                        )
                    ]
                )
            return orig(stmt, params)

        conn.execute = ex  # type: ignore[method-assign]
        with patch("app.core.storage.storage_signed_url", AsyncMock(return_value="https://signed")):
            r = call(c, "query", {"op": "document.download", "args": {"doc_id": DOC}})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["url"] == "https://signed"
    assert conn.actions() == ["compliance.document_viewed"]


# ── institutions & entitlements ───────────────────────────────────────────────


class InstConn(FakeConn):
    """FakeConn plus an institution row and the module catalogue."""

    def __init__(self, approved: bool = False, stage: str = "pending") -> None:
        super().__init__()
        self.inst = {
            "institution_id": INST,
            "name": "MCB",
            "approved": approved,
            "onboarding_stage": stage,
            "approved_at": None,
            "suspended_at": None,
            "suspension_reason": None,
        }

    def execute(self, stmt: Any, params: dict | None = None) -> _Res:
        q, p = str(stmt), params or {}
        if "FROM institution.institution WHERE id" in q:
            self.sql.append((q, p))
            return _Res([SimpleNamespace(_mapping=dict(self.inst))])
        if "UPDATE institution.institution" in q:
            self.sql.append((q, p))
            self.inst["approved"] = "approved = true" in q
            self.inst["onboarding_stage"] = "approved" if "approved = true" in q else "suspended"
            return _Res([])
        if "FROM entitlements.module WHERE module_code" in q:
            self.sql.append((q, p))
            known = {"AUTOBID": ("Autobid", False), "DEALS": ("Deals", True)}
            hit = known.get(p["c"])
            return _Res([SimpleNamespace(name=hit[0], in_every_package=hit[1])] if hit else [])
        if "INSERT INTO entitlements.institution_entitlement" in q:
            self.sql.append((q, p))
            row = {
                "institution_id": INST,
                "module_code": p["c"],
                "plan_tier": p["tier"],
                "status": p["status"],
                "valid_from": datetime.now(UTC),
                "valid_to": p["valid_to"],
            }
            return _Res([SimpleNamespace(_mapping=row)])
        return super().execute(stmt, params)


@contextmanager
def inst_channel(conn: InstConn):
    @contextmanager
    def svc():
        yield conn

    with (
        patch.object(settings, "admin_command_verify_keys", KEY.decode()),
        patch.object(internal_admin, "service_session", svc),
        patch.object(internal_admin, "verify_token", AsyncMock(return_value=staff())),
    ):
        yield TestClient(app, raise_server_exceptions=False)


def cmd(op: str, args: dict, maker: str = MAKER) -> dict:
    return {"op": op, "command_id": str(uuid.uuid4()), "maker_sub": maker, "args": args}


@pytest.mark.parametrize(
    "op,args",
    [
        ("institution.approve", {"institution_id": INST}),
        ("institution.suspend", {"institution_id": INST, "reason": "Licence under review"}),
        ("entitlement.set", {"institution_id": INST, "module_code": "AUTOBID", "status": "active"}),
    ],
)
def test_institution_ops_are_four_eyes(op: str, args: dict) -> None:
    conn = InstConn()
    with inst_channel(conn) as c:
        r = call(c, "commands", cmd(op, args, maker=CHECKER))
    assert r.status_code == 403 and r.json()["error"] == "four_eyes"
    assert not any(
        "UPDATE institution.institution" in q or "INSERT INTO entitlements" in q
        for q, _ in conn.sql
    )


def test_approve_sets_approver_and_audits() -> None:
    conn = InstConn()
    with inst_channel(conn) as c:
        r = call(c, "commands", cmd("institution.approve", {"institution_id": INST}))
    assert r.status_code == 200, r.text
    upd = next(p for q, p in conn.sql if "UPDATE institution.institution" in q)
    assert upd["by"] == CHECKER
    assert conn.actions() == ["institution.approved"]


def test_approving_an_approved_bank_is_refused() -> None:
    conn = InstConn(approved=True, stage="approved")
    with inst_channel(conn) as c:
        r = call(c, "commands", cmd("institution.approve", {"institution_id": INST}))
    assert r.status_code == 409 and conn.actions() == []


def test_suspend_needs_reason_and_records_it() -> None:
    conn = InstConn(approved=True, stage="approved")
    with inst_channel(conn) as c:
        assert (
            call(
                c, "commands", cmd("institution.suspend", {"institution_id": INST, "reason": "no"})
            ).status_code
            == 422
        )
        r = call(
            c,
            "commands",
            cmd(
                "institution.suspend",
                {"institution_id": INST, "reason": "Licence under review by regulator"},
            ),
        )
    assert r.status_code == 200, r.text
    assert conn.actions() == ["institution.suspended"]


@pytest.mark.parametrize(
    "args,code",
    [
        ({"institution_id": INST, "module_code": "NOPE", "status": "active"}, 422),
        ({"institution_id": INST, "module_code": "AUTOBID", "status": "forever"}, 422),
        (
            {
                "institution_id": INST,
                "module_code": "AUTOBID",
                "status": "active",
                "plan_tier": "gold",
            },
            422,
        ),
        (
            {
                "institution_id": INST,
                "module_code": "AUTOBID",
                "status": "active",
                "valid_to": "2020-01-01T00:00:00Z",
            },
            422,
        ),
    ],
)
def test_entitlement_validation(args: dict, code: int) -> None:
    conn = InstConn()
    with inst_channel(conn) as c:
        assert call(c, "commands", cmd("entitlement.set", args)).status_code == code
    assert not any("INSERT INTO entitlements" in q for q, _ in conn.sql)


def test_entitlement_set_upserts_and_audits_before_after() -> None:
    conn = InstConn()
    with inst_channel(conn) as c:
        r = call(
            c,
            "commands",
            cmd(
                "entitlement.set",
                {
                    "institution_id": INST,
                    "module_code": "AUTOBID",
                    "status": "trial",
                    "plan_tier": "trial",
                },
            ),
        )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "trial"
    meta = json.loads(next(p for q, p in conn.sql if "INSERT INTO audit.event" in q)["meta"])
    assert meta["module_code"] == "AUTOBID" and "after" in meta and meta["before"] is None


def test_a_module_in_every_package_cannot_be_changed_for_one_bank() -> None:
    conn = InstConn()
    args = {"institution_id": INST, "module_code": "DEALS", "status": "suspended"}
    with inst_channel(conn) as c:
        r = call(c, "commands", cmd("entitlement.set", args))
    assert r.status_code == 422 and r.json()["error"] == "in_every_package"
    assert "Deals is in every package" in r.text
    assert not any("INSERT INTO entitlements" in q for q, _ in conn.sql)


# ── read-only: groups and audit ───────────────────────────────────────────────


def _q(conn: FakeConn, body: dict):
    @contextmanager
    def svc():
        yield conn

    with (
        patch.object(settings, "admin_command_verify_keys", KEY.decode()),
        patch.object(internal_admin, "service_session", svc),
        patch.object(internal_admin, "verify_token", AsyncMock(return_value=staff())),
    ):
        return call(TestClient(app, raise_server_exceptions=False), "query", body)


def test_groups_list_is_read_only_and_has_no_command() -> None:
    conn = FakeConn()
    assert _q(conn, {"op": "groups.list"}).status_code == 200
    assert any("FROM institution.system_group" in q for q, _ in conn.sql)
    assert "group.set_modules" not in internal_admin.COMMANDS
    assert not any(op.startswith("group.") for op in internal_admin.COMMANDS)


@pytest.mark.parametrize(
    "args",
    [
        {"action_prefix": "x'; drop"},
        {"action_prefix": ""},
        {"before": "yesterday"},
        {"limit": "lots"},
        {"institution_id": "nope"},
    ],
)
def test_audit_search_validates_filters(args: dict) -> None:
    conn = FakeConn()
    r = _q(conn, {"op": "audit.search", "args": args})
    assert r.status_code == 422
    assert not any("FROM audit.event" in q for q, _ in conn.sql)


def test_audit_search_clamps_limit_and_passes_filters() -> None:
    conn = FakeConn()
    r = _q(
        conn,
        {
            "op": "audit.search",
            "args": {
                "institution_id": INST,
                "action_prefix": "compliance.",
                "limit": 5000,
                "before": "2026-10-27T10:00:00Z",
            },
        },
    )
    assert r.status_code == 200
    p = next(p for q, p in conn.sql if "FROM audit.event" in q)
    assert p["limit"] == 200 and p["iid"] == INST and p["prefix"] == "compliance."


# ── commission schedule (db/058) ─────────────────────────────────────────────


class CommConn(FakeConn):
    """FakeConn plus billing.set/end_commission_rule; `fail` makes the function raise."""

    def __init__(self, fail: str | None = None) -> None:
        super().__init__()
        self.fail = fail

    def execute(self, stmt: Any, params: dict | None = None) -> _Res:
        q, p = str(stmt), params or {}
        if "billing.set_commission_rule" in q or "billing.end_commission_rule" in q:
            self.sql.append((q, p))
            if self.fail:
                from sqlalchemy.exc import DBAPIError

                raise DBAPIError(q, p, Exception(f"ERROR: P0001: {self.fail}"))
            row = {"id": str(uuid.uuid4()), "institution_id": p.get("iid"),
                   "product_code": p.get("product"), "rate": p.get("rate"),
                   "effective_from": p.get("start"), "ended_on": p.get("ended")}
            return _Res([SimpleNamespace(_mapping=row)])
        return super().execute(stmt, params)


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def commission(**over: Any) -> dict:
    a = {"institution_id": INST, "product_code": "home_loan", "rate": "0.0045",
         "effective_from": _today(), "reason": "MCB mortgage rate agreed in pilot"}
    a.update(over)
    return a


def test_commission_set_is_four_eyes() -> None:
    conn = CommConn()
    with inst_channel(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", cmd("commission.set", commission(), maker=CHECKER))
    assert r.status_code == 403 and r.json()["error"] == "four_eyes"
    assert not any("billing." in q for q, _ in conn.sql)


def test_commission_set_calls_the_schedule_and_audits() -> None:
    conn = CommConn()
    with inst_channel(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", cmd("commission.set", commission()))
    assert r.status_code == 200, r.text
    sent = next(p for q, p in conn.sql if "billing.set_commission_rule" in q)
    assert sent["rate"] == "0.0045" and sent["maker"] == MAKER and sent["checker"] == CHECKER
    assert conn.actions() == ["commission.set"]


def test_commission_platform_default_scope_is_allowed() -> None:
    conn = CommConn()
    with inst_channel(conn) as c:  # type: ignore[arg-type]
        args = commission(institution_id=None, product_code=None, rate="0.009")
        r = call(c, "commands", cmd("commission.set", args))
    assert r.status_code == 200, r.text
    sent = next(p for q, p in conn.sql if "billing.set_commission_rule" in q)
    assert sent["iid"] is None and sent["product"] is None


@pytest.mark.parametrize(
    "over",
    [
        {"rate": "0.06"},          # above 5%
        {"rate": "-0.001"},
        {"rate": "0.00125"},       # more than 4 decimals
        {"rate": "abc"},
        {"rate": "NaN"},
        {"effective_from": "01/11/2026"},
        {"reason": "short"},
        {"product_code": "home loan; drop"},
        {"institution_id": "not-a-uuid"},
    ],
)
def test_commission_set_validation(over: dict) -> None:
    conn = CommConn()
    with inst_channel(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", cmd("commission.set", commission(**over)))
    assert r.status_code == 422, r.text
    assert not any("billing." in q for q, _ in conn.sql)


@pytest.mark.parametrize(
    "fail,status,code",
    [
        ("COMMISSION_LATER_RULE_EXISTS", 409, "later_rule_exists"),
        ("COMMISSION_DATE_IN_PAST", 422, "invalid_field"),
        ("COMMISSION_UNKNOWN_PRODUCT", 422, "invalid_field"),
    ],
)
def test_commission_db_refusals_are_mapped_and_recorded(fail: str, status: int, code: str) -> None:
    conn = CommConn(fail=fail)
    with inst_channel(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", cmd("commission.set", commission()))
    assert r.status_code == status and r.json()["error"] == code
    assert len(conn.log) == 1  # refusal stored, so a retry gets the same answer
    assert conn.actions() == []


def test_commission_default_cannot_be_ended() -> None:
    conn = CommConn(fail="COMMISSION_DEFAULT_CANNOT_END")
    with inst_channel(conn) as c:  # type: ignore[arg-type]
        args = {"rule_id": str(uuid.uuid4()), "ended_on": _today(),
                "reason": "Trying to end the default"}
        r = call(c, "commands", cmd("commission.end", args))
    assert r.status_code == 422 and r.json()["error"] == "default_cannot_end"


def test_commission_end_calls_the_schedule() -> None:
    conn = CommConn()
    rid = str(uuid.uuid4())
    with inst_channel(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", cmd("commission.end", {
            "rule_id": rid, "ended_on": _today(), "reason": "Pilot pricing ends this month"}))
    assert r.status_code == 200, r.text
    sent = next(p for q, p in conn.sql if "billing.end_commission_rule" in q)
    assert sent["rid"] == rid
    assert conn.actions() == ["commission.ended"]


# ── fee models (db/072) ──────────────────────────────────────────────────────


def test_commission_set_sends_the_whole_fee_model() -> None:
    conn = CommConn()
    args = commission(product_code="savings_plan", basis="annualised", rate="0.01",
                      params={"months": 12}, min_fee="250", max_fee="5000",
                      clawback_months=6, clawback_mode="pro_rata")
    with inst_channel(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", cmd("commission.set", args))
    assert r.status_code == 200, r.text
    sent = next(p for q, p in conn.sql if "billing.set_commission_rule" in q)
    assert sent["basis"] == "annualised" and sent["rate"] == "0.01"
    assert sent["params"] == '{"months": 12}'
    assert sent["min_fee"] == "250" and sent["max_fee"] == "5000"
    assert sent["claw_months"] == 6 and sent["claw_mode"] == "pro_rata"


def test_commission_flat_fee_has_no_rate() -> None:
    conn = CommConn()
    args = commission(basis="flat", rate=None, params={"amount": 350})
    with inst_channel(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", cmd("commission.set", args))
    assert r.status_code == 200, r.text
    sent = next(p for q, p in conn.sql if "billing.set_commission_rule" in q)
    assert sent["rate"] is None and sent["basis"] == "flat"


def test_commission_old_shape_still_means_rate_on_booked_amount() -> None:
    conn = CommConn()
    with inst_channel(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", cmd("commission.set", commission()))
    assert r.status_code == 200
    sent = next(p for q, p in conn.sql if "billing.set_commission_rule" in q)
    assert sent["basis"] == "booked_amount" and sent["params"] == "{}"
    assert sent["claw_months"] == 0 and sent["claw_mode"] == "none"


@pytest.mark.parametrize(
    "over",
    [
        {"basis": "balance_trail"},
        {"basis": "flat", "rate": "0.01", "params": {"amount": 350}},
        {"clawback_months": 40, "clawback_mode": "full"},
        {"clawback_months": 6},                       # months without a mode
        {"clawback_months": "6", "clawback_mode": "full"},
        {"clawback_mode": "sometimes"},
        {"min_fee": "-1"},
        {"max_fee": "12.345"},
        {"params": ["months", 12]},
        {"params": {"x": "y" * 3000}},
    ],
)
def test_fee_model_shape_is_checked_before_the_database(over: dict) -> None:
    conn = CommConn()
    with inst_channel(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", cmd("commission.set", commission(**over)))
    assert r.status_code == 422, r.text
    assert not any("billing." in q for q, _ in conn.sql)


def test_database_rule_check_message_reaches_the_admin() -> None:
    conn = CommConn(fail="COMMISSION_RULE_INVALID: months must be a whole number from 1 to 60")
    args = commission(basis="annualised", rate="0.01", params={"months": 0})
    with inst_channel(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", cmd("commission.set", args))
    assert r.status_code == 422
    assert r.json() == {"error": "invalid_field",
                        "detail": "months must be a whole number from 1 to 60"}


class _PreviewConn:
    def __init__(self, shape_error: str | None = None, fail: str | None = None) -> None:
        self.shape_error, self.fail = shape_error, fail
        self.calls: list[tuple[str, dict]] = []

    def execute(self, stmt: Any, params: dict | None = None) -> Any:
        q, p = str(stmt), params or {}
        self.calls.append((q, p))
        if "rule_shape_error" in q:
            return SimpleNamespace(scalar=lambda: self.shape_error)
        if "compute_fee" in q:
            if self.fail:
                from sqlalchemy.exc import DBAPIError

                raise DBAPIError(q, p, Exception(f"ERROR: {self.fail}"))
            return SimpleNamespace(scalar=lambda: {"fee": 250, "floor_applied": True})
        raise AssertionError(q)


def test_preview_uses_the_database_calculation() -> None:
    conn = _PreviewConn()
    out = ia._q_commission_preview(conn, {  # type: ignore[arg-type]
        "basis": "annualised", "rate": "0.01", "params": {"months": 12}, "min_fee": "250",
        "inputs": {"amount": "1000", "monthly_amount": 500}}, "staff")
    assert out == {"calc": {"fee": 250, "floor_applied": True}}
    q, p = conn.calls[-1]
    assert "billing.compute_fee" in q
    assert json.loads(p["i"]) == {"amount": 1000.0, "monthly_amount": 500.0}


def test_preview_refuses_a_malformed_model() -> None:
    conn: Any = _PreviewConn(shape_error="months must be a whole number from 1 to 60")
    args = {"basis": "annualised", "rate": "0.01", "params": {"months": 0}, "inputs": {"amount": 1}}
    with pytest.raises(ia.ChannelError) as e:
        ia._q_commission_preview(conn, args, "staff")
    assert e.value.status == 422 and "months" in e.value.detail
    assert not any("compute_fee" in q for q, _ in conn.calls)


def test_preview_names_the_missing_input() -> None:
    conn: Any = _PreviewConn(fail="FEE_INPUT_MISSING:monthly_amount")
    args = {"basis": "annualised", "rate": "0.01", "params": {"months": 12},
            "inputs": {"amount": 1000}}
    with pytest.raises(ia.ChannelError) as e:
        ia._q_commission_preview(conn, args, "staff")
    assert e.value.code == "input_missing" and "monthly amount" in e.value.detail


def test_preview_is_registered_as_a_query() -> None:
    assert ia.SYNC_QUERIES["commission.preview"] is ia._q_commission_preview


# ── Keycloak staff actor (ADR 0008 step 3) ────────────────────────────────────

def kc_staff(**over: Any) -> dict:
    return {"idp": "keycloak-staff", "sub": str(uuid.uuid4()),   # differs from MAKER (four-eyes)
            "azp": "ficium-admin-portal", "email": "kj@ficium.net", "email_verified": True,
            "amr": ["pwd", "hwk"], **over}


def test_keycloak_staff_actor_with_passkey_is_accepted() -> None:
    with channel(kc_staff()) as (c, conn):
        r = call(c, "commands", grant())
    assert r.status_code == 200, r.text
    assert conn.sql, "the command ran"


@pytest.mark.parametrize(
    "over,code",
    [
        ({"azp": "ficium-admin-app"}, "not_staff"),        # signed in on the other admin site
        ({"email_verified": False}, "not_staff"),
        ({"email": "someone@gmail.com"}, "not_staff"),
        ({"amr": ["pwd"]}, "passkey_required"),
        ({"amr": ["pwd", "otp"]}, "passkey_required"),
    ],
)
def test_keycloak_staff_actor_rules(over: dict, code: str) -> None:
    with channel(kc_staff(**over)) as (c, conn):
        r = call(c, "commands", grant())
    assert r.status_code == 403 and r.json()["error"] == code
    assert conn.sql == []


def test_channel_asks_for_staff_tokens_only() -> None:
    with channel() as (c, _), patch.object(internal_admin, "verify_token",
                                           AsyncMock(return_value=staff())) as v:
        call(c, "query", {"op": "compliance.overview"})
    assert v.await_args.kwargs == {"staff": True}


# ── bid disclosure (db/107) ───────────────────────────────────────────────────


class DisclosureConn(InstConn):
    def __init__(self, mode: str = "named") -> None:
        super().__init__(approved=True, stage="approved")
        self.mode = mode

    def execute(self, stmt: Any, params: dict | None = None) -> _Res:
        q, p = str(stmt), params or {}
        if "SELECT bid_disclosure FROM institution.institution" in q:
            self.sql.append((q, p))
            return _Res([SimpleNamespace(bid_disclosure=self.mode)])
        if "SET bid_disclosure" in q:
            self.sql.append((q, p))
            self.mode = p["m"]
            return _Res([])
        return super().execute(stmt, params)


def _disclosure(mode: str = "anonymous", reason: str = "Bank asked to bid anonymously") -> dict:
    return {"institution_id": INST, "bid_disclosure": mode, "reason": reason}


def test_bid_disclosure_is_four_eyes() -> None:
    conn = DisclosureConn()
    with inst_channel(conn) as c:
        r = call(c, "commands", cmd("institution.set_bid_disclosure", _disclosure(), maker=CHECKER))
    assert r.status_code == 403 and r.json()["error"] == "four_eyes"
    assert conn.mode == "named"


def test_bid_disclosure_set_and_audited() -> None:
    conn = DisclosureConn()
    with inst_channel(conn) as c:
        r = call(c, "commands", cmd("institution.set_bid_disclosure", _disclosure()))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["bid_disclosure"] == "anonymous"
    assert conn.mode == "anonymous"
    assert conn.actions() == ["institution.bid_disclosure_set"]


@pytest.mark.parametrize(
    "args,code",
    [
        (_disclosure(mode="secret"), 422),
        (_disclosure(reason="short"), 422),
        (_disclosure(mode="named"), 409),
    ],
)
def test_bid_disclosure_validation(args: dict, code: int) -> None:
    conn = DisclosureConn()
    with inst_channel(conn) as c:
        r = call(c, "commands", cmd("institution.set_bid_disclosure", args))
    assert r.status_code == code, r.text
    assert conn.mode == "named" and conn.actions() == []


# ── days to answer a client (db/133) ───────────────────────────────────────────


class AnswerDaysConn(InstConn):
    days = 5

    def execute(self, stmt: Any, params: dict | None = None) -> _Res:
        q, p = str(stmt), params or {}
        if "SELECT answer_days" in q:
            return _Res([SimpleNamespace(answer_days=self.days)])
        if "SET answer_days" in q:
            self.days = p["d"]
            return _Res([])
        return super().execute(stmt, params)


@pytest.mark.parametrize(
    ("days", "code"), [(3, 200), (5, 409), (0, 422), (31, 422), ("3", 422), (True, 422)])
def test_answer_days(days: Any, code: int) -> None:
    conn = AnswerDaysConn(approved=True, stage="approved")
    args = {"institution_id": INST, "answer_days": days, "reason": "Agreed with the bank"}
    with inst_channel(conn) as c:
        own = cmd("institution.set_answer_days", args, maker=CHECKER)
        assert call(c, "commands", own).status_code == 403
        r = call(c, "commands", cmd("institution.set_answer_days", args))
    assert r.status_code == code, r.text
    assert conn.days == (days if code == 200 else 5)
    assert conn.actions() == (["institution.answer_days_set"] if code == 200 else [])


# ── anonymous bids, every bank (db/113) ───────────────────────────────────────


class SwitchConn(InstConn):
    allowed = True

    def execute(self, stmt: Any, params: dict | None = None) -> _Res:
        q, p = str(stmt), params or {}
        if "SELECT anonymous_bids_allowed" in q:
            return _Res([SimpleNamespace(anonymous_bids_allowed=self.allowed)])
        if "UPDATE marketplace.setting" in q:
            self.allowed = p["a"]
            return _Res([])
        return super().execute(stmt, params)


def _switch(allowed: Any = False, reason: str = "Clients should see who is bidding") -> dict:
    return {"allowed": allowed, "reason": reason}


def test_anonymous_bids_switch_is_four_eyes_and_audited() -> None:
    conn = SwitchConn(approved=True, stage="approved")
    with inst_channel(conn) as c:
        r = call(c, "commands", cmd("institution.set_anonymous_bids", _switch(), maker=CHECKER))
        assert r.status_code == 403 and r.json()["error"] == "four_eyes" and conn.allowed is True
        r = call(c, "commands", cmd("institution.set_anonymous_bids", _switch()))
    assert r.status_code == 200, r.text
    assert conn.allowed is False and conn.actions() == ["marketplace.anonymous_bids_set"]


@pytest.mark.parametrize(
    "args,code", [(_switch("no"), 422), (_switch(reason="short"), 422), (_switch(True), 409)])
def test_anonymous_bids_switch_validation(args: dict, code: int) -> None:
    conn = SwitchConn(approved=True, stage="approved")
    with inst_channel(conn) as c:
        r = call(c, "commands", cmd("institution.set_anonymous_bids", args))
    assert r.status_code == code, r.text
    assert conn.allowed is True and conn.actions() == []
