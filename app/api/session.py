# =============================================================================
# ficium-portal-api — Session context
# =============================================================================
# GET /session: who the caller is, as this API resolved it. The portal reads
# this instead of decoding the token, because a Keycloak token proves identity
# only (ADR 0008): bank, role and permissions come from the bank database
# (core/member_context.py).
# Read-only; nothing in it is new information to the caller.
# =============================================================================

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import text

from ..core.db import tenant_session
from ..core.realms import SecurityPolicy
from ..deps import current_claims
from .bids import MARKET_SQL

router = APIRouter(prefix="/session", tags=["session"])

_PLATFORM_ROLES = ("admin", "super_admin")


@router.get("")
async def get_session(
    claims: dict = Depends(current_claims),
) -> dict:
    role = claims.get("user_role")
    out: dict = {
        "sub":                claims.get("sub"),
        "idp":                claims.get("idp"),
        "email":              claims.get("email"),
        "user_role":          role,
        "institution_id":     claims.get("institution_id"),
        "member_id":          claims.get("member_id"),
        "module_permissions": list(claims.get("module_permissions") or []),
        "display_name":       claims.get("display_name"),
    }
    if role in _PLATFORM_ROLES or not claims.get("institution_id"):
        return out

    with tenant_session(claims) as conn:
        row = conn.execute(
            text("""
                SELECT m.id::text AS member_id, m.full_name, m.email, i.security_policy
                  FROM institution.member m
                  JOIN institution.institution i ON i.id = m.institution_id
                 WHERE m.auth_user_id = CAST(:sub AS uuid) AND m.active
                 LIMIT 1
            """),
            {"sub": claims.get("sub")},
        ).mappings().first()
        # Currency, date format and wording of the bank's country (db/111).
        market = conn.execute(text(MARKET_SQL), {"iid": claims["institution_id"]}).mappings().first()
    if market:
        out["market"] = {k: market[k] for k in ("country", "currency", "locale", "id_document_label")}
    if row:
        out["member_id"] = out["member_id"] or row["member_id"]
        out["display_name"] = out["display_name"] or row["full_name"]
        out["email"] = out["email"] or row["email"]
        # The bank's idle timeout (Setup > Security); the portal signs out after it.
        out["idle_timeout_minutes"] = SecurityPolicy.from_dict(
            row.get("security_policy")).idle_timeout_minutes
    return out
