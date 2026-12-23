"""API keys, for the bank's administrators (Setup > Institution > API keys).

  GET  /api-keys              every key of the bank, with who asked, approved and revoked
  GET  /api-keys/scopes       what a key can be allowed to do (core/scopes.py)
  POST /api-keys              ask for a key; shown once, works after a second administrator
                              approves it in the Inbox (governance.action, api_key.create)
  POST /api-keys/{id}/replace a new key with the same scopes; once approved, both work until the
                              overlap ends, so a system can be switched over without a gap
  POST /api-keys/{id}/revoke  stops it at once; one administrator is enough
  GET  /api-keys/calls        every call made with the bank's keys (core/call_log.py)

Keys are never deleted: bookings and credit decisions name the key that recorded them.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core.api_keys import generate_api_key
from ..core.call_log import KEEP_DAYS
from ..core.integration_access import integration_admin, refusal
from ..core.scopes import SCOPE_KEYS, SCOPES
from ..deps import tenant_conn

router = APIRouter(prefix="/api-keys", tags=["api-keys"], dependencies=[Depends(integration_admin)])

_KEYS = """
    SELECT k.id, k.label, k.key_prefix, k.scopes, k.created_at, k.expires_at, k.approved_at,
           k.revoked_at, k.last_used_at, host(k.last_used_ip) AS last_used_ip, k.rejection_note,
           institution.user_display_name(k.institution_id, k.requested_by) AS requested_by,
           institution.user_display_name(k.institution_id, k.approved_by)  AS approved_by,
           (SELECT coalesce(nullif(btrim(m.full_name), ''), m.email) FROM institution.member m
             WHERE m.id = k.revoked_by) AS revoked_by,
           k.overlap_days, (SELECT o.key_prefix FROM institution.api_key o WHERE o.id = k.replaces) AS replaces,
           (SELECT n.key_prefix FROM institution.api_key n
             WHERE n.replaces = k.id AND n.revoked_at IS NULL AND n.mc_status IN ('pending_approval', 'approved')
             LIMIT 1) AS replaced_by,
           CASE WHEN k.revoked_at IS NOT NULL THEN 'revoked'
                WHEN k.mc_status = 'rejected' THEN 'rejected'
                WHEN k.expires_at <= now()    THEN 'expired'
                WHEN k.mc_status = 'approved' THEN 'active'
                ELSE 'pending' END AS status
      FROM institution.api_key k
"""


class CreateKeyRequest(BaseModel):
    label: str = Field(..., min_length=1, max_length=120, description="What will use it")
    scopes: list[str] = Field(..., min_length=1)
    expires_days: int = Field(default=365, ge=1, le=366)


class ReplaceKeyRequest(BaseModel):
    expires_days: int = Field(default=365, ge=1, le=366)
    overlap_days: int = Field(default=7, ge=1, le=30, description="How long the old key keeps working")


@router.get("/scopes")
def list_scopes() -> list[dict[str, Any]]:
    return [{"key": s.key, "label": s.label, "description": s.description, "writes": s.writes}
            for s in SCOPES]


@router.get("")
def list_keys(conn: Session = Depends(tenant_conn)) -> list[dict[str, Any]]:
    # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL)
    rows = conn.execute(text(_KEYS + " ORDER BY k.created_at DESC")).mappings()
    return [dict(r) for r in rows]


@router.post("", status_code=201)
def create_key(body: Annotated[CreateKeyRequest, Body()], conn: Session = Depends(tenant_conn)) -> dict[str, Any]:
    scopes = sorted(set(body.scopes))
    unknown = [s for s in scopes if s not in SCOPE_KEYS]
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown scopes: {', '.join(unknown)}.")
    return _new_key(conn, "SELECT institution.request_api_key(:l, :p, :h, CAST(:s AS text[]), :d)",
                    {"l": body.label, "s": scopes, "d": body.expires_days})


@router.post("/{key_id}/replace", status_code=201)
def replace_key(key_id: uuid.UUID, body: Annotated[ReplaceKeyRequest, Body()],
                conn: Session = Depends(tenant_conn)) -> dict[str, Any]:
    return _new_key(conn, "SELECT institution.replace_api_key(:id, :p, :h, :d, :o)",
                    {"id": key_id, "d": body.expires_days, "o": body.overlap_days})


def _new_key(conn: Session, sql: str, params: dict[str, Any]) -> dict[str, Any]:
    raw_key, prefix, key_hash = generate_api_key()
    try:
        made = conn.execute(text(sql), {**params, "p": prefix, "h": key_hash}).scalar_one()
    except DBAPIError as exc:
        raise refusal(exc) from exc
    # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL)
    row = conn.execute(text(_KEYS + " WHERE k.id = CAST(:id AS uuid)"), {"id": made["id"]}).mappings().one()
    conn.commit()
    return {**dict(row), "action_id": made["action_id"], "raw_key": raw_key}


@router.post("/{key_id}/revoke")
def revoke_key(key_id: uuid.UUID, conn: Session = Depends(tenant_conn)) -> dict[str, str]:
    try:
        conn.execute(text("SELECT institution.revoke_api_key(:id)"), {"id": key_id})
    except DBAPIError as exc:
        raise refusal(exc) from exc
    conn.commit()
    return {"id": str(key_id), "status": "revoked"}


@router.get("/calls")
def list_calls(
    conn: Session = Depends(tenant_conn),
    key_id: uuid.UUID | None = None,
    result: Literal["all", "failed"] = "all",
    q: str | None = Query(default=None, max_length=300, description="A request id, or the start of a path"),
    until: datetime | None = Query(default=None, description="Calls at or before this time"),
    before: int | None = Query(default=None, description="With until: also before this call id (next page)"),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    """Newest first. For the next page, pass back `next`: {until, before}."""
    where: list[str] = ["true"]                      # row level security keeps it to this bank
    params: dict[str, Any] = {"lim": limit + 1}
    if key_id:
        where.append("c.api_key_id = :key")
        params["key"] = key_id
    if result == "failed":
        where.append("c.status >= 400")
    if q and (term := q.strip()):
        if term.startswith("/"):
            where.append("starts_with(c.path, :q)")
        else:
            where.append("c.request_id = :q")
        params["q"] = term
    if until and before is not None:
        where.append("(c.at, c.id) < (:until, :before)")
        params |= {"until": until, "before": before}
    elif until:
        where.append("c.at <= :until")
        params["until"] = until
    # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant pieces; values are bound)
    rows = conn.execute(text(f"""
        SELECT c.id, c.at, c.request_id, c.method, c.path, c.status, c.duration_ms, host(c.client_ip) AS client_ip,
               c.error, c.message, c.api_key_id, k.label AS key_label, k.key_prefix
          FROM institution.api_call c JOIN institution.api_key k ON k.id = c.api_key_id
         WHERE {' AND '.join(where)} ORDER BY c.at DESC, c.id DESC LIMIT :lim
    """), params).mappings().all()
    page = [dict(r) for r in rows[:limit]]
    more = {"until": page[-1]["at"], "before": page[-1]["id"]} if len(rows) > limit else None
    return {"calls": page, "next": more, "kept_days": KEEP_DAYS}
