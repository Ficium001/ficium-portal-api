"""DELETE /api-keys/{id}: a revoked key that booked loans or recorded credit
decisions cannot be deleted (db/077, ON DELETE RESTRICT). The endpoint must
answer 409 with a clear reason, not a 500."""
from __future__ import annotations

import os
import uuid
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")
os.environ.setdefault("APP_DATABASE_URL", "postgresql://test:test@localhost:5432/test")
os.environ.setdefault("APP_SERVICE_SECRET", "test-secret-1234")

from app.deps import current_claims, tenant_conn  # noqa: E402
from app.main import app  # noqa: E402

INST = str(uuid.uuid4())
KEY = str(uuid.uuid4())


class _R:
    def __init__(self, row: Any = None) -> None:
        self._row = row

    def fetchone(self) -> Any:
        return self._row


class Conn:
    def __init__(self, mode: str) -> None:
        self.mode = mode  # "deleted" | "active" | "has_history"
        self.committed = self.rolled_back = False

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _R:
        if "DELETE FROM institution.api_key" in str(stmt):
            if self.mode == "has_history":
                raise IntegrityError(str(stmt), params, Exception(
                    'update or delete on table "api_key" violates foreign key constraint '
                    '"loan_booking_api_key_id_fkey"'))
            return _R(SimpleNamespace(id=KEY) if self.mode == "deleted" else None)
        return _R()

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True


def _client(conn: Conn) -> TestClient:
    app.dependency_overrides[tenant_conn] = lambda: conn
    claims = {"sub": str(uuid.uuid4()), "institution_id": INST}
    app.dependency_overrides[current_claims] = lambda: claims
    return TestClient(app)


def teardown_function() -> None:
    app.dependency_overrides.clear()


def test_delete_revoked_key_without_history() -> None:
    conn = Conn("deleted")
    r = _client(conn).delete(f"/api-keys/{KEY}")
    assert r.status_code == 204
    assert conn.committed


def test_delete_active_key_is_refused() -> None:
    r = _client(Conn("active")).delete(f"/api-keys/{KEY}")
    assert r.status_code == 409
    assert "active" in r.json()["detail"]


def test_delete_key_with_bookings_is_409_not_500() -> None:
    conn = Conn("has_history")
    r = _client(conn).delete(f"/api-keys/{KEY}")
    assert r.status_code == 409
    assert "bookings or credit decisions" in r.json()["detail"]
    assert conn.rolled_back and not conn.committed
