# ruff: noqa: E501  (prose and SQL read better on one line)
"""References: what Ficium's database holds where an on-premise bank's client data would be.

    [[bank:client:4f2a91c07b3d55e109ac4f2a91c07b3d:full_name]]     a value: table, row and column at the bank
    onprem/<bank>/deals/<deal>/<document>/<file>.pdf               a file

They look like what they are, to anyone reading a table or a log. db/130 refuses anything else in the columns
that hold client data of such a bank (institution.is_bank_reference: keep the two in step).
"""
from __future__ import annotations

import dataclasses
import hashlib
import re
import uuid
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

CLIENT_COLUMNS = ("full_name", "email", "phone", "address", "date_of_birth", "document_number")
PATH = "onprem/"
_FORM = r"\[\[bank:(client|text|document):([0-9a-f]{32}):([a-z_]{2,20})\]\]"
_REF = re.compile(_FORM)
Want = tuple[str, str, str]         # table, row, column


@dataclass(frozen=True)
class Caller:
    """For whom data is asked: the bank's own access log names them (ficium_access)."""

    institution_id: str
    id: str | None
    name: str | None
    through: str
    system: bool = False        # a program with an API key, not a person at a screen

    def who(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "through": self.through}


# Set when the caller is known (deps.py, or the signing page). Whatever is read for a request is read
# for that bank only: a reference that belongs to another bank is not followed.
caller: ContextVar[Caller | None] = ContextVar("onprem_caller", default=None)


def new_row() -> str:
    return uuid.uuid4().hex


def ref(table: str, row: str, column: str) -> str:
    return f"[[bank:{table}:{row}:{column}]]"


def is_ref(value: Any) -> bool:
    return isinstance(value, str) and _REF.fullmatch(value) is not None


def hidden(text: str) -> str:
    """For Ficium's own staff, who cannot ask a bank's database."""
    return _REF.sub("(kept at the bank)", text)


def document_row(path: str) -> str:
    """As the connector names it (store.document_id)."""
    return hashlib.sha256(path.encode()).hexdigest()[:32]


def bank_of(path: str) -> str:
    """The bank a file path belongs to. Only ever a path made here: upper case, '..' and the like are refused."""
    m = re.fullmatch(r"onprem/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/[A-Za-z0-9/_.-]{1,300}", path)
    if m is None or ".." in path:
        raise ValueError("not a file at a bank")
    return m.group(1)


def _fields(v: Any) -> dict[str, Any] | None:
    return {f.name: getattr(v, f.name) for f in dataclasses.fields(v)} if dataclasses.is_dataclass(v) and not isinstance(v, type) else None


def found_in(value: Any) -> list[Want]:
    """Every reference in a text, or anywhere inside dicts, lists and dataclasses; once each, in order."""
    seen: dict[Want, None] = {}

    def look(v: Any) -> None:
        if isinstance(v, str):
            for m in _REF.finditer(v):
                seen[(m[1], m[2], m[3])] = None
        elif isinstance(v, Mapping):
            for x in v.values():
                look(x)
        elif isinstance(v, (list, tuple, set)):
            for x in v:
                look(x)
        elif (fields := _fields(v)) is not None:
            look(fields)

    look(value)
    return list(seen)


def replaced(value: Any, values: Mapping[Want, str | None]) -> Any:
    """The same thing with the values in place. A reference that is the whole text becomes its value (None when
    the bank has none); inside a sentence, an empty text."""
    if isinstance(value, str):
        if (m := _REF.fullmatch(value)) is not None:
            return values.get((m[1], m[2], m[3]))
        return _REF.sub(lambda m: values.get((m[1], m[2], m[3])) or "", value)
    if isinstance(value, Mapping):
        return {k: replaced(v, values) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return type(value)(replaced(v, values) for v in value)
    if (fields := _fields(value)) is not None:
        return dataclasses.replace(value, **{k: replaced(v, values) for k, v in fields.items()})
    return value
