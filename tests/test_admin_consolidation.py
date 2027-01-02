"""
Guards for the admin/identity schema consolidation (migrations 024+).

The old `admin` and `identity` schemas are being retired; platform staff and their groups now live
in `portal_admin`. These tests pin that contract so nothing quietly reads the old tables again.
No database required.
"""
from __future__ import annotations

import os
import re
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")

from app.deps import current_claims, tenant_conn  # noqa: E402
from app.main import app  # noqa: E402

APP_DIR = Path(__file__).resolve().parent.parent / "app"

# Objects that used to live in the retired schemas. `portal_admin.x` and `auth_portal.x` never match
# because the character before the schema name may not be a letter or underscore.
_OLD = re.compile(
    r"(?<![A-Za-z_])(?:admin|identity)\."
    r"(?:user|\"user\"|role|system_group|session|commission_event|notification_log|profile|"
    r"login_event|is_admin|has_permission|current_user_id|get_user_display_name)\b"
)


def test_no_code_reads_the_retired_admin_or_identity_schemas():
    offenders = []
    for path in APP_DIR.rglob("*.py"):
        for no, line in enumerate(path.read_text().splitlines(), 1):
            code = line.split("#", 1)[0]  # comments may still name the old tables
            if _OLD.search(code):
                offenders.append(f"{path.relative_to(APP_DIR.parent)}:{no}: {line.strip()}")
    assert not offenders, "Retired schemas referenced:\n" + "\n".join(offenders)


class _Result:
    def __init__(self, row=None, rows=None):
        self._row, self._rows = row, rows or []

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class RecordingSession:
    """Records the SQL it is asked to run and answers from a queue of canned results."""

    def __init__(self, *results: _Result):
        self.sql: list[str] = []
        self._results = list(results)

    def execute(self, stmt, params=None):
        self.sql.append(str(stmt))
        return self._results.pop(0) if self._results else _Result()

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def _claims(**kw):
    base = {
        "sub": "4224540d-d59c-4584-8271-cb6ef24c472d",
        "role": "authenticated",
        "user_role": "super_admin",
    }
    base.update(kw)

    async def _dep():
        return base

    return _dep


def _conn(session):
    def _dep(claims=None):
        yield session

    return _dep


def test_my_access_never_reads_the_retired_admin_tables(monkeypatch):
    """Ficium staff are not portal members; the old admin_users path (always empty) is gone
    (db/091). A login with no membership simply opens nothing."""
    session = RecordingSession(_Result(), _Result())
    monkeypatch.setattr("app.api.members.service_session", lambda: nullcontext(session))
    app.dependency_overrides[current_claims] = _claims()
    try:
        r = TestClient(app, raise_server_exceptions=False).get("/members/my-access")
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 200 and r.json() is None
    sql = " ".join(session.sql)
    assert "admin_users" not in sql and "institution.member" in sql


def test_member_login_history_comes_from_keycloak_and_keeps_its_shape():
    member = SimpleNamespace(
        auth_user_id="aaaaaaaa-0000-0000-0000-000000000001",
        email="m@example.invalid",
        full_name="M",
        active=True,
        institution_id="00000000-0000-0000-0000-0000000000aa",
    )
    event = {"id": "e1", "email": "m@example.invalid", "ip": "10.0.0.1", "user_agent": None,
             "country": None, "city": None, "outcome": "success", "failure_reason": None,
             "occurred_at": int(datetime(2026, 10, 5, 14, 33, tzinfo=UTC).timestamp() * 1000)}
    asked: list[tuple[str, int]] = []

    class Dir:
        def login_events(self, uid: str, limit: int) -> list[dict]:
            asked.append((uid, limit))
            return [dict(event)]

    tenant = RecordingSession(_Result(row=member), _Result(rows=[]), _Result(rows=[]))
    app.dependency_overrides[current_claims] = _claims(user_role="institution_admin")
    app.dependency_overrides[tenant_conn] = _conn(tenant)
    try:
        with patch("app.api.members.directory_for", lambda _iid: Dir()):
            url = "/members/11111111-1111-1111-1111-111111111111/audit"
            r = TestClient(app, raise_server_exceptions=False).get(url)
    finally:
        app.dependency_overrides.clear()

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["login_history"] == "ok" and len(body["logins"]) == 1
    entry = body["logins"][0]
    assert set(entry) == {
        "id", "email", "ip", "user_agent", "country", "city",
        "outcome", "failure_reason", "occurred_at",
    }
    assert entry["outcome"] == "success" and entry["occurred_at"].startswith("2026-10-05")
    assert asked == [("aaaaaaaa-0000-0000-0000-000000000001", 50)]


def test_member_audit_still_answers_when_keycloak_cannot_be_read():
    from app.core.identity import IdentityError
    member = SimpleNamespace(auth_user_id="aaaaaaaa-0000-0000-0000-000000000001",
                             email="m@example.invalid", full_name="M", active=True,
                             institution_id="00000000-0000-0000-0000-0000000000aa")

    class Down:
        def login_events(self, uid: str, limit: int) -> list[dict]:
            raise IdentityError(503, "identity_unavailable", "down")

    tenant = RecordingSession(_Result(row=member), _Result(rows=[]), _Result(rows=[]))
    app.dependency_overrides[current_claims] = _claims(user_role="institution_admin")
    app.dependency_overrides[tenant_conn] = _conn(tenant)
    try:
        with patch("app.api.members.directory_for", lambda _iid: Down()):
            r = TestClient(app, raise_server_exceptions=False).get(
                "/members/11111111-1111-1111-1111-111111111111/audit")
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 200 and r.json()["login_history"] == "unavailable"
    assert r.json()["logins"] == []


# Dropped by db/092 (legacy in-database admin model). institution.system_group,
# commission_event and set_updated_at remain until phase B3.
_DROPPED_092 = re.compile(
    r"portal_admin\.(?:admin_users|admin_roles|admin_sessions|admin_dual_control_actions|"
    r"admin_audit_log|is_admin|has_permission|my_role_slug|my_permissions|get_user_display_name|"
    r"get_my_group|get_user_groups|get_institutions|admin_\w+_dual_control)\b"
    r"|\bget_admin_(?:audit|dual_control|me|metrics|roles|sessions|users)\b|\bdetect_portal_user_type\b"
)


def test_no_code_uses_the_legacy_admin_model_dropped_by_092():
    offenders = []
    for path in APP_DIR.rglob("*.py"):
        for no, line in enumerate(path.read_text().splitlines(), 1):
            if _DROPPED_092.search(line.split("#", 1)[0]):
                offenders.append(f"{path.relative_to(APP_DIR.parent)}:{no}: {line.strip()}")
    assert not offenders, "Objects dropped by db/092 still referenced:\n" + "\n".join(offenders)


def test_no_code_uses_the_portal_admin_schema():
    """db/093 moved the last live tables out (institution.system_group,
    billing.commission_event); db/094 drops the schema."""
    offenders = []
    for path in APP_DIR.rglob("*.py"):
        for no, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"\bportal_admin\.", line.split("#", 1)[0]):
                offenders.append(f"{path.relative_to(APP_DIR.parent)}:{no}: {line.strip()}")
    assert not offenders, "portal_admin still referenced:\n" + "\n".join(offenders)
