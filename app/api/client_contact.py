# =============================================================================
# ficium-portal-api — How soon this bank contacts a client who accepted its offer
#
#   GET /institution/client-contact   the promise clients see now, and any change waiting
#   PUT /institution/client-contact   ask for a new one (admin; four-eyes, db/117)
#
# In business days; null promises no time. marketplace.accept_bid hands it to the client app.
# =============================================================================
from __future__ import annotations

import json

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, tenant_conn

router = APIRouter(prefix="/institution/client-contact", tags=["institutions"])


class ClientContactInput(BaseModel):
    days: int | None = Field(ge=1, le=30, strict=True)   # required: null must be said, not implied


def _state(conn: Session, claims: dict) -> dict:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    row = conn.execute(text("""
        SELECT i.client_contact_days AS days, a.id AS action_id, a.payload -> 'days' AS new_days
          FROM institution.institution i
          LEFT JOIN governance.action a
            ON a.institution_id = i.id AND a.category = 'sla.client_contact'
           AND a.status = 'pending' AND (a.expires_at IS NULL OR a.expires_at > now())
         WHERE i.id = CAST(:iid AS uuid)
         LIMIT 1
    """), {"iid": iid}).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Institution not found.")
    return {"days": row["days"],
            "pending": {"days": row["new_days"]} if row["action_id"] else None}


@router.get("")
def get_contact_time(
    claims: dict = Depends(current_claims), conn: Session = Depends(tenant_conn),
) -> dict:
    return _state(conn, claims)


@router.put("")
def set_contact_time(
    body: ClientContactInput = Body(...),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    if claims.get("user_role", "") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Requires institution admin.")
    now = _state(conn, claims)
    if now["pending"]:
        raise HTTPException(status_code=409,
            detail="A change to the contact time is already waiting for approval.")
    if now["days"] == body.days:
        raise HTTPException(status_code=409, detail="That is already your contact time.")
    conn.execute(
        text("SELECT institution.submit_for_approval("
             "'sla.client_contact', 'institution', CAST(:iid AS uuid), CAST(:p AS jsonb))"),
        {"iid": claims["institution_id"], "p": json.dumps({"days": body.days})},
    )
    conn.commit()
    return _state(conn, claims)
