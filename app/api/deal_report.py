"""The proposal report of a deal, made from its live record (core/deal_report.py).

  GET /pipelines/{id}/standing     where it stands, for the top of the deal page
  GET /pipelines/{id}/report.pdf   the whole report

Read by the people who have Deals. Also by the people deciding this deal's credit, who need no
access to Deals to vote and so had nothing to read but seven figures.
"""
from __future__ import annotations

from dataclasses import asdict
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core import deal_report
from ..core.db import service_session
from ..core.deal_report_pdf import render
from ..core.onprem.filling import filled
from ..deps import current_claims, may, require_module
from .approval_engine import _record as record
from .approval_engine import takes_part
from .deal_documents import _deal

router = APIRouter(
    prefix="/pipelines", tags=["deal-report"], dependencies=[Depends(require_module("pipeline"))],
)


def _read(conn: Session, claims: dict[str, Any], pipeline_id: UUID) -> deal_report.Record:
    of = {"iid": claims.get("institution_id"), "pid": pipeline_id}
    if not may(claims, "inst:pipeline"):
        approval = conn.execute(text("""
            SELECT id FROM institution.approval_instance
             WHERE institution_id = CAST(:iid AS uuid) AND entity_type = 'facility' AND entity_id = :pid
             ORDER BY started_at DESC LIMIT 1
        """), of).scalar()
        if approval is None or not takes_part(conn, claims, str(approval)):
            raise HTTPException(status_code=403, detail=(
                "You need access to Deals for this. An administrator can add it to your group."))
    iid = str(claims.get("institution_id"))
    _deal(conn, iid, str(pipeline_id))
    # A document the workflow asks for since the deal began is on its list only after this.
    conn.execute(text("SELECT marketplace.ensure_deal_documents(:pid)"), of)
    conn.commit()
    return deal_report.read(conn, iid, pipeline_id)


@router.get("/{pipeline_id}/standing")
def standing(pipeline_id: UUID, claims: dict = Depends(current_claims)) -> dict:
    with service_session() as conn:
        return asdict(deal_report.standing(_read(conn, claims, pipeline_id)))


@router.get("/{pipeline_id}/report.pdf", response_class=Response)
def report(pipeline_id: UUID, claims: dict = Depends(current_claims)) -> Response:
    with service_session() as conn:
        found = _read(conn, claims, pipeline_id)
        reader = conn.execute(text(
            "SELECT institution.user_display_name(CAST(:iid AS uuid), CAST(:uid AS uuid))"),
            {"iid": claims["institution_id"], "uid": claims["sub"]}).scalar()
    # An on-premise bank's words and names come from its own database, with no connection of ours held.
    made = deal_report.build(filled(found, claims["institution_id"]), reader or claims.get("email") or "a colleague")
    with service_session() as conn:
        record(conn, claims, "deal.report_made", "loan_pipeline", pipeline_id, made.subtitle)
        conn.commit()
    return Response(render(made), media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{made.file_name}"', "Cache-Control": "no-store"})
