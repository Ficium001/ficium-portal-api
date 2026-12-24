# ruff: noqa: E501  (SQL and message text)
"""One shape for every error answer:

    {"error": "missing_scope", "detail": "This API key does not have ...", "request_id": "..."}

`error` is for programs and never changes its meaning; `detail` is a sentence for people and may be
reworded; `request_id` finds the call in the bank's own call log and in ours. Input that cannot be
read (422) also lists `fields`: [{"field": "rate", "message": "..."}]. What was sent is not repeated.

A route raises Problem(status, code, detail) where a program needs to tell the case apart, and a
plain HTTPException everywhere else: its code then follows from the status.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

BY_STATUS = {
    400: "bad_request", 401: "not_signed_in", 403: "forbidden", 404: "not_found",
    405: "method_not_allowed", 409: "conflict", 410: "gone", 413: "too_large", 415: "unsupported_type",
    422: "invalid_input", 429: "rate_limited", 500: "internal_error", 503: "unavailable",
}


@dataclass(frozen=True)
class BankCode:
    status: int
    means: str
    fix: str        # what the bank's developer or administrator does about it


_WAIT = "Try again after the seconds in `Retry-After`."

# Every code a bank's system can get from /v1. Shown in the reference (/v1/docs/errors) and next to
# each failed call in the portal, so the advice is written once.
BANK_CODES: dict[str, BankCode] = {
    "missing_api_key": BankCode(401, "No API key was sent.", "Send `Authorization: Bearer fic_live_...` with every call."),
    "invalid_api_key": BankCode(401, "We do not know this key.", "Check that all of it was copied, and nothing else."),
    "api_key_not_approved": BankCode(401, "The key waits for approval.", "A second administrator approves it in the portal, under Approvals."),
    "api_key_rejected": BankCode(401, "The key was not approved.", "Create a new one."),
    "api_key_expired": BankCode(401, "The key has ended.", "Create a new one. Next time replace it before it ends: both work while you switch."),
    "api_key_revoked": BankCode(401, "An administrator stopped this key.", "Create a new one for this system."),
    "not_an_api_key": BankCode(403, "A portal sign-in was sent, not an API key.", "Create a key in the portal, under API keys."),
    "institution_suspended": BankCode(403, "Your institution is suspended.", "Contact Ficium."),
    "institution_not_live": BankCode(403, "Your institution is not live on Ficium yet.", "Requests and bids open once Ficium approves it."),
    "missing_scope": BankCode(403, "The key does not have this permission.", "Create a key with the permission that the message names."),
    "forbidden": BankCode(403, "Not allowed for your institution.", "Contact Ficium if you expected this to work."),
    "not_found": BankCode(404, "It does not exist, or is not yours.", "Check the id, and that it comes from the same environment."),
    "unknown_address": BankCode(404, "There is no such address.", "Compare it with the reference, letter by letter."),
    "method_not_allowed": BankCode(405, "This address does not take this method.", "The message says which it takes."),
    "conflict": BankCode(409, "Not possible in the current state.", "The message says why. Read the bid or the deal again before you retry."),
    "invalid_input": BankCode(422, "Something is missing or wrong.", "The message and `fields` name what to correct. The same call will fail again."),
    "rate_limited": BankCode(429, "Too many calls.", _WAIT + " Webhooks save you from polling."),
    "internal_error": BankCode(500, "Our fault.", "Try again later. If it stays, send Ficium the `request_id`."),
    "unavailable": BankCode(503, "Ficium is busy.", _WAIT),
    "channel_paused": BankCode(503, "Ficium has paused the bank API.", _WAIT),
    "bank_data_unreachable": BankCode(503, "Your own database did not answer. Only on-premise banks see this.", _WAIT + " If it stays, look at the log of the Ficium connector at your bank."),
}


class Problem(HTTPException):
    def __init__(self, status_code: int, code: str, detail: str,
                 headers: dict[str, str] | None = None) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.code = code


def code_for(status: int) -> str:
    return BY_STATUS.get(status) or ("bad_request" if status < 500 else "internal_error")


def problem_response(request: Request, status: int, code: str, detail: Any,
                     headers: dict[str, str] | None = None, **more: Any) -> JSONResponse:
    # Kept for the call log (core/call_log.py), which writes after the answer is made.
    request.state.problem = (code, detail if isinstance(detail, str) else None)
    return JSONResponse(status_code=status, headers=headers, content=jsonable_encoder({
        "error": code, "detail": detail, **more,
        "request_id": getattr(request.state, "request_id", None)}))


def _field(error: Any) -> dict[str, str]:
    where = [str(p) for p in error["loc"]]
    name = ".".join(where[1:] or where)
    return {"field": name, "message": error["msg"].removeprefix("Value error, ")}


async def _http_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, StarletteHTTPException)
    headers = dict(exc.headers) if exc.headers else None
    code = (getattr(exc, "code", None) or (headers or {}).get("X-Ficium-Reason")
            or code_for(exc.status_code))
    return problem_response(request, exc.status_code, code, exc.detail, headers)


async def _unreadable(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, RequestValidationError)
    fields = [_field(e) for e in exc.errors()]
    said = " ".join(f"{f['field']}: {f['message'].rstrip('.')}." for f in fields[:5])
    return problem_response(request, 422, "invalid_input", said, fields=fields)


def install(app: FastAPI) -> None:
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _unreadable)
