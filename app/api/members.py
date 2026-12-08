# =============================================================================
# ficium-portal-api — Members router
# =============================================================================

from __future__ import annotations

import json

from argon2 import PasswordHasher
from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..core.db import service_session
from ..core.identity import IdentityError, directory, keycloak_enabled
from ..core.pending import pending_actions
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, tenant_conn

router = APIRouter(prefix="/members", tags=["members"])


def _require_institution_admin(claims: dict) -> None:
    """
    Gate for member-management actions (role change, deactivate, reactivate,
    password reset). Distinct from the platform-admin check in get_my_group
    above — this one intentionally DOES include institution_admin, since
    it's institution-side admins (e.g. a bank's own admin users) who are
    meant to manage their own institution's members.
    """
    if claims.get("user_role") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Requires institution admin.")


def _row(row) -> dict:
    return dict(row._mapping)


@router.get("/me")
async def get_my_role(
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """The caller's own institution_members row."""
    sub = claims.get("sub")
    row = conn.execute(
        text("""
            SELECT *
            FROM institution.member
            WHERE auth_user_id = :uid
            LIMIT 1
        """),
        {"uid": sub},
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Member not found.")
    return _row(row)


@router.get("/my-group")
async def get_my_group(
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict | None:
    """
    Resolve the caller's group and module_permissions.
    Uses sub from the verified JWT directly (avoids auth.uid() inside
    SECURITY DEFINER which may return null in pgbouncer transaction mode).
    Priority: custom institution group > platform system group.
    """
    sub = claims.get("sub")
    if not sub:
        return None

    # 1. Custom institution group
    row = conn.execute(
        text("""
            SELECT jsonb_build_object(
                'id',                 g.id::TEXT,
                'slug',               g.slug,
                'label',              g.label,
                'description',        COALESCE(g.description, ''),
                'module_permissions', to_jsonb(g.module_permissions),
                'user_type',          'institution',
                'is_system',          g.is_system
            ) AS grp
            FROM  institution.member im
            JOIN  institution.group g ON g.id = im.custom_group_id
            WHERE im.auth_user_id = :uid
              AND im.active       = true
            LIMIT 1
        """),
        {"uid": sub},
    ).fetchone()
    if row and row.grp:
        return row.grp

    # 2. Ficium system group fallback (member.group_id -> institution.system_group)
    row = conn.execute(
        text("""
            SELECT jsonb_build_object(
                'id',                 ug.id::TEXT,
                'slug',               ug.slug,
                'label',              ug.label,
                'description',        COALESCE(ug.description, ''),
                'module_permissions', to_jsonb(ug.module_permissions),
                'user_type',          'institution',
                'is_system',          ug.is_system
            ) AS grp
            FROM  institution.member im
            JOIN  institution.system_group ug ON ug.id = im.group_id
            WHERE im.auth_user_id = :uid
              AND im.active       = true
            LIMIT 1
        """),
        {"uid": sub},
    ).fetchone()
    if row and row.grp:
        return row.grp

    return None


@router.get("")
async def list_members(
    include_inactive: bool = False,
    conn: Session = Depends(tenant_conn),
) -> list[dict]:
    """All members of the caller's institution (RLS-scoped). Active only by default."""
    where = "" if include_inactive else "WHERE active = true"
    rows = conn.execute(
        # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
        text(f"""
            SELECT m.*, au.is_active AS auth_active
            FROM institution.member m
            LEFT JOIN auth_portal.auth_users au ON au.id = m.auth_user_id
            {where}
            ORDER BY m.created_at
        """)
    ).fetchall()
    return [_serialize(dict(r._mapping)) for r in rows]


@router.get("/pending")
async def list_pending_member_actions(
    conn: Session = Depends(tenant_conn),
) -> list[dict]:
    """Pending user changes (four-eyes) for this institution, from governance.action."""
    return pending_actions(conn, "user.")


# =============================================================================
# Member management endpoints
# =============================================================================



def _hasher() -> PasswordHasher:
    return PasswordHasher(time_cost=3, memory_cost=65_536, parallelism=4, hash_len=32, salt_len=16)


def _serialize(m: dict) -> dict:
    for k in ("id", "auth_user_id", "institution_id", "group_id", "system_group_id", "custom_group_id"):
        if m.get(k) is not None:
            m[k] = str(m[k])
    for k in ("created_at", "updated_at"):
        if m.get(k) is not None:
            m[k] = m[k].isoformat()
    return m


@router.get("/{member_id}")
async def get_member(
    member_id: str,
    conn: Session = Depends(tenant_conn),
) -> dict:
    """Get a single member by ID (scoped to caller's institution)."""
    row = conn.execute(
        text("""
            SELECT m.*, au.is_active AS auth_active
            FROM institution.member m
            LEFT JOIN auth_portal.auth_users au ON au.id = m.auth_user_id
            WHERE m.id = :mid
        """),
        {"mid": member_id},
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Member not found.")
    out = _serialize(dict(row._mapping))
    if keycloak_enabled() and out.get("auth_user_id"):
        out["login"] = await _keycloak_login(out["auth_user_id"])
    return out


async def _keycloak_login(uid: str) -> dict:
    """Sign-in state read live from Keycloak (never copied here)."""
    try:
        st = await run_in_threadpool(directory().login_state, uid)
    except IdentityError:
        return {"available": False}
    return {"available": True, "exists": st.exists, "enabled": st.enabled,
            "password_set": st.password_set, "authenticator_set": st.otp_set,
            "invite_pending": "UPDATE_PASSWORD" in st.pending_actions or not st.password_set}


def _submit(conn: Session, category: str, member_id: str, payload: dict) -> dict:
    """Route a user change through four-eyes (governance.submit). User changes
    are platform-locked to four-eyes, so this always queues for a checker; the
    database applies the change atomically when the checker approves."""
    row = conn.execute(
        text("""
            SELECT a.id, a.status, a.control
              FROM governance.action a
             WHERE a.id = institution.submit_for_approval(
                     :cat, 'member', CAST(:mid AS uuid), CAST(:payload AS jsonb))
        """),
        {"cat": category, "mid": member_id, "payload": json.dumps(payload)},
    ).fetchone()
    conn.commit()
    if row is None:
        raise HTTPException(status_code=500, detail="Submission returned no action.")
    return {"action_id": str(row.id), "status": _outcome(row.status, row.control)}


def _outcome(status: str, control: str) -> str:
    return "executed" if control == "single" and status == "approved" else "pending_approval"


def _load_member(conn: Session, member_id: str):
    row = conn.execute(
        text("SELECT id, is_primary_admin FROM institution.member WHERE id = :mid"),
        {"mid": member_id},
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Member not found.")
    return row


@router.patch("/{member_id}")
async def update_member(
    member_id: str,
    body: dict = Body(...),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    Request a change to a member's full_name, email and/or member_role.
    Each changed field becomes one four-eyes action (user.update); nothing
    changes until a second person approves. Primary admin cannot be modified.
    Previously applied instantly by one admin (bypassing four-eyes).
    """
    _require_institution_admin(claims)
    if _load_member(conn, member_id).is_primary_admin:
        raise HTTPException(status_code=403, detail="Primary admin cannot be modified.")

    changes: dict[str, str] = {}
    if body.get("full_name"):
        changes["full_name"] = str(body["full_name"]).strip()
    if body.get("email"):
        changes["email"] = str(body["email"]).strip().lower()
    if body.get("member_role"):
        allowed_roles = {"maker", "checker", "viewer", "analyst"}
        if body["member_role"] not in allowed_roles:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid role. Must be one of: {sorted(allowed_roles)}",
            )
        changes["member_role"] = body["member_role"]
    if not changes:
        raise HTTPException(status_code=422, detail="Nothing to update.")

    results = [
        _submit(conn, "user.update", member_id,
                {"member_id": member_id, "field": field, "value": value})
        for field, value in changes.items()
    ]
    return {
        "status": "pending_approval",
        "fields": list(changes),
        "action_ids": [r["action_id"] for r in results],
    }


@router.post("/{member_id}/deactivate")
async def deactivate_member(
    member_id: str,
    body: dict = Body(default={}),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """Request deactivation (four-eyes). Applied by the database on approval;
    the login row follows via institution.sync_member_login_state."""
    _require_institution_admin(claims)
    if _load_member(conn, member_id).is_primary_admin:
        raise HTTPException(status_code=403, detail="Primary admin cannot be deactivated.")
    return {"member_id": member_id,
            **_submit(conn, "user.deactivate", member_id, {"member_id": member_id})}


@router.post("/{member_id}/reactivate")
async def reactivate_member(
    member_id: str,
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """Request reactivation (four-eyes). Applied by the database on approval."""
    _require_institution_admin(claims)
    _load_member(conn, member_id)
    return {"member_id": member_id,
            **_submit(conn, "user.reactivate", member_id, {"member_id": member_id})}


@router.post("/{member_id}/reset-password")
async def reset_member_password(
    member_id: str,
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    Request a password reset (four-eyes, platform-locked). Once a second person
    approves, that checker releases the temporary password once via
    POST /approvals/{action_id}/release-password. Until 2026-10-19 one admin
    reset it directly and saw the password: a one-person account takeover.
    """
    _require_institution_admin(claims)
    row = conn.execute(
        text("SELECT id, is_primary_admin, auth_user_id FROM institution.member WHERE id = :mid"),
        {"mid": member_id},
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Member not found.")
    if row.is_primary_admin:
        raise HTTPException(status_code=403, detail="The primary admin's password cannot be reset here.")
    if not row.auth_user_id:
        raise HTTPException(status_code=400, detail="This user has not signed up yet.")
    return {"member_id": member_id,
            **_submit(conn, "user.reset_password", member_id, {"member_id": member_id})}

# Re-sending is not four-eyes: the person was already approved (user.create), and the link
# goes only to the email a checker approved (email changes are four-eyes too). It grants
# nothing new. Guarded instead: Keycloak mode, active member, password never set, admin
# caller, at most one email per member per RESEND_COOLDOWN_MIN, and audited.
RESEND_COOLDOWN_MIN = 10


@router.post("/{member_id}/resend-invite")
async def resend_member_invite(
    member_id: str,
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """Email a not-yet-activated user their set-password link again (Keycloak)."""
    _require_institution_admin(claims)
    if not keycloak_enabled():
        raise HTTPException(status_code=409, detail="Invitations are not sent by email in this environment.")
    # Loaded through the caller's tenant session: it must belong to the caller's bank.
    row = conn.execute(
        text("SELECT id, institution_id, auth_user_id, email, active FROM institution.member WHERE id = :mid"),
        {"mid": member_id},
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Member not found.")
    if not row.active:
        raise HTTPException(status_code=409, detail="This user is deactivated. Reactivate them first.")
    if not row.auth_user_id:
        raise HTTPException(status_code=409, detail="This user has no sign-in yet.")
    uid = str(row.auth_user_id)
    try:
        state = await run_in_threadpool(directory().login_state, uid)
    except IdentityError as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    if state.password_set:
        raise HTTPException(status_code=409, detail="This user has already set a password. Use a password reset instead.")
    with service_session() as svc:
        # One at a time per member, so two quick clicks cannot both pass the cooldown.
        svc.execute(text("SELECT pg_advisory_xact_lock(hashtext('invite:' || :mid))"), {"mid": member_id})
        recent = svc.execute(text("""
            SELECT 1 FROM audit.event
             WHERE action = 'member.invite_resent' AND resource_id = CAST(:mid AS uuid)
               AND occurred_at > now() - make_interval(mins => :m)
             LIMIT 1"""), {"mid": member_id, "m": RESEND_COOLDOWN_MIN}).fetchone()
        if recent is not None:
            raise HTTPException(status_code=429,
                                detail=f"An invitation was sent in the last {RESEND_COOLDOWN_MIN} minutes. Ask them to check spam first.")
        try:
            await run_in_threadpool(directory().send_setup_email, uid, new_user=True)
        except IdentityError as e:
            raise HTTPException(status_code=502 if e.code == "email_not_sent" else e.status,
                                detail="The email could not be sent. Try again later." if e.code == "email_not_sent" else e.detail) from None
        svc.execute(text("""
            INSERT INTO audit.event (actor_id, actor_type, institution_id, action, resource_type, resource_id,
                                     resource_label, outcome, metadata)
            VALUES (CAST(:sub AS uuid), 'member', :iid, 'member.invite_resent', 'member', CAST(:mid AS uuid),
                    :email, 'success', '{}'::jsonb)
        """), {"sub": claims.get("sub"), "iid": row.institution_id, "mid": member_id, "email": row.email})
        svc.commit()
    return {"ok": True, "email_sent": True, "email": row.email,
            "message": "We emailed them a new link to set their password and authenticator (valid 24 hours)."}


@router.get("/{member_id}/audit")
async def get_member_audit(
    member_id: str,
    limit: int = 50,
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    Per-user audit report:
      - Login history (auth_portal.auth_audit_events)
      - Portal actions (audit.event)
      - Governance actions they initiated or checked (governance.action)
    """
    # Get member's auth_user_id and email
    member = conn.execute(
        text("SELECT auth_user_id, email, full_name, active FROM institution.member WHERE id = :mid"),
        {"mid": member_id},
    ).fetchone()
    if member is None:
        raise HTTPException(status_code=404, detail="Member not found.")

    auth_uid = str(member.auth_user_id) if member.auth_user_id else None

    # Login history. Source is auth_portal.auth_audit_events (what ficium-auth actually writes);
    # the old identity.login_event table was never populated, so this tab used to show nothing.
    # Tenant sessions cannot read auth_portal (RLS, no policies), so this single read runs in a
    # privileged session. Authorisation is already established: `member` above was loaded through
    # the caller's tenant session, i.e. it belongs to the caller's institution.
    logins = []
    if auth_uid:
        with service_session() as svc:
            login_rows = svc.execute(
                text("""
                    SELECT id,
                           event_metadata ->> 'email' AS email,
                           ip_address                 AS ip,
                           user_agent,
                           NULL::text                 AS country,
                           NULL::text                 AS city,
                           outcome,
                           NULL::text                 AS failure_reason,
                           created_at                 AS occurred_at
                    FROM auth_portal.auth_audit_events
                    WHERE user_id = :uid
                      AND event_type IN ('login.success', 'login.failed')
                    ORDER BY created_at DESC
                    LIMIT :lim
                """),
                {"uid": auth_uid, "lim": limit},
            ).fetchall()
        for r in login_rows:
            m = dict(r._mapping)
            m["id"] = str(m["id"]) if m.get("id") else None
            if m.get("occurred_at"):
                m["occurred_at"] = m["occurred_at"].isoformat()
            logins.append(m)

    # Portal actions (audit.event)
    actions = []
    if auth_uid:
        action_rows = conn.execute(
            text("""
                SELECT id, occurred_at, action, resource_type, resource_label,
                       outcome, outcome_note, actor_ip, session_id
                FROM audit.event
                WHERE actor_id = :uid
                ORDER BY occurred_at DESC
                LIMIT :lim
            """),
            {"uid": auth_uid, "lim": limit},
        ).fetchall()
        for r in action_rows:
            m = dict(r._mapping)
            m["id"] = str(m["id"]) if m.get("id") else None
            if m.get("occurred_at"):
                m["occurred_at"] = m["occurred_at"].isoformat()
            actions.append(m)

    # Governance actions they initiated
    gov_rows = conn.execute(
        text("""
            SELECT id, category, status, resource_type, resource_label,
                   maker_role, checker_role, created_at, checked_at
            FROM governance.action
            WHERE maker_id = :uid OR checker_id = :uid
            ORDER BY created_at DESC
            LIMIT :lim
        """),
        {"uid": auth_uid, "lim": limit},
    ).fetchall() if auth_uid else []

    governance = []
    for r in gov_rows:
        m = dict(r._mapping)
        m["id"] = str(m["id"]) if m.get("id") else None
        for k in ("created_at", "checked_at"):
            if m.get(k):
                m[k] = m[k].isoformat()
        governance.append(m)

    return {
        "member": {
            "id": member_id,
            "email": member.email,
            "full_name": member.full_name,
            "active": member.active,
            "auth_user_id": auth_uid,
        },
        "logins": logins,
        "actions": actions,
        "governance": governance,
    }
