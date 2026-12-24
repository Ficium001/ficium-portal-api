# ruff: noqa: E501  (prose and SQL read better on one line)
"""Putting the bank's values where the references are.

fill() does it for anything that is about to be used here: a report, a letter, an email. For what goes to a
screen or a bank's system nobody has to remember: FillAnswers looks at every JSON answer to somebody of an
on-premise bank on its way out. One question to the bank for the whole answer, however many clients are in it.

Nothing is remembered between two answers. When the bank's database cannot be reached, a screen still opens: the
words UNREACHABLE stand where the client's data would be, and the header HEADER gives the reason, on which the
portal shows its notice. It says "ok" when the values are there, and the notice goes. A system gets an error
instead: it must not store those words as a name.
"""
from __future__ import annotations

import json
from typing import Any

import structlog
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..aio import run_async
from . import queue, refs

log = structlog.get_logger()

HEADER = "Ficium-Bank-Data"
UNREACHABLE = "(at your bank, not available now)"
MISSING = "(not in your bank's database)"
AT_ONCE = 2000
_MARK = b"[[bank:"


async def values(institution_id: str, wanted: list[refs.Want], who: dict[str, Any]) -> dict[refs.Want, str | None]:
    got: dict[refs.Want, str | None] = {}
    for i in range(0, len(wanted), AT_ONCE):
        some = wanted[i:i + AT_ONCE]
        head, _ = await queue.look_up(institution_id, {"op": "read", "want": [list(w) for w in some], "who": who})
        missing = set(head["missing"])
        if missing:
            log.error("bank_records_missing", institution_id=institution_id, count=len(missing))
        got |= {w: MISSING if w[1] in missing else v for w, v in zip(some, head["values"], strict=True)}
    return got


async def fill(value: Any, institution_id: Any, through: str = "Ficium") -> Any:
    """The same thing with the bank's values in it. Raises BankStoreError when they cannot be had. `through`: what
    the bank's access log says when no person or system of theirs asked."""
    wanted = refs.found_in(value)
    if not wanted:
        return value
    caller = refs.caller.get()
    if caller is not None and caller.institution_id != str(institution_id):
        raise PermissionError("another bank's client data")
    who = caller.who() if caller else {"through": through}
    return refs.replaced(value, await values(str(institution_id), wanted, who))


def filled(value: Any, institution_id: Any) -> Any:
    """fill() from a plain `def` route."""
    return run_async(fill, value, institution_id) if refs.found_in(value) else value


class FillAnswers:
    """ASGI middleware: the bank's values into every JSON answer that has references in it. Only once the route
    is done, so that no database connection of it is held while the bank is asked."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        nobody = refs.caller.set(None)      # set in deps.py once the caller is known
        start: Message | None = None
        body: list[bytes] = []

        async def outgoing(message: Message) -> None:
            nonlocal start
            if message["type"] == "http.response.start" and self._caller(scope) is not None \
                    and MutableHeaders(raw=message["headers"]).get("content-type", "").startswith("application/json"):
                start = message
            elif start is None:
                await send(message)
            elif message["type"] == "http.response.body":
                body.append(message.get("body", b""))

        try:
            await self.app(scope, receive, outgoing)
        finally:
            refs.caller.reset(nobody)
        if start is not None:
            raw = b"".join(body)
            if _MARK in raw:
                raw = await self._filled(scope, start, raw)
            await send(start)
            await send({"type": "http.response.body", "body": raw, "more_body": False})

    @staticmethod
    def _caller(scope: Scope) -> refs.Caller | None:
        found: refs.Caller | None = scope.get("state", {}).get("onprem_caller")
        return found

    async def _filled(self, scope: Scope, start: Message, raw: bytes) -> bytes:
        caller = self._caller(scope)
        assert caller is not None
        answer, headers = json.loads(raw), MutableHeaders(raw=start["headers"])
        wanted = refs.found_in(answer)
        headers[HEADER] = "ok"
        try:
            got = await values(caller.institution_id, wanted, caller.who())
        except queue.BankStoreError as e:
            log.warning("answer_without_bank_data", institution_id=caller.institution_id, code=e.code, path=scope["path"])
            headers[HEADER] = e.code
            if caller.system:
                start["status"] = 503
                headers["Retry-After"] = "30"
                answer = {"error": "bank_data_unreachable", "detail": e.said, "request_id": scope["state"].get("request_id")}
                scope["state"]["problem"] = (answer["error"], e.said)       # the bank's call log
            got = dict.fromkeys(wanted, UNREACHABLE)
        made = json.dumps(refs.replaced(answer, got), ensure_ascii=False, separators=(",", ":")).encode()
        headers["Content-Length"] = str(len(made))
        headers["Cache-Control"] = "no-store"
        return made
