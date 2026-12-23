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

# What a bank's system can get from /v1, and what to do about it. Served in /v1/docs.
BANK_CODES: dict[str, str] = {
    "missing_api_key": "401. Send `Authorization: Bearer fic_live_...`.",
    "invalid_api_key": "401. We do not know this key. Check that all of it was copied.",
    "api_key_not_approved": "401. A second administrator has not approved the key yet.",
    "api_key_rejected": "401. The key was not approved. Create a new one.",
    "api_key_expired": "401. Create a new key, or replace a key before it ends.",
    "api_key_revoked": "401. An administrator stopped this key.",
    "not_an_api_key": "403. A portal sign-in does not work here.",
    "institution_suspended": "403. Contact Ficium.",
    "institution_not_live": "403. Your institution is not live on Ficium yet.",
    "missing_scope": "403. The key may not do this. Create one that may.",
    "forbidden": "403. Not allowed for your institution.",
    "not_found": "404. It does not exist, or is not yours.",
    "method_not_allowed": "405. This address does not take this method.",
    "conflict": "409. Not possible in the current state; `detail` says why.",
    "invalid_input": "422. `fields` names what to correct.",
    "rate_limited": "429. Wait for the seconds in `Retry-After`.",
    "internal_error": "500. Our fault. Try again later; quote `request_id` if it stays.",
    "unavailable": "503. Try again after `Retry-After`.",
    "channel_paused": "503. Ficium paused the bank API. Try again after `Retry-After`.",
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
