"""Reading deals and clients, for the systems a bank opens the loan or the account in.

  GET /v1/pipeline                  pipeline:read
  GET /v1/pipeline/{loan_id}        pipeline:read   everything about the deal, no personal data
  GET /v1/bids/{bid_id}/client      clients:read    who the client is, once they accepted

The client has a scope of their own: a system that moves deals forward has no need to know who
somebody is. The approver of a key sees which it asks for, and every read is written to the bank's
audit log before the answer leaves. It goes by the bid, the id a bank's system has had since it made
the offer.

Included in the bank API's router (marketplace.py), so /v1/docs lists these with the rest.
"""
# ruff: noqa: E501  (SQL reads better on one line)

from __future__ import annotations

import json
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from sqlalchemy import text

from ...core.autobid_facts import load_request, request_object
from ...core.client_ip import client_ip
from ...core.db import service_session as _svc
from ...core.ratelimit import limiter
from ...deps import api_key_claims
from ..bids import conditions_text
from . import schemas
from .paging import Paged
from .spec import CLIENTS, DEALS, call

router = APIRouter(prefix="/v1")

BID_ID = Path(description="The bid: `id` in `GET /v1/bids`.", examples=[schemas.BID])
LOAN_ID = Path(description="The deal: `loan_id` in `GET /v1/pipeline` and in the webhooks.", examples=[schemas.DEAL])
STAGE_ID = Path(description="The stage the deal is at: `stage_id` in `GET /v1/pipeline/{loan_id}`.", examples=[schemas.STAGE])

_DEAL = """
    SELECT lp.id AS loan_id, lp.bid_id, lp.request_id, lp.status::text AS status,
           coalesce(r.params ->> 'app_product_type', integration.app_type_for_product(p.code)) AS product_type,
           r.currency::text AS currency, r.test_for IS NOT NULL AS test, lp.deal_amount, lp.deal_rate, lp.deal_term_months,
           lp.started_at, lp.completed_at, lp.closed_at, lp.closed_reason,
           greatest(lp.updated_at, bk.updated_at,
             (SELECT max(x.updated_at) FROM marketplace.pipeline_stage_instance x WHERE x.pipeline_id = lp.id),
             (SELECT max(x.updated_at) FROM marketplace.deal_document x WHERE x.pipeline_id = lp.id)) AS updated_at,
           lp.current_stage_id AS stage_id, d.stage_key::text AS stage_key, d.label AS stage_label,
           bk.core_reference
      FROM marketplace.loan_pipeline lp
      JOIN marketplace.request r ON r.id = lp.request_id
      JOIN catalog.product p ON p.id = r.product_id
      LEFT JOIN marketplace.pipeline_stage_instance s ON s.id = lp.current_stage_id
      LEFT JOIN institution.pipeline_stage_def d ON d.id = s.stage_def_id
      LEFT JOIN marketplace.loan_booking bk ON bk.pipeline_id = lp.id
"""
_MINE = " WHERE lp.institution_id = CAST(:iid AS uuid)"
# Deals of which anything changed: only the changes are read, not every deal of the bank.
_CHANGED = """
      JOIN (SELECT x.id, max(x.at) AS at FROM (
              SELECT id, updated_at AS at FROM marketplace.loan_pipeline WHERE institution_id = CAST(:iid AS uuid) AND updated_at >= :since
              UNION ALL SELECT pipeline_id, updated_at FROM marketplace.loan_booking WHERE institution_id = CAST(:iid AS uuid) AND updated_at >= :since
              UNION ALL SELECT pipeline_id, updated_at FROM marketplace.deal_document WHERE institution_id = CAST(:iid AS uuid) AND updated_at >= :since
              UNION ALL SELECT s.pipeline_id, s.updated_at FROM marketplace.pipeline_stage_instance s
                          JOIN marketplace.loan_pipeline p ON p.id = s.pipeline_id AND p.institution_id = CAST(:iid AS uuid)
                         WHERE s.updated_at >= :since) x GROUP BY x.id) c ON c.id = lp.id
"""


@router.get("/pipeline", response_model=schemas.DealList, **call("List your deals", "pipeline:read", DEALS))
def list_deals(
    paged: Paged,
    claims: dict[str, Any] = Depends(api_key_claims),
    status: Literal["active", "completed", "declined", "withdrawn"] | None = Query(default=None, description="Only deals in this state.", examples=["active"]),
) -> dict[str, Any]:
    """Your deals, newest first, each with the stage it is at. For the rest of a deal, read it by its `loan_id`."""
    of = {"iid": claims["institution_id"], "status": status, **paged.params}
    changed = _CHANGED if paged.since else ""
    which = " AND (CAST(:status AS text) IS NULL OR lp.status::text = :status)"
    with _svc() as conn:
        rows = conn.execute(
            # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL; values are bound)
            text(_DEAL + changed + _MINE + which + paged.sql("lp.started_at", "c.at", "lp.id")), of).mappings().all()
        rows, next_cursor = paged.cut(rows, "started_at", "loan_id")
        total = conn.execute(
            # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL; values are bound)
            text("SELECT count(*) FROM marketplace.loan_pipeline lp" + changed + _MINE + which), of).scalar()
    return {"total": total, "limit": paged.limit, "next_cursor": next_cursor, "deals": [dict(r) for r in rows]}


@router.get("/pipeline/{loan_id}", response_model=schemas.Deal, **call(
    "Read a deal", "pipeline:read", DEALS, refused={"not_found": "The deal is not yours."}))
def read_deal(loan_id: Annotated[uuid.UUID, LOAN_ID], claims: dict[str, Any] = Depends(api_key_claims)) -> dict[str, Any]:
    """
    One deal: the terms the client accepted, every stage and document, the credit decisions and
    the booking. No personal data: the client is at `GET /v1/bids/{bid_id}/client`.
    """
    of = {"iid": claims["institution_id"], "id": str(loan_id)}
    with _svc() as conn:
        deal = conn.execute(
            # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL; values are bound)
            text(_DEAL + _MINE + " AND lp.id = CAST(:id AS uuid)"), of).mappings().first()
        if deal is None:
            raise HTTPException(status_code=404, detail="Deal not found.")
        # A document the workflow asks for since the deal began is on its list only after this.
        conn.execute(text("SELECT marketplace.ensure_deal_documents(CAST(:id AS uuid))"), of)
        conn.commit()
        terms = conn.execute(text("""
            SELECT b.rate_type, b.fee_structure, b.conditions,
                   b.conditions ->> 'counter_reason' AS counter_reason
              FROM marketplace.bid b WHERE b.id = :bid"""), {"bid": deal["bid_id"]}).mappings().one()
        stages = conn.execute(text("""
            SELECT s.id AS stage_id, d.stage_key::text AS stage_key, d.label, s.position, s.status::text AS status,
                   d.requires_maker_checker, d.approval_route AS credit_decision,
                   (SELECT y.name FROM institution.department y WHERE y.institution_id = CAST(:iid AS uuid) AND y.key = COALESCE(s.department_key, marketplace.step_department(s.id))) AS department, s.started_at, marketplace.due_now(s.sla_due_at, s.client_since, s.client_paused, CAST(:iid AS uuid)) AS due_at, s.completed_at
              FROM marketplace.pipeline_stage_instance s JOIN institution.pipeline_stage_def d ON d.id = s.stage_def_id
             WHERE s.pipeline_id = CAST(:id AS uuid) ORDER BY s.position"""), of).mappings().all()
        documents = conn.execute(text("""
            SELECT dd.id AS document_id, q.name, q.document_type, q.provided_by, q.mandatory, dd.status, s.id AS stage_id,
                   q.credit_decision_id IS NOT NULL AS credit_condition, dd.uploaded_at, dd.reviewed_at
              FROM marketplace.deal_document dd JOIN institution.doc_requirement q ON q.id = dd.requirement_id
              LEFT JOIN marketplace.pipeline_stage_instance s ON s.pipeline_id = dd.pipeline_id AND s.stage_def_id = q.stage_def_id
             WHERE dd.pipeline_id = CAST(:id AS uuid) AND (q.is_active OR q.mandatory OR dd.status <> 'required')
             ORDER BY s.position NULLS LAST, q.position, q.name"""), of).mappings().all()
        decisions = conn.execute(text("""
            SELECT outcome, conditions, reason, external_reference, source, decided_at, superseded_at FROM marketplace.credit_decision
             WHERE pipeline_id = CAST(:id AS uuid) ORDER BY created_at DESC"""), of).mappings().all()
        booking = conn.execute(text("""
            SELECT core_reference, booked_on, disbursed_amount, disbursed_on, monthly_amount, term_months, closed_on, closure_reason
              FROM marketplace.loan_booking WHERE pipeline_id = CAST(:id AS uuid)"""), of).mappings().first()
    return {
        **{k: v for k, v in deal.items() if k != "core_reference"}, **terms,
        "conditions": conditions_text(terms["conditions"]),
        "stages": [dict(s) for s in stages], "documents": [dict(d) for d in documents],
        "credit_decisions": [dict(c) for c in decisions], "booking": dict(booking) if booking else None,
    }


@router.get("/bids/{bid_id}/client", response_model=schemas.Client, response_model_exclude_unset=True, **call(
    "Read the client", "clients:read", CLIENTS, refused={"not_found": "The bid is not yours, or the client has not accepted it."}))
@limiter.limit("60/minute")  # one client per won bid: more than this is copying, not opening accounts
def read_client(request: Request, bid_id: Annotated[uuid.UUID, BID_ID],
                claims: dict[str, Any] = Depends(api_key_claims)) -> dict[str, Any]:
    """
    Who the client is, once they accepted your bid, and the figures they gave with their request.
    Personal data: every read is in your audit log with the key that made it, and a key may make 60
    a minute. A detail the client did not give is null.
    """
    iid = claims["institution_id"]
    with _svc() as conn:
        found = conn.execute(text("""
            SELECT a.bid_id, a.request_id, lp.id AS loan_id, a.revealed_at, a.full_name, a.email, a.phone, a.address,
                   a.date_of_birth, a.document_number, a.co_applicants,
                   (SELECT m.id_document_label FROM catalog.market_rule m WHERE m.country = r.country) AS document_label
              FROM marketplace.bid_acceptance a
              JOIN marketplace.request r ON r.id = a.request_id
              LEFT JOIN marketplace.loan_pipeline lp ON lp.bid_id = a.bid_id
             WHERE a.bid_id = CAST(:bid AS uuid) AND a.institution_id = CAST(:iid AS uuid)
        """), {"bid": str(bid_id), "iid": iid}).mappings().first()
        if found is None:
            raise HTTPException(status_code=404, detail="No accepted bid of yours with this id.")
        asked = load_request(conn, str(found["request_id"]), iid)
        # Before the answer: if this cannot be written, nothing is told.
        conn.execute(text("""
            INSERT INTO audit.event (actor_type, actor_ip, institution_id, action, resource_type, resource_id, outcome, metadata)
            VALUES ('api', CAST(:ip AS inet), CAST(:iid AS uuid), 'client.read', 'bid', CAST(:bid AS uuid), 'success', CAST(:meta AS jsonb))
        """), {"ip": client_ip(request), "iid": iid, "bid": str(bid_id),
               "meta": json.dumps({"api_key_id": claims["key_id"], "loan_id": found["loan_id"] and str(found["loan_id"])})})
        conn.commit()
    figures = request_object(asked) if asked else {"facts": {}, "people": []}
    return {**found, "co_applicants": found["co_applicants"] or [], "facts": figures["facts"], "people": figures["people"]}
