"""Ficium staff define the required documents (four-eyes) and can upload a bank's document
(the uploader cannot approve it): portal-api internal_admin, db/087. Validation is checked
here without a database; the SQL was run against a real cell (see the PR)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.api import internal_admin as ia

IID, DT = str(uuid.uuid4()), str(uuid.uuid4())
CTX = {"checker": str(uuid.uuid4()), "maker": str(uuid.uuid4()), "command_id": str(uuid.uuid4())}


class NoDb:
    """Validation must refuse before any SQL runs."""

    def execute(self, *a: Any, **k: Any) -> Any:
        raise AssertionError("SQL ran before validation refused the input")


def test_doc_type_set_and_document_register_are_registered_with_the_right_control() -> None:
    assert "doc_type.set" in ia.FOUR_EYES_OPS          # changes what every bank must hold
    assert "document.register" not in ia.FOUR_EYES_OPS  # one person; review is the second
    assert ia.COMMANDS["doc_type.set"] is ia._c_doc_type_set
    assert ia.COMMANDS["document.register"] is ia._c_document_register
    assert "doc_types.list" in ia.SYNC_QUERIES


GOOD_TYPE = {"code": "board_resolution", "label": "Board resolution", "is_mandatory": True}


@pytest.mark.parametrize("over", [
    {"code": "Board Resolution"}, {"code": "ab"}, {"code": "1abc"}, {"code": "a" * 42},
    {"label": "x"}, {"description": "d" * 501}, {"is_mandatory": "yes"},
    {"applies_to": []}, {"applies_to": ["casino"]}, {"applies_to": ["fintech", "fintech"]},
    {"applies_to": "fintech"}, {"sort_order": -1}, {"sort_order": True}, {"retired": "no"},
])
def test_doc_type_set_validates_before_touching_the_database(over: dict[str, Any]) -> None:
    with pytest.raises(ia.ChannelError) as e:
        ia._c_doc_type_set(NoDb(), {**GOOD_TYPE, **over}, CTX)  # type: ignore[arg-type]
    assert e.value.status == 422


def _register(**over: Any) -> dict[str, Any]:
    return {"institution_id": IID, "doc_type_id": DT, "file_name": "resolution.pdf",
            "mime_type": "application/pdf",
            "storage_path": f"{IID}/staff/{DT}/{uuid.uuid4()}.pdf", **over}


@pytest.mark.parametrize("over", [
    {"storage_path": f"{uuid.uuid4()}/staff/{DT}/{uuid.uuid4()}.pdf"},   # another bank's folder
    {"storage_path": f"{IID}/{DT}/{uuid.uuid4()}.pdf"},                  # the bank's own folder
    {"storage_path": f"{IID}/staff/{DT}/../../x.pdf"},
    {"storage_path": f"{IID}/staff/{DT}/{uuid.uuid4()}.exe"},
    {"mime_type": "application/x-msdownload"}, {"mime_type": "text/html"},
    {"file_name": "../evil.pdf"}, {"file_name": ".hidden"}, {"file_name": ""},
    {"expiry_date": "31/12/2027"},
])
def test_document_register_accepts_only_this_uploads_path_and_safe_files(
    over: dict[str, Any],
) -> None:
    with pytest.raises(ia.ChannelError) as e:
        ia._c_document_register(NoDb(), _register(**over), CTX)  # type: ignore[arg-type]
    assert e.value.status == 422


class UploaderIs:
    def __init__(self, who: str) -> None:
        self.who = who

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
        if "SELECT uploaded_by_staff" in str(stmt):
            return SimpleNamespace(fetchone=lambda: SimpleNamespace(uploaded_by_staff=self.who))
        raise AssertionError("the review must stop before changing anything")


def test_the_person_who_uploaded_a_document_cannot_approve_it() -> None:
    with pytest.raises(ia.ChannelError) as e:
        ia._c_document_review(
            UploaderIs(CTX["checker"]), {"doc_id": DT, "decision": "approve"}, CTX,  # type: ignore[arg-type]
        )
    assert e.value.status == 409 and e.value.code == "four_eyes"
