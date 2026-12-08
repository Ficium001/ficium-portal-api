"""POST /members/{id}/resend-invite: re-send a not-yet-activated user's set-password link."""
from __future__ import annotations

import contextlib
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.api import members
from app.core.identity import IdentityError, LoginState

MID = "11111111-1111-4111-8111-111111111111"
UID = "87189d8d-5388-442f-a53b-8b1523b66756"
ADMIN = {"sub": "22222222-2222-4222-8222-222222222222", "user_role": "institution_admin"}


class _Res:
    def __init__(self, row: Any) -> None:
        self.row = row

    def fetchone(self) -> Any:
        return self.row


class Tenant:
    def __init__(self, row: Any) -> None:
        self.row = row

    def execute(self, *_: Any, **__: Any) -> _Res:
        return _Res(self.row)


class Svc:
    def __init__(self, recent: bool) -> None:
        self.recent, self.sql, self.committed = recent, [], False

    def execute(self, stmt: Any, params: Any = None) -> _Res:
        s = str(stmt)
        self.sql.append(s)
        return _Res(object() if (self.recent and "FROM audit.event" in s) else None)

    def commit(self) -> None:
        self.committed = True


class Dir:
    def __init__(self, password_set: bool = False, fail: str | None = None) -> None:
        self.password_set, self.fail, self.sent = password_set, fail, []

    def login_state(self, uid: str) -> LoginState:
        return LoginState(exists=True, enabled=True, password_set=self.password_set, otp_set=False,
                          pending_actions=("UPDATE_PASSWORD",))

    def send_setup_email(self, uid: str, *, new_user: bool, reset_otp: bool = False) -> None:
        if self.fail:
            raise IdentityError(500, self.fail, "nope")
        self.sent.append((uid, new_user))


def member(**over: Any) -> SimpleNamespace:
    return SimpleNamespace(**{"id": MID, "institution_id": "i", "auth_user_id": UID,
                              "email": "asha@bank.mu", "active": True, **over})


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    state: dict[str, Any] = {"dir": Dir(), "svc": Svc(recent=False)}
    monkeypatch.setattr(members, "keycloak_enabled", lambda: True)
    monkeypatch.setattr(members, "directory", lambda: state["dir"])

    @contextlib.contextmanager
    def svc() -> Iterator[Svc]:
        yield state["svc"]
    monkeypatch.setattr(members, "service_session", svc)
    return state


async def call(row: Any, claims: dict = ADMIN) -> dict:
    return await members.resend_member_invite(MID, claims=claims, conn=Tenant(row))


async def test_sends_the_new_user_email_and_audits_it(env) -> None:
    out = await call(member())
    assert out["email_sent"] is True
    assert env["dir"].sent == [(UID, True)]
    sql = env["svc"].sql
    assert any("INSERT INTO audit.event" in s and "member.invite_resent" in s for s in sql)
    assert any("pg_advisory_xact_lock" in s for s in env["svc"].sql)
    assert env["svc"].committed


@pytest.mark.parametrize("row,claims,status", [
    (member(), {"sub": "x", "user_role": "member"}, 403),   # not an admin
    (None, ADMIN, 404),                                      # not this bank's member (RLS)
    (member(active=False), ADMIN, 409),                      # deactivated
    (member(auth_user_id=None), ADMIN, 409),                 # no sign-in
])
async def test_refusals(env, row, claims, status) -> None:
    with pytest.raises(HTTPException) as e:
        await call(row, claims)
    assert e.value.status_code == status
    assert env["dir"].sent == []


async def test_already_activated_users_get_a_reset_not_an_invite(env) -> None:
    env["dir"] = Dir(password_set=True)
    with pytest.raises(HTTPException) as e:
        await call(member())
    assert e.value.status_code == 409 and "password reset" in e.value.detail
    assert env["dir"].sent == []


async def test_one_email_per_cooldown(env) -> None:
    env["svc"] = Svc(recent=True)
    with pytest.raises(HTTPException) as e:
        await call(member())
    assert e.value.status_code == 429
    assert env["dir"].sent == []


async def test_failed_email_is_reported_and_not_audited_as_sent(env) -> None:
    env["dir"] = Dir(fail="email_not_sent")
    with pytest.raises(HTTPException) as e:
        await call(member())
    assert e.value.status_code == 502
    assert not any("INSERT INTO audit.event" in s for s in env["svc"].sql)


async def test_not_offered_in_ficium_auth_mode(env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(members, "keycloak_enabled", lambda: False)
    with pytest.raises(HTTPException) as e:
        await call(member())
    assert e.value.status_code == 409
