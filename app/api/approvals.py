# =============================================================================
# ficium-portal-api — Approvals router (maker-checker core)
# Replaces: usePendingActions, useSubmitBid, useApproveAction, useRejectAction
#
# These call the SAME SECURITY DEFINER RPCs the frontend used on Supabase:
#   submit_for_approval(p_action_category, p_resource_type, p_resource_id, p_payload)
#   approve_action(p_action_id, p_note)
#   reject_action(p_action_id, p_note)
# Dual-control enforcement lives in those functions — unchanged.
# =============================================================================

from __future__ import annotations

import json

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core.bidding import refusal
from ..core.db import service_session
from ..core.departments import refusal as departments_refusal
from ..core.identity import IdentityError, directory, directory_for, realm_of_institution
from ..core.observability import describe_error
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims as get_claims
from ..deps import tenant_conn

router = APIRouter(prefix="/approvals", tags=["approvals"])


def _row_to_dict(row) -> dict:
    return dict(row._mapping)


# ── Category → module permission mapping ──────────────────────────────────────
# Which module_permissions a caller needs to see or decide an action. The prefix is
# split_part(category, '.', 1). None: administrators only. A category that is not listed here is
# refused to everyone but administrators, so forgetting to add one never opens it.
CATEGORY_MODULE: dict[str, str | None] = {
    "bid":      "inst:bid_approval",
    "benefit":  "inst:benefits",
    "product":  "inst:products",
    "user":     "inst:team",
    "departments": None,   # what people open, and who sees which client (db/150)
    "work":     None,      # which department gets a new request (db/150)
    "api_key":  None,      # db/116
    "webhook":  None,      # db/116
    "approval": None,      # who approves credit (db/122)
    "workflow": None,      # which stages and documents a deal goes through (db/126)
    "sla":      "inst:settings",
    "document": "inst:documents",
    "security": "inst:settings",
    # Switching four-eyes off: only admins see and approve it (db/044).
    "four_eyes": None,
}


def _caller_permitted(category: str, claims: dict) -> bool:
    """Return True if the caller's module_permissions cover this action category."""
    is_super = claims.get("user_role", "") in INSTITUTION_ADMIN_ROLES
    if is_super:
        return True
    module  = CATEGORY_MODULE.get(category.split(".")[0])
    return module is not None and module in claims.get("module_permissions", [])


def _check_action_permission(
    action_id: str, claims: dict, conn: Session
) -> None:
    """
    Fetch the action category and verify the caller has the required module.
    Raises 404 if not found (scoped by institution via RLS), 403 if not permitted.
    """
    row = conn.execute(
        text("SELECT category FROM governance.action WHERE id = :aid LIMIT 1"),
        {"aid": action_id},
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Action not found.")
    if not _caller_permitted(row.category, claims):
        raise HTTPException(
            status_code=403,
            detail=f"You do not have permission to action '{row.category}' requests.",
        )


# An approval is expired when it is still 'pending' past expires_at. The sweep
# (db/054, pg_cron every 5 min) writes that down, but reads never wait for it:
# this expression is the single definition of the state the screens show.
_EFFECTIVE_STATUS = (
    "CASE WHEN status = 'pending' AND expires_at IS NOT NULL AND expires_at <= now() "
    "THEN 'expired' ELSE status END"
)
_QUEUE_STATES = ("pending", "expired", "approved", "rejected")


def _queue_visibility(claims: dict, scope: str | None) -> tuple[bool, list[str]]:
    """Who sees what: (is_super, permitted category prefixes). Validates scope."""
    if scope is not None and scope not in ("bids", "internal"):
        raise HTTPException(status_code=422, detail="scope must be 'bids' or 'internal'.")
    perms: list[str] = claims.get("module_permissions", [])
    is_super = claims.get("user_role", "") in INSTITUTION_ADMIN_ROLES
    prefixes = [p for p, m in CATEGORY_MODULE.items() if is_super or m in perms]
    return is_super, prefixes


def _maybe_my_member_id(conn: Session) -> str | None:
    """Caller's member id, or None. The queue is readable without it; it only
    powers the 'initiated by you' marker."""
    try:
        row = conn.execute(
            text("SELECT (institution.current_member_ctx()).member_id AS id")).fetchone()
    except Exception:
        return None
    return str(row.id) if row is not None and row.id is not None else None


_SCOPE_SQL = """
  AND (
    :is_super
    OR split_part(category, '.', 1) = ANY(:prefixes)
  )
  AND (
    :scope IS NULL
    OR (:scope = 'bids'     AND split_part(category, '.', 1) =  'bid')
    OR (:scope = 'internal' AND split_part(category, '.', 1) <> 'bid')
  )
"""

_ROW_COLUMNS = """
    id,
    category          AS action_category,
    {status}          AS action_status,
    scope, label, risk, institution_id, maker_id, maker_role,
    resource_type, resource_id, resource_label, payload, payload_before, change,
    checker_id, checker_role, checker_note, checked_at,
    (SELECT coalesce(nullif(btrim(m.full_name), ''), m.email) FROM institution.member m WHERE m.id = action.maker_id) AS maker_name,
    (SELECT coalesce(nullif(btrim(m.full_name), ''), m.email) FROM institution.member m WHERE m.id = action.checker_id) AS checker_name,
    execution_status, executed_at, execution_error, expires_at,
    created_at        AS initiated_at,
    created_at, updated_at,
    governance.mine_to_decide(action) AS can_decide
"""


def _serialise_action(row, me: str | None) -> dict:
    r = _row_to_dict(row)
    for k in ("id", "institution_id", "maker_id", "checker_id", "resource_id"):
        if r.get(k) is not None:
            r[k] = str(r[k])
    for k in ("checked_at", "executed_at", "expires_at", "initiated_at", "created_at", "updated_at"):
        if r.get(k) is not None:
            r[k] = r[k].isoformat()
    # Four-eyes: you can never approve your own. can_decide says whether it waits for you:
    # not your own, nor what an administrator or another department decides on (db/150).
    r["is_mine"] = me is not None and r.get("maker_id") == me
    return r


@router.get("/pending")
def list_pending_actions(
    scope:  str | None = None,
    conn:   Session = Depends(tenant_conn),
    claims: dict    = Depends(get_claims),
) -> list[dict]:
    """
    Pending maker-checker actions scoped to the caller's module permissions.
    Only actions whose category maps to a module the caller holds are returned.
    e.g. bid.* requires inst:bid_approval; benefit.* requires inst:products.

    `scope` optionally narrows to one queue:
      bids     — bid.* only        (Marketplace > Approvals screen)
      internal — everything but bid.* (Dual Control screen)

    The two portal screens partition this list between them. They used to each
    fetch the full set and discard the other's half client-side, which meant two
    over-fetching polls and a split rule duplicated in UI code where the halves
    could drift apart. Filtering here keeps the partition authoritative in one
    place and cuts each response to what its caller actually renders.
    """
    is_super, allowed_prefixes = _queue_visibility(claims, scope)
    if not allowed_prefixes and not is_super:
        return []

    rows = conn.execute(
        # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
        text(
            "SELECT " + _ROW_COLUMNS.format(status="status") + """
            FROM governance.action
            WHERE status = 'pending'
              AND (expires_at IS NULL OR expires_at > now())
            """ + _SCOPE_SQL + """
            ORDER BY expires_at ASC NULLS LAST
            """
        ),
        {"is_super": is_super, "prefixes": allowed_prefixes, "scope": scope},
    ).fetchall()
    me = _maybe_my_member_id(conn)
    return [_serialise_action(row, me) for row in rows]


@router.get("/queue")
def list_queue(
    state:  str,
    scope:  str | None = None,
    limit:  int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    conn:   Session = Depends(tenant_conn),
    claims: dict    = Depends(get_claims),
) -> dict:
    """
    One lifecycle state of the approval queue: pending | expired | approved |
    rejected. Same visibility rules as /pending. `action_status` is the
    EFFECTIVE state, so a pending row past its expiry is reported as expired
    even if the sweep has not run yet.

    pending sorts soonest-expiry first (what to do next); the three finished
    states sort newest decision first. Paged with limit/offset; `total` is the
    full count for that state.
    """
    if state not in _QUEUE_STATES:
        raise HTTPException(
            status_code=422, detail=f"state must be one of {', '.join(_QUEUE_STATES)}.")
    is_super, prefixes = _queue_visibility(claims, scope)
    if not prefixes and not is_super:
        return {"items": [], "total": 0}

    params = {"is_super": is_super, "prefixes": prefixes, "scope": scope, "state": state}
    where = f"WHERE ({_EFFECTIVE_STATUS}) = :state " + _SCOPE_SQL
    total = conn.execute(
        # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
        text("SELECT count(*) AS n FROM governance.action " + where), params).scalar_one()
    order = ("expires_at ASC NULLS LAST" if state == "pending"
             else "COALESCE(checked_at, expires_at, updated_at) DESC, id")
    rows = conn.execute(
        # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
        text(
            "SELECT " + _ROW_COLUMNS.format(status=_EFFECTIVE_STATUS)
            + " FROM governance.action " + where
            + f" ORDER BY {order} LIMIT :limit OFFSET :offset"
        ),
        {**params, "limit": limit, "offset": offset},
    ).fetchall()
    me = _maybe_my_member_id(conn)
    return {"items": [_serialise_action(row, me) for row in rows], "total": total}


@router.get("/queue/counts")
def queue_counts(
    scope:  str | None = None,
    conn:   Session = Depends(tenant_conn),
    claims: dict    = Depends(get_claims),
) -> dict[str, int]:
    """Counts for the four tabs, plus `needs_me`: pending items the caller may decide on."""
    is_super, prefixes = _queue_visibility(claims, scope)
    zero = {s: 0 for s in _QUEUE_STATES} | {"needs_me": 0}
    if not prefixes and not is_super:
        return zero
    rows = conn.execute(
        # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
        text(
            f"SELECT ({_EFFECTIVE_STATUS}) AS state, count(*) AS n, "
            "count(*) FILTER (WHERE status = 'pending' AND governance.mine_to_decide(action)) AS mine "
            "FROM governance.action WHERE true " + _SCOPE_SQL + " GROUP BY 1"
        ),
        {"is_super": is_super, "prefixes": prefixes, "scope": scope},
    ).fetchall()
    out = dict(zero)
    for r in rows:
        if r.state in _QUEUE_STATES:
            out[r.state] = int(r.n)
        if r.state == "pending":
            out["needs_me"] = int(r.mine)
    return out


@router.post("/submit")
def submit_for_approval(
    body: dict = Body(...),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    Submit an action for dual-control approval.
    body: { action_category, resource_type, resource_id?, payload? }

    Blocks submission if a pending action already exists for the same
    resource_id + resource type within the institution (resource lock).
    """
    missing = {"action_category", "resource_type"} - set(body)
    if missing:
        raise HTTPException(
            status_code=422,
            detail=f"Missing required fields: {sorted(missing)}",
        )

    resource_id  = body.get("resource_id")
    action_category = body["action_category"]
    if action_category.split(".")[0] in ("api_key", "webhook"):
        raise HTTPException(status_code=422, detail="Use /api-keys or /webhooks for this.")
    if action_category.split(".")[0] == "approval":
        raise HTTPException(status_code=422, detail="Use /approval-engine for this.")
    if action_category.split(".")[0] == "workflow":
        raise HTTPException(status_code=422, detail="Use /pipelines/templates for this.")
    if action_category.split(".")[0] in ("departments", "work") or action_category in ("user.create", "user.departments"):
        raise HTTPException(status_code=422, detail="Use /institution/departments, /institution/work or /members for this.")

    # ── Resource lock: block if another pending action exists for this resource ──
    if resource_id:
        # Extract the domain prefix (e.g. "user" from "user.update")
        domain = action_category.split(".")[0]
        conflict = conn.execute(
            text("""
                SELECT id, category
                FROM governance.action
                WHERE resource_id   = :rid
                  AND status        = 'pending'
                  AND split_part(category, '.', 1) = :domain
                LIMIT 1
            """),
            {"rid": resource_id, "domain": domain},
        ).fetchone()
        if conflict:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"A pending '{conflict.category}' action already exists for this resource. "
                    f"It must be approved or rejected before new changes can be submitted."
                ),
            )

    try:
        result = conn.execute(
            text("""
                SELECT institution.submit_for_approval(
                    :cat, :rtype, :rid, CAST(:payload AS jsonb)
                ) AS action_id
            """),
            {
                "cat":     action_category,
                "rtype":   body["resource_type"],
                "rid":     resource_id,
                "payload": json.dumps(body.get("payload", {})),
            },
        ).fetchone()
    except DBAPIError as exc:
        raise refusal(exc) from exc
    if result is None:
        raise HTTPException(
            status_code=500,
            detail="submit_for_approval returned no action id.",
        )
    # Four-eyes may be switched off for this action (Setup > Controls). Then
    # governance.submit has already executed it, as single control, audited.
    state = conn.execute(
        text("SELECT status, control FROM governance.action WHERE id = :aid"),
        {"aid": result.action_id},
    ).fetchone()
    executed = state is not None and state.control == "single" and state.status == "approved"
    return {
        "action_id": str(result.action_id),
        "status": "executed" if executed else "pending_approval",
    }


@router.post("/{action_id}/approve")
def approve_action(
    action_id: str,
    body:   dict    = Body(default={}),
    conn:   Session = Depends(tenant_conn),
    claims: dict    = Depends(get_claims),
) -> dict:
    """Approve a pending action — caller must hold the module for this action category."""
    _check_action_permission(action_id, claims, conn)
    try:
        result = conn.execute(
            text("SELECT institution.approve_action(:aid, :note) AS res"),
            {"aid": action_id, "note": body.get("note")},
        ).fetchone()
    except Exception as e:
        msg = str(getattr(e, "orig", e))
        if "CHANGED_SINCE_REQUEST" in msg:
            # db/063: the record no longer matches what the maker saw, so approving would
            # authorise something nobody asked for.
            raise HTTPException(status_code=409, detail=(
                "This record changed after the request was made, so it is no longer what was "
                "asked for. Reject it and ask for the change again.")) from e
        if "BID_OUTSIDE_PRODUCT_LIMITS: " in msg:
            # db/103: the bid breaks the bank's own product limits. Say which, plainly.
            why = msg.split("BID_OUTSIDE_PRODUCT_LIMITS: ", 1)[1].split("\n")[0]
            raise HTTPException(status_code=422,
                                detail=f"This bid is outside your product limits: {why}.") from e
        if "BID_REFUSED: " in msg:
            # db/111: it stopped being an offer the bank can make while it waited.
            raise HTTPException(status_code=409, detail=msg.split("BID_REFUSED: ", 1)[1].split("\n")[0]) from e
        for refused in ("INTEGRATION_REFUSED: ", "APPROVAL_REFUSED: ", "WORKFLOW_REFUSED: ", "TIERS_REFUSED: ", "DEPARTMENTS_REFUSED: ", "CLIENT_WAIT_REFUSED: ", "WORK_CALENDAR_REFUSED: ", "NET_WORTH_REFUSED: ", "BID_REFUSED: "):
            if refused in msg:
                raise HTTPException(status_code=409, detail=msg.split(refused, 1)[1].split("\n")[0]) from e
        raise HTTPException(status_code=400, detail=describe_error(e)) from e
    return {"result": result.res if result else None}


@router.post("/{action_id}/reject")
def reject_action(
    action_id: str,
    body:   dict    = Body(...),
    conn:   Session = Depends(tenant_conn),
    claims: dict    = Depends(get_claims),
) -> dict:
    """Reject a pending action — caller must hold the module for this action category."""
    note = body.get("note")
    if not note:
        raise HTTPException(status_code=422, detail="A rejection note is required.")
    _check_action_permission(action_id, claims, conn)
    try:
        result = conn.execute(
            text("SELECT institution.reject_action(:aid, :note) AS res"),
            {"aid": action_id, "note": note},
        ).fetchone()
    except Exception as e:
        raise HTTPException(status_code=400, detail=describe_error(e)) from e
    return {"result": result.res if result else None}


@router.post("/{action_id}/execute-update")
def execute_user_update(
    action_id: str,
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    Kept for older portal builds. Since migration 040 the database applies a
    user.update atomically when the checker approves (governance.execute), so
    this only reports the result. It used to apply the change itself in a
    second, browser-driven call, which could be skipped or replayed.
    """
    row = conn.execute(
        text("SELECT category, status, execution_status FROM governance.action WHERE id = :aid"),
        {"aid": action_id},
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Action not found.")
    if row.category != "user.update":
        raise HTTPException(status_code=400, detail="Not a user.update action.")
    if row.status != "approved" or row.execution_status != "executed":
        raise HTTPException(status_code=409, detail="Not executed: the action is not approved.")
    return {"ok": True}


@router.post("/{action_id}/provision-user")
def provision_user_from_action(
    action_id: str,
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    Provision a new institution user after a user.create action is approved: a Keycloak
    login and the institution.member row linking it to the bank, with their departments.
    The person sets their own password from Keycloak's emailed link; nobody sees it.
    """

    # 1. Load the approved action (scoped to caller's institution via tenant_conn)
    row = conn.execute(
        text("""
            SELECT a.id, a.category, a.status, a.institution_id, a.payload
            FROM governance.action a
            WHERE a.id = :aid
        """),
        {"aid": action_id},
    ).fetchone()

    if row is None:
        raise HTTPException(status_code=404, detail="Action not found.")
    if row.category != "user.create":
        raise HTTPException(status_code=400, detail="Action is not a user.create action.")
    if row.status != "approved":
        raise HTTPException(status_code=400, detail=f"Action is not approved (status: {row.status}).")

    payload        = row.payload
    email          = (payload.get("email") or "").strip().lower()
    first_name     = (payload.get("first_name") or "").strip()
    last_name      = (payload.get("last_name") or "").strip()
    full_name      = f"{first_name} {last_name}".strip() or email
    departments    = payload.get("departments") or []
    institution_id = str(row.institution_id)

    if not email:
        raise HTTPException(status_code=400, detail="No email in action payload.")
    if not departments:
        raise HTTPException(status_code=400, detail="No departments in action payload.")

    return _provision_user_keycloak(conn, action_id, email, full_name, institution_id, departments)


def _provision_user_keycloak(conn: Session, action_id: str, email: str, full_name: str,
                             institution_id: str, departments: list[dict]) -> dict:
    """Keycloak mode: the login is a Keycloak user and the new person sets their own
    password from an emailed link. Nobody, the approver included, sees a password.
    Same guard as before: only the approving checker, once (db/043)."""
    me = _my_member_id(conn)
    with service_session() as svc:
        _claim_credential(svc, action_id, "user.create", me)
        other = svc.execute(text("""
            SELECT 1 FROM institution.member
             WHERE lower(email) = :e AND institution_id <> CAST(:iid AS uuid) LIMIT 1
        """), {"e": email, "iid": institution_id}).fetchone()
        if other is not None:
            raise HTTPException(status_code=409, detail="That email is already registered to another institution.")
        try:
            uid, _ = directory(realm_of_institution(svc, institution_id)).create_user(
                email, full_name)
        except IdentityError as e:
            raise HTTPException(status_code=e.status, detail=e.detail) from None
        already = svc.execute(text("""
            SELECT 1 FROM institution.member
             WHERE auth_user_id = CAST(:uid AS uuid) AND institution_id = CAST(:iid AS uuid)
        """), {"uid": uid, "iid": institution_id}).fetchone()
        created = already is None
        if created:
            # No group_id: the database gives the ordinary one (assign_default_member_group). It used
            # to be institution_admin, and since sign-in moved to Keycloak that group is what makes an
            # administrator (core/member_context.py): everyone a bank added was one, whatever it had
            # chosen for them. What they open and do comes from their departments (db/150).
            member = svc.execute(text("""
                INSERT INTO institution.member (institution_id, auth_user_id, email, full_name, role, is_primary_admin, active)
                VALUES (:iid, CAST(:uid AS uuid), :email, :full_name, 'member', false, true) RETURNING id
            """), {"iid": institution_id, "uid": uid, "email": email, "full_name": full_name}).scalar_one()
            try:
                svc.execute(text("SELECT institution.set_departments(CAST(:iid AS uuid), :mid, CAST(:d AS jsonb))"),
                            {"iid": institution_id, "mid": member, "d": json.dumps(departments)})
            except DBAPIError as exc:      # one of them went since: nobody is added half
                raise departments_refusal(exc) from exc
    # Committed. The email goes out after, so it never invites someone who was not added.
    email_sent = _send_setup_email(uid, institution_id, new_user=True)
    return {
        "ok": True, "created": created, "user_id": uid, "email": email, "full_name": full_name,
        "email_sent": email_sent,
        "message": ("We emailed them a link to set their password and authenticator (valid 24 hours)."
                    if email_sent else
                    "The user was added, but the email could not be sent. Re-send it from Members."),
    }


def _send_setup_email(uid: str, institution_id: str, *, new_user: bool) -> bool:
    try:
        directory_for(institution_id).send_setup_email(uid, new_user=new_user)
        return True
    except IdentityError:
        return False


# ─── Credential release: once, only to the approving checker (db/043) ─────────

_CLAIM_CREDENTIAL = text("""
    UPDATE governance.action
       SET credential_released_at = now(),
           execution_status = 'executed', executed_at = now(), updated_at = now()
     WHERE id = :aid
       AND category = :cat
       AND status = 'approved'
       AND checker_id = :me
       AND credential_released_at IS NULL
    RETURNING payload, institution_id
""")


def _my_member_id(conn: Session) -> str:
    row = conn.execute(text("SELECT (institution.current_member_ctx()).member_id AS id")).fetchone()
    if row is None or row.id is None:
        raise HTTPException(status_code=403, detail="Not an active member of this institution.")
    return str(row.id)


def _claim_credential(svc: Session, action_id: str, category: str, me: str):
    """Claim the right to see a temporary password. Same transaction as the
    password write (service_session commits both or neither)."""
    claimed = svc.execute(_CLAIM_CREDENTIAL,
                          {"aid": action_id, "cat": category, "me": me}).fetchone()
    if claimed is None:
        raise HTTPException(
            status_code=409,
            detail="Only the person who approved this can see the password, and only once.",
        )
    return claimed



@router.post("/{action_id}/release-password")
def release_reset_password(
    action_id: str,
    claims: dict = Depends(get_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    After a user.reset_password action is approved, the CHECKER who approved it calls
    this once: Keycloak emails the person a reset link and their sessions end.
    Nobody else, and never twice.
    """
    me = _my_member_id(conn)
    return _release_reset_keycloak(conn, action_id, me, claims)


def _release_reset_keycloak(conn: Session, action_id: str, me: str, claims: dict) -> dict:
    """Keycloak mode: the approved reset emails the person a reset link and ends their
    sessions. Their authenticator stays; nobody sees a password."""
    with service_session() as svc:
        claimed = _claim_credential(svc, action_id, "user.reset_password", me)
        member = svc.execute(
            text("""
                SELECT m.auth_user_id::text AS uid, m.email, m.full_name
                  FROM institution.member m
                 WHERE m.id = CAST(:mid AS uuid) AND m.institution_id = :iid
                   AND m.auth_user_id IS NOT NULL AND NOT m.is_primary_admin
            """),
            {"mid": (claimed.payload or {}).get("member_id"), "iid": claimed.institution_id},
        ).fetchone()
        if member is None:
            raise HTTPException(status_code=404, detail="That user can no longer be reset.")
        svc.execute(
            text("""
                INSERT INTO audit.event (actor_id, actor_type, institution_id, action,
                                         resource_type, outcome, governance_action_id)
                VALUES (CAST(:actor AS uuid), 'member', :iid, 'user.reset_password.released',
                        'member', 'success', CAST(:aid AS uuid))
            """),
            {"actor": claims.get("sub"), "iid": claimed.institution_id, "aid": action_id},
        )
    try:
        directory_for(str(claimed.institution_id)).logout(member.uid)
    except IdentityError:
        pass                     # the link below still forces a new password
    email_sent = _send_setup_email(member.uid, str(claimed.institution_id), new_user=False)
    return {
        "ok": True, "email": member.email, "full_name": member.full_name, "email_sent": email_sent,
        "message": ("We emailed them a link to choose a new password (valid 24 hours). "
                    "They have been signed out everywhere." if email_sent else
                    "The reset was approved and they were signed out, but the email could not be sent. Ask for a new reset."),
    }

