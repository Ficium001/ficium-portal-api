"""Bank-side compliance documents API (security, B2).

- A bank can only register a file in its own folder, in the exact shape
  /documents/upload-url hands out. Download signs whatever path the row holds,
  so a free-form path would let one bank read another bank's file.
- Banks never review documents: the old POST /documents/{id}/review let any
  bank admin approve or reject any bank's document through a service session,
  with no audit and no four-eyes. Review is Ficium staff only (admin channel).
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.deps import current_claims, tenant_conn
from app.main import app

INST = str(uuid.uuid4())
OTHER = str(uuid.uuid4())
DT = str(uuid.uuid4())
FILE = str(uuid.uuid4())


class Conn:
    def __init__(self) -> None:
        self.sql: list[tuple[str, dict]] = []

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
        q = " ".join(str(stmt).split())
        self.sql.append((q, params or {}))
        if "FROM institution.doc_type" in q:
            return SimpleNamespace(fetchone=lambda: SimpleNamespace(id=DT))
        path = (params or {}).get("storage_path")
        row = SimpleNamespace(_mapping={"id": "d1", "storage_path": path})
        return SimpleNamespace(fetchone=lambda: row)

    def commit(self) -> None:
        pass


def _client(conn: Conn, role: str = "institution_admin") -> TestClient:
    async def claims() -> dict[str, Any]:
        return {"sub": str(uuid.uuid4()), "institution_id": INST, "member_id": str(uuid.uuid4()),
                "user_role": role, "module_permissions": ["inst:documents"]}

    def tenant(claims: Any = None):  # noqa: ANN202
        yield conn

    app.dependency_overrides[current_claims] = claims
    app.dependency_overrides[tenant_conn] = tenant
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _clean() -> Any:
    yield
    app.dependency_overrides.clear()


def _register(conn: Conn, path: str, doc_type_id: str = DT) -> Any:
    return _client(conn).post("/documents", json={
        "doc_type_id": doc_type_id, "storage_path": path, "file_name": "licence.pdf",
        "mime_type": "application/pdf"})


def test_registers_a_file_in_its_own_folder() -> None:
    c = Conn()
    r = _register(c, f"{INST}/{DT}/{FILE}.pdf")
    assert r.status_code == 200, r.text
    insert = next(p for q, p in c.sql if "INSERT INTO institution.doc" in q)
    assert insert["storage_path"] == f"{INST}/{DT}/{FILE}.pdf" and insert["iid"] == INST


@pytest.mark.parametrize("path", [
    f"{OTHER}/{DT}/{FILE}.pdf",                     # another bank's file
    f"{INST}/staff/{DT}/{FILE}.pdf",                # staff upload slot
    f"{INST}/{DT}/../../{OTHER}/{DT}/{FILE}.pdf",   # climbs out
    f"{INST}/{uuid.uuid4()}/{FILE}.pdf",            # a different doc type's folder
    f"{INST}/{DT}/{FILE}.exe",                      # not an allowed type
    f"{INST}/{DT}/licence.pdf",                     # not a name upload-url hands out
    f"{INST}/deals/x/y/{FILE}.pdf",
])
def test_refuses_any_other_path_before_touching_the_db(path: str) -> None:
    c = Conn()
    r = _register(c, path)
    assert r.status_code == 422
    assert not any("INSERT INTO institution.doc" in q for q, _ in c.sql)


def test_doc_type_id_must_be_a_uuid() -> None:
    c = Conn()
    assert _register(c, f"{INST}/../{FILE}.pdf", doc_type_id="..").status_code == 422
    assert c.sql == []


def test_register_no_longer_writes_the_legacy_reviewer_column() -> None:
    c = Conn()
    _register(c, f"{INST}/{DT}/{FILE}.pdf")
    insert = next(q for q, _ in c.sql if "INSERT INTO institution.doc" in q)
    assert "reviewed_by =" not in insert and "reviewed_by_staff = NULL" in insert


async def _upload(path: str, **_: Any) -> dict[str, str]:
    return {"upload_url": f"https://signed.example/{path}", "storage_path": path}


def test_upload_url_is_always_in_the_banks_own_folder() -> None:
    with patch("app.api.documents.storage_signed_upload_url", _upload):
        r = _client(Conn()).post("/documents/upload-url", json={
            "doc_type_id": DT, "file_name": "a./../../x", "mime_type": "application/pdf"})
    assert r.status_code == 200, r.text
    path = r.json()["storage_path"]
    assert path.startswith(f"{INST}/{DT}/") and path.endswith(".pdf") and ".." not in path


@pytest.mark.parametrize("body", [
    {"doc_type_id": "../x", "mime_type": "application/pdf"},
    {"doc_type_id": DT, "mime_type": "text/html"},
    {"mime_type": "application/pdf"},
])
def test_upload_url_refuses_bad_input(body: dict) -> None:
    with patch("app.api.documents.storage_signed_upload_url", _upload):
        assert _client(Conn()).post("/documents/upload-url", json=body).status_code == 422


@pytest.mark.parametrize("role", ["institution_admin", "admin", "super_admin"])
def test_banks_cannot_review_documents(role: str) -> None:
    r = _client(Conn(), role).post(f"/documents/{uuid.uuid4()}/review",
                                  json={"action": "approve"})
    assert r.status_code in (404, 405)
