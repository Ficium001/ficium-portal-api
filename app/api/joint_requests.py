# =============================================================================
# ficium-portal-api — Whose figures count when several people ask together (db/148)
#
#   GET /institution/joint-requests   the bank's choice now, and any change waiting
#   PUT /institution/joint-requests   ask for another (admin; four-eyes, product.joint_set)
# =============================================================================
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core import four_eyes
from ..core.db import service_session
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, tenant_conn

router = APIRouter(prefix="/institution/joint-requests", tags=["products"])

CATEGORY = "product.joint_set"


class JointFigures(BaseModel):
    model_config = ConfigDict(extra="forbid")

    figures: Literal["together", "first"]


def _state(claims: dict[str, Any]) -> dict[str, Any]:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    with service_session() as conn:
        row = conn.execute(text("""
            SELECT i.joint_figures AS figures,
                   (SELECT a.payload ->> 'figures' FROM governance.action a
                     WHERE a.institution_id = i.id AND a.category = :c AND a.status = 'pending'
                       AND a.expires_at > now() ORDER BY a.created_at DESC LIMIT 1) AS pending
              FROM institution.institution i WHERE i.id = CAST(:iid AS uuid)
        """), {"iid": iid, "c": CATEGORY}).mappings().one()
    return {**row, "can_change": claims.get("user_role", "") in INSTITUTION_ADMIN_ROLES}


@router.get("")
def get_joint_figures(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    return _state(claims)


@router.put("")
def set_joint_figures(
    body: JointFigures = Body(...),
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    was = _state(claims)
    if not was["can_change"]:
        raise HTTPException(status_code=403, detail="Only an administrator can change this.")
    if was["pending"]:
        raise HTTPException(status_code=409, detail="A change to this already waits for approval.")
    if was["figures"] == body.figures:
        raise HTTPException(status_code=409, detail="Nothing changed.")
    four_eyes.submit(conn, CATEGORY, "institution", str(claims["institution_id"]), {"figures": body.figures})
    conn.commit()
    return _state(claims)
