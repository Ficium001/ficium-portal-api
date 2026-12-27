# =============================================================================
# ficium-portal-api — Net worth ranges (Setup › Client tiers, db/142)
#
#   GET /institution/net-worth-ranges   the bank's limits, the rules that use them,
#                                       a change that waits, every approved version
#   PUT /institution/net-worth-ranges   ask to change them (admin; always two people)
#
# A bank sees a client's net worth as one of its own ranges, never the figure. There is
# no preview on purpose: trying limits one after the other would give the figure away.
# =============================================================================
from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core import four_eyes
from ..core.db import service_session
from ..core.net_worth import net_worth_limits
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, tenant_conn

router = APIRouter(prefix="/institution/net-worth-ranges", tags=["products"])
CATEGORY = "product.net_worth_set"


class ChangeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # None: go back to Ficium's starting limits.
    limits: list[int] | None = Field(max_length=10)
    reason: str | None = Field(default=None, max_length=500)


def _iid(claims: dict[str, Any]) -> str:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    return str(iid)


def _pending(svc: Session, iid: str) -> dict[str, Any] | None:
    row = svc.execute(text("""
        SELECT a.id AS action_id, a.payload -> 'limits' AS limits, a.payload ->> 'reason' AS reason, a.created_at, m.full_name AS maker_name
          FROM governance.action a LEFT JOIN institution.member m ON m.id = a.maker_id
         WHERE a.institution_id = CAST(:iid AS uuid) AND a.category = :c AND a.status = 'pending' AND a.expires_at > now()
         ORDER BY a.created_at DESC LIMIT 1
    """), {"iid": iid, "c": CATEGORY}).mappings().first()
    return dict(row) if row else None


@router.get("")
def get_net_worth_ranges(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    iid = _iid(claims)
    with service_session() as svc:
        history = [dict(r) for r in svc.execute(text("""
            SELECT v.version_no, v.limits, v.is_live, v.live_from, v.live_until, m.full_name AS asked_by, k.full_name AS approved_by
              FROM institution.net_worth_ranges v LEFT JOIN governance.action a ON a.id = v.via_action_id
              LEFT JOIN institution.member m ON m.id = a.maker_id LEFT JOIN institution.member k ON k.id = a.checker_id
             WHERE v.institution_id = CAST(:iid AS uuid) ORDER BY v.version_no DESC LIMIT 50
        """), {"iid": iid}).mappings().all()]
        used = svc.execute(text("SELECT name, amount FROM institution.net_worth_used(CAST(:iid AS uuid)) ORDER BY amount, name"), {"iid": iid}).mappings().all()
        return {
            "limits": net_worth_limits(svc, iid),
            "own": bool(history and history[0]["limits"]),
            "starting": svc.execute(text("SELECT institution.starting_net_worth_limits()")).scalar(),
            "used_by": [{"name": r["name"], "amount": int(r["amount"])} for r in used],
            "pending": _pending(svc, iid),
            "can_change": claims.get("user_role", "") in INSTITUTION_ADMIN_ROLES,
            "history": history,
        }


@router.put("")
def set_net_worth_ranges(
    body: Annotated[ChangeBody, Body()],
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    iid = _iid(claims)
    if claims.get("user_role", "") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Only an administrator can change net worth ranges.")
    with service_session() as svc:
        if _pending(svc, iid):
            raise HTTPException(status_code=409, detail="A change to your net worth ranges already waits for approval.")
        live = svc.execute(text("SELECT version_no, limits, is_live FROM institution.net_worth_ranges WHERE institution_id = CAST(:iid AS uuid) ORDER BY version_no DESC LIMIT 1"),
                           {"iid": iid}).mappings().first()
        if body.limits == (live["limits"] if live else None) or (body.limits and body.limits == net_worth_limits(svc, iid)):
            raise HTTPException(status_code=409, detail="Nothing changed.")
        problem = svc.execute(text("SELECT institution.net_worth_ranges_problem(CAST(:iid AS uuid), CAST(:p AS jsonb))"),
                              {"iid": iid, "p": json.dumps(body.limits)}).scalar()
        if problem:
            raise HTTPException(status_code=422, detail=problem)
    reason = (body.reason or "").strip()
    asked = four_eyes.submit(conn, CATEGORY, "net_worth_ranges", None,
                             {"limits": body.limits, "based_on": live["version_no"] if live else 0, **({"reason": reason} if reason else {})})
    conn.commit()
    return {"pending": not asked.executed, "status": asked.status, "action_id": asked.action_id}
