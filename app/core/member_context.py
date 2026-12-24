"""Who a Keycloak-authenticated caller is in the bank database.

Keycloak tokens only prove who the person is (sub, email); what they may do comes from here,
at each request (ficium-identity docs/CUTOVER.md, section 4):

  sub -> active institution.member (member.auth_user_id = sub)
      -> institution_id, member_id,
         user_role: "institution_admin" for the bank's admins (primary admin or the
                    institution_admin system group), else "member" - which no admin
                    check accepts, so access then comes from module permissions only.
                    A Keycloak token can never yield super_admin or staff roles.
         module_permissions: the member's custom group, else their system group.
         member_role: maker | checker | viewer | api_operator. A viewer reads, never writes.
         keeps_own_data: an on-premise bank (core/onprem/); member_name is for its access log.

Result: one claims shape for every endpoint. And a member removed or moved to another
group loses access on their next request, not when their token expires.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from .db import service_session

_SQL = text("""
    SELECT m.id::text             AS member_id,
           m.institution_id::text AS institution_id,
           (m.is_primary_admin OR COALESCE(sg.slug, '') = 'institution_admin') AS is_admin,
           COALESCE(cg.module_permissions, sg.module_permissions, '{}'::text[]) AS modules,
           COALESCE(m.member_role, 'maker') AS member_role,
           COALESCE(NULLIF(btrim(m.full_name), ''), m.email) AS member_name,
           i.keycloak_realm, i.deployment_model = 'on_prem' AS keeps_own_data
      FROM institution.member m
      JOIN institution.institution i ON i.id = m.institution_id
      LEFT JOIN institution."group"      cg ON cg.id = m.custom_group_id
      LEFT JOIN institution.system_group sg ON sg.id = m.group_id
     WHERE m.auth_user_id = CAST(:sub AS uuid) AND m.active
     LIMIT 2
""")


class NotAMember(Exception):
    """No active membership, or more than one (no bank picker yet)."""


def member_claims(claims: dict[str, Any]) -> dict[str, Any]:
    """Return claims with the bank context filled from the database. Raises NotAMember."""
    with service_session() as conn:
        rows = conn.execute(_SQL, {"sub": claims["sub"]}).mappings().all()
    if not rows:
        raise NotAMember("No active membership for this login.")
    if len(rows) > 1:
        raise NotAMember("This login belongs to more than one bank.")
    m = rows[0]
    # The token must come from this bank's own realm (ADR 0009). A bank not yet moved to its
    # own realm (keycloak_realm NULL) signs in through the shared realm only.
    if claims.get("idp") == "keycloak" and claims.get("realm") != m["keycloak_realm"]:
        raise NotAMember("This login is not from your bank's sign-in.")
    out = {k: v for k, v in claims.items()
           if k not in ("institution_id", "member_id", "user_role", "module_permissions",
                        "member_role", "member_name", "keeps_own_data")}
    out.update({
        "institution_id":     m["institution_id"],
        "member_id":          m["member_id"],
        "user_role":          "institution_admin" if m["is_admin"] else "member",
        "module_permissions": list(m["modules"] or []),
        "member_role":        m["member_role"],
        "member_name":        m["member_name"],
        "keeps_own_data":     bool(m["keeps_own_data"]),
        "role":               "authenticated",   # Postgres role for RLS
    })
    return out
