# ruff: noqa: E501
"""An e-sign envelope may not be raised against another bank's document.

The create-envelope form takes document_path as free text. Before this was checked, a
member could name another bank's object in the shared bucket (an object keyed by that
bank's institution_id) or step outside the bucket with "..", and the server would
download, hash, store and send it for signature. These tests build a real two-bank cell
and prove a foreign or escaped path is refused, while the bank's own objects and the
bare logical names the current flow still uses go through.
"""
from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.api import esign


def test_document_path_allowed_unit() -> None:
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    # The bank's own objects
    assert esign._document_path_allowed(a, f"{a}/deals/{uuid.uuid4()}/{uuid.uuid4()}/f.pdf")
    assert esign._document_path_allowed(a, f"doc-templates/{a}/generated/{uuid.uuid4()}/f.pdf")
    assert esign._document_path_allowed(a, f"{a}/{uuid.uuid4()}/f.pdf")       # compliance doc
    # A bare logical name carries no institution segment: left to the existing flow
    assert esign._document_path_allowed(a, "x.pdf")
    # Another bank's object, both layouts
    assert not esign._document_path_allowed(a, f"{b}/deals/{uuid.uuid4()}/{uuid.uuid4()}/f.pdf")
    assert not esign._document_path_allowed(a, f"doc-templates/{b}/generated/{uuid.uuid4()}/f.pdf")
    # Escapes and nonsense
    assert not esign._document_path_allowed(a, f"../other-bucket/{a}/f.pdf")
    assert not esign._document_path_allowed(a, f"/{a}/f.pdf")
    assert not esign._document_path_allowed(a, "")


@pytest.fixture()
def _no_storage_or_mail(monkeypatch: pytest.MonkeyPatch) -> None:
    """Storage and email are stubbed: these tests are about authorisation, not I/O. If
    the scope check ever lets a foreign path through, this records that the bytes were read."""
    seen: dict[str, Any] = {"downloaded": []}

    async def _download(path: str) -> bytes:
        seen["downloaded"].append(path)
        return b"%PDF-1.4 stub"

    async def _send(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(esign, "_storage_download", _download)
    monkeypatch.setattr(esign, "_send_email", _send)
    monkeypatch.setenv("ESIGN_OTP_PEPPER", "x")
    return seen


def _give_esign(bank: Any) -> None:
    bank.q("UPDATE institution.system_group SET module_permissions = '{*,inst:esign}' "
           "WHERE slug = 'institution_admin'")


def _body(iid_path: str) -> dict[str, Any]:
    return {"entity_type": "custom", "entity_id": str(uuid.uuid4()), "title": "t",
            "document_path": iid_path, "borrower_name": "B", "borrower_email": "b@x.test",
            "countersigner_name": "C", "countersigner_email": "c@x.test", "countersigner_ref": str(uuid.uuid4())}


def test_foreign_and_escaped_paths_refused(bank: Any, api: Any, _no_storage_or_mail: Any) -> None:
    _give_esign(bank)
    foreign = f"{bank.b}/deals/{uuid.uuid4()}/{uuid.uuid4()}/stolen.pdf"   # bank.b is the OTHER bank
    escape = f"../other-bucket/{uuid.uuid4()}.pdf"
    for path in (foreign, escape, f"doc-templates/{bank.b}/generated/{uuid.uuid4()}/x.pdf"):
        r = api("ann").post("/esign/envelopes", json=_body(path))
        assert r.status_code == 404, (path, r.status_code, r.text)
    assert _no_storage_or_mail["downloaded"] == [], "a refused path still reached storage"


def test_missing_fields_are_422_not_500(bank: Any, api: Any, _no_storage_or_mail: Any) -> None:
    _give_esign(bank)
    r = api("ann").post("/esign/envelopes", json={"title": "t"})
    assert r.status_code == 422, r.text


def test_own_path_is_accepted(bank: Any, api: Any, _no_storage_or_mail: Any) -> None:
    _give_esign(bank)
    own = f"{bank.a}/deals/{uuid.uuid4()}/{uuid.uuid4()}/mine.pdf"   # bank.a is ann's bank
    r = api("ann").post("/esign/envelopes", json=_body(own))
    assert r.status_code == 200, r.text
    assert r.json()["envelope_id"]
    assert _no_storage_or_mail["downloaded"] == [own]
