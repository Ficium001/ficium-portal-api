# =============================================================================
# ficium-portal-api — /v1/ Public API (machine-to-machine)
#
# Versioned, stable API surface for institution system integrations.
# Accepts EITHER a portal JWT (human operators) or an institution API key.
#
# Scope requirements:
#   GET  /v1/requests          → marketplace:read
#   POST /v1/bids              → bids:write
#   GET  /v1/bids              → bids:read
#   PUT  /v1/pipeline/.../advance → pipeline:write
#   POST /v1/pipeline/{id}/booking → pipeline:write  (record core banking booking)
#   PUT  /v1/pipeline/{id}/booking → pipeline:write  (correct it)
#   GET  /v1/pipeline/{id}/booking/requirements → pipeline:write (fee inputs to send)
#   POST /v1/pipeline/{id}/booking/closure      → pipeline:write (account ended)
#   GET  /v1/analytics/summary → analytics:read
#
# Response shape is stable — breaking changes increment to /v2/.
# =============================================================================

from __future__ import annotations

import json
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from ...core.autobid_facts import REQUEST_SQL, request_object
from ...core.bidding import refusal
from ...core.booking import (
    BookingInput,
    ClosureInput,
    fee_inputs,
    has_booking_permission,
    record_booking,
    record_closure,
)
from ...core.credit_decision import CreditDecisionInput, has_decision_permission, record_decision
from ...core.db import service_session as _svc
from ...core.db import tenant_session
from ...core.live import require_live_api
from ...core.ratelimit import limiter
from ...core.webhooks import dispatch_event
from ...deps import api_or_jwt_claims, require_scope
from ..bids import FeeStructure, ImproveBody
from ..pipeline import documents_gate

router = APIRouter(prefix="/v1", tags=["v1-public-api"])


def _institution_id_from_claims(claims: dict[str, Any]) -> str:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Cannot determine institution from token.")
    return str(iid)


# ---------------------------------------------------------------------------
# GET /v1/requests — Browse marketplace requests eligible for this institution
# ---------------------------------------------------------------------------

@router.get("/requests", dependencies=[Depends(require_scope("marketplace:read")), Depends(require_live_api)])
def list_requests(
    claims: dict[str, Any] = Depends(api_or_jwt_claims),
    product_type: str | None = Query(default=None, max_length=40),
    amount_min: float | None = Query(default=None),
    amount_max: float | None = Query(default=None),
    limit: int = Query(default=20, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """
    Open borrower requests this institution may bid on (products it has enabled,
    not declined by it), as the anonymous request object: the same shape the
    autobid decision engine receives (app/core/autobid_facts.py).

    Rewritten 2026-11-26: the old query read columns that do not exist
    (request.product_type, amount_requested, purpose; product_config.product_type,
    is_active) and status 'open', which ingested requests never take, so this
    endpoint could never have answered.
    """
    iid = _institution_id_from_claims(claims)
    where = """
        WHERE r.status = 'bidding' AND r.bid_window_closes_at > now()
          AND r.country = institution.home_market(CAST(:iid AS uuid))
          AND EXISTS (SELECT 1 FROM institution.product_config pc
                       WHERE pc.institution_id = CAST(:iid AS uuid)
                         AND pc.product_id = r.product_id AND pc.enabled = true)
          AND NOT EXISTS (SELECT 1 FROM marketplace.request_decline d
                           WHERE d.request_id = r.id AND d.institution_id = CAST(:iid AS uuid))
          AND (CAST(:pt AS text) IS NULL OR coalesce(r.params ->> 'app_product_type',
               integration.app_type_for_product(p.code)) = CAST(:pt AS text))
          AND (CAST(:amin AS numeric) IS NULL OR r.amount >= CAST(:amin AS numeric))
          AND (CAST(:amax AS numeric) IS NULL OR r.amount <= CAST(:amax AS numeric))
    """
    params: dict[str, Any] = {"iid": iid, "pt": product_type, "amin": amount_min,
                              "amax": amount_max, "lim": limit, "off": offset}
    with _svc() as conn:
        rows = conn.execute(
            # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL; values are bound)
            text(REQUEST_SQL + where + """
                 ORDER BY r.created_at DESC LIMIT :lim OFFSET :off"""),
            params,
        ).mappings().all()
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
        "limit": limit,
        "offset": offset,
        "requests": [{**request_object(dict(r)), "already_bid": str(r["id"]) in mine} for r in rows],
    }


# ---------------------------------------------------------------------------
# GET /v1/bids — List institution's own bids
# ---------------------------------------------------------------------------

@router.get("/bids", dependencies=[Depends(require_scope("bids:read"))])
def list_bids(
    claims: dict[str, Any] = Depends(api_or_jwt_claims),
    status: str | None = Query(default=None),
    limit: int = Query(default=20, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict:
    iid = _institution_id_from_claims(claims)

    with _svc() as conn:
        params: dict[str, Any] = {"iid": iid, "lim": limit, "off": offset}
        filters = ["b.institution_id = CAST(:iid AS uuid)"]
        if status:
            filters.append("b.status = :status")
            params["status"] = status

        where = " AND ".join(filters)

        rows = conn.execute(
            # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
            text(f"""
                SELECT
                    b.id, b.request_id, b.status,
                    b.rate, b.rate_type, b.amount_offered, b.term_months,
                    b.rate_valid_days, b.conditions, b.fee_structure, b.submitted_at, b.expires_at,
                    marketplace.accept_by(b.id) AS accept_by, b.version, b.closed_reason, r.currency,
                    coalesce(r.params ->> 'app_product_type',
                             integration.app_type_for_product(p.code)) AS product_type,
                    r.amount AS amount_requested, r.ficium_risk_tier
                FROM marketplace.bid b
                JOIN marketplace.request r ON r.id = b.request_id
                JOIN catalog.product p ON p.id = r.product_id
                WHERE {where}
                ORDER BY b.submitted_at DESC
                LIMIT :lim OFFSET :off
            """),
            params,
        ).fetchall()

        total = conn.execute(
            # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
            text(f"SELECT COUNT(*) FROM marketplace.bid b WHERE {where}"),
            params,
        ).scalar()

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "bids": [dict(r._mapping) for r in rows],
    }


# ---------------------------------------------------------------------------
# POST /v1/bids — Submit a bid programmatically from institution LOS
# ---------------------------------------------------------------------------

class BidSubmitRequest(BaseModel):
    request_id: uuid.UUID
    # A fraction, as every bid is stored and shown: 0.0875 = 8.75 % a year. Was gt=0, lt=100,
    # which let a bank send 8.75 meaning 8.75 % and have it shown as 875 %.
    rate: float = Field(..., gt=0, le=1, description="Annual rate as a fraction: 0.0875 = 8.75 %")
    rate_type: str = Field(..., pattern="^(fixed|variable)$")
    amount_offered: float = Field(..., gt=0)
    term_months: int = Field(..., gt=0, le=600)
    rate_valid_days: int = Field(default=30, ge=1, le=365)
    conditions: str | None = Field(default=None, max_length=2000)
    # {"fees": [{"label", "type": fixed|percent, "value", "when": upfront|monthly}],
    #  "reference": {"code", "margin_pct"}, "late_charges": "..."}. Ficium adds "quote".
    fee_structure: FeeStructure | None = None


class BidImproveRequest(ImproveBody):
    """Only better terms for the client: a lower rate or fee, a higher amount, or longer validity with one of them."""


def _send(claims: dict[str, Any], category: str, rtype: str, rid: str, payload: dict[str, Any],
          idempotency_key: str | None) -> JSONResponse:
    """One bid action, under the bank's own four-eyes switch (Setup > Controls).

    201 = it took effect. 202 = a second person in the bank must approve it in the portal
    first; look for it in GET /v1/bids. The maker of record is the person who asked for the
    API key, so somebody else has to approve.
    """
    if idempotency_key:
        if not 8 <= len(idempotency_key) <= 100:
            raise HTTPException(status_code=422, detail="Idempotency-Key must be 8 to 100 characters.")
        payload["idempotency_key"] = idempotency_key
    try:
        if claims.get("key_id"):
            with _svc() as conn:
                res = conn.execute(
                    text("SELECT marketplace.submit_for_key(CAST(:k AS uuid), :c, CAST(:p AS jsonb))"),
                    {"k": claims["key_id"], "c": category, "p": json.dumps(payload)},
                ).scalar_one()
                conn.commit()
        else:  # a person's token: the same path as the portal
            with tenant_session(claims) as conn:
                aid = conn.execute(
                    text("SELECT institution.submit_for_approval(:c, :t, CAST(:rid AS uuid), CAST(:p AS jsonb))"),
                    {"c": category, "t": rtype, "rid": rid, "p": json.dumps({**payload, "submitted_via": "api"})},
                ).scalar()
                row = conn.execute(text("""
                    SELECT a.status, b.id AS bid_id FROM governance.action a
                      LEFT JOIN marketplace.bid b ON b.via_action_id = a.id WHERE a.id = :a"""), {"a": aid}).one()
                conn.commit()
                res = {"action_id": str(aid), "bid_id": str(row.bid_id) if row.bid_id else payload.get("bid_id"),
                       "status": "executed" if row.status == "approved" else row.status}
    except DBAPIError as exc:
        raise refusal(exc) from exc
    live = res["status"] == "executed"
    return JSONResponse(status_code=201 if live else 202, content={
        "id": res.get("bid_id"), "action_id": res["action_id"],
        "status": "submitted" if live else ("pending_approval" if res["status"] == "pending" else res["status"]),
    })


@router.post("/bids", status_code=201, response_model=None,
             dependencies=[Depends(require_scope("bids:write")), Depends(require_live_api)])
@limiter.limit("60/minute")  # tighter than global default — bid writes are the key abuse vector
def submit_bid(
    request: Request,  # required by slowapi's per-route limiter
    body: Annotated[BidSubmitRequest, Body()],
    claims: dict[str, Any] = Depends(api_or_jwt_claims),
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """
    Submit a bid on a marketplace request from an institution system. The same rules as the
    portal and Autobid (db/111): open request, licensed product, the bank's limits, one offer
    per request, valid fees. Send an Idempotency-Key to make a retry safe.

    No webhook here: 'bid.accepted' means the BORROWER accepted, and the caller already has
    the result in this response.
    """
    _institution_id_from_claims(claims)
    p = body.model_dump(mode="json", exclude_none=True)
    if body.conditions:
        p["conditions"] = {"text": body.conditions}
    return _send(claims, "bid.submit", "request", p["request_id"], p, idempotency_key)


@router.post("/bids/{bid_id}/improve", status_code=201, response_model=None,
             dependencies=[Depends(require_scope("bids:write")), Depends(require_live_api)])
@limiter.limit("60/minute")
def improve_bid(
    request: Request,
    bid_id: uuid.UUID,
    body: Annotated[BidImproveRequest, Body()],
    claims: dict[str, Any] = Depends(api_or_jwt_claims),
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """Better terms on a live bid, before the window closes; once per bid in most markets."""
    _institution_id_from_claims(claims)
    return _send(claims, "bid.improve", "bid", str(bid_id), {**body.payload(), "bid_id": str(bid_id)}, idempotency_key)


# ---------------------------------------------------------------------------
# PUT /v1/pipeline/{loan_id}/stages/{stage_id}/advance
# ---------------------------------------------------------------------------

class StageAdvanceRequest(BaseModel):
    note: str | None = Field(default=None, max_length=1000)
    metadata: dict | None = None


@router.put(
    "/pipeline/{loan_id}/stages/{stage_id}/advance",
    dependencies=[Depends(require_scope("pipeline:write"))],
)
def advance_pipeline_stage(
    loan_id: str,
    stage_id: str,
    background: BackgroundTasks,
    body: Annotated[StageAdvanceRequest, Body()],
    claims: dict[str, Any] = Depends(api_or_jwt_claims),
) -> dict:
    """
    Advance a pipeline stage from the institution's LOS.

    The stage must be the deal's active stage. A stage that requires
    maker-checker goes to 'awaiting_approval' and a portal user approves it
    (four-eyes stays with people); otherwise it completes and the next stage
    activates, or the deal completes after the last one.

    Fixed Oct 2026: this compared against 'in_progress' / 'cancelled', which
    are not values of stage_status_enum / pipeline_status_enum, so every call
    returned 409 and the endpoint had never worked.
    """
    iid = _institution_id_from_claims(claims)

    with _svc() as conn:
        # Verify pipeline belongs to institution
        pipeline = conn.execute(
            text("""
                SELECT id, status FROM marketplace.loan_pipeline
                WHERE id = CAST(:lid AS uuid) AND institution_id = CAST(:iid AS uuid)
            """),
            {"lid": loan_id, "iid": iid},
        ).fetchone()
        if pipeline is None:
            raise HTTPException(status_code=404, detail="Pipeline not found.")
        if pipeline.status != "active":
            raise HTTPException(status_code=409, detail=f"Pipeline is {pipeline.status}.")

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
            {"sid": stage_id, "lid": loan_id},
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

        documents_gate(conn, loan_id, stage_id)

        if stage.requires_maker_checker:
            conn.execute(
                text("""
                    UPDATE marketplace.pipeline_stage_instance
                    SET status = 'awaiting_approval', submitted_at = now(),
                        notes = COALESCE(:note, notes), updated_at = now()
                    WHERE id = CAST(:sid AS uuid)
                """),
                {"sid": stage_id, "note": body.note},
            )
            conn.commit()
            background.add_task(dispatch_event, iid, "pipeline.stage_changed", {
                "loan_id": loan_id, "stage_id": stage_id, "stage_key": stage.stage_key,
                "previous_status": "active", "new_status": "awaiting_approval",
                "pipeline_completed": False, "note": body.note,
            })
            return {
                "loan_id": loan_id, "stage_id": stage_id, "stage_key": stage.stage_key,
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
            {"sid": stage_id, "note": body.note},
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
            {"lid": loan_id, "next_pos": stage.position + 1},
        ).fetchone()

        # If no next stage, complete the pipeline
        if next_stage is None:
            conn.execute(
                text("""
                    UPDATE marketplace.loan_pipeline
                    SET status = 'completed', completed_at = now(), updated_at = now()
                    WHERE id = CAST(:lid AS uuid)
                """),
                {"lid": loan_id},
            )
            pipeline_done = True
        else:
            conn.execute(
                text("""
                    UPDATE marketplace.loan_pipeline
                    SET current_stage_id = CAST(:nid AS uuid), updated_at = now()
                    WHERE id = CAST(:lid AS uuid)
                """),
                {"nid": str(next_stage.id), "lid": loan_id},
            )
            pipeline_done = False

        conn.commit()

    background.add_task(dispatch_event, iid, "pipeline.stage_changed", {
        "loan_id": loan_id,
        "stage_id": stage_id,
        "stage_key": stage.stage_key,
        "previous_status": "active",
        "new_status": "completed",
        "pipeline_completed": pipeline_done,
        "note": body.note,
    })

    return {
        "loan_id": loan_id,
        "stage_id": stage_id,
        "stage_key": stage.stage_key,
        "status": "completed",
        "pipeline_completed": pipeline_done,
        "next_stage_id": str(next_stage.id) if next_stage else None,
    }


# ---------------------------------------------------------------------------
# POST|PUT /v1/pipeline/{loan_id}/booking — the bank's core banking system
# reports that the loan is booked (or corrects the record).
# ---------------------------------------------------------------------------

def _v1_require_booking_permission(claims: dict[str, Any]) -> bool:
    """Checks a portal-token caller's live permission; returns True for an API key."""
    is_api_key = claims.get("auth_method") == "api_key"
    if not is_api_key:
        # A person using a portal token: same permission as the portal endpoint.
        with _svc() as conn:
            row = conn.execute(
                text("""
                    SELECT COALESCE(cg.module_permissions, pg.module_permissions, '{}'::text[]) AS modules
                      FROM institution.member m
                      LEFT JOIN institution."group"      cg ON cg.id = m.custom_group_id
                      LEFT JOIN institution.system_group pg ON pg.id = m.group_id
                     WHERE m.auth_user_id = CAST(:uid AS uuid) AND m.active
                     LIMIT 1
                """),
                {"uid": claims.get("sub")},
            ).first()
        if not has_booking_permission(list(row.modules) if row else [], claims.get("user_role")):
            raise HTTPException(status_code=403, detail="Requires 'inst:booking'.")
    return is_api_key


def _v1_booking(
    loan_id: str, body: BookingInput, claims: dict[str, Any],
    background: BackgroundTasks, correction: bool,
) -> dict:
    iid = _institution_id_from_claims(claims)
    is_api_key = _v1_require_booking_permission(claims)
    with _svc() as conn:
        booking = record_booking(
            conn, institution_id=iid, pipeline_id=loan_id, body=body,
            source="api" if is_api_key else "portal",
            actor_id=None if is_api_key else claims.get("sub"),
            actor_email=None if is_api_key else claims.get("email"),
            api_key_id=claims.get("key_id") if is_api_key else None,
            correction=correction, background=background,
        )
    return {"loan_id": loan_id, **booking}


@router.get(
    "/pipeline/{loan_id}/booking/requirements",
    dependencies=[Depends(require_scope("pipeline:write"))],
)
def pipeline_booking_requirements(
    loan_id: str,
    claims: dict[str, Any] = Depends(api_or_jwt_claims),
) -> dict:
    """
    Which optional booking fields this deal needs: monthly_amount (regular
    savings and investment plans) and/or term_months (term products). Send them
    with the booking; without them the booking is refused with 422.
    """
    iid = _institution_id_from_claims(claims)
    with _svc() as conn:
        needs = fee_inputs(conn, iid, loan_id)
    if needs is None:
        raise HTTPException(status_code=404, detail="Deal not found.")
    return {"loan_id": loan_id, "requires": needs}


@router.post(
    "/pipeline/{loan_id}/booking/closure",
    dependencies=[Depends(require_scope("pipeline:write"))],
)
def close_pipeline_booking(
    loan_id: str,
    background: BackgroundTasks,
    body: Annotated[ClosureInput, Body()],
    claims: dict[str, Any] = Depends(api_or_jwt_claims),
) -> dict:
    """
    Report that the booked account ended: the client stopped the plan, closed
    the deposit or cancelled the loan. Once only; a closed booking can no
    longer be corrected. Fires the deal.booking_closed webhook.
    """
    iid = _institution_id_from_claims(claims)
    is_api_key = _v1_require_booking_permission(claims)
    with _svc() as conn:
        booking = record_closure(
            conn, institution_id=iid, pipeline_id=loan_id, body=body,
            source="api" if is_api_key else "portal",
            actor_id=None if is_api_key else claims.get("sub"),
            actor_email=None if is_api_key else claims.get("email"),
            api_key_id=claims.get("key_id") if is_api_key else None,
            background=background,
        )
    return {"loan_id": loan_id, **booking}


@router.post(
    "/pipeline/{loan_id}/booking",
    status_code=201,
    dependencies=[Depends(require_scope("pipeline:write"))],
)
def record_pipeline_booking(
    loan_id: str,
    background: BackgroundTasks,
    body: Annotated[BookingInput, Body()],
    claims: dict[str, Any] = Depends(api_or_jwt_claims),
) -> dict:
    """
    Record that the deal's loan is booked in your core banking system.
    The deal must have completed every processing stage. One booking per deal;
    use PUT to correct it. Fires the deal.booked webhook.
    """
    return _v1_booking(loan_id, body, claims, background, correction=False)


@router.put(
    "/pipeline/{loan_id}/booking",
    dependencies=[Depends(require_scope("pipeline:write"))],
)
def correct_pipeline_booking(
    loan_id: str,
    background: BackgroundTasks,
    body: Annotated[BookingInput, Body()],
    claims: dict[str, Any] = Depends(api_or_jwt_claims),
) -> dict:
    """Correct a recorded booking. Previous values are kept in the audit trail."""
    return _v1_booking(loan_id, body, claims, background, correction=True)


# ---------------------------------------------------------------------------
# POST /v1/pipeline/{loan_id}/credit-decision — the bank's credit system reports
# its decision, for products whose credit stage is decision_source='external'.
# ---------------------------------------------------------------------------

@router.post(
    "/pipeline/{loan_id}/credit-decision",
    status_code=201,
    dependencies=[Depends(require_scope("pipeline:write"))],
)
def record_pipeline_credit_decision(
    loan_id: str,
    background: BackgroundTasks,
    body: Annotated[CreditDecisionInput, Body()],
    claims: dict[str, Any] = Depends(api_or_jwt_claims),
) -> dict:
    """
    Record the credit decision made in your own system.

    outcome: approved | approved_with_conditions | referred_back | declined.
    external_reference is required (your application or minute number).
    conditions are required for approved_with_conditions; reason for
    referred_back and declined. Approval advances the deal, refer-back keeps
    the stage open, decline declines the deal. Fires deal.credit_decided (and
    deal.closed on decline). Refused with 409 for products whose credit is
    decided in Ficium's approval engine.
    """
    iid = _institution_id_from_claims(claims)
    is_api_key = claims.get("auth_method") == "api_key"
    if not is_api_key:
        with _svc() as conn:
            row = conn.execute(
                text("""
                    SELECT COALESCE(cg.module_permissions, pg.module_permissions, '{}'::text[]) AS modules
                      FROM institution.member m
                      LEFT JOIN institution."group"      cg ON cg.id = m.custom_group_id
                      LEFT JOIN institution.system_group pg ON pg.id = m.group_id
                     WHERE m.auth_user_id = CAST(:uid AS uuid) AND m.active
                     LIMIT 1
                """),
                {"uid": claims.get("sub")},
            ).first()
        if not has_decision_permission(list(row.modules) if row else [], claims.get("user_role")):
            raise HTTPException(status_code=403, detail="Requires 'inst:approvals'.")
    with _svc() as conn:
        decision = record_decision(
            conn, institution_id=iid, pipeline_id=loan_id, body=body,
            source="api" if is_api_key else "portal",
            actor_id=None if is_api_key else claims.get("sub"),
            actor_email=None if is_api_key else claims.get("email"),
            api_key_id=claims.get("key_id") if is_api_key else None,
            background=background,
        )
    return {"loan_id": loan_id, **decision}


# ---------------------------------------------------------------------------
# GET /v1/analytics/summary
# ---------------------------------------------------------------------------

@router.get("/analytics/summary", dependencies=[Depends(require_scope("analytics:read"))])
def analytics_summary(
    claims: dict[str, Any] = Depends(api_or_jwt_claims),
    days: int = Query(default=30, ge=1, le=365),
) -> dict:
    """Summarised bid/pipeline performance metrics for the institution."""
    iid = _institution_id_from_claims(claims)

    with _svc() as conn:
        bids = conn.execute(
            text("""
                SELECT
                    COUNT(*)                                        AS total_bids,
                    COUNT(*) FILTER (WHERE status = 'accepted')    AS accepted_bids,
                    COUNT(*) FILTER (WHERE status = 'rejected')    AS rejected_bids,
                    COUNT(*) FILTER (WHERE status = 'submitted')   AS pending_bids,
                    AVG(rate)                                       AS avg_rate,
                    AVG(amount_offered)                             AS avg_amount,
                    SUM(amount_offered) FILTER (WHERE status='accepted') AS total_accepted_value
                FROM marketplace.bid
                WHERE institution_id = CAST(:iid AS uuid)
                  AND submitted_at >= now() - CAST(:days || ' days' AS interval)
            """),
            {"iid": iid, "days": days},
        ).fetchone()

        pipelines = conn.execute(
            text("""
                SELECT
                    COUNT(*)                                           AS total_pipelines,
                    COUNT(*) FILTER (WHERE status = 'completed')      AS completed_pipelines,
                    COUNT(*) FILTER (WHERE status = 'in_progress')    AS active_pipelines,
                    AVG(deal_amount)                                   AS avg_deal_amount,
                    AVG(deal_rate)                                     AS avg_deal_rate,
                    AVG(EXTRACT(EPOCH FROM (completed_at - started_at))/86400)
                        FILTER (WHERE status = 'completed')           AS avg_completion_days
                FROM marketplace.loan_pipeline
                WHERE institution_id = CAST(:iid AS uuid)
                  AND started_at >= now() - CAST(:days || ' days' AS interval)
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
