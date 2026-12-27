"""Setup > Integrations > Test requests, for the bank's administrators (core/test_requests.py).

  GET  /test-requests                what can be made here, and those made so far
  POST /test-requests                make one
  POST /test-requests/{id}/answer    accept, reject or cancel, as its client
"""
# ruff: noqa: E501  (SQL reads better on one line)
from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Body, Depends
from sqlalchemy import text

from ..core import autobid_engine, test_requests
from ..core.client_tiers import add_tiers
from ..core.config import settings
from ..core.db import service_session
from ..core.integration_access import integration_admin
from ..core.live import require_live
from ..deps import current_claims

router = APIRouter(prefix="/test-requests", tags=["test-requests"], dependencies=[Depends(integration_admin)])


@router.get("")
def list_test_requests(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    if not settings.test_requests:
        return {"available": False, "products": [], "requests": []}
    of = {"i": claims["institution_id"]}
    with service_session() as conn:
        products = conn.execute(text("""
            SELECT integration.app_type_for_product(p.code) AS product_type, p.label
              FROM institution.product_config pc JOIN catalog.product p ON p.id = pc.product_id
             WHERE pc.institution_id = CAST(:i AS uuid) AND pc.enabled AND p.code <> 'mixed_portfolio'
               AND integration.app_type_for_product(p.code) IS NOT NULL ORDER BY p.label"""), of).mappings().all()
        rows = conn.execute(text("""
            SELECT r.id, r.consumer_ref, p.label AS product_label, r.amount, r.currency, r.term_months, r.ficium_risk_tier,
                   r.created_at, r.bid_window_closes_at,
                   CASE WHEN r.status = 'bidding' AND r.bid_window_closes_at <= now() THEN 'closed' ELSE r.status END AS status,
                   b.id AS bid_id, b.status AS bid_status, b.rate, b.submitted_via, lp.id AS loan_id, lp.status AS deal_status, bk.core_reference,
                   EXISTS (SELECT 1 FROM governance.action a WHERE a.category = 'bid.submit' AND a.status = 'pending' AND a.expires_at > now()
                              AND a.institution_id = r.test_for AND a.payload ->> 'request_id' = r.id::text) AS bid_waiting
              FROM marketplace.request r JOIN catalog.product p ON p.id = r.product_id
              LEFT JOIN marketplace.bid b ON b.request_id = r.id AND b.institution_id = r.test_for
              LEFT JOIN marketplace.loan_pipeline lp ON lp.bid_id = b.id
              LEFT JOIN marketplace.loan_booking bk ON bk.pipeline_id = lp.id
             WHERE r.test_for = CAST(:i AS uuid) ORDER BY r.created_at DESC LIMIT 200"""), of).mappings().all()
        tiered = add_tiers(conn, claims["institution_id"], rows)
    return {"available": True, "products": [dict(p) for p in products], "requests": tiered}


@router.post("", status_code=201, dependencies=[Depends(require_live)])
def create_test_request(background: BackgroundTasks, body: Annotated[test_requests.TestRequestInput, Body()],
                        claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    test_requests.require_available()
    with service_session() as conn:
        rid = test_requests.create(conn, claims["institution_id"], body, test_requests.by_member(claims))
        conn.commit()
    background.add_task(autobid_engine.evaluate_request, rid)
    return {"id": rid}


@router.post("/{request_id}/answer", dependencies=[Depends(require_live)])
def answer_test_request(request_id: uuid.UUID, body: Annotated[test_requests.TestAnswerInput, Body()],
                        claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    test_requests.require_available()
    with service_session() as conn:
        done = test_requests.answer(conn, claims["institution_id"], request_id, body.answer, test_requests.by_member(claims))
        conn.commit()
    return done
