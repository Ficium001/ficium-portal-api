"""Webhook endpoints, for the bank's administrators (Setup > Institution > Webhooks).

  GET    /webhooks/events            what an endpoint can subscribe to (core/webhook_events.py)
  GET    /webhooks                   the bank's endpoints: state, what waits, change waiting for approval
  POST   /webhooks                   add one: secret shown once, live after a second administrator approves
  PUT    /webhooks/{id}              change its name, address or events: same approval, the current
                                     settings stay in force until then
  POST   /webhooks/{id}/pause        stop sending, at once; events wait
  POST   /webhooks/{id}/resume       send again, starting with what waited
  POST   /webhooks/{id}/test         send one test event now and say what came back
  POST   /webhooks/{id}/secret       new signing secret, shown once; the old one also signs for a while
  POST   /webhooks/{id}/secret/end-old  stop signing with the old one now
  POST   /webhooks/{id}/resend       send again: one event, or all that were not delivered
  GET    /webhooks/deliveries        every event, to all endpoints or one: what was sent, attempts,
                                     the last answer, the next attempt
  DELETE /webhooks/{id}              remove it and its log, at once

Sending: core/webhooks.py. Rules and audit: db/116, db/121.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, HttpUrl
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core import api_traffic, sealed, webhooks
from ..core.aio import run_async
from ..core.integration_access import integration_admin, refusal
from ..core.problems import Problem
from ..core.ratelimit import limiter
from ..core.ssrf import WebhookUrlError, validate_webhook_url
from ..core.webhook_events import BY_KEY, CATALOG, WEBHOOK_EVENTS
from ..deps import tenant_conn

router = APIRouter(prefix="/webhooks", tags=["webhooks"], dependencies=[Depends(integration_admin)])

_HOOKS = """
    SELECT w.id, w.label, w.endpoint_url, w.event_types, w.created_at, w.rejection_note,
           w.secret_set_at,
           CASE WHEN w.previous_secret_until > now() THEN w.previous_secret_until END AS old_secret_until,
           (SELECT count(*) FROM institution.webhook_delivery d
             WHERE d.webhook_id = w.id AND d.status IN ('failed', 'abandoned') AND d.event_type <> 'ping') AS not_delivered,
           w.last_fired_at, w.last_status, w.failure_count, w.failing_since, w.paused_at, w.paused_reason,
           CASE WHEN w.mc_status = 'pending_approval' THEN 'pending'
                WHEN w.mc_status = 'rejected' THEN 'rejected'
                WHEN NOT w.active THEN 'paused'
                WHEN w.failing_since IS NOT NULL THEN 'failing'
                ELSE 'active' END AS status,
           (SELECT count(*) FROM institution.webhook_delivery d
             WHERE d.webhook_id = w.id AND d.status IN ('pending', 'retrying')) AS waiting,
           (SELECT a.change -> 'rows' FROM governance.action a
             WHERE a.institution_id = w.institution_id AND a.category = 'webhook.update' AND a.status = 'pending'
               AND a.expires_at > now() AND a.payload ->> 'webhook_id' = w.id::text LIMIT 1) AS pending_change
      FROM institution.webhook w
"""


class WebhookRequest(BaseModel):
    label: str = Field(..., min_length=1, max_length=120)
    endpoint_url: HttpUrl
    event_types: list[str] = Field(..., min_length=1)


class WebhookChange(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=120)
    endpoint_url: HttpUrl | None = None
    event_types: list[str] | None = Field(default=None, min_length=1)


class SecretChange(BaseModel):
    keep_old_days: int = Field(default=7, ge=0, le=30, description="0: the old secret stops now")


class ResendRequest(BaseModel):
    delivery_id: uuid.UUID | None = Field(default=None, description="None: all that were not delivered")


def _new_secret(claims: dict[str, Any]) -> tuple[str, str]:
    """(the secret, shown once; what is stored)"""
    if not sealed.ready():
        raise Problem(503, "unavailable", "Ficium cannot store signing secrets right now. Contact Ficium support.")
    secret = webhooks.new_secret()
    return secret, sealed.seal(secret, sealed.webhook_owner(str(claims["institution_id"])))


def _events(names: list[str]) -> list[str]:
    unknown = sorted(set(names) - WEBHOOK_EVENTS)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown events: {', '.join(unknown)}.")
    return sorted(set(names))


def _address(url: HttpUrl) -> str:
    try:
        validate_webhook_url(str(url))
    except WebhookUrlError as e:
        raise HTTPException(status_code=422, detail=f"This address cannot be used: {e}") from e
    return str(url)


def _call(conn: Session, sql: str, params: dict[str, Any]) -> Any:
    try:
        return conn.execute(text(sql), params).scalar()
    except DBAPIError as exc:
        raise refusal(exc) from exc


def _one(conn: Session, webhook_id: Any) -> dict[str, Any]:
    # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL)
    row = conn.execute(text(_HOOKS + " WHERE w.id = CAST(:id AS uuid)"), {"id": str(webhook_id)}).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Webhook not found.")
    return dict(row)


def _saved(conn: Session, webhook_id: Any) -> dict[str, Any]:
    """The endpoint as it is now, committed before the answer leaves."""
    row = _one(conn, webhook_id)
    conn.commit()
    return row


@router.get("/events")
def list_events() -> list[dict[str, str]]:
    return [{"key": e.key, "group": e.group, "label": e.label, "description": e.description}
            for e in CATALOG]


_RESULTS = {
    "delivered": "d.status = 'delivered'",
    "waiting": "d.status IN ('pending', 'retrying')",
    "not_delivered": "d.status IN ('failed', 'abandoned')",
}


@router.get("/deliveries")
def list_deliveries(
    conn: Session = Depends(tenant_conn),
    webhook_id: uuid.UUID | None = None,
    event_type: str | None = Query(default=None, max_length=60),
    result: Literal["all", "delivered", "waiting", "not_delivered"] = "all",
    q: uuid.UUID | None = Query(default=None, description="An event id, or the id of a deal, bid or request in it"),
    until: datetime | None = Query(default=None, description="Events at or before this time"),
    before: uuid.UUID | None = Query(default=None, description="With until: also before this one (next page)"),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    """Newest first, with the body as it was sent. For the next page, pass back `next`: {until, before}."""
    where, params = ["true"], {"lim": limit + 1}        # type: tuple[list[str], dict[str, Any]]
    if webhook_id:
        where.append("d.webhook_id = :hook")
        params["hook"] = webhook_id
    if event_type:
        where.append("d.event_type = :type")
        params["type"] = event_type
    if result != "all":
        where.append(_RESULTS[result])
    if q:
        where.append("(d.event_id = :q OR EXISTS (SELECT 1 FROM jsonb_each_text(d.payload) v WHERE v.value = CAST(:q AS text)))")
        params["q"] = q
    if until and before:
        where.append("(d.created_at, d.id) < (:until, :before)")
        params |= {"until": until, "before": before}
    elif until:
        where.append("d.created_at <= :until")
        params["until"] = until
    # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant pieces; values are bound)
    rows = conn.execute(text(f"""
        SELECT d.id, d.webhook_id, w.label AS endpoint, d.event_id, d.event_type, d.payload, d.status, d.attempts,
               d.created_at, d.last_attempt_at, d.next_retry_at, d.delivered_at, d.resent_at, d.response_status, d.response_body
          FROM institution.webhook_delivery d JOIN institution.webhook w ON w.id = d.webhook_id
         WHERE {' AND '.join(where)} ORDER BY d.created_at DESC, d.id DESC LIMIT :lim
    """), params).mappings().all()
    page = []
    for r in rows[:limit]:
        event = BY_KEY.get(r["event_type"])
        sent = webhooks.encode(str(r["event_id"]), r["event_type"], r["created_at"], r["payload"])
        page.append({**{k: v for k, v in r.items() if k != "payload"},
                     "title": event.label if event else "Test", "body": json.loads(sent)})
    more = {"until": page[-1]["created_at"], "before": page[-1]["id"]} if len(rows) > limit else None
    return {"deliveries": page, "next": more, "max_attempts": webhooks.ATTEMPTS}


@router.get("")
def list_webhooks(conn: Session = Depends(tenant_conn)) -> list[dict[str, Any]]:
    # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL)
    return [dict(r) for r in conn.execute(text(_HOOKS + " ORDER BY w.created_at DESC")).mappings()]


@router.post("", status_code=201)
def create_webhook(body: Annotated[WebhookRequest, Body()], conn: Session = Depends(tenant_conn),
                   claims: dict[str, Any] = Depends(integration_admin)) -> dict[str, Any]:
    secret, stored = _new_secret(claims)
    made = _call(conn, "SELECT institution.request_webhook(:l, :u, CAST(:e AS jsonb), :s)", {
        "l": body.label, "u": _address(body.endpoint_url), "e": json.dumps(_events(body.event_types)), "s": stored})
    return {**_saved(conn, made["id"]), "action_id": made["action_id"], "signing_secret": secret}


@router.put("/{webhook_id}", status_code=202)
def change_webhook(webhook_id: uuid.UUID, body: Annotated[WebhookChange, Body()],
                   conn: Session = Depends(tenant_conn)) -> dict[str, Any]:
    changes: dict[str, Any] = {}
    if body.label is not None:
        changes["label"] = body.label.strip()
    if body.endpoint_url is not None:
        changes["endpoint_url"] = _address(body.endpoint_url)
    if body.event_types is not None:
        changes["event_types"] = _events(body.event_types)
    made = _call(conn, "SELECT institution.request_webhook_change(:w, CAST(:c AS jsonb))",
                 {"w": webhook_id, "c": json.dumps(changes)})
    return {**_saved(conn, webhook_id), "action_id": made["action_id"]}


@router.post("/{webhook_id}/pause")
def pause_webhook(webhook_id: uuid.UUID, conn: Session = Depends(tenant_conn)) -> dict[str, Any]:
    _call(conn, "SELECT institution.set_webhook_active(:w, false)", {"w": webhook_id})
    return _saved(conn, webhook_id)


@router.post("/{webhook_id}/resume")
def resume_webhook(webhook_id: uuid.UUID, conn: Session = Depends(tenant_conn)) -> dict[str, Any]:
    _call(conn, "SELECT institution.set_webhook_active(:w, true)", {"w": webhook_id})
    return _saved(conn, webhook_id)


@router.post("/{webhook_id}/secret")
def replace_secret(webhook_id: uuid.UUID, body: Annotated[SecretChange, Body()], conn: Session = Depends(tenant_conn),
                   claims: dict[str, Any] = Depends(integration_admin)) -> dict[str, Any]:
    secret, stored = _new_secret(claims)
    _call(conn, "SELECT institution.replace_webhook_secret(:w, :s, :d)",
          {"w": webhook_id, "s": stored, "d": body.keep_old_days})
    return {**_saved(conn, webhook_id), "signing_secret": secret}


@router.post("/{webhook_id}/secret/end-old")
def end_old_secret(webhook_id: uuid.UUID, conn: Session = Depends(tenant_conn)) -> dict[str, Any]:
    _call(conn, "SELECT institution.end_previous_webhook_secret(:w)", {"w": webhook_id})
    return _saved(conn, webhook_id)


@router.post("/{webhook_id}/resend", status_code=202)
def resend_events(webhook_id: uuid.UUID, body: Annotated[ResendRequest, Body()],
                  conn: Session = Depends(tenant_conn)) -> dict[str, int]:
    n = _call(conn, "SELECT institution.resend_webhook_events(:w, :d)", {"w": webhook_id, "d": body.delivery_id})
    conn.commit()
    return {"events": n}


@router.delete("/{webhook_id}", status_code=204, response_model=None)
def delete_webhook(webhook_id: uuid.UUID, conn: Session = Depends(tenant_conn)) -> None:
    _call(conn, "SELECT institution.delete_webhook(:w)", {"w": webhook_id})
    conn.commit()


async def _send_test(delivery: webhooks.Delivery) -> webhooks.Answer:
    async with webhooks.new_client() as client:
        return await webhooks.post_event(client, delivery.endpoint_url, delivery.secrets(), delivery.event_id,
                                         webhooks.encode(delivery.event_id, delivery.event_type,
                                                         delivery.occurred_at, delivery.payload))


@router.post("/{webhook_id}/test")
@limiter.limit("10/minute")
def test_webhook(request: Request, webhook_id: uuid.UUID,
                 claims: dict[str, Any] = Depends(integration_admin)) -> dict[str, Any]:
    """Waits for the endpoint, so the answer is on screen at once. The secret is read as the
    service: a bank session cannot see it (db/102)."""
    if api_traffic.paused(webhooks.CHANNEL):
        raise HTTPException(status_code=409, detail="Ficium has paused webhook sending. Try again later.")
    if not sealed.ready():
        raise Problem(503, "unavailable", "Ficium cannot sign messages right now. Contact Ficium support.")
    delivery = webhooks.start_test(str(claims["institution_id"]), str(webhook_id))
    if delivery is None:
        raise HTTPException(status_code=409, detail="This endpoint is not approved yet, so nothing can be sent to it.")
    answer = run_async(_send_test, delivery)
    webhooks.finish_test(delivery, answer)
    return {"delivered": answer.ok, "status": answer.status, "answer": answer.text, "ms": answer.ms,
            "event_id": delivery.event_id}
