# ruff: noqa: E501  (SQL reads better on one line)
"""The same call, sent twice by a bank's system: the second gets the first one's answer.

A line can drop after the work is saved and before the answer arrives, so the bank sends it again.
These calls change one deal, and the deal itself says whether that change was made: nothing has to
be remembered, and the bank has no key to send. Something different is still refused as before.

Every function locks the deal first, so two calls at the same moment take turns.
"""
from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from .booking import BookingInput, ClosureInput
from .credit_decision import CreditDecisionInput


def lock_deal(conn: Session, institution_id: str, loan_id: str) -> str | None:
    """The deal's status, and nobody else moves it before this transaction ends. None: not this bank's."""
    status: str | None = conn.execute(text("""
        SELECT status::text FROM marketplace.loan_pipeline
         WHERE id = CAST(:id AS uuid) AND institution_id = CAST(:iid AS uuid) FOR UPDATE"""),
        {"id": loan_id, "iid": institution_id}).scalar()
    return status


def _booked(conn: Session, institution_id: str, loan_id: str) -> dict[str, Any] | None:
    lock_deal(conn, institution_id, loan_id)
    return conn.execute(text("""
        SELECT to_jsonb(b) FROM marketplace.loan_booking b
         WHERE b.pipeline_id = CAST(:id AS uuid) AND b.institution_id = CAST(:iid AS uuid)"""),
        {"id": loan_id, "iid": institution_id}).scalar()


def booking(conn: Session, institution_id: str, loan_id: str, body: BookingInput) -> dict[str, Any] | None:
    was = _booked(conn, institution_id, loan_id)
    if was is None or was["closed_on"]:
        return None
    sent = body.model_dump()
    same = (was["core_reference"] == body.core_reference.strip()
            and all(was[k] == (sent[k].isoformat() if sent[k] else None) for k in ("booked_on", "disbursed_on"))
            and all(was[k] == (None if sent[k] is None else float(sent[k])) for k in ("disbursed_amount", "monthly_amount"))
            and was["term_months"] == body.term_months and was["notes"] == body.notes)
    return was if same else None


def closure(conn: Session, institution_id: str, loan_id: str, body: ClosureInput) -> dict[str, Any] | None:
    was = _booked(conn, institution_id, loan_id)
    same = was and was["closed_on"] == body.closed_on.isoformat() and was["closure_reason"] == body.reason.strip()
    return was if same else None


def decision(conn: Session, institution_id: str, loan_id: str, body: CreditDecisionInput) -> dict[str, Any] | None:
    """The same decision on this deal, if it was recorded. Another reference, reason or date is a new one."""
    lock_deal(conn, institution_id, loan_id)
    at = body.decided_at
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=dt.UTC)      # as the database reads it
    was = conn.execute(text("""
        SELECT c.id, c.pipeline_id, c.stage_instance_id AS stage_id, c.outcome, c.conditions, c.reason,
               c.external_reference, c.decided_at, c.source, lp.status::text AS deal_status,
               CASE WHEN c.outcome LIKE 'approved%' THEN (
                 SELECT n.id FROM marketplace.pipeline_stage_instance n
                   JOIN marketplace.pipeline_stage_instance s ON s.id = c.stage_instance_id
                  WHERE n.pipeline_id = c.pipeline_id AND n.position > s.position ORDER BY n.position LIMIT 1) END AS next_stage_id
          FROM marketplace.credit_decision c JOIN marketplace.loan_pipeline lp ON lp.id = c.pipeline_id
         WHERE c.pipeline_id = CAST(:id AS uuid) AND c.institution_id = CAST(:iid AS uuid) AND c.source = 'api'
           AND c.outcome = :outcome AND c.external_reference = btrim(:ref) AND c.conditions = CAST(:conds AS jsonb)
           AND c.reason IS NOT DISTINCT FROM nullif(btrim(:reason), '')
           AND (CAST(:at AS timestamptz) IS NULL OR c.decided_at = :at)
         ORDER BY c.created_at DESC LIMIT 1"""),
        {"id": loan_id, "iid": institution_id, "outcome": body.outcome, "ref": body.external_reference,
         "conds": json.dumps(body.conditions), "reason": body.reason, "at": at}).mappings().first()
    return dict(was) if was else None


def stage(conn: Session, loan_id: str, stage_id: uuid.UUID | str) -> dict[str, Any] | None:
    """A stage that is done, or waits for a colleague. Not the credit decision stage, which only a
    decision completes. The caller holds the deal (lock_deal)."""
    was = conn.execute(text("""
        SELECT d.stage_key::text AS stage_key, s.status::text AS status,
               (SELECT n.id FROM marketplace.pipeline_stage_instance n
                 WHERE n.pipeline_id = s.pipeline_id AND n.position > s.position ORDER BY n.position LIMIT 1) AS next_stage_id
          FROM marketplace.pipeline_stage_instance s JOIN institution.pipeline_stage_def d ON d.id = s.stage_def_id
         WHERE s.id = CAST(:sid AS uuid) AND s.pipeline_id = CAST(:id AS uuid)
           AND s.status IN ('completed', 'awaiting_approval') AND NOT d.approval_route"""),
        {"sid": str(stage_id), "id": loan_id}).mappings().first()
    if was is None:
        return None
    done = was["status"] == "completed"
    return {"loan_id": loan_id, "stage_id": str(stage_id), "stage_key": was["stage_key"], "status": was["status"],
            "pipeline_completed": done and was["next_stage_id"] is None, "next_stage_id": was["next_stage_id"] if done else None}
