"""API keys, for the bank's administrators (Setup > Institution > API keys).

  GET  /api-keys              every key of the bank, with who asked, approved and revoked
  GET  /api-keys/scopes       what a key can be allowed to do (core/scopes.py)
  POST /api-keys              ask for a key; shown once, works after a second administrator
                              approves it in the Inbox (governance.action, api_key.create)
  POST /api-keys/{id}/revoke  stops it at once; one administrator is enough

Keys are never deleted: bookings and credit decisions name the key that recorded them.
"""
from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core.api_keys import generate_api_key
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
    raw_key, prefix, key_hash = generate_api_key()
    try:
        made = conn.execute(
            text("SELECT institution.request_api_key(:l, :p, :h, CAST(:s AS text[]), :d)"),
            {"l": body.label, "p": prefix, "h": key_hash, "s": scopes, "d": body.expires_days},
        ).scalar_one()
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
