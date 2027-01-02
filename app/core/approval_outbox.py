"""Approval and e-sign outbox → portal notifications.

The approval engine (db/007) and e-sign write every state change to
institution.approval_outbox in the same transaction as the change. Until now nothing
read it, so nobody was told an approval was waiting, an SLA was breached, or a document
was signed. This drains it.

Each tick:
  1. Sweeps (the database functions existed, nothing called them):
       institution.approvals_expire_overdue()  SLA breach -> notify / escalate / expire
       institution.esign_expire_overdue()      envelopes past expires_at -> expired
     Both lock with SKIP LOCKED, so replicas can run them at the same time.
  2. Drain: up to BATCH unprocessed rows, oldest first, FOR UPDATE SKIP LOCKED. For each
     row, one bank-wide notification (public.portal_notifications) and processed_at, in
     the same transaction: every event gives exactly one notification, with any number of
     replicas, and a crash part-way through leaves the rest for the next tick.

  3. Webhooks: in the same transaction, each event joins the queue of the bank's webhooks
     that subscribe to it (app.core.webhooks.queue_event). Payload: the outbox payload
     (instance_id / envelope_id, entity_type, entity_id, ...).

render() is pure (event + context -> notification) and holds every message. Unknown
events are marked processed and logged as errors, so one bad row can't block the queue.

OFF switch: APPROVAL_OUTBOX_ENABLED=false.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.orm import Session

from . import bank_emails, deal_tasks
from .config import settings
from .db import service_session
from .identity_sync import reconcile_once
from .webhook_events import WEBHOOK_EVENTS
from .webhooks import queue_event

log = structlog.get_logger()

BATCH = 100

# Kinds the portal's notification screen already knows (InstitutionNotifications.tsx).
NEEDS_ACTION = "approval_needed"   # shown as "action required"
DEAL_APPROVED = "pipeline_approved"
INFO = "system"


@dataclass(frozen=True)
class Notice:
    kind: str
    title: str
    body: str | None
    link: str | None


def _subject(ctx: dict[str, Any]) -> str:
    """'Deal approval', 'Credit approval', ... falling back to the entity type."""
    return str(ctx.get("template") or "").strip() or (
        str(ctx.get("entity_type") or "item").replace("_", " ").capitalize())


def _entity_link(ctx: dict[str, Any]) -> str | None:
    if ctx.get("entity_type") == "loan_pipeline" and ctx.get("entity_id"):
        return f"/deals/{ctx['entity_id']}"
    return None


def _stage(ctx: dict[str, Any]) -> str:
    name = str(ctx.get("stage") or "").strip()
    who = str(ctx.get("approver") or "").strip()
    if name and who:
        return f"{name} ({who.replace('_', ' ')})"
    return name or (who.replace("_", " ") if who else "the next stage")


def render(event: str, payload: dict[str, Any], ctx: dict[str, Any]) -> Notice | None:
    """One notification per event, or None to record the event without telling anyone
    (a stage completing is followed by its own requested/completed/rejected event)."""
    subj = _subject(ctx)
    if event == "approval.requested":
        return Notice(NEEDS_ACTION, f"Approval needed: {subj}",
                      f"Waiting at {_stage(ctx)}.", "/inbox")
    if event == "approval.stage.completed":
        if payload.get("outcome") == "approved" and ctx.get("status") == "in_progress":
            return Notice(NEEDS_ACTION, f"Approval needed: {subj}",
                          f"Previous stage approved. Now waiting at {_stage(ctx)}.", "/inbox")
        return None
    if event == "approval.sla.breached":
        return Notice(NEEDS_ACTION, f"Overdue: {subj}",
                      f"{_stage(ctx).capitalize()} has passed its deadline.", "/inbox")
    if event == "approval.escalated":
        return Notice(NEEDS_ACTION, f"Escalated: {subj}",
                      "The deadline passed, so it went to the escalation route.", "/inbox")
    if event == "approval.completed":
        deal = ctx.get("entity_type") == "loan_pipeline"
        return Notice(DEAL_APPROVED if deal else INFO, f"Approved: {subj}",
                      "Every stage approved.", _entity_link(ctx))
    if event == "approval.rejected":
        return Notice(INFO, f"Rejected: {subj}", f"Rejected at {_stage(ctx)}.", _entity_link(ctx))
    if event == "approval.withdrawn":
        reason = str(payload.get("reason") or "").strip()
        return Notice(INFO, f"Withdrawn: {subj}", f"Reason: {reason}" if reason else None,
                      _entity_link(ctx))
    if event == "approval.expired":
        return Notice(INFO, f"Expired: {subj}",
                      "No decision before the deadline. Start it again if it is still needed.",
                      _entity_link(ctx))
    title = str(ctx.get("title") or "Document").strip()
    if event == "esign.completed":
        return Notice(INFO, f"Signed: {title}", "Every party has signed.", _entity_link(ctx))
    if event == "esign.declined":
        reason = str(payload.get("reason") or "").strip()
        return Notice(NEEDS_ACTION, f"Signature declined: {title}",
                      f"Reason: {reason}" if reason else "A signer declined.", _entity_link(ctx))
    if event == "esign.expired":
        return Notice(NEEDS_ACTION, f"Signing expired: {title}",
                      "Not every party signed in time. Send it again if it is still needed.",
                      _entity_link(ctx))
    raise LookupError(event)


_APPROVAL_CTX = text("""
    SELECT i.entity_type, i.entity_id::text AS entity_id, i.status,
           t.name AS template, sd.name AS stage,
           institution.signer_words(sd, i.institution_id, i.entity_id) AS approver
      FROM institution.approval_instance i
      JOIN institution.approval_template t ON t.id = i.template_id
      LEFT JOIN institution.approval_stage_instance si
             ON si.instance_id = i.id AND si.seq = i.current_seq
      LEFT JOIN institution.approval_stage_def sd ON sd.id = si.stage_def_id
     WHERE i.id = CAST(:id AS uuid)
""")
_ESIGN_CTX = text("""
    SELECT e.title, e.entity_type, e.entity_id::text AS entity_id
      FROM institution.esign_envelope e WHERE e.id = CAST(:id AS uuid)
""")


def _context(conn: Session, event: str, payload: dict[str, Any]) -> dict[str, Any]:
    if event.startswith("esign.") and payload.get("envelope_id"):
        row = conn.execute(_ESIGN_CTX, {"id": payload["envelope_id"]}).mappings().first()
    elif payload.get("instance_id"):
        row = conn.execute(_APPROVAL_CTX, {"id": payload["instance_id"]}).mappings().first()
    else:
        row = None
    return dict(row) if row else {}


def drain_once(limit: int = BATCH) -> dict[str, int]:
    """Process up to `limit` outbox rows in one transaction. Returns counts."""
    counts = {"processed": 0, "notified": 0, "unknown": 0}
    with service_session() as conn:
        rows = conn.execute(text("""
            SELECT id, institution_id::text AS institution_id, event, payload
              FROM institution.approval_outbox
             WHERE processed_at IS NULL
             ORDER BY id
             LIMIT :n
               FOR UPDATE SKIP LOCKED
        """), {"n": limit}).mappings().all()
        for r in rows:
            payload = r["payload"] or {}
            try:
                notice = render(r["event"], payload, _context(conn, r["event"], payload))
            except LookupError:
                counts["unknown"] += 1
                log.error("approval_outbox_unknown_event",
                          outbox_id=r["id"], outbox_event=r["event"])
                notice = None
            if notice is not None:
                conn.execute(text("""
                    INSERT INTO public.portal_notifications
                        (institution_id, kind, title, body, link, metadata)
                    VALUES (CAST(:iid AS uuid), :kind, :title, :body, :link, CAST(:meta AS jsonb))
                """), {"iid": r["institution_id"], "kind": notice.kind, "title": notice.title,
                       "body": notice.body, "link": notice.link,
                       "meta": json.dumps({"event": r["event"], "outbox_id": r["id"], **payload})})
                counts["notified"] += 1
            if r["event"] in WEBHOOK_EVENTS:
                queue_event(conn, r["institution_id"], r["event"], dict(payload))
            conn.execute(text(
                "UPDATE institution.approval_outbox SET processed_at = now() WHERE id = :id"
            ), {"id": r["id"]})
            counts["processed"] += 1
        conn.commit()
    return counts


def sweep_once() -> dict[str, int]:
    """Run the SLA / expiry sweeps; their events land in the outbox for drain_once."""
    with service_session() as conn:
        approvals = conn.execute(text("SELECT institution.approvals_expire_overdue()")).scalar_one()
        envelopes = conn.execute(text("SELECT institution.esign_expire_overdue()")).scalar_one()
        conn.commit()
    return {"approvals_overdue": int(approvals or 0), "envelopes_expired": int(envelopes or 0)}


async def tick() -> None:
    steps = (("sweep", sweep_once), ("drain", drain_once), ("identity", reconcile_once))
    for name, step in steps:
        try:
            counts = await asyncio.to_thread(step)
        except Exception:  # noqa: BLE001 - a DB blip must not kill the loop
            log.exception("approval_outbox_error", step=name)
            continue
        if any(counts.values()):
            log.info(f"approval_outbox_{name}", **counts)


async def tell_late_tasks() -> None:
    """Tasks on deals that passed their day (core/deal_tasks.py). Here because this loop always
    runs and already tells people what is overdue."""
    try:
        emails = await asyncio.to_thread(deal_tasks.tell_late)
    except Exception:  # noqa: BLE001 - a DB blip must not kill the loop
        log.exception("approval_outbox_error", step="late_tasks")
        return
    for email in emails:
        await deal_tasks.send(email)


async def run_forever(stop: asyncio.Event) -> None:
    log.info("approval_outbox_started", interval_s=settings.approval_outbox_interval_s)
    while not stop.is_set():
        await tick()
        await tell_late_tasks()
        await bank_emails.run_once()
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.approval_outbox_interval_s)
        except TimeoutError:
            pass
    log.info("approval_outbox_stopped")
