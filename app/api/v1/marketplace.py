"""The bank API, /v1: a bank's own systems, signed in with an API key (deps.api_key_claims).

Every route names the scope its key must hold (core/scopes.py). Portal sign-ins are refused
here: people use the portal's own routes, where their group's permissions apply.

  GET  /v1/requests                             marketplace:read
  GET  /v1/bids                                 bids:read
  POST /v1/bids, /v1/bids/{id}/improve          bids:write
  POST /v1/bids/{id}/answer                     bids:write
  PUT  /v1/pipeline/{id}/stages/{id}/advance    pipeline:write
  *    /v1/pipeline/{id}/booking...             pipeline:write
  POST /v1/pipeline/{id}/credit-decision        pipeline:write
  GET  /v1/pipeline, /v1/pipeline/{id}          pipeline:read    (deals.py)
  GET  /v1/bids/{id}/client                     clients:read     (deals.py)
  GET  /v1/analytics/summary                    analytics:read
  POST /v1/test-requests, .../{id}/answer       tests:write      (testing.py)

The shape of an answer is stable: a breaking change would go to /v2. Documented for banks at
/v1/docs and in docs/API-INTEGRATION-GUIDE.md.
"""

from __future__ import annotations

import json
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from ...core import repeats
from ...core.answers import AnswerBody, record_answer
from ...core.autobid_facts import REQUEST_SQL, request_object
from ...core.bidding import refusal
from ...core.booking import (
    BookingInput,
    ClosureInput,
    fee_inputs,
    record_booking,
    record_closure,
)
from ...core.client_tiers import add_tiers
from ...core.credit_decision import CreditDecisionInput, record_decision
from ...core.db import service_session as _svc
from ...core.fees import FeeStructure
from ...core.ratelimit import limiter
from ...deps import api_key_claims
from ..bids import ImproveBody, conditions_text, stored_conditions
from ..pipeline import complete_deal, documents_gate, queue_stage_changed
from . import deals, schemas, testing
from .deals import BID_ID, LOAN_ID, STAGE_ID
from .paging import Paged
from .spec import BIDS, DEALS, FIGURES, IDEMPOTENCY_KEY, call

router = APIRouter(prefix="/v1")
router.routes.extend(deals.router.routes + testing.router.routes)   # one list: /v1/docs and unknown.py read it


# ---------------------------------------------------------------------------
# GET /v1/requests — Browse marketplace requests eligible for this institution
# ---------------------------------------------------------------------------

@router.get("/requests", response_model=schemas.RequestList, response_model_exclude_unset=True,
            **call("List open requests", "marketplace:read", BIDS, live=True))
def list_requests(
    paged: Paged,
    claims: dict[str, Any] = Depends(api_key_claims),
    product_type: str | None = Query(default=None, max_length=40, description="Only this product.", examples=["personal_loan"]),
    amount_min: float | None = Query(default=None, description="Only this amount or more, in your own currency.", examples=[50000]),
    amount_max: float | None = Query(default=None, description="Only this amount or less, in your own currency.", examples=[500000]),
) -> dict[str, Any]:
    """
    The client requests you can bid on now: your products, your market, still open, and not
    declined by you. Newest first. The client is anonymous until they accept a bid. One that closes
    leaves this list.
    """
    iid = claims["institution_id"]
    where = """
        WHERE r.status = 'bidding' AND r.bid_window_closes_at > now()
          AND r.country = institution.home_market(CAST(:iid AS uuid))
          AND (r.test_for IS NULL OR r.test_for = CAST(:iid AS uuid))
          AND EXISTS (SELECT 1 FROM institution.product_config pc
                       WHERE pc.institution_id = CAST(:iid AS uuid)
                         AND pc.product_id = r.product_id AND pc.enabled = true)
          AND NOT EXISTS (SELECT 1 FROM marketplace.request_decline d
                           WHERE d.request_id = r.id AND d.institution_id = CAST(:iid AS uuid))
          AND (CAST(:pt AS text) IS NULL OR coalesce(r.params ->> 'app_product_type',
               integration.app_type_for_product(p.code)) = CAST(:pt AS text))
          AND (CAST(:amin AS numeric) IS NULL OR r.amount * r.home_rate >= CAST(:amin AS numeric))
          AND (CAST(:amax AS numeric) IS NULL OR r.amount * r.home_rate <= CAST(:amax AS numeric))
          AND (CAST(:since AS timestamptz) IS NULL OR r.updated_at >= :since)
    """
    params: dict[str, Any] = {"iid": iid, "pt": product_type, "amin": amount_min,
                              "amax": amount_max, **paged.params}
    with _svc() as conn:
        rows = conn.execute(
            # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL; values are bound)
            text(REQUEST_SQL + where + paged.sql("r.created_at", "r.updated_at", "r.id")),
            params,
        ).mappings().all()
        rows, next_cursor = paged.cut(rows, "created_at", "id")
        asked = add_tiers(conn, iid, rows)
        total = conn.execute(
            # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
            text("SELECT count(*) FROM marketplace.request r "
                 "JOIN catalog.product p ON p.id = r.product_id " + where),
            params,
        ).scalar()
        mine = {str(x[0]) for x in conn.execute(text("""
            SELECT request_id FROM marketplace.bid
             WHERE institution_id = CAST(:iid AS uuid) AND status <> 'withdrawn'
               AND request_id = ANY (CAST(:ids AS uuid[]))
        """), {"iid": iid, "ids": [str(r["id"]) for r in rows]}).fetchall()} if rows else set()

    return {
        "total": total,
        "limit": paged.limit,
        "next_cursor": next_cursor,
        "requests": [{**request_object(r), "updated_at": r["updated_at"], "already_bid": str(r["id"]) in mine}
                     for r in asked],
    }


# ---------------------------------------------------------------------------
# GET /v1/bids — List institution's own bids
# ---------------------------------------------------------------------------

@router.get("/bids", response_model=schemas.BidList, **call("List your bids", "bids:read", BIDS))
def list_bids(
    paged: Paged,
    claims: dict[str, Any] = Depends(api_key_claims),
    status: str | None = Query(default=None, description="Only bids in this state.", examples=["submitted"]),
) -> dict[str, Any]:
    """Your bids and what became of them, newest first."""
    iid = claims["institution_id"]

    with _svc() as conn:
        params: dict[str, Any] = {"iid": iid, **paged.params}
        filters = ["b.institution_id = CAST(:iid AS uuid)"]
        if status:
            filters.append("b.status = :status")
            params["status"] = status
        if paged.since:
            filters.append("b.updated_at >= :since")
        where = " AND ".join(filters)

        rows = conn.execute(
            # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
            text(f"""
                SELECT
                    b.id, b.request_id, b.status,
                    b.rate, b.rate_type, b.amount_offered, b.term_months,
                    b.rate_valid_days, b.conditions, b.fee_structure, b.submitted_at, b.updated_at, b.expires_at,
                    marketplace.accept_by(b.id) AS accept_by, b.version, b.closed_reason, r.currency,
                    coalesce(r.params ->> 'app_product_type',
                             integration.app_type_for_product(p.code)) AS product_type,
                    r.amount AS amount_requested, r.ficium_risk_tier,
                    CASE WHEN bt.bid_id IS NOT NULL THEN jsonb_build_object('source', bt.source, 'code', bt.code, 'name', bt.name) END AS client_tier
                FROM marketplace.bid b
                JOIN marketplace.request r ON r.id = b.request_id
                JOIN catalog.product p ON p.id = r.product_id
                LEFT JOIN marketplace.bid_tier bt ON bt.bid_id = b.id
                WHERE {where} {paged.sql("b.submitted_at", "b.updated_at", "b.id")}
            """),
            params,
        ).mappings().all()
        rows, next_cursor = paged.cut(rows, "submitted_at", "id")

        total = conn.execute(
            # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
            text(f"SELECT COUNT(*) FROM marketplace.bid b WHERE {where}"),
            params,
        ).scalar()

    return {
        "total": total,
        "limit": paged.limit,
        "next_cursor": next_cursor,
        "bids": [{**r, "conditions": conditions_text(r["conditions"]),
                  "counter_reason": r["conditions"].get("counter_reason") if isinstance(r["conditions"], dict) else None}
                 for r in rows],
    }


# ---------------------------------------------------------------------------
# POST /v1/bids — Submit a bid programmatically from institution LOS
# ---------------------------------------------------------------------------

class BidSubmitRequest(BaseModel):
    request_id: uuid.UUID = Field(..., description="The request, from `GET /v1/requests`.", examples=[schemas.REQUEST])
    # A fraction, as every bid is stored and shown: 0.0875 = 8.75 % a year. Was gt=0, lt=100,
    # which let a bank send 8.75 meaning 8.75 % and have it shown as 875 %.
    rate: float = Field(..., gt=0, le=1, description="Yearly rate as a fraction: 0.0875 is 8.75 %.", examples=[0.0875])
    rate_type: str = Field(..., pattern="^(fixed|variable)$", description="`fixed` or `variable`.", examples=["fixed"])
    amount_offered: float = Field(..., gt=0, examples=[250000],
                                  description="What you offer. Less than was asked is a counter-offer: say why in `counter_reason`.")
    term_months: int = Field(..., gt=0, le=600, description="Term in months.", examples=[60])
    rate_valid_days: int = Field(default=30, ge=1, le=365, description="How many days the offer stands.", examples=[30])
    conditions: str | None = Field(default=None, max_length=2000, examples=["Subject to income verification."],
                                   description="Your conditions. The client reads them.")
    counter_reason: str | None = Field(default=None, max_length=300, examples=[None],
                                       description="Why you offer less than was asked. The client reads it.")
    # {"fees": [{"label", "type": fixed|percent, "value", "when": upfront|monthly}],
    #  "reference": {"code", "margin_pct"}, "late_charges": "..."}. Ficium adds "quote".
    fee_structure: FeeStructure | None = Field(
        default=None, examples=[schemas.FEES],
        description="Every fee the client pays. Ficium works out the APR from it, so leave none out.")


class BidImproveRequest(ImproveBody):
    """Only better terms for the client: a lower rate or fee, a higher amount, or longer validity with one of them."""


def _send(claims: dict[str, Any], category: str, payload: dict[str, Any],
          idempotency_key: str | None) -> JSONResponse:
    """One bid action, under the bank's own four-eyes switch (Setup > Controls).

    201 = it took effect. 202 = a second person in the bank must approve it in the portal
    first; look for it in GET /v1/bids. The maker of record is the person who asked for the
    API key, so somebody else has to approve.
    """
    if idempotency_key:
        payload["idempotency_key"] = idempotency_key
    try:
        with _svc() as conn:
            res = conn.execute(
                text("SELECT marketplace.submit_for_key(CAST(:k AS uuid), :c, CAST(:p AS jsonb))"),
                {"k": claims["key_id"], "c": category, "p": json.dumps(payload)},
            ).scalar_one()
            conn.commit()
    except DBAPIError as exc:
        raise refusal(exc) from exc
    live = res["status"] == "executed"
    return JSONResponse(status_code=201 if live else 202, content={
        "id": res.get("bid_id"), "action_id": res["action_id"],
        "status": "submitted" if live else ("pending_approval" if res["status"] == "pending" else res["status"]),
    })


_SENT = {
    201: (schemas.BidSent, "The client has it."),
    202: (schemas.BidSent, "Your bank asks for a second person on bids. Somebody other than the person who asked for "
                           "the key approves it in the portal; then it is in `GET /v1/bids`."),
}



@router.post("/bids", status_code=201, response_model=None, **call(
    "Place a bid", "bids:write", BIDS, live=True, answers=_SENT, refused={
        "conflict": "Bidding on the request has closed, or your bank has a bid on it already.",
        "invalid_input": "A field is wrong, or the offer is outside your product limits."}))
@limiter.limit("60/minute")  # tighter than global default — bid writes are the key abuse vector
def submit_bid(
    request: Request,  # required by slowapi's per-route limiter
    body: Annotated[BidSubmitRequest, Body()],
    claims: dict[str, Any] = Depends(api_key_claims),
    idempotency_key: Annotated[str | None, IDEMPOTENCY_KEY] = None,
) -> JSONResponse:
    """
    Offers your terms on an open request. The same rules hold as in the portal: a product you
    offer, your own limits, one bid for each request. Always send an `Idempotency-Key`, so a
    retry is safe. At most 60 a minute for each key.
    """
    p = body.model_dump(mode="json", exclude_none=True, exclude={"conditions", "counter_reason"})
    words = stored_conditions(text=body.conditions, counter_reason=body.counter_reason)
    if words:
        p["conditions"] = words
    return _send(claims, "bid.submit", p, idempotency_key)


@router.post("/bids/{bid_id}/improve", status_code=201, response_model=None, **call(
    "Improve a bid", "bids:write", BIDS, live=True, answers=_SENT, refused={
        "conflict": "The bid is no longer open, was improved before, or the new terms are not better.",
        "invalid_input": "A field is wrong, or the offer is outside your product limits."}))
@limiter.limit("60/minute")
def improve_bid(
    request: Request,
    bid_id: Annotated[uuid.UUID, BID_ID],
    body: Annotated[BidImproveRequest, Body()],
    claims: dict[str, Any] = Depends(api_key_claims),
    idempotency_key: Annotated[str | None, IDEMPOTENCY_KEY] = None,
) -> JSONResponse:
    """
    Better terms on a bid the client still has, before the window closes: a lower rate or fee,
    a higher amount, or longer validity with one of them. Send only what changes. Most markets
    allow it once for each bid.
    """
    return _send(claims, "bid.improve", {**body.payload(), "bid_id": str(bid_id)}, idempotency_key)


@router.post("/bids/{bid_id}/answer", response_model=schemas.BidAnswer, **call(
    "Answer a client who accepted", "bids:write", BIDS, live=True, refused={
        "conflict": "This client already has an answer.",
        "invalid_input": "`declined` needs a reason, and `confirmed` takes none."}))
@limiter.limit("60/minute")
def answer_bid(
    request: Request,
    bid_id: Annotated[uuid.UUID, BID_ID],
    body: Annotated[AnswerBody, Body()],
    claims: dict[str, Any] = Depends(api_key_claims),
) -> dict[str, Any]:
    """
    Will you lend? The client sees the date your answer is due, `due_at`. If you run the deal on
    Ficium, your credit decision answers for you. After `declined` you can no longer read who the
    client is. The same answer sent twice is harmless.
    """
    with _svc() as conn:
        return record_answer(conn, str(claims["institution_id"]), str(bid_id), body, actor=None, email=None, role="api_key")


# ---------------------------------------------------------------------------
# PUT /v1/pipeline/{loan_id}/stages/{stage_id}/advance
# ---------------------------------------------------------------------------

class StageAdvanceRequest(BaseModel):
    note: str | None = Field(default=None, max_length=1000, examples=["Documents checked in LOS"],
                             description="A note for your colleagues, kept on the stage.")


@router.put("/pipeline/{loan_id}/stages/{stage_id}/advance", response_model=schemas.StageMoved, **call(
    "Complete a stage", "pipeline:write", DEALS, refused={
        "not_found": "The deal or the stage is not yours.",
        "conflict": "It is not the active stage, a required document is open, or it is the credit decision "
                    "stage. `detail` says which."}))
def advance_pipeline_stage(
    loan_id: Annotated[uuid.UUID, LOAN_ID],
    stage_id: Annotated[uuid.UUID, STAGE_ID],
    body: Annotated[StageAdvanceRequest, Body()],
    claims: dict[str, Any] = Depends(api_key_claims),
) -> dict[str, Any]:
    """
    Completes the stage the deal is at and starts the next one, or completes the deal after the
    last. Where your workflow asks for a second person, the stage waits as `awaiting_approval`
    until a colleague approves it in the portal. Sent again for a stage that is done, it changes
    nothing and answers the same.
    """
    iid, deal, stage_ref = claims["institution_id"], str(loan_id), str(stage_id)

    with _svc() as conn:
        # Held until the end: two calls at the same moment would each move the deal on.
        status = repeats.lock_deal(conn, iid, deal)
        if status is None:
            raise HTTPException(status_code=404, detail="Pipeline not found.")
        if status in ("active", "completed") and (done := repeats.stage(conn, deal, stage_ref)):
            return done
        if status != "active":
            raise HTTPException(status_code=409, detail=f"Pipeline is {status}.")

        # Verify stage belongs to this pipeline and is in_progress
        stage = conn.execute(
            text("""
                SELECT psi.id, psi.status, psi.position,
                       psd.stage_key, psd.borrower_label, psd.requires_maker_checker,
                       psd.approval_route, psd.decision_source
                FROM marketplace.pipeline_stage_instance psi
                JOIN institution.pipeline_stage_def psd ON psd.id = psi.stage_def_id
                WHERE psi.id          = CAST(:sid AS uuid)
                  AND psi.pipeline_id = CAST(:lid AS uuid)
            """),
            {"sid": stage_ref, "lid": deal},
        ).fetchone()
        if stage is None:
            raise HTTPException(status_code=404, detail="Stage not found in this pipeline.")
        if stage.status != "active":
            raise HTTPException(status_code=409, detail=f"Stage is {stage.status}, not active.")

        # The credit stage is never ticked through from outside. Before Oct 2026
        # this endpoint ignored approval_route, so any pipeline:write key could
        # complete credit approval without the committee or DoA limits.
        if stage.approval_route:
            if stage.decision_source == "external":
                raise HTTPException(status_code=409, detail=(
                    "This is the credit decision stage. Record the decision with "
                    "POST /v1/pipeline/{loan_id}/credit-decision."))
            raise HTTPException(status_code=409, detail=(
                "This is the credit decision stage. It is decided in Ficium's approval "
                "engine; submit it from the portal."))

        documents_gate(conn, deal, stage_ref)

        if stage.requires_maker_checker:
            conn.execute(
                text("""
                    UPDATE marketplace.pipeline_stage_instance
                    SET status = 'awaiting_approval', submitted_at = now(),
                        notes = COALESCE(:note, notes), updated_at = now()
                    WHERE id = CAST(:sid AS uuid)
                """),
                {"sid": stage_ref, "note": body.note},
            )
            queue_stage_changed(conn, iid, deal, stage_ref, "awaiting_approval", note=body.note)
            conn.commit()
            return {
                "loan_id": deal, "stage_id": stage_ref, "stage_key": stage.stage_key,
                "status": "awaiting_approval", "pipeline_completed": False, "next_stage_id": None,
            }

        # Complete this stage
        conn.execute(
            text("""
                UPDATE marketplace.pipeline_stage_instance
                SET status       = 'completed',
                    completed_at = now(),
                    notes        = COALESCE(:note, notes),
                    updated_at   = now()
                WHERE id = CAST(:sid AS uuid)
            """),
            {"sid": stage_ref, "note": body.note},
        )

        # Activate the next stage if it exists
        next_stage = conn.execute(
            text("""
                UPDATE marketplace.pipeline_stage_instance
                SET status     = 'active',
                    started_at = now(),
                    updated_at = now()
                WHERE pipeline_id = CAST(:lid AS uuid)
                  AND position    = :next_pos
                  AND status      = 'pending'
                RETURNING id, position
            """),
            {"lid": deal, "next_pos": stage.position + 1},
        ).fetchone()

        # If no next stage, complete the pipeline
        if next_stage is None:
            complete_deal(conn, deal)
            pipeline_done = True
        else:
            conn.execute(
                text("""
                    UPDATE marketplace.loan_pipeline
                    SET current_stage_id = CAST(:nid AS uuid), updated_at = now()
                    WHERE id = CAST(:lid AS uuid)
                """),
                {"nid": str(next_stage.id), "lid": deal},
            )
            pipeline_done = False

        queue_stage_changed(conn, iid, deal, stage_ref, "completed", pipeline_completed=pipeline_done,
                            next_stage_id=str(next_stage.id) if next_stage else None, note=body.note)
        conn.commit()

    return {
        "loan_id": deal,
        "stage_id": stage_ref,
        "stage_key": stage.stage_key,
        "status": "completed",
        "pipeline_completed": pipeline_done,
        "next_stage_id": str(next_stage.id) if next_stage else None,
    }


# ---------------------------------------------------------------------------
# POST|PUT /v1/pipeline/{loan_id}/booking — the bank's core banking system
# reports that the loan is booked (or corrects the record).
# ---------------------------------------------------------------------------

def _as_key(claims: dict[str, Any], loan_id: uuid.UUID) -> dict[str, Any]:
    """Who recorded it, for record_booking / record_closure / record_decision."""
    return {"institution_id": claims["institution_id"], "pipeline_id": str(loan_id), "source": "api",
            "actor_id": None, "actor_email": None, "api_key_id": claims["key_id"]}


def _booking(loan_id: uuid.UUID, body: BookingInput, claims: dict[str, Any], correction: bool) -> dict[str, Any]:
    with _svc() as conn:
        booking = (repeats.booking(conn, claims["institution_id"], str(loan_id), body)
                   or record_booking(conn, body=body, correction=correction, **_as_key(claims, loan_id)))
    return {"loan_id": str(loan_id), **booking}


@router.get("/pipeline/{loan_id}/booking/requirements", response_model=schemas.BookingNeeds, **call(
    "See what a booking needs", "pipeline:write", DEALS, refused={"not_found": "The deal is not yours."}))
def pipeline_booking_requirements(
    loan_id: Annotated[uuid.UUID, LOAN_ID],
    claims: dict[str, Any] = Depends(api_key_claims),
) -> dict[str, Any]:
    """
    Which optional fields the booking of this deal must carry: `monthly_amount` for regular savings
    and investment plans, `term_months` for term products. Without them the booking is refused.
    """
    with _svc() as conn:
        needs = fee_inputs(conn, claims["institution_id"], str(loan_id))
    if needs is None:
        raise HTTPException(status_code=404, detail="Deal not found.")
    return {"loan_id": str(loan_id), "requires": needs}


@router.post("/pipeline/{loan_id}/booking/closure", response_model=schemas.Booking, **call(
    "Report that the account ended", "pipeline:write", DEALS, refused={
        "not_found": "The deal is not yours, or has no booking.",
        "conflict": "The booking is closed already, with another date or reason.",
        "invalid_input": "The date is before the booking or in the future, or the reason is too short."}))
def close_pipeline_booking(
    loan_id: Annotated[uuid.UUID, LOAN_ID],
    body: Annotated[ClosureInput, Body()],
    claims: dict[str, Any] = Depends(api_key_claims),
) -> dict[str, Any]:
    """
    The booked account ended: the client stopped the plan, closed the deposit or cancelled the
    loan. A closed booking can no longer be corrected. Sends `deal.booking_closed`.
    """
    with _svc() as conn:
        booking = (repeats.closure(conn, claims["institution_id"], str(loan_id), body)
                   or record_closure(conn, body=body, **_as_key(claims, loan_id)))
    return {"loan_id": str(loan_id), **booking}


_BOOKING_REFUSED = {
    "not_found": "The deal is not yours.",
    "conflict": "A stage is still open, the reference is used by another deal, or the booking is closed or "
                "recorded already with other values. `detail` says which.",
    "invalid_input": "A field is missing or wrong: a date outside the deal, or an amount above it.",
}


@router.post("/pipeline/{loan_id}/booking", status_code=201, response_model=schemas.Booking, **call(
    "Record the booking", "pipeline:write", DEALS, refused=_BOOKING_REFUSED))
def record_pipeline_booking(
    loan_id: Annotated[uuid.UUID, LOAN_ID],
    body: Annotated[BookingInput, Body()],
    claims: dict[str, Any] = Depends(api_key_claims),
) -> dict[str, Any]:
    """
    The deal is booked in your core banking system. Every stage must be done first, and a deal has
    one booking: correct it with `PUT`. Sends `deal.booked`.
    """
    return _booking(loan_id, body, claims, correction=False)


@router.put("/pipeline/{loan_id}/booking", response_model=schemas.Booking, **call(
    "Correct the booking", "pipeline:write", DEALS, refused={
        **_BOOKING_REFUSED, "not_found": "The deal is not yours, or has no booking."}))
def correct_pipeline_booking(
    loan_id: Annotated[uuid.UUID, LOAN_ID],
    body: Annotated[BookingInput, Body()],
    claims: dict[str, Any] = Depends(api_key_claims),
) -> dict[str, Any]:
    """
    Replaces a recorded booking: send every field again. The old values stay in your audit log.
    Sends `deal.booking_corrected`.
    """
    return _booking(loan_id, body, claims, correction=True)


# ---------------------------------------------------------------------------
# POST /v1/pipeline/{loan_id}/credit-decision — the bank's credit system reports
# its decision, for products whose credit stage is decision_source='external'.
# ---------------------------------------------------------------------------

@router.post("/pipeline/{loan_id}/credit-decision", status_code=201, response_model=schemas.DecisionRecorded, **call(
    "Record the credit decision", "pipeline:write", DEALS, refused={
        "not_found": "The deal is not yours.",
        "conflict": "The deal is not at its credit decision stage, or credit for this product is decided in the portal.",
        "invalid_input": "The outcome needs conditions or a reason that you did not send."}))
def record_pipeline_credit_decision(
    loan_id: Annotated[uuid.UUID, LOAN_ID],
    body: Annotated[CreditDecisionInput, Body()],
    claims: dict[str, Any] = Depends(api_key_claims),
) -> dict[str, Any]:
    """
    The decision your own credit system made. An approval moves the deal on, `referred_back` keeps the
    stage open, and `declined` ends the deal. Sends `deal.credit_decided`, and `deal.closed` when declined.
    """
    with _svc() as conn:
        decision = (repeats.decision(conn, claims["institution_id"], str(loan_id), body)
                    or record_decision(conn, body=body, **_as_key(claims, loan_id)))
    return {"loan_id": str(loan_id), **decision}


# ---------------------------------------------------------------------------
# GET /v1/analytics/summary
# ---------------------------------------------------------------------------

@router.get("/analytics/summary", response_model=schemas.Figures, **call("Read your totals", "analytics:read", FIGURES))
def analytics_summary(
    claims: dict[str, Any] = Depends(api_key_claims),
    days: int = Query(default=30, ge=1, le=365, description="How many days back.", examples=[30]),
) -> dict[str, Any]:
    """Your bids and deals over a period, counted and averaged. Amounts are in your own currency."""
    iid = claims["institution_id"]

    with _svc() as conn:
        bids = conn.execute(
            text("""
                SELECT
                    COUNT(*)                                        AS total_bids,
                    COUNT(*) FILTER (WHERE b.status = 'accepted')    AS accepted_bids,
                    COUNT(*) FILTER (WHERE b.status = 'rejected')    AS rejected_bids,
                    COUNT(*) FILTER (WHERE b.status IN ('submitted', 'under_review')) AS pending_bids,
                    COUNT(*) FILTER (WHERE b.status = 'expired')     AS expired_bids,
                    COUNT(*) FILTER (WHERE b.status = 'withdrawn')   AS withdrawn_bids,
                    AVG(b.rate)                                       AS avg_rate,
                    AVG(b.amount_offered * r.home_rate)                             AS avg_amount,
                    SUM(b.amount_offered * r.home_rate) FILTER (WHERE b.status='accepted') AS total_accepted_value
                FROM marketplace.bid b JOIN marketplace.request r ON r.id = b.request_id
                WHERE b.institution_id = CAST(:iid AS uuid)
                  AND b.submitted_at >= now() - CAST(:days || ' days' AS interval)
            """),
            {"iid": iid, "days": days},
        ).fetchone()

        pipelines = conn.execute(
            text("""
                SELECT
                    COUNT(*)                                           AS total_pipelines,
                    COUNT(*) FILTER (WHERE lp.status = 'completed')      AS completed_pipelines,
                    COUNT(*) FILTER (WHERE lp.status = 'active')         AS active_pipelines,
                    AVG(lp.deal_amount * coalesce(r.home_rate, 1))                                   AS avg_deal_amount,
                    AVG(lp.deal_rate)                                     AS avg_deal_rate,
                    AVG(EXTRACT(EPOCH FROM (lp.completed_at - lp.started_at))/86400)
                        FILTER (WHERE lp.status = 'completed')           AS avg_completion_days
                FROM marketplace.loan_pipeline lp LEFT JOIN marketplace.request r ON r.id = lp.request_id
                WHERE lp.institution_id = CAST(:iid AS uuid)
                  AND lp.started_at >= now() - CAST(:days || ' days' AS interval)
            """),
            {"iid": iid, "days": days},
        ).fetchone()

    if bids is None or pipelines is None:
        raise HTTPException(status_code=500, detail="Intelligence query returned no row.")
    bid_d = dict(bids._mapping)
    pip_d = dict(pipelines._mapping)

    # Round floats
    for k, v in bid_d.items():
        if v is not None and isinstance(v, float):
            bid_d[k] = round(v, 4)
    for k, v in pip_d.items():
        if v is not None and isinstance(v, float):
            pip_d[k] = round(v, 2)

    acceptance_rate = (
        round(bid_d["accepted_bids"] / bid_d["total_bids"] * 100, 1)
        if bid_d["total_bids"]
        else 0.0
    )

    return {
        "period_days": days,
        "bids": {**bid_d, "acceptance_rate_pct": acceptance_rate},
        "pipelines": pip_d,
    }
