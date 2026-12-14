# =============================================================================
# ficium-portal-api — Setup > Security: the bank's own sign-in rules (ADR 0009)
# =============================================================================
#   GET /institution/security   current policy, Ficium's floor and limits, any pending change
#   PUT /institution/security   ask for a new policy (institution admin; LOCKED four-eyes)
#
# The bank may only tighten Ficium's floor (core/realms.py policy_problems; the database
# re-checks it on approval, db/105). An approved policy is stored on the institution and
# applied to the bank's Keycloak realm by the identity sync (core/identity_sync.py), so a
# Keycloak outage at approval time only delays it.
# =============================================================================

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core.realms import FLOOR, LIMITS, SecurityPolicy, policy_problems, portal_url
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, tenant_conn

router = APIRouter(prefix="/institution/security", tags=["security"])

_FACTOR = {"otp": "Authenticator app", "passkey": "Passkey", "either": "Authenticator app or passkey"}


class PolicyInput(BaseModel):
    password_min_length: int = Field(..., strict=True)
    require_upper: bool
    require_lower: bool
    require_digit: bool
    require_special: bool
    password_history: int = Field(..., strict=True)
    password_expiry_days: int = Field(..., strict=True)
    lockout_after_failures: int = Field(..., strict=True)
    second_factor: str
    idle_timeout_minutes: int = Field(..., strict=True)
    max_session_hours: int = Field(..., strict=True)


def _lines(p: SecurityPolicy) -> list[str]:
    chars = [n for n, on in (("upper case", p.require_upper), ("lower case", p.require_lower),
                             ("a digit", p.require_digit), ("a special character", p.require_special))
             if on]
    return [
        f"at least {p.password_min_length} characters"
        + (f", with {', '.join(chars)}" if chars else ""),
        f"last {p.password_history} not reused"
        + (f", changed every {p.password_expiry_days} days" if p.password_expiry_days else ""),
        f"locked after {p.lockout_after_failures} failed attempts",
        _FACTOR[p.second_factor],
        f"signed out after {p.idle_timeout_minutes} min idle, at most {p.max_session_hours} h",
    ]


@router.get("")
async def get_security(
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    row = conn.execute(text("""
        SELECT portal_slug, keycloak_realm, security_policy
          FROM institution.institution WHERE id = CAST(:iid AS uuid)
    """), {"iid": claims.get("institution_id")}).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Institution not found.")
    pending = conn.execute(text("""
        SELECT id::text AS id, payload, created_at, maker_id::text AS maker_id
          FROM governance.action
         WHERE scope = 'institution' AND category = 'security.policy_update' AND status = 'pending'
         ORDER BY created_at DESC LIMIT 1
    """)).mappings().first()
    policy = SecurityPolicy.from_dict(row["security_policy"])
    return {
        "own_sign_in": row["keycloak_realm"] is not None,
        "sign_in_address": portal_url(row["portal_slug"]) if row["portal_slug"] else None,
        "policy": policy.to_dict(),
        "summary": _lines(policy),
        "floor": FLOOR.to_dict(),
        "limits": {k: {"min": lo, "max": hi} for k, (lo, hi) in LIMITS.items()},
        "pending": ({"id": pending["id"], "policy": (pending["payload"] or {}).get("policy"),
                     "created_at": pending["created_at"].isoformat(),
                     "mine": pending["maker_id"] == claims.get("member_id")}
                    if pending else None),
    }


@router.put("")
async def request_security_change(
    body: PolicyInput = Body(...),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    if claims.get("user_role", "") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Requires institution admin.")
    own = conn.execute(text(
        "SELECT keycloak_realm, security_policy FROM institution.institution WHERE id = CAST(:iid AS uuid)"),
        {"iid": claims.get("institution_id")}).mappings().first()
    if own is None or not own["keycloak_realm"]:
        raise HTTPException(status_code=409, detail=(
            "Your bank still signs in through Ficium's shared sign-in. Ask Ficium to move it "
            "to its own sign-in first."))
    policy = SecurityPolicy.from_dict(body.model_dump())
    problems = policy_problems(policy)
    if problems:
        raise HTTPException(status_code=422, detail=" ".join(problems))
    before = SecurityPolicy.from_dict(own["security_policy"])
    if policy == before:
        raise HTTPException(status_code=409, detail="That is already your policy.")
    payload = {
        "policy": policy.to_dict(),
        # Readable lines for the approval screen (describe_change lists top-level text).
        **{f"rule_{i + 1}": f"{new} (was {old})" if new != old else new
           for i, (new, old) in enumerate(zip(_lines(policy), _lines(before), strict=True))},
    }
    row = conn.execute(text("""
        SELECT a.id, a.status, a.control
          FROM governance.action a
         WHERE a.id = institution.submit_for_approval(
                 'security.policy_update', 'institution', CAST(:iid AS uuid), CAST(:p AS jsonb))
    """), {"iid": claims.get("institution_id"), "p": json.dumps(payload)}).fetchone()
    conn.commit()
    if row is None:
        raise HTTPException(status_code=500, detail="Submission returned no action.")
    return {"pending": True, "status": "pending_approval", "action_id": str(row.id)}
