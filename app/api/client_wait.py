# =============================================================================
# ficium-portal-api — What happens while a deal waits for the client (db/144)
#
#   GET /institution/client-wait   the bank's choice now, and any change waiting
#   PUT /institution/client-wait   ask for another (admin; four-eyes, deals.client_wait)
# =============================================================================
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core import four_eyes
from ..core.db import service_session
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, require_module, tenant_conn

router = APIRouter(prefix="/institution/client-wait", tags=["pipeline-templates"],
                   dependencies=[Depends(require_module("pipeline"))])

CATEGORY = "deals.client_wait"


class ClientWait(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pause: bool                                             # the deadline stops meanwhile
    tell_days: int | None = Field(ge=1, le=30, strict=True)      # none: nobody is told
    remind_days: int | None = Field(ge=1, le=30, strict=True)    # none: only by hand
    remind_times: int = Field(default=2, ge=1, le=5, strict=True)


def _state(claims: dict[str, Any]) -> dict[str, Any]:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    with service_session() as conn:
        row = conn.execute(text("""
            SELECT i.client_wait AS now,
                   (SELECT a.payload FROM governance.action a
                     WHERE a.institution_id = i.id AND a.category = :c AND a.status = 'pending'
                       AND a.expires_at > now() ORDER BY a.created_at DESC LIMIT 1) AS pending
              FROM institution.institution i WHERE i.id = CAST(:iid AS uuid)
        """), {"iid": iid, "c": CATEGORY}).mappings().one()
    return dict(row)


@router.get("")
def get_client_wait(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    return _state(claims)


@router.put("")
def set_client_wait(
    body: ClientWait = Body(...),
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    if claims.get("user_role", "") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Requires institution admin.")
    was = _state(claims)
    if was["pending"]:
        raise HTTPException(status_code=409, detail="A change to this already waits for approval.")
    wanted = json.loads(body.model_dump_json())
    if was["now"] == wanted:
        raise HTTPException(status_code=409, detail="Nothing changed.")
    four_eyes.submit(conn, CATEGORY, "institution", str(claims["institution_id"]), wanted)
    conn.commit()
    return _state(claims)
