"""The Users and Groups screens list pending four-eyes changes from governance.action,
where governance.submit puts them, not from the retired institution.pending_actions."""

from __future__ import annotations

import datetime as dt
import uuid
from types import SimpleNamespace
from typing import Any

from app.api import groups, members
from app.core.pending import pending_actions


class Conn:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows, self.sql, self.params = rows, [], []

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
        self.sql.append(str(stmt))
        self.params.append(params)
        return SimpleNamespace(fetchall=lambda: [SimpleNamespace(_mapping=r) for r in self.rows])


ROW = {"id": uuid.uuid4(), "action_category": "user.create", "action_status": "pending",
       "maker_id": uuid.uuid4(), "institution_id": uuid.uuid4(), "resource_id": None,
       "checker_id": None, "initiated_at": dt.datetime(2026, 12, 4, 12, tzinfo=dt.UTC),
       "created_at": dt.datetime(2026, 12, 4, 12, tzinfo=dt.UTC), "checked_at": None,
       "expires_at": None, "executed_at": None, "payload": {"email": "a@b.mu"}}


def test_reads_governance_action_pending_institution_changes_only() -> None:
    c = Conn([ROW])
    out = pending_actions(c, "user.")  # type: ignore[arg-type]
    q = c.sql[0]
    assert "FROM governance.action" in q and "pending_actions" not in q
    assert "scope = 'institution'" in q and "status = 'pending'" in q
    assert "category LIKE :prefix" in q and c.params[0] == {"prefix": "user.%"}
    assert out[0]["id"] == str(ROW["id"]) and out[0]["initiated_at"] == "2026-12-04T12:00:00+00:00"
    assert out[0]["payload"] == {"email": "a@b.mu"}


async def test_users_and_groups_screens_use_it() -> None:
    cu, cg = Conn([ROW]), Conn([])
    assert len(await members.list_pending_member_actions(conn=cu)) == 1  # type: ignore[arg-type]
    assert await groups.list_pending_group_actions(conn=cg) == []  # type: ignore[arg-type]
    assert cu.params[0] == {"prefix": "user.%"} and cg.params[0] == {"prefix": "group.%"}


def test_only_known_prefixes() -> None:
    import pytest
    with pytest.raises(ValueError):
        pending_actions(Conn([]), "x' OR 1=1 --")  # type: ignore[arg-type]
