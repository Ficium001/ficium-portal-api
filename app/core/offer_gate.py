# ruff: noqa: E501  (SQL reads better on one line)
"""
Server-side gate for sending a deal's documents for signature.

Before: the approval gate in institution.esign_create_envelope() applied only
when the CLIENT labelled the envelope 'offer_letter' or 'investment_mandate',
and the only way to supply an approval was a preset that no screen ever passed.
So an offer letter sent from a deal always failed with a vague 409, and the same
document labelled "Other" (or a loan agreement, which mapped to 'custom') went
out with no approval at all.

Now the server decides: any envelope raised against a deal needs that deal's
approved credit decision. The client's label no longer opens or closes the gate.
When the gate is shut, the message names the step that is pending and who has it.

A decision is made in one of two places (core/credit_decision.py), and either opens
the gate:
  in Ficium            an approved 'facility' instance, or an approved 'offer_letter'
                       instance where an institution runs one
  in the bank's system the deal's latest recorded decision, when it approves. Until
                       db/122 this one was not looked at, so a bank on the standard
                       workflow could never send an offer letter.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from .db import service_session

# Template category -> e-sign envelope type. Anything that binds the bank to
# lend is an offer. Deal envelopes are gated regardless; this is the label.
ENVELOPE_TYPE_FOR_CATEGORY: dict[str, str] = {
    "facility_letter": "offer_letter",
    "loan_agreement": "offer_letter",
    "legal_agreement": "offer_letter",
    "terms_conditions": "custom",
    "other": "custom",
}


@dataclass
class ApprovalState:
    state: str  # approved | pending | rejected | none
    instance_id: str | None  # the approval in Ficium; None when the bank decided elsewhere
    message: str

    @property
    def approved(self) -> bool:
        return self.state == "approved"


def is_deal(conn: Session, institution_id: str, entity_id: str) -> bool:
    row = conn.execute(text("""
        SELECT 1 FROM marketplace.loan_pipeline
        WHERE id = CAST(:id AS uuid) AND institution_id = CAST(:iid AS uuid)
    """), {"id": str(entity_id), "iid": str(institution_id)}).fetchone()
    return row is not None


def _when(ts: datetime | None) -> str:
    return ts.strftime("%d %b %Y %H:%M UTC") if ts else ""


def _waiting_at(institution_id: str, instance_id: object, pipeline_id: str) -> str:
    """The step a credit approval waits at, who signs it and by when. Read on the service's session: who is in
    which department is not for a bank user's own to ask (db/150)."""
    with service_session() as svc:
        stage = svc.execute(text("""
            SELECT si.id, si.seq, si.due_at, sd.name, sd.committee_id, institution.signer_words(sd, CAST(:iid AS uuid), CAST(:pid AS uuid)) AS signer
              FROM institution.approval_stage_instance si
              JOIN institution.approval_stage_def sd ON sd.id = si.stage_def_id
              JOIN institution.approval_instance i ON i.id = si.instance_id AND i.institution_id = CAST(:iid AS uuid)
             WHERE si.instance_id = :id AND si.status = 'active'
             ORDER BY si.seq LIMIT 1
        """), {"id": instance_id, "iid": str(institution_id), "pid": str(pipeline_id)}).fetchone()
        if stage is None:
            return "Credit approval is in progress. Try again shortly."
        who = str(stage.signer)
        if stage.committee_id is None:
            names = svc.execute(text("""
                SELECT coalesce(nullif(btrim(m.full_name), ''), m.email) AS name FROM institution.member m
                 WHERE m.institution_id = CAST(:iid AS uuid) AND m.active AND m.deactivated_at IS NULL
                   AND institution.approvals_is_eligible(:stage, m.auth_user_id)
                 ORDER BY 1 LIMIT 3
            """), {"iid": str(institution_id), "stage": stage.id}).fetchall()
            who = (f"{' or '.join(n.name for n in names)} ({who})" if names else
                   f"{who}, and there is none yet: add one under People and departments")
    due = f", due {_when(stage.due_at)}" if stage.due_at else ""
    return f'Waiting for credit approval: step {stage.seq} "{stage.name}" is with {who}{due}.'


def deal_approval(conn: Session, institution_id: str, pipeline_id: str) -> ApprovalState:
    """The deal's credit decision as it stands, wherever it is made, with a message
    naming any pending step and its approver."""
    ids = {"iid": str(institution_id), "pid": str(pipeline_id)}
    deal = conn.execute(text("""
        SELECT lp.status::text AS status, d.outcome, d.reason, d.external_reference,
               EXISTS (SELECT 1 FROM marketplace.pipeline_stage_instance psi
                         JOIN institution.pipeline_stage_def sd ON sd.id = psi.stage_def_id
                        WHERE psi.pipeline_id = lp.id AND sd.approval_route
                          AND sd.decision_source = 'external') AS decided_elsewhere
          FROM marketplace.loan_pipeline lp
          LEFT JOIN LATERAL (SELECT cd.* FROM marketplace.credit_decision cd
                              WHERE cd.pipeline_id = lp.id AND cd.superseded_at IS NULL
                              ORDER BY cd.created_at DESC LIMIT 1) d ON d.source <> 'engine'
         WHERE lp.id = CAST(:pid AS uuid) AND lp.institution_id = CAST(:iid AS uuid)
    """), ids).fetchone()
    if deal is not None and deal.status in ("declined", "withdrawn"):
        return ApprovalState("rejected", None,
                             f"This deal is {deal.status}, so nothing can be sent for it.")

    inst = conn.execute(text("""
        SELECT id, status, resolved_at
        FROM institution.approval_instance
        WHERE institution_id = CAST(:iid AS uuid) AND entity_id = CAST(:pid AS uuid)
          AND entity_type IN ('facility', 'offer_letter')
          -- the deal went back before that decision (db/143): credit decides again
          AND started_at > COALESCE((SELECT max(superseded_at) FROM marketplace.credit_decision
                                      WHERE pipeline_id = CAST(:pid AS uuid)), '-infinity')
        ORDER BY (status = 'approved') DESC, started_at DESC
        LIMIT 1
    """), ids).fetchone()

    if inst is not None and inst.status == "approved":
        return ApprovalState("approved", str(inst.id), "Credit approval granted.")

    if deal is not None and deal.outcome and (inst is None or inst.status != "in_progress"):
        if deal.outcome in ("approved", "approved_with_conditions"):
            return ApprovalState("approved", None,
                                 f"Credit approved, reference {deal.external_reference}.")
        return ApprovalState("pending", None, (
            f"Credit was referred back, reference {deal.external_reference}: \"{deal.reason}\". "
            "Record the new decision on the deal, then send the offer."
        ))

    if inst is None:
        return ApprovalState("none", None, (
            "This deal has no credit decision yet. Record it on the deal's credit "
            "stage, then send the offer."
            if deal is not None and deal.decided_elsewhere else
            "This deal has no credit approval yet. Submit it for credit approval "
            "on the deal's credit stage, then send the offer."
        ))

    if inst.status == "in_progress":
        return ApprovalState("pending", str(inst.id), _waiting_at(institution_id, inst.id, pipeline_id))

    when = f" on {_when(inst.resolved_at)}" if inst.resolved_at else ""
    return ApprovalState("rejected", str(inst.id), (
        f"Credit approval was {inst.status}{when}. Resubmit the deal for credit "
        "approval before sending documents."
    ))


def envelope_type_for_generation(
    conn: Session, institution_id: str, generation_id: str | None, document_path: str,
) -> str | None:
    """Envelope type implied by the template a generated document came from.
    Matches on the generation id or, failing that, its output path."""
    row = conn.execute(text("""
        SELECT t.doc_category
        FROM institution.doc_generation g
        JOIN institution.doc_template t ON t.id = g.template_id
        WHERE g.institution_id = CAST(:iid AS uuid)
          AND (g.id::text = :gid OR g.output_pdf_path = :path OR g.output_docx_path = :path)
        LIMIT 1
    """), {"iid": str(institution_id), "gid": str(generation_id or ""),
           "path": document_path}).fetchone()
    if row is None:
        return None
    return ENVELOPE_TYPE_FOR_CATEGORY.get(row.doc_category, "custom")


def deal_borrower(conn: Session, institution_id: str, pipeline_id: str) -> dict:
    """Borrower identity revealed on bid acceptance. Read server-side so the
    signing link goes to the identity the deal holds, not to typed text."""
    row = conn.execute(text("""
        SELECT ba.full_name, ba.email, ba.co_applicants, cp.label AS product_label,
               UPPER(LEFT(lp.consumer_id::text, 8)) AS consumer_ref
        FROM marketplace.loan_pipeline lp
        LEFT JOIN marketplace.request r ON r.id = lp.request_id
        LEFT JOIN catalog.product cp ON cp.id = r.product_id
        LEFT JOIN marketplace.bid_acceptance ba
               ON ba.request_id = lp.request_id AND ba.institution_id = lp.institution_id
        WHERE lp.id = CAST(:pid AS uuid) AND lp.institution_id = CAST(:iid AS uuid)
    """), {"pid": str(pipeline_id), "iid": str(institution_id)}).fetchone()
    if row is None:
        return {}
    return {
        "name": row.full_name or "",
        "email": row.email or "",
        "product_label": row.product_label or "",
        "consumer_ref": row.consumer_ref or "",
        # Everyone else who has to sign (db/148).
        "others": [{"name": c.get("full_name") or "", "email": c.get("email") or "",
                    "role": c.get("role")} for c in row.co_applicants or []],
    }
