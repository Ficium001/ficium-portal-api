# =============================================================================
# ficium-portal-api — Pipeline module API
# Prefix: /pipelines  (institution-facing, JWT-authenticated)
#
# Endpoints, and the access each one takes (deps.require_permission):
#   GET  /pipelines               — list institution's pipelines           inst:pipeline or inst:doctemplates
#   GET  /pipelines/{id}          — pipeline detail + stages + Phase 2 reveal          inst:pipeline
#   POST /pipelines/{id}/stages/{stage_id}/advance   — mark stage complete / submit for approval   inst:pipeline
#   POST /pipelines/{id}/stages/{stage_id}/approve   — checker approves (maker-checker stages)     inst:pipeline
#   GET  /pipelines/{id}/stages/{stage_id}/people    — who in its department can be given a stage   inst:pipeline
#   POST /pipelines/{id}/stages/{stage_id}/owner     — take, give or put back a stage              inst:pipeline
#   POST /pipelines/{id}/stages/{stage_id}/send-back — to who did it, or to an earlier stage       inst:pipeline
#   POST /pipelines/{id}/stages/{stage_id}/remind    — remind the client of the papers to send      inst:pipeline
#   POST /pipelines/{id}/close                         — decline (bank) or withdraw (borrower), with reason   inst:pipeline
#   POST /pipelines/{id}/credit-decision               — record a decision made in the bank's own system   inst:approvals
# Every POST also refuses view-only members.
#
# Credit approval (db/026): a stage with approval_route=true is decided by the
# approval engine, not by a checker click. Submitting it routes the facility
# through the institution's DoA rules (committees, limits); the engine's
# outcome moves the deal via a DB trigger (approve -> next stage, reject ->
# deal declined). Its decision happens in Inbox > Credit.
#
# Architecture notes:
#   - Fully modular: no cross-module imports outside shared db/deps/config.
#   - All writes use service_session (bypass tenant RLS) so the portal user
#     can advance stages belonging to their institution.
#   - Institution scoping enforced via explicit institution_id guard on every query.
#   - maker-checker: advance -> status='awaiting_approval'; approve -> status='completed' + next stage activates.
#   - what comes next, and who may do what with a stage: core/deal_steps.py (db/143).
# =============================================================================
from __future__ import annotations

import json
from decimal import Decimal
from typing import Literal
from uuid import UUID

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core import doa, four_eyes
from ..core.approval_errors import NO_APPROVER_MESSAGE, pg_detail
from ..core.credit_decision import (
    CreditDecisionInput,
    has_decision_permission,
    list_decisions,
    record_decision,
)
from ..core.db import service_session
from ..core.deal_steps import (
    finish_step,
    refusal,
    refuse_checker,
    refuse_other,
    steps_of,
    work,
)
from ..core.webhooks import queue_event
from ..deps import (
    current_claims,
    refuse_viewer,
    require_module,
    require_permission,
    sees_deal,
    tenant_conn,
)
from .notifications import _write_notification

log = structlog.get_logger()

# Every route below requires the institution to be licensed for the
# "pipeline" module (institution.licensed_modules) — a pricing/
# entitlement gate. Each route then asks for the person's own access.
router = APIRouter(
    prefix="/pipelines",
    tags=["pipeline"],
    dependencies=[Depends(require_module("pipeline")), Depends(sees_deal)],
)
_READS = [Depends(require_permission("inst:pipeline"))]
_WRITES = [Depends(require_permission("inst:pipeline", write=True))]


def _documents_outstanding(conn, pipeline_id: str, stage_id: str) -> int:
    """Mandatory checklist documents of this stage not yet verified or waived (db/027)."""
    conn.execute(text("SELECT marketplace.ensure_deal_documents(CAST(:pid AS uuid))"),
                 {"pid": pipeline_id})
    n = conn.execute(text("SELECT marketplace.stage_documents_outstanding(CAST(:sid AS uuid))"),
                     {"sid": stage_id}).scalar_one()
    return int(n or 0)


def documents_gate(conn, pipeline_id: str, stage_id: str) -> None:
    """A stage is not finished while a required paper is open. The conditions of the credit
    decision are such papers (db/122), and are named."""
    n = _documents_outstanding(conn, pipeline_id, stage_id)
    if not n:
        return
    conditions: list[str] = conn.execute(text("""
        SELECT array_agg(r.name ORDER BY r.position)
          FROM marketplace.pipeline_stage_instance psi
          JOIN marketplace.deal_document dd ON dd.pipeline_id = psi.pipeline_id
          JOIN institution.doc_requirement r ON r.id = dd.requirement_id
         WHERE psi.id = CAST(:sid AS uuid) AND r.stage_def_id = psi.stage_def_id
           AND r.credit_decision_id IS NOT NULL AND dd.status NOT IN ('verified', 'waived')
    """), {"sid": stage_id}).scalar_one() or []
    said = []
    if papers := n - len(conditions):
        said.append(f"{papers} required document{'s' if papers > 1 else ''} for this stage "
                    f"{'are' if papers > 1 else 'is'} not verified or waived yet.")
    if conditions:
        said.append(f"Open condition{'s' if len(conditions) > 1 else ''} of the credit approval: "
                    f"{'; '.join(conditions)}.")
    raise HTTPException(status_code=409, detail=" ".join([*said, "See the Documents tab."]))


def _rows(result) -> list[dict]:  return [dict(r._mapping) for r in result.fetchall()]
def _one(result)  -> dict | None:
    row = result.fetchone()
    return dict(row._mapping) if row else None


# ── GET /pipelines ─────────────────────────────────────────────────────────────
# Also read by the people who issue letters from Document templates: they pick the deal here.
@router.get("", dependencies=[Depends(require_permission("inst:pipeline", "inst:doctemplates"))])
def list_pipelines(
    status: str = Query(default="active"),
    claims: dict = Depends(current_claims),
    conn:   Session = Depends(tenant_conn),
) -> list[dict]:
    """
    List all loan pipelines for the caller's institution.
    Returns summary rows with current stage info and SLA status.
    """
    institution_id = claims.get("institution_id")
    if not institution_id:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")

    rows = _rows(conn.execute(text("""
        SELECT
            lp.id,
            lp.request_id,
            lp.status,
            -- anonymised consumer ref (first 8 chars of anon UUID)
            UPPER(LEFT(lp.consumer_id::text, 8))           AS consumer_ref,
            cp.label                                        AS product_label,
            (SELECT r.currency FROM marketplace.request r WHERE r.id = lp.request_id) AS currency,
            lp.deal_amount,
            lp.deal_rate,
            lp.deal_term_months,
            lp.started_at,
            -- current stage denormalised
            psd.label                                       AS current_stage_label,
            psd.stage_key                                   AS current_stage_key,
            psi_cur.status                                  AS current_stage_status,
            psi_cur.id                                      AS current_stage_instance_id,
            marketplace.due_now(psi_cur.sla_due_at, psi_cur.client_since, psi_cur.client_paused, lp.institution_id) AS current_sla_due_at,
            -- progress counts
            (SELECT COUNT(*) FROM marketplace.pipeline_stage_instance x
             WHERE x.pipeline_id = lp.id AND x.status = 'completed')::int AS stages_completed,
            -- SLA breached if active and past due
            (psi_cur.sla_due_at IS NOT NULL
             AND marketplace.due_now(psi_cur.sla_due_at, psi_cur.client_since, psi_cur.client_paused, lp.institution_id) < now()
             AND psi_cur.status NOT IN ('completed','skipped'))            AS sla_breached,
            -- booked in the bank's core system (db/025)
            EXISTS (SELECT 1 FROM marketplace.loan_booking b
                    WHERE b.pipeline_id = lp.id)                           AS booked,
            -- the people with an open task on it (db/124), and whether the reader is one
            ARRAY(SELECT DISTINCT COALESCE(NULLIF(btrim(m.full_name), ''), m.email)
                    FROM marketplace.deal_task t JOIN institution.member m ON m.id = t.assignee_id
                   WHERE t.pipeline_id = lp.id AND t.status = 'open' ORDER BY 1) AS tasked,
            EXISTS (SELECT 1 FROM marketplace.deal_task t
                    WHERE t.pipeline_id = lp.id AND t.status = 'open'
                      AND t.assignee_id = CAST(:me AS uuid))               AS tasked_me
        FROM marketplace.loan_pipeline lp
        JOIN marketplace.pipeline_stage_instance psi_cur
            ON  psi_cur.id = lp.current_stage_id
        JOIN institution.pipeline_stage_def psd
            ON  psd.id = psi_cur.stage_def_id
        LEFT JOIN catalog.product cp
            ON  cp.id = (
                SELECT r.product_id FROM marketplace.request r WHERE r.id = lp.request_id
            )
        WHERE lp.institution_id = :iid
          AND (:status = 'all' OR lp.status = :status)
        ORDER BY lp.started_at DESC
    """), {"iid": institution_id, "status": status, "me": claims.get("member_id")}))

    with service_session() as svc:
        more = steps_of(svc, institution_id, claims.get("member_id"), [str(r["id"]) for r in rows])
    return [{**r, **more[str(r["id"])]} for r in rows]


# ── GET /pipelines/{id} ────────────────────────────────────────────────────────
@router.get("/{pipeline_id}", dependencies=_READS)
def get_pipeline(
    pipeline_id: str,
    claims: dict = Depends(current_claims),
    conn:   Session = Depends(tenant_conn),
) -> dict:
    """
    Full pipeline detail: deal info, Phase 2 borrower identity, all stage instances.
    """
    institution_id = claims.get("institution_id")
    if not institution_id:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")

    # Pipeline header + Phase 2 reveal
    pipeline = _one(conn.execute(text("""
        SELECT
            lp.id,
            lp.request_id,
            lp.bid_id,
            lp.status,
            (SELECT r.currency FROM marketplace.request r WHERE r.id = lp.request_id) AS currency,
            lp.deal_amount,
            lp.deal_rate,
            lp.deal_term_months,
            lp.started_at,
            lp.completed_at,
            lp.closed_reason,
            lp.closed_at,
            UPPER(LEFT(lp.consumer_id::text, 8))  AS consumer_ref,
            cp.label                               AS product_label,
            -- Phase 2 reveal from bid_acceptance
            ba.full_name    AS borrower_name,
            ba.email        AS borrower_email,
            ba.phone        AS borrower_phone,
            ba.address      AS borrower_address,
            -- The others on a joint request (db/148): role, name and contact details.
            ba.co_applicants
        FROM marketplace.loan_pipeline lp
        LEFT JOIN catalog.product cp ON cp.id = (
            SELECT r.product_id FROM marketplace.request r WHERE r.id = lp.request_id
        )
        LEFT JOIN marketplace.bid_acceptance ba
            ON  ba.request_id = lp.request_id
            AND ba.institution_id = lp.institution_id
        WHERE lp.id = :pid AND lp.institution_id = :iid
    """), {"pid": pipeline_id, "iid": institution_id}))

    if not pipeline:
        raise HTTPException(status_code=404, detail="Pipeline not found.")

    # Materialise the document checklist so stage counts are complete.
    with service_session() as svc:
        svc.execute(text("SELECT marketplace.ensure_deal_documents(CAST(:pid AS uuid))"),
                    {"pid": pipeline_id})
        svc.commit()

        # Stage instances. The deal is this bank's, and the reader may see it: both are asked above.
        stages = _rows(svc.execute(text("""
        SELECT
            psi.id,
            psi.pipeline_id,
            psi.position,
            psi.status,
            psi.notes,
            psi.submitted_by,
            psi.submitted_at,
            psi.approved_by,
            psi.approved_at,
            psi.started_at,
            psi.completed_at,
            marketplace.due_now(psi.sla_due_at, psi.client_since, psi.client_paused, CAST(:iid AS uuid)) AS sla_due_at,
            marketplace.step_waiting(psi.id) AS waiting,
            psi.updated_at,
            -- from stage def
            psd.stage_key,
            psd.label,
            psd.description,
            psd.borrower_label,
            psd.borrower_visible,
            psd.requires_maker_checker,
            psd.requires_documents,
            psd.approval_route,
            psd.decision_source,
            -- document checklist for this stage (db/027)
            (SELECT count(*) FROM marketplace.deal_document dd
               JOIN institution.doc_requirement r ON r.id = dd.requirement_id
              WHERE dd.pipeline_id = psi.pipeline_id AND r.stage_def_id = psi.stage_def_id
                AND r.mandatory)::int                                         AS documents_required,
            (SELECT count(*) FROM marketplace.deal_document dd
               JOIN institution.doc_requirement r ON r.id = dd.requirement_id
              WHERE dd.pipeline_id = psi.pipeline_id AND r.stage_def_id = psi.stage_def_id
                AND r.mandatory AND dd.status IN ('verified', 'waived'))::int AS documents_done,
            psi.approval_instance_id,
            ai.status                         AS approval_status,
            psi.rejection_reason,
            psd.sla_hours,
            -- SLA breach flag
            (psi.sla_due_at IS NOT NULL
             AND marketplace.due_now(psi.sla_due_at, psi.client_since, psi.client_paused, CAST(:iid AS uuid)) < now()
             AND psi.status NOT IN ('completed','skipped'))  AS sla_breached,
            psd.alongside,
            marketplace.left_out(psi.id) AS left_out,
            (SELECT d.name FROM institution.department d WHERE d.institution_id = CAST(:iid AS uuid) AND d.key = COALESCE(psi.department_key, marketplace.step_department(psi.id))) AS department,
            marketplace.step_work(CAST(:me AS uuid), psi.id) AS work,
            -- documents placeholder (extend when doc uploads are wired in)
            '[]'::jsonb AS documents
        FROM marketplace.pipeline_stage_instance psi
        JOIN institution.pipeline_stage_def psd ON psd.id = psi.stage_def_id
        LEFT JOIN institution.approval_instance ai ON ai.id = psi.approval_instance_id
        WHERE psi.pipeline_id = :pid
        ORDER BY psi.position
    """), {"pid": pipeline_id, "iid": institution_id, "me": claims.get("member_id")}))
        history = _rows(svc.execute(text("""
        SELECT e.stage_id, d.label AS stage, e.what, COALESCE(o.full_name, o.email) AS owner, COALESCE(b.full_name, b.email) AS by, e.reason, e.at,
               (SELECT x.name FROM institution.department x WHERE x.institution_id = e.institution_id AND x.key = e.department_key) AS department
          FROM marketplace.step_event e JOIN marketplace.pipeline_stage_instance s ON s.id = e.stage_id
          JOIN institution.pipeline_stage_def d ON d.id = s.stage_def_id
          LEFT JOIN institution.member o ON o.id = e.owner_id LEFT JOIN institution.member b ON b.id = e.by_member
         WHERE e.pipeline_id = :pid ORDER BY e.id DESC LIMIT 300
    """), {"pid": pipeline_id}))
        fields = (svc.execute(text("SELECT institution.step_fields(CAST(:iid AS uuid))"), {"iid": institution_id}).scalar()
                  if any(x["left_out"] for x in stages) else [])

    credit_decisions = list_decisions(conn, institution_id, pipeline_id)
    return {**pipeline, "stages": stages, "history": history, "fields": fields, "credit_decisions": credit_decisions}


def queue_stage_changed(
    conn: Session, institution_id: str, pipeline_id: str, stage_id: str, new_status: str,
    *, pipeline_completed: bool = False, next_stage_id: str | None = None, note: str | None = None,
) -> None:
    """pipeline.stage_changed, whoever moved the stage: a person here or the bank's system (/v1)."""
    stage_key = conn.execute(text("""
        SELECT d.stage_key FROM marketplace.pipeline_stage_instance s
          JOIN institution.pipeline_stage_def d ON d.id = s.stage_def_id WHERE s.id = CAST(:sid AS uuid)
    """), {"sid": stage_id}).scalar()
    queue_event(conn, institution_id, "pipeline.stage_changed", {
        "loan_id": pipeline_id, "stage_id": stage_id, "stage_key": stage_key, "new_status": new_status,
        "pipeline_completed": pipeline_completed, "next_stage_id": next_stage_id, "note": note,
    })


# ── POST /pipelines/{id}/stages/{stage_id}/advance ────────────────────────────
@router.post("/{pipeline_id}/stages/{stage_id}/advance", dependencies=_WRITES)
def advance_stage(
    pipeline_id: str,
    stage_id:    str,
    body:        dict = Body(default={}),
    claims:      dict = Depends(current_claims),
) -> dict:
    """
    Advance an active stage.
    - If requires_maker_checker: status -> awaiting_approval (submitted by this user)
    - Else: status -> completed, next stage activated, current_stage_id updated.
    """
    institution_id = claims.get("institution_id")
    member_id      = claims.get("sub")
    notes          = body.get("notes")

    if not institution_id:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")

    with service_session() as conn:
        # Guard: pipeline belongs to this institution
        pipeline = _one(conn.execute(text("""
            SELECT lp.id, lp.status, lp.current_stage_id
            FROM marketplace.loan_pipeline lp
            WHERE lp.id = :pid AND lp.institution_id = :iid
            FOR UPDATE   -- two calls at the same moment take turns
        """), {"pid": pipeline_id, "iid": institution_id}))
        if not pipeline:
            raise HTTPException(status_code=404, detail="Pipeline not found.")
        if pipeline["status"] != "active":
            raise HTTPException(status_code=409, detail="Pipeline is not active.")

        # Guard: stage belongs to this pipeline and is active
        stage = _one(conn.execute(text("""
            SELECT psi.id, psi.status, psd.requires_maker_checker, psd.approval_route,
                   psd.decision_source, psd.label
            FROM marketplace.pipeline_stage_instance psi
            JOIN institution.pipeline_stage_def psd ON psd.id = psi.stage_def_id
            WHERE psi.id = :sid AND psi.pipeline_id = :pid
        """), {"sid": stage_id, "pid": pipeline_id}))
        if not stage:
            raise HTTPException(status_code=404, detail="Stage not found.")
        if stage["status"] != "active":
            raise HTTPException(status_code=409,
                detail=f"Stage is '{stage['status']}', not active.")
        mine = work(conn, claims.get("member_id"), stage_id)
        refuse_other(mine)

        documents_gate(conn, pipeline_id, stage_id)

        if stage["approval_route"] and stage["decision_source"] == "external":
            raise HTTPException(status_code=409,
                detail="This product's credit decision is made in your credit system. "
                       "Record the decision on the deal instead.")

        if stage["approval_route"]:
            if not member_id:
                raise HTTPException(status_code=403, detail="Member identity could not be resolved.")
            return _submit_for_credit_approval(
                conn, institution_id, pipeline_id, stage_id, member_id, notes,
            )

        if stage["requires_maker_checker"]:
            # Maker submits — moves to awaiting_approval
            conn.execute(text("""
                UPDATE marketplace.pipeline_stage_instance
                SET status       = 'awaiting_approval',
                    submitted_by = :member,
                    submitted_at = now(),
                    rejection_reason = NULL,
                    notes        = COALESCE(:notes, notes),
                    updated_at   = now()
                WHERE id = :sid
            """), {"sid": stage_id, "member": member_id, "notes": notes})
            if not mine["department_key"]:   # the checkers of a department hear it by name (db/143)
                _write_notification(
                    conn, institution_id,
                    kind="approval_needed",
                    title="Stage awaiting approval",
                    body="A pipeline stage requires checker sign-off.",
                    link=f"/deals/{pipeline_id}",
                    metadata={"pipeline_id": pipeline_id, "stage_id": stage_id},
                )
            queue_stage_changed(conn, institution_id, pipeline_id, stage_id, "awaiting_approval", note=notes)
            conn.commit()
            return {"status": "awaiting_approval", "stage_id": stage_id, "pipeline_id": pipeline_id}
        else:
            if not member_id:
                raise HTTPException(status_code=403, detail="Member identity could not be resolved.")
            return _complete_stage(conn, pipeline_id, stage_id, member_id, notes, institution_id)


# ── POST /pipelines/{id}/stages/{stage_id}/approve ────────────────────────────
@router.post("/{pipeline_id}/stages/{stage_id}/approve", dependencies=_WRITES)
def approve_stage(
    pipeline_id: str,
    stage_id:    str,
    body:        dict = Body(default={}),
    claims:      dict = Depends(current_claims),
) -> dict:
    """
    Checker approves a stage in awaiting_approval state.
    Completes it and activates the next stage (or closes the pipeline if last).
    """
    institution_id = claims.get("institution_id")
    member_id      = claims.get("sub")
    notes          = body.get("notes")

    if not institution_id:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")

    with service_session() as conn:
        pipeline = _one(conn.execute(text("""
            SELECT lp.id, lp.status FROM marketplace.loan_pipeline lp
            WHERE lp.id = :pid AND lp.institution_id = :iid
            FOR UPDATE   -- two calls at the same moment take turns
        """), {"pid": pipeline_id, "iid": institution_id}))
        if not pipeline:
            raise HTTPException(status_code=404, detail="Pipeline not found.")

        stage = _one(conn.execute(text("""
            SELECT psi.id, psi.status, psi.approval_instance_id
            FROM marketplace.pipeline_stage_instance psi
            WHERE psi.id = :sid AND psi.pipeline_id = :pid
        """), {"sid": stage_id, "pid": pipeline_id}))
        if not stage:
            raise HTTPException(status_code=404, detail="Stage not found.")
        if stage["approval_instance_id"]:
            raise HTTPException(status_code=409,
                detail="This stage is decided by credit approval, in Inbox > Credit.")
        if stage["status"] != "awaiting_approval":
            raise HTTPException(status_code=409,
                detail=f"Stage is '{stage['status']}', not awaiting approval.")
        mine = work(conn, claims.get("member_id"), stage_id)
        refuse_checker(mine)
        documents_gate(conn, pipeline_id, stage_id)   # a paper can be reopened while it waits
        # Four-eyes: the approver is nobody who worked on it, unless the bank switched
        # "Approve a deal stage" off in Setup › Controls (db/109).
        alone = mine["worked"]
        if alone and not four_eyes.allow_self_approval(institution_id, "deal.stage_approve", conn):
            raise HTTPException(status_code=403,
                detail="Maker and checker must be different users.")
        if alone:
            four_eyes.record_single_control(institution_id, "deal.stage_approve",
                                            "pipeline_stage", stage_id, member_id,
                                            claims.get("user_role"), {"pipeline_id": pipeline_id},
                                            conn=conn)

        conn.execute(text("""
            UPDATE marketplace.pipeline_stage_instance
            SET approved_by = :member, approved_at = now(),
                notes       = COALESCE(:notes, notes), updated_at = now()
            WHERE id = :sid
        """), {"sid": stage_id, "member": member_id, "notes": notes})

        if not member_id:
            raise HTTPException(status_code=403, detail="Member identity could not be resolved.")
        return _complete_stage(conn, pipeline_id, stage_id, member_id, notes, institution_id)


# ── Shared: finish a stage and start what comes next (or complete the deal) ────
def _complete_stage(
    conn: Session, pipeline_id: str, stage_id: str, member_id: str, notes: str | None, institution_id: str,
) -> dict:
    done = finish_step(conn, pipeline_id, stage_id, member_id, notes)
    queue_stage_changed(conn, institution_id, pipeline_id, stage_id, "completed", note=notes,
                        pipeline_completed=done["completed"], next_stage_id=done["next_stage_id"])
    if done["started"] and not done["in_department"]:   # a department hears it by name (db/143)
        _write_notification(
            conn, institution_id,
            kind="pipeline_advanced",
            title="Pipeline stage completed",
            body="A processing stage has been completed and the next stage is now active.",
            link=f"/deals/{pipeline_id}",
            metadata={"pipeline_id": pipeline_id, "completed_stage_id": stage_id},
        )
    conn.commit()
    # The borrower hears about it from deal.progress_updated (db/033): no direct call.
    if done["completed"]:
        return {"status": "completed", "pipeline_id": pipeline_id}
    return {"status": "advanced", "next_stage_id": done["next_stage_id"], "pipeline_id": pipeline_id}


# ── Credit approval: route a facility through the DoA rules ───────────────────
def _load_facility_rules(conn: Session, institution_id: str) -> list[doa.DoaRule]:
    # Explicit institution filter: this runs on a service session (no RLS).
    rows = conn.execute(text("""
        SELECT id, entity_type, priority, conditions, template_id
        FROM institution.doa_rule
        WHERE institution_id = :iid AND entity_type = 'facility' AND status = 'active'
    """), {"iid": institution_id}).fetchall()
    return [
        doa.DoaRule(
            id=str(r.id), entity_type=r.entity_type, priority=r.priority,
            conditions=r.conditions if isinstance(r.conditions, dict) else json.loads(r.conditions),
            template_id=str(r.template_id),
        )
        for r in rows
    ]


def _submit_for_credit_approval(
    conn: Session, institution_id: str, pipeline_id: str, stage_id: str,
    member_id: str, notes: str | None,
) -> dict:
    deal = _one(conn.execute(text("""
        SELECT lp.deal_amount, lp.deal_rate, lp.deal_term_months,
               UPPER(LEFT(lp.consumer_id::text, 8)) AS consumer_ref,
               cp.code AS product_code, cp.label AS product_label,
               COALESCE(r.currency, cp.currency, 'MUR') AS currency, COALESCE(r.home_rate, 1) AS home_rate,
               institution.client_tier(lp.institution_id, r.id) AS client_tier,
               od.key AS department_key, od.name AS department_name,
               r.params ->> 'collateral_type' AS collateral_type,
               marketplace.client_names(ba.full_name, ba.co_applicants) AS borrower_name
        FROM marketplace.loan_pipeline lp
        LEFT JOIN marketplace.request r ON r.id = lp.request_id
        LEFT JOIN catalog.product cp ON cp.id = r.product_id
        LEFT JOIN marketplace.bid_acceptance ba
               ON ba.request_id = lp.request_id AND ba.institution_id = lp.institution_id
        LEFT JOIN institution.department od
               ON od.institution_id = lp.institution_id AND od.key = marketplace.offer_department(lp.id)
        WHERE lp.id = :pid
    """), {"pid": pipeline_id})) or {}

    secured = doa.is_secured(deal.get("product_code"), deal.get("collateral_type"))
    # The approval rules are written in the bank's tiers of today, so the client is read in those too.
    tier = deal.get("client_tier") or {}
    # The approval rules' amounts are in the bank's own currency.
    home_amount = (
        Decimal(str(deal["deal_amount"])) * Decimal(str(deal.get("home_rate") or 1))
        if deal.get("deal_amount") is not None else None
    )
    params = doa.facility(
        amount=home_amount,
        currency=deal.get("currency"), risk_tier=tier.get("code"), weakest=tier.get("weakest") or "D",
        department=deal.get("department_key"),
        product_type=deal.get("product_code"), secured=secured,
        tenor_months=deal.get("deal_term_months"),
    )
    try:
        rule = doa.evaluate(_load_facility_rules(conn, institution_id), params)
    except doa.NoMatchingRule as exc:
        raise HTTPException(
            status_code=409,
            detail="No credit approval rule covers this facility. "
                   "Add one under Setup > Credit approval.",
        ) from exc

    snapshot = {
        "pipeline_id": pipeline_id,
        "amount": float(deal["deal_amount"]) if deal.get("deal_amount") is not None else None,
        "home_amount": float(home_amount) if home_amount is not None else None,
        "rate": float(deal["deal_rate"]) if deal.get("deal_rate") is not None else None,
        "term_months": deal.get("deal_term_months"),
        "currency": deal.get("currency"),
        "risk_tier": tier.get("code"),
        "risk_tier_name": tier.get("name"),
        "department": deal.get("department_name"),
        "secured": secured,
        "product_code": deal.get("product_code"),
        "product_label": deal.get("product_label"),
        "borrower_name": deal.get("borrower_name"),
        "consumer_ref": deal.get("consumer_ref"),
        "maker_notes": notes,
    }
    try:
        row = conn.execute(text("""
            SELECT institution.approvals_route(
                CAST(:iid AS uuid), 'facility', CAST(:pid AS uuid), CAST(:maker AS uuid),
                CAST(:snap AS jsonb), CAST(:tpl AS uuid), CAST(:rule AS uuid)) AS id
        """), {
            "iid": institution_id, "pid": pipeline_id, "maker": member_id,
            "snap": json.dumps(snapshot), "tpl": rule.template_id, "rule": rule.id,
        }).fetchone()
    except Exception as exc:  # noqa: BLE001 — engine codes
        conn.rollback()
        if "APPROVALS_TEMPLATE_NOT_ACTIVE" in str(exc):
            raise HTTPException(status_code=409,
                detail="The approval chain this facility routes to is not active.") from exc
        if "APPROVALS_NO_APPROVER" in str(exc):
            why = pg_detail(exc)
            raise HTTPException(status_code=409,
                detail=f"{why} {NO_APPROVER_MESSAGE}" if why else NO_APPROVER_MESSAGE) from exc
        raise
    if row is None:
        raise HTTPException(status_code=500, detail="Internal error.")
    instance_id = str(row.id)

    conn.execute(text("""
        UPDATE marketplace.pipeline_stage_instance
        SET status = 'awaiting_approval', submitted_by = :member, submitted_at = now(),
            notes = COALESCE(:notes, notes), approval_instance_id = CAST(:inst AS uuid),
            rejection_reason = NULL, updated_at = now()
        WHERE id = :sid
    """), {"member": member_id, "notes": notes, "inst": instance_id, "sid": stage_id})
    _write_notification(
        conn, institution_id,
        kind="approval_needed",
        title="Facility submitted for credit approval",
        body="A facility is waiting for a credit decision.",
        link="/inbox?section=credit",
        metadata={"pipeline_id": pipeline_id, "approval_instance_id": instance_id},
    )
    queue_stage_changed(conn, institution_id, pipeline_id, stage_id, "awaiting_approval", note=notes)
    conn.commit()
    return {"status": "awaiting_approval", "stage_id": stage_id, "pipeline_id": pipeline_id,
            "approval_instance_id": instance_id}


# ── Who has a stage, and sending back (db/143) ────────────────────────────────
def _own_deal(conn: Session, institution_id: str | None, pipeline_id: str, stage_id: str) -> None:
    if not conn.execute(text("""
        SELECT 1 FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id
         WHERE s.id = CAST(:sid AS uuid) AND l.id = CAST(:pid AS uuid) AND l.institution_id = CAST(:iid AS uuid)
    """), {"sid": stage_id, "pid": pipeline_id, "iid": institution_id}).first():
        raise HTTPException(status_code=404, detail="Stage not found.")


class OwnerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    what: Literal["take", "give", "put_back", "move"]
    member_id: UUID | None = None
    department: str | None = Field(default=None, max_length=40)     # to move: one the workflow names for this stage
    reason: str | None = Field(default=None, max_length=300)


class SendBackBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # None: back to who did this stage. Otherwise an earlier one.
    to: UUID | None = None
    reason: str = Field(max_length=500)
    # Every stage after it is done again. Credit, and what follows it, always is.
    redo_all: bool = False


@router.get("/{pipeline_id}/stages/{stage_id}/people", dependencies=_READS)
def stage_people(pipeline_id: UUID, stage_id: UUID, claims: dict = Depends(current_claims)) -> dict:
    """people: who works in the stage's department (without one: everybody who works on deals), and what each has.
    departments: the others that the workflow lets do this stage."""
    with service_session() as conn:
        _own_deal(conn, claims.get("institution_id"), str(pipeline_id), str(stage_id))
        people = _rows(conn.execute(text("""
            SELECT m.id::text AS id, COALESCE(NULLIF(btrim(m.full_name), ''), m.email) AS name, dm.role, s.owner_id = m.id AS has_it,
                   institution.is_away(m.id) AS away, institution.can_work_on(m.id, l.id) AS can,
                   (SELECT count(*) FROM marketplace.pipeline_stage_instance x JOIN marketplace.loan_pipeline y ON y.id = x.pipeline_id AND y.status = 'active'
                     WHERE x.owner_id = m.id AND x.status = 'active')::int AS waiting
              FROM marketplace.pipeline_stage_instance s JOIN marketplace.loan_pipeline l ON l.id = s.pipeline_id
              LEFT JOIN institution.department d ON d.institution_id = l.institution_id AND d.key = s.department_key AND d.removed_at IS NULL
              JOIN institution.member m ON m.institution_id = l.institution_id AND m.active AND m.deactivated_at IS NULL
              LEFT JOIN institution.department_member dm ON dm.department_id = d.id AND dm.member_id = m.id
             WHERE s.id = CAST(:sid AS uuid) AND CASE WHEN d.id IS NULL THEN institution.can_work_on(m.id, l.id) ELSE dm.role <> 'looks' END
             ORDER BY 2
        """), {"sid": str(stage_id)}))
        others = _rows(conn.execute(text("SELECT key, name FROM marketplace.step_targets(CAST(:sid AS uuid))"), {"sid": str(stage_id)}))
    return {"people": people, "departments": others}


@router.post("/{pipeline_id}/stages/{stage_id}/owner", dependencies=_WRITES)
def stage_owner(pipeline_id: UUID, stage_id: UUID, body: OwnerBody, claims: dict = Depends(current_claims)) -> dict:
    """Takes effect at once, and is kept in the deal's history. The deadline does not start again."""
    with service_session() as conn:
        _own_deal(conn, claims.get("institution_id"), str(pipeline_id), str(stage_id))
        try:
            conn.execute(text("SELECT marketplace.step_act(CAST(:me AS uuid), CAST(:sid AS uuid), :what, CAST(:to AS uuid), :why, :department)"),
                         {"me": claims.get("member_id"), "sid": str(stage_id), "what": body.what, "to": str(body.member_id) if body.member_id else None,
                          "why": body.reason, "department": body.department})
        except DBAPIError as exc:
            conn.rollback()
            raise refusal(exc) from exc
        conn.commit()
    return {"ok": True}


@router.post("/{pipeline_id}/stages/{stage_id}/send-back", dependencies=_WRITES)
def send_stage_back(pipeline_id: UUID, stage_id: UUID, body: SendBackBody, claims: dict = Depends(current_claims)) -> dict:
    """The deal goes back, with the reason. `again`: how many finished stages are done again."""
    iid, pid = str(claims.get("institution_id")), str(pipeline_id)
    with service_session() as conn:
        _own_deal(conn, iid, pid, str(stage_id))
        try:
            back = conn.execute(text("SELECT marketplace.send_back(CAST(:me AS uuid), CAST(:sid AS uuid), CAST(:to AS uuid), :why, :all)"),
                                {"me": claims.get("member_id"), "sid": str(stage_id), "to": str(body.to) if body.to else None, "why": body.reason, "all": body.redo_all}).scalar_one()
        except DBAPIError as exc:
            conn.rollback()
            raise refusal(exc) from exc
        queue_stage_changed(conn, iid, pid, back["stage_id"], "active", next_stage_id=back["stage_id"], note=body.reason.strip())
        conn.commit()
    return {"stage_id": back["stage_id"], "again": len(back["again"])}


@router.post("/{pipeline_id}/stages/{stage_id}/remind", dependencies=_WRITES)
def remind_client(pipeline_id: UUID, stage_id: UUID, claims: dict = Depends(current_claims)) -> dict:
    """A message from the bank to the client, naming the papers still to come (db/144). Once a day at most."""
    with service_session() as conn:
        _own_deal(conn, claims.get("institution_id"), str(pipeline_id), str(stage_id))
        mine = work(conn, claims.get("member_id"), str(stage_id))
        if not (mine.get("can_do") or mine.get("can_give")):
            raise HTTPException(status_code=403, detail="Only the person who has this step, or the head, can remind the client.")
        try:
            conn.execute(text("SELECT marketplace.remind_client(CAST(:sid AS uuid), CAST(:me AS uuid))"),
                         {"sid": str(stage_id), "me": claims.get("member_id")})
        except DBAPIError as exc:
            conn.rollback()
            if "CHAT_" in str(exc):
                raise HTTPException(status_code=409, detail="The conversation with this client is closed.") from exc
            raise refusal(exc) from exc
        conn.commit()
    return {"ok": True}


# ── POST /pipelines/{id}/close ────────────────────────────────────────────────
_CLOSE_ERRORS: dict[str, tuple[int, str]] = {
    "DEAL_NOT_FOUND": (404, "Deal not found."),
    "DEAL_NOT_ACTIVE": (409, "This deal is already closed."),
    "DEAL_REASON_REQUIRED": (422, "Give a reason (at least 5 characters)."),
    "DEAL_OUTCOME_INVALID": (422, "Outcome must be 'declined' or 'withdrawn'."),
}


@router.post("/{pipeline_id}/close", dependencies=_WRITES)
def close_deal(
    pipeline_id: str,
    body:        dict = Body(...),
    claims:      dict = Depends(current_claims),
) -> dict:
    """
    Close a deal that will not proceed.
      declined  — the bank declines (failed conditions, credit, fraud ...)
      withdrawn — the borrower withdrew
    A reason is mandatory and kept on the deal and in the audit log. Any
    credit approval in progress is withdrawn.
    """
    institution_id = claims.get("institution_id")
    member_id = claims.get("sub")
    if not institution_id or not member_id:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    outcome = body.get("outcome")
    reason = (body.get("reason") or "").strip()

    with service_session() as conn:
        try:
            result = conn.execute(text("""
                SELECT marketplace.close_deal(
                    CAST(:pid AS uuid), CAST(:iid AS uuid), :outcome, :reason, CAST(:actor AS uuid)
                ) AS r
            """), {"pid": pipeline_id, "iid": institution_id, "outcome": outcome,
                   "reason": reason, "actor": member_id}).scalar_one()
        except Exception as exc:  # noqa: BLE001 — mapped below
            conn.rollback()
            for code, (status, detail) in _CLOSE_ERRORS.items():
                if code in str(exc):
                    raise HTTPException(status_code=status, detail=detail) from exc
            raise
        conn.execute(text("""
            INSERT INTO audit.event
                (id, occurred_at, actor_id, actor_type, actor_email, actor_role,
                 institution_id, action, resource_type, resource_id, outcome, metadata)
            VALUES
                (gen_random_uuid(), now(), CAST(:actor AS uuid), 'member', :email, :role,
                 CAST(:iid AS uuid), :action, 'loan_pipeline', CAST(:pid AS uuid), 'success',
                 CAST(:meta AS jsonb))
        """), {"actor": member_id, "email": claims.get("email"), "role": claims.get("user_role"),
               "iid": institution_id, "action": f"deal.{outcome}", "pid": pipeline_id,
               "meta": json.dumps({"reason": reason})})
        queue_event(conn, institution_id, "deal.closed", {
            "loan_id": pipeline_id, "outcome": outcome, "reason": reason,
        })
        conn.commit()

    return dict(result)


# ── POST /pipelines/{id}/credit-decision ──────────────────────────────────────
@router.post("/{pipeline_id}/credit-decision", status_code=201)
def record_credit_decision(
    pipeline_id: str,
    body:        CreditDecisionInput = Body(...),
    conn:        Session = Depends(tenant_conn),
    claims:      dict = Depends(current_claims),
) -> dict:
    """
    Record a credit decision made in the institution's own system, for a
    product whose credit stage is set to decision_source='external'.
    approved / approved_with_conditions advance the deal; referred_back keeps
    the stage open with the reason; declined declines the deal.
    """
    institution_id = claims.get("institution_id")
    member_id = claims.get("sub")
    if not institution_id or not member_id:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    # Live group permissions, not the JWT snapshot (same as booking).
    row = conn.execute(text("SELECT modules FROM institution.current_member_ctx_v2()")).first()
    if not has_decision_permission(list(row.modules) if row and row.modules else [],
                                   claims.get("user_role")):
        raise HTTPException(status_code=403, detail="Requires 'inst:approvals'.")
    refuse_viewer(claims)
    with service_session() as svc:
        return record_decision(
            svc, institution_id=str(institution_id), pipeline_id=pipeline_id, body=body,
            source="portal", actor_id=member_id, actor_email=claims.get("email"),
            api_key_id=None,
        )
