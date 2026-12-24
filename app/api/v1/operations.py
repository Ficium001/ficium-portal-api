"""The calls of the bank API by operationId, which is what the call log keeps (db/127): what each is
called, and where the reference explains it. For the screens that show what a bank's systems did."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi.routing import APIRoute

from ...core.problems import BANK_CODES
from . import marketplace


@dataclass(frozen=True)
class Operation:
    title: str
    method: str
    path: str
    docs: str           # its page in the reference, on this service


OPERATIONS: dict[str, Operation] = {
    r.name: Operation(str(r.summary), next(iter(r.methods or ())), r.path, f"/v1/docs/{r.name.replace('_', '-')}")
    for r in marketplace.router.routes if isinstance(r, APIRoute)
}


def title_of(operation: str | None) -> str:
    known = OPERATIONS.get(operation or "")
    return known.title if known else "Another address"


def explain(call: dict[str, Any]) -> dict[str, Any]:
    """A row of the call log with its name, its page, and for a failed one what to do about it."""
    known, code = OPERATIONS.get(call["operation"] or ""), BANK_CODES.get(call["error"] or "")
    return {**call, "title": title_of(call["operation"]), "docs": known.docs if known else "/v1/docs",
            "means": code.means if code else None, "fix": code.fix if code else None}
