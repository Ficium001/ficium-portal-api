# =============================================================================
# ficium-portal-api — Members router
# =============================================================================

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core import four_eyes
from ..core.db import service_session
from ..core.departments import refusal
from ..core.identity import IdentityError, directory_for
from ..core.pending import pending_actions
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, require_permission, tenant_conn

log = structlog.get_logger()

router = APIRouter(prefix="/members", tags=["members"])


def _require_institution_admin(claims: dict) -> None:
    """
    Gate for member-management actions (role change, deactivate, reactivate,
    password reset): a bank's own administrators manage their own people.
    """
    if claims.get("user_role") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Requires institution admin.")


def _row(row) -> dict:
    return dict(row._mapping)


@router.get("/me")
def get_my_role(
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


_ACCESS = """
    SELECT m.id::text AS member_id, a.is_admin, coalesce(m.member_role, 'maker') AS member_role, a.modules, a.products::text[] AS products,
           institution.departments_of(m.id) AS departments
      FROM institution.member m CROSS JOIN LATERAL institution.access_of(m.id) a
     WHERE m.auth_user_id = CAST(:uid AS uuid) AND m.active
"""


@router.get("/my-access")
def get_my_access(claims: dict = Depends(current_claims)) -> dict | None:
    """What the caller opens, and the departments it comes from. products: null is every product."""
    if not claims.get("sub"):
        return None
    with service_session() as conn:
        row = conn.execute(text(_ACCESS), {"uid": claims["sub"]}).fetchone()
    return _row(row) if row else None


@router.get("/my-group")
def get_my_group(claims: dict = Depends(current_claims)) -> dict | None:
    """The same in the shape of a group, for pages opened before db/150. Goes in the next release."""
    mine = get_my_access(claims)
    return mine and {
        "id": mine["member_id"], "slug": "institution_admin" if mine["is_admin"] else "member", "is_system": mine["is_admin"],
        "label": "Administrator" if mine["is_admin"] else ", ".join(d["name"] for d in mine["departments"]),
        "description": "", "module_permissions": mine["modules"], "user_type": "institution"}


@router.get("")
def list_members(
    include_inactive: bool = False,
    claims: dict = Depends(current_claims),
) -> list[dict]:
    """Everyone in the caller's bank, with their departments. Active only by default.

    Logins live in Keycloak, so there is no join to them here.
    Sign-in state comes from GET /members/{id} (Keycloak, read live)."""
    with service_session() as conn:
        rows = conn.execute(text("""
            SELECT m.*, institution.is_bank_admin(m.id) AS is_admin, institution.departments_of(m.id) AS departments, institution.is_away(m.id) AS away
              FROM institution.member m
             WHERE m.institution_id = CAST(:iid AS uuid) AND (:all OR m.active)
             ORDER BY m.created_at
        """), {"iid": claims.get("institution_id"), "all": include_inactive}).fetchall()
    return [_serialize(dict(r._mapping)) for r in rows]


@router.get("/pending")
def list_pending_member_actions(
    conn: Session = Depends(tenant_conn),
) -> list[dict]:
    """Pending user changes (four-eyes) for this institution, from governance.action."""
    return pending_actions(conn, "user.")


# =============================================================================
# Member management endpoints
# =============================================================================



def _serialize(m: dict) -> dict:
    for k in ("id", "auth_user_id", "institution_id", "group_id", "system_group_id", "custom_group_id"):
        if m.get(k) is not None:
            m[k] = str(m[k])
    for k in ("created_at", "updated_at"):
        if m.get(k) is not None:
            m[k] = m[k].isoformat()
    return m


@router.get("/{member_id}")
def get_member(
    member_id: str,
    conn: Session = Depends(tenant_conn),
) -> dict:
    """Get a single member by ID (scoped to caller's institution)."""
    row = conn.execute(
        text("""
            SELECT m.*
            FROM institution.member m
            WHERE m.id = :mid
        """),
        {"mid": member_id},
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Member not found.")
    out = _serialize(dict(row._mapping))
    with service_session() as svc:      # the row above is the caller's own bank's
        out["departments"] = svc.execute(text("SELECT institution.departments_of(CAST(:mid AS uuid))"), {"mid": member_id}).scalar()
    if out.get("auth_user_id"):
        out["login"] = _keycloak_login(out["auth_user_id"], str(out["institution_id"]))
    return out


def _keycloak_login(uid: str, institution_id: str) -> dict:
    """Sign-in state read live from Keycloak (never copied here), in the bank's realm."""
    try:
        d = directory_for(institution_id)
        st = d.login_state(uid)
    except IdentityError:
        return {"available": False}
    return {"available": True, "exists": st.exists, "enabled": st.enabled,
            "password_set": st.password_set, "authenticator_set": st.otp_set,
            "invite_pending": "UPDATE_PASSWORD" in st.pending_actions or not st.password_set}


class InDepartment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    role: Literal["works", "checks", "head", "looks"]


class NewPerson(BaseModel):
    model_config = ConfigDict(extra="forbid")

    first_name: str = Field(min_length=1, max_length=70)
    last_name: str = Field(default="", max_length=70)
    email: str = Field(min_length=3, max_length=255)
    departments: list[InDepartment] = Field(min_length=1, max_length=40)


class Departments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    departments: list[InDepartment] = Field(max_length=40)
    reason: str | None = Field(default=None, max_length=500)


class HandOver(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to: UUID | None = None          # None: each department shares it out
    reason: str | None = Field(default=None, max_length=300)
    only_check: bool = False        # say what would happen, and change nothing


_TEAM = [Depends(require_permission("inst:team", write=True))]


def _ask(conn: Session, category: str, member_id: str | None, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        asked = four_eyes.submit(conn, category, "member", member_id, payload)
        conn.commit()
    except DBAPIError as exc:
        conn.rollback()
        raise refusal(exc) from exc
    return {"pending": not asked.executed, "status": asked.status, "action_id": asked.action_id}


@router.post("", dependencies=_TEAM)
def add_person(body: Annotated[NewPerson, Body()], conn: Session = Depends(tenant_conn)) -> dict[str, Any]:
    """One form and one approval: the person, and what they do in which departments. Whoever approves adds them
    (POST /approvals/{id}/provision-user), and they get an email to set their password."""
    return _ask(conn, "user.create", None, {
        "first_name": body.first_name.strip(), "last_name": body.last_name.strip(), "email": body.email.strip().lower(),
        "departments": [d.model_dump() for d in body.departments]})


@router.put("/{member_id}/departments", dependencies=_TEAM)
def change_persons_departments(
    member_id: UUID, body: Annotated[Departments, Body()], conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    """All of them: one that is left out is one they leave."""
    reason = (body.reason or "").strip()
    return _ask(conn, "user.departments", str(member_id), {
        "member_id": str(member_id), "departments": [d.model_dump() for d in body.departments], **({"reason": reason} if reason else {})})


@router.get("/{member_id}/cases")
def persons_cases(member_id: UUID, claims: dict = Depends(current_claims)) -> dict[str, Any]:
    """What somebody has open, and the colleagues who share a department with them. For themselves, whoever
    leads one of their departments, and administrators."""
    iid, me, them = claims.get("institution_id"), str(claims.get("member_id")), str(member_id)
    with service_session() as svc:
        if me != them and claims.get("user_role") not in INSTITUTION_ADMIN_ROLES and not svc.execute(
                text("SELECT institution.heads(CAST(:me AS uuid), CAST(:them AS uuid))"), {"me": me, "them": them}).scalar():
            raise HTTPException(status_code=403, detail="Only their head or an administrator can see this.")
        of = {"iid": iid, "them": them}
        if svc.execute(text("SELECT 1 FROM institution.member WHERE id = CAST(:them AS uuid) AND institution_id = CAST(:iid AS uuid)"), of).first() is None:
            raise HTTPException(status_code=404, detail="Member not found.")
        have = svc.execute(text("""
            SELECT count(DISTINCT request_id) FILTER (WHERE pipeline_id IS NULL)::int AS requests,
                   count(DISTINCT pipeline_id) FILTER (WHERE kind <> 'task')::int AS deals, count(*) FILTER (WHERE kind = 'task')::int AS tasks
              FROM institution.cases_of(CAST(:them AS uuid))
        """), of).mappings().one()
        colleagues = svc.execute(text("""
            SELECT m.id::text AS id, coalesce(nullif(btrim(m.full_name), ''), m.email) AS name, institution.is_away(m.id) AS away, string_agg(d.name, ', ' ORDER BY d.name) AS departments
              FROM institution.department_member mine JOIN institution.department d ON d.id = mine.department_id
              JOIN institution.department_member dm ON dm.department_id = d.id AND dm.role <> 'looks' AND dm.member_id <> mine.member_id
              JOIN institution.member m ON m.id = dm.member_id AND m.active AND m.deactivated_at IS NULL
             WHERE mine.member_id = CAST(:them AS uuid) AND mine.institution_id = CAST(:iid AS uuid) GROUP BY m.id ORDER BY 2
        """), of).mappings().all()
        rules = svc.execute(text("SELECT institution.work_rules(CAST(:iid AS uuid))"), {"iid": iid}).scalar() or {}
    return {**have, "colleagues": [dict(c) for c in colleagues], "can_hand_over": me != them or bool(rules.get("holders"))}


@router.post("/{member_id}/hand-over")
def hand_over(member_id: UUID, body: Annotated[HandOver, Body()], conn: Session = Depends(tenant_conn)) -> dict[str, Any]:
    """Everything they have open goes to one colleague, at once. left: what stays, and why."""
    try:
        done: dict[str, Any] = conn.execute(text("SELECT institution.hand_over(CAST(:them AS uuid), CAST(:to AS uuid), :why)"),
                                            {"them": str(member_id), "to": str(body.to) if body.to else None, "why": body.reason}).scalar_one()
        if body.only_check:
            conn.rollback()
        else:
            conn.commit()
    except DBAPIError as exc:
        conn.rollback()
        said = str(getattr(exc, "orig", exc)).split("\n")[0]
        if "HANDOVER_NOT_FOUND" in said:
            raise HTTPException(status_code=404, detail="Member not found.") from exc
        if "HANDOVER_REFUSED: " in said:
            raise HTTPException(status_code=409, detail=said.split("HANDOVER_REFUSED: ", 1)[1]) from exc
        raise
    return done


def _submit(conn: Session, category: str, member_id: str, payload: dict) -> dict:
    """Route a user change through four-eyes (governance.submit). User changes
    are platform-locked to four-eyes, so this always queues for a checker; the
    database applies the change atomically when the checker approves."""
    asked = four_eyes.submit(conn, category, "member", member_id, payload)
    conn.commit()
    return {"action_id": asked.action_id, "status": asked.status}


def _load_member(conn: Session, member_id: str):
    row = conn.execute(
        text("SELECT id, is_primary_admin FROM institution.member WHERE id = :mid"),
        {"mid": member_id},
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Member not found.")
    return row


@router.patch("/{member_id}")
def update_member(
    member_id: str,
    body: dict = Body(...),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    Request a change to a member's full_name and/or email. What they do is set by their
    departments (PUT /members/{id}/departments).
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
    if not changes:
        raise HTTPException(status_code=422, detail="Nothing to update.")

    asked = [
        four_eyes.submit(conn, "user.update", "member", member_id,
                         {"member_id": member_id, "field": field, "value": value})
        for field, value in changes.items()
    ]
    conn.commit()       # all the fields or none
    return {
        "status": "pending_approval",
        "fields": list(changes),
        "action_ids": [a.action_id for a in asked],
    }


@router.post("/{member_id}/deactivate")
def deactivate_member(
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
def reactivate_member(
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
def reset_member_password(
    member_id: str,
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    Request a password reset (four-eyes, platform-locked). Once a second person
    approves, that checker triggers it once via POST /approvals/{action_id}/release-password:
    Keycloak emails the person a reset link and ends their sessions. Nobody sees a password.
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
# nothing new. Guarded instead: active member, password never set, admin
# caller, at most one email per member per RESEND_COOLDOWN_MIN, and audited.
RESEND_COOLDOWN_MIN = 10


@router.post("/{member_id}/resend-invite")
def resend_member_invite(
    member_id: str,
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """Email a not-yet-activated user their set-password link again (Keycloak)."""
    _require_institution_admin(claims)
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
        bank_dir = directory_for(str(row.institution_id))
        state = bank_dir.login_state(uid)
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
            bank_dir.send_setup_email(uid, new_user=True)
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
def get_member_audit(
    member_id: str,
    limit: int = 50,
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    Per-user audit report:
      - Login history (Keycloak sign-in events, 90 days)
      - Portal actions (audit.event)
      - Governance actions they initiated or checked (governance.action)
    """
    # Get member's auth_user_id and email
    member = conn.execute(
        text("SELECT auth_user_id, email, full_name, active, institution_id "
             "FROM institution.member WHERE id = :mid"),
        {"mid": member_id},
    ).fetchone()
    if member is None:
        raise HTTPException(status_code=404, detail="Member not found.")

    auth_uid = str(member.auth_user_id) if member.auth_user_id else None

    # Login history: Keycloak's sign-in events for this person (kept 90 days by the realm).
    # Authorisation is already established: `member` above was loaded through the caller's
    # tenant session, i.e. it belongs to the caller's institution. If Keycloak cannot be
    # read, the rest of the report still answers and says so.
    logins: list[dict] = []
    login_history = "ok"
    if auth_uid:
        try:
            bank_dir = directory_for(str(member.institution_id))
            logins = bank_dir.login_events(auth_uid, limit)
        except IdentityError as e:
            log.warning("member_login_history_unavailable", code=e.code)
            login_history = "unavailable"
        for m in logins:
            if isinstance(m.get("occurred_at"), (int, float)):
                m["occurred_at"] = datetime.fromtimestamp(m["occurred_at"] / 1000, UTC).isoformat()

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
        "login_history": login_history,
        "actions": actions,
        "governance": governance,
    }
