"""Test requests by API (core/test_requests.py): a bank's developers run their integration from the
request to the booking on their own, as often as they like. Included in the bank API's router."""
from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Path

from ...core import autobid_engine, test_requests
from ...core.autobid_facts import load_request, request_object
from ...core.db import service_session as _svc
from ...deps import api_key_claims
from . import schemas
from .spec import IDEMPOTENCY_KEY, TESTING, call

router = APIRouter(prefix="/v1")
_ELSEWHERE = {"not_found": "Test requests are switched off in this environment, or this one is not yours."}


@router.post("/test-requests", status_code=201, response_model=schemas.OpenRequest, response_model_exclude_unset=True,
             **call("Create a test request", "tests:write", TESTING, live=True, refused={
                 **_ELSEWHERE, "conflict": "You do not have this product, or 50 test requests are open."}))
def create_test_request(
    background: BackgroundTasks,
    body: Annotated[test_requests.TestRequestInput, Body()],
    claims: dict[str, Any] = Depends(api_key_claims),
    idempotency_key: Annotated[str | None, IDEMPOTENCY_KEY] = None,
) -> dict[str, Any]:
    """
    A request like a client's, that only your bank sees. Everything else is real: `request.new`,
    your bid, approvals, Autobid, the deal and the booking. No client is told and no fee is charged.
    """
    test_requests.require_available()
    with _svc() as conn:
        iid = claims["institution_id"]
        repeat = test_requests.made_with(conn, iid, idempotency_key, body) if idempotency_key else None
        rid = repeat or test_requests.create(conn, iid, body, test_requests.by_key(claims))
        if idempotency_key and not repeat:
            test_requests.keep_key(conn, iid, idempotency_key, body, rid)
        made = load_request(conn, rid, iid)
        conn.commit()
    assert made is not None
    if not repeat:
        background.add_task(autobid_engine.evaluate_request, rid)
    return {**request_object(made), "already_bid": False}


@router.post("/test-requests/{request_id}/answer", response_model=schemas.TestAnswered,
             **call("Answer as the test client", "tests:write", TESTING, live=True, refused={
                 **_ELSEWHERE, "conflict": "There is no offer to answer yet, or the request has ended."}))
def answer_test_request(
    request_id: Annotated[uuid.UUID, Path(description="The test request.", examples=[schemas.REQUEST])],
    body: Annotated[test_requests.TestAnswerInput, Body()],
    claims: dict[str, Any] = Depends(api_key_claims),
) -> dict[str, Any]:
    """
    Do what the client would do with your offer. `accept` starts the deal and sends `bid.accepted`,
    with an invented client to read. `reject` and `cancel` send `bid.rejected`.
    """
    test_requests.require_available()
    with _svc() as conn:
        done = test_requests.answer(conn, claims["institution_id"], request_id, body.answer, test_requests.by_key(claims))
        conn.commit()
    return done
