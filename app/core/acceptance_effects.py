"""What the winning bank is told when a client accepts its bid (contract acceptance call,
app/api/acceptance.py): a portal notification and two webhook events."""
from __future__ import annotations

from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..api.notifications import _write_notification
from .webhooks import queue_event

log = structlog.get_logger()


def after_acceptance(conn: Session, result: dict[str, Any], request_id: str, bid_id: str) -> None:
    """In the acceptance's own transaction: both are stored, or neither. A savepoint keeps a
    problem here from undoing the acceptance itself.

    Field names follow what marketplace.accept_bid() returns (pipeline_id, amount_offered, rate,
    term_months).
    """
    bank = result.get("institution_id")
    if not bank:
        return
    pipeline_id = str(result["pipeline_id"]) if result.get("pipeline_id") else None
    ids = {"bid_id": bid_id, "request_id": request_id, "pipeline_id": pipeline_id,
           "loan_id": pipeline_id}     # loan_id: the name every other event uses for the same id
    savepoint = conn.begin_nested()
    try:
        _write_notification(
            conn, str(bank), kind="bid_accepted", title="Your bid was accepted!",
            body=(f"A borrower accepted your {result.get('product_label', 'loan')} offer. "
                  "Their identity has been revealed."),
            link="/bids", metadata={"request_id": request_id, "bid_id": bid_id})
        # The stage the deal starts at: what a bank's system needs to work it through /v1.
        stage_id = conn.execute(text(
            "SELECT current_stage_id::text FROM marketplace.loan_pipeline "
            "WHERE id = CAST(:p AS uuid)"), {"p": pipeline_id}).scalar()
        queue_event(conn, str(bank), "bid.accepted", {
            **ids, "stage_id": stage_id,
            "deal_amount": result.get("amount_offered"), "deal_rate": result.get("rate"),
            "deal_term_months": result.get("term_months"), "institution_id": str(bank)})
        # A separate signal for the system that fetches the client's details. None in here.
        queue_event(conn, str(bank), "identity.revealed", {**ids, "pii_available": True})
        savepoint.commit()
    except Exception:  # noqa: BLE001 - the client's acceptance stands
        savepoint.rollback()
        log.exception("acceptance_not_announced", institution_id=str(bank), bid_id=bid_id)
