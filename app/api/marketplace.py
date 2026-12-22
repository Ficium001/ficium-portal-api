from __future__ import annotations

import asyncio
import json
import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core.db import service_session
from ..core.live import require_live
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..core.webhooks import dispatch_event
from ..deps import current_claims, tenant_conn

router = APIRouter(prefix="/marketplace", tags=["marketplace"])

def _row(r) -> dict: return dict(r._mapping)

# ── GET /marketplace/requests ─────────────────────────────────────────────────
@router.get("/requests", dependencies=[Depends(require_live)])
async def list_requests(
    product_type: str | None = Query(default=None),
    conn: Session = Depends(tenant_conn),
) -> list[dict]:
    sql = """
        SELECT r.id, r.consumer_ref, r.product_id,
               p.code    AS product_code,
               p.label   AS product_label,
               pf.label  AS product_family_label,
               r.country, r.currency, r.amount, r.term_months,
               r.params, r.metadata, r.status, r.allocation_mode,
               r.bid_window_opens_at, r.bid_window_closes_at,
               r.source, r.created_at,
               r.ficium_risk_tier, r.ficium_score, r.named_bidder_consent,
               -- The list carries the name only; the rest is read when a request is opened (/identity).
               rc.full_name AS client_name, rc.request_id IS NOT NULL AS client_details_shared,
               (SELECT COUNT(*) FROM marketplace.bid b
                WHERE b.request_id = r.id
                  AND b.status NOT IN ('withdrawn','rejected')) AS bid_count,
               (
                 SELECT json_agg(json_build_object(
                   'product_type',   cp.code,
                   'product_label',  cp.label,
                   'amount',         ra.amount
                 ) ORDER BY ra.sort_order)
                 FROM marketplace.request_allocation ra
                 JOIN catalog.product cp ON cp.id = ra.product_id
                 WHERE ra.request_id = r.id
               ) AS allocations
        FROM marketplace.request r
        JOIN catalog.product        p  ON p.id  = r.product_id
        JOIN catalog.product_family pf ON pf.id = p.family_id
        LEFT JOIN marketplace.request_client rc ON rc.request_id = r.id
        WHERE r.status IN ('open', 'bidding')
          AND r.bid_window_closes_at > now()
          AND r.bid_window_opens_at  <= now()
          -- A request this institution declined leaves its queue only (db/035).
          AND NOT EXISTS (SELECT 1 FROM marketplace.request_decline d
                           WHERE d.request_id = r.id
                             AND d.institution_id = (SELECT institution_id FROM institution.current_member_ctx_v2()))
    """
    params: dict = {}
    if product_type:
        sql += " AND p.code = :pt"
        params["pt"] = product_type
    sql += " ORDER BY r.bid_window_closes_at ASC"
    rows = conn.execute(text(sql), params).fetchall()
    # No fallback to the App DB here: marketplace.request (Portal DB) is the
    # single source of truth post Phase-1-sync, and is RLS-scoped by
    # institution + product_scope. A raw App DB fallback previously bypassed
    # both — every open request, every institution, every product, with no
    # filtering at all — and triggered any time a member's scoped query
    # legitimately returned zero rows (e.g. a product-restricted group with
    # no current matches). Removed rather than "fixed to be scoped" so there
    # is exactly one authorization path to maintain, not two that can drift.
    return [_row(r) for r in rows]

# ── GET /marketplace/intelligence ─────────────────────────────────────────────
_DEMAND_SQL = """
    SELECT integration.app_type_for_product(p.code)                       AS product_type,
           count(*)                                                       AS total_requests,
           count(*) FILTER (WHERE r.status IN ('open', 'bidding'))        AS open_requests,
           avg(r.amount)                                                  AS avg_amount,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY r.amount)          AS median_amount,
           avg(r.term_months)                                             AS avg_term_months,
           100.0 * count(*) FILTER (WHERE r.accepted_at IS NOT NULL)
                 / nullif(count(*), 0)                                    AS close_rate_pct
      FROM marketplace.request r
      JOIN catalog.product p ON p.id = r.product_id
     WHERE r.created_at > now() - interval '90 days'
     GROUP BY 1
"""


def _load_intelligence() -> dict:
    from ..core.market_intelligence import shape
    with service_session() as svc:
        built = svc.execute(text("SELECT integration.build_market_intelligence()")).scalar() or {}
        demand = [_row(r) for r in svc.execute(text(_DEMAND_SQL)).fetchall()]
    return shape(built, demand)


@router.get("/intelligence", dependencies=[Depends(require_live)])
async def market_intelligence(
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    Anonymous market aggregates for the Marketplace strip and Analytics.

    The portal used to fetch /api/intelligence from its own origin, which has no API, so the
    strip never rendered. Same numbers the borrower side receives (build_market_intelligence),
    with competitor figures suppressed below MIN_INSTITUTIONS per product. Caller must be a
    member of an institution; the aggregates are computed outside tenant RLS on purpose
    (they span institutions) and carry no institution, request or borrower identifiers.
    """
    if not claims.get("institution_id"):
        raise HTTPException(status_code=403, detail="No institution context.")
    if conn.execute(text("SELECT 1 FROM institution.current_member_ctx_v2()")).fetchone() is None:
        raise HTTPException(status_code=403, detail="Not a member of an institution.")
    return await asyncio.to_thread(_load_intelligence)


# ── GET /marketplace/my-bids ──────────────────────────────────────────────────
@router.get("/my-bids")
async def list_my_bids(
    status: str | None = Query(default=None),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> list[dict]:
    if claims.get("user_role") in INSTITUTION_ADMIN_ROLES:
        return []
    # identity_disclosed: the borrower's identity reached this bank before acceptance (db/107;
    # identity_disclosure is RLS-scoped to the caller's bank).
    sql = (
        "SELECT mb.*, EXISTS (SELECT 1 FROM marketplace.identity_disclosure d"
        " WHERE d.request_id = mb.request_id) OR EXISTS (SELECT 1 FROM marketplace.request_client c"
        " WHERE c.request_id = mb.request_id) AS identity_disclosed"
        " FROM marketplace.my_bids mb"
    )
    params: dict = {}
    if status:
        sql += " WHERE mb.status = :st"
        params["st"] = status
    sql += " ORDER BY mb.submitted_at DESC"
    return [_row(r) for r in conn.execute(text(sql), params).fetchall()]

# ── POST /marketplace/bids ────────────────────────────────────────────────────
@router.post("/bids", dependencies=[Depends(require_live)])
async def submit_bid(
    body: dict = Body(...),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    Submit a bid FOR APPROVAL. Bids are platform-locked to four-eyes
    (governance.four_eyes_catalog: bid.submit), so this always queues for a
    checker; the bid reaches the borrower only when a second person approves.
    Until 2026-10-19 this endpoint inserted a live bid in one step, bypassing
    four-eyes (the portal UI never used it; any portal user could).
    """
    required = {"request_id", "rate", "rate_type", "amount_offered", "term_months"}
    missing = required - set(body.keys())
    if missing:
        raise HTTPException(status_code=422, detail=f"Missing fields: {missing}")
    if not claims.get("institution_id"):
        raise HTTPException(status_code=403, detail="No institution context.")

    req = conn.execute(
        text("SELECT status FROM marketplace.request WHERE id = CAST(:rid AS uuid)"),
        {"rid": body["request_id"]},
    ).fetchone()
    if req is None:
        raise HTTPException(status_code=404, detail="Request not found.")
    if req.status != "bidding":
        raise HTTPException(status_code=409, detail="This request is not open for bids.")

    payload = {k: body[k] for k in (*sorted(required), "conditions", "allocations") if k in body}
    payload["submitted_via"] = "portal"
    row = conn.execute(
        text("""
            SELECT institution.submit_for_approval(
              'bid.submit', 'request', CAST(:rid AS uuid), CAST(:p AS jsonb)) AS id
        """),
        {"rid": body["request_id"], "p": json.dumps(payload, default=str)},
    ).fetchone()
    conn.commit()
    return {"status": "pending_approval", "action_id": str(row.id) if row else None}

# ── GET /marketplace/bids/{bid_id} ───────────────────────────────────────────
@router.get("/bids/{bid_id}")
async def get_bid(bid_id: str, conn: Session = Depends(tenant_conn)) -> dict:
    row = conn.execute(text("SELECT * FROM marketplace.my_bids WHERE id = :id"), {"id": bid_id}).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Bid not found.")
    return _row(row)

# ── POST /marketplace/bids/{bid_id}/withdraw ─────────────────────────────────
WITHDRAWABLE_BID_STATUSES = frozenset({"draft", "submitted", "under_review"})
WITHDRAW_REASON_MAX = 500


@router.post("/bids/{bid_id}/withdraw")
async def withdraw_bid(
    bid_id: str,
    body: dict = Body(default={}),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    Withdraw an offer this institution no longer stands behind.

    Goes through governance as `bid.withdraw` (four-eyes on by default, switchable in Setup >
    Controls), so with four-eyes on a second person approves before the borrower is told.
    Only an unresolved bid can be withdrawn; the table trigger from db/061 enforces it again at
    execution, so a bid accepted while its withdrawal waited for a checker stays accepted.
    The borrower receives bid.withdrawn through the contract outbox (db/018 trigger).
    """
    if not claims.get("institution_id"):
        raise HTTPException(status_code=403, detail="No institution context.")
    try:
        uuid.UUID(bid_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Bid not found.") from exc
    reason = str(body.get("reason") or "").strip()
    if not reason:
        raise HTTPException(status_code=422, detail="Give a reason for withdrawing this offer.")
    if len(reason) > WITHDRAW_REASON_MAX:
        raise HTTPException(status_code=422, detail=f"Reason too long (max {WITHDRAW_REASON_MAX} characters).")

    # RLS-scoped: only this institution's own bids are visible.
    bid = conn.execute(
        text("SELECT status FROM marketplace.my_bids WHERE id = CAST(:id AS uuid)"), {"id": bid_id},
    ).fetchone()
    if bid is None:
        raise HTTPException(status_code=404, detail="Bid not found.")
    if bid.status not in WITHDRAWABLE_BID_STATUSES:
        raise HTTPException(status_code=409, detail=f"This offer is {bid.status} and can no longer be withdrawn.")

    pending = conn.execute(
        text("""
            SELECT 1 FROM governance.action
             WHERE resource_id = CAST(:id AS uuid) AND category = 'bid.withdraw' AND status = 'pending'
             LIMIT 1
        """),
        {"id": bid_id},
    ).fetchone()
    if pending is not None:
        raise HTTPException(status_code=409, detail="A withdrawal of this offer is already waiting for approval.")

    try:
        row = conn.execute(
            text("""
                SELECT institution.submit_for_approval(
                  'bid.withdraw', 'bid', CAST(:id AS uuid), CAST(:p AS jsonb)) AS id
            """),
            {"id": bid_id, "p": json.dumps({"bid_id": bid_id, "reason": reason})},
        ).fetchone()
    except DBAPIError as exc:
        if "BID_NOT_WITHDRAWABLE" in str(getattr(exc, "orig", exc)):
            conn.rollback()
            raise HTTPException(status_code=409, detail="This offer can no longer be withdrawn.") from exc
        raise
    if row is None or row.id is None:
        raise HTTPException(status_code=500, detail="The withdrawal could not be recorded.")

    # With four-eyes switched off, governance.submit has already executed it (single control, audited).
    state = conn.execute(
        text("SELECT status, control FROM governance.action WHERE id = :aid"), {"aid": row.id},
    ).fetchone()
    conn.commit()
    executed = state is not None and state.control == "single" and state.status == "approved"
    return {"action_id": str(row.id), "status": "withdrawn" if executed else "pending_approval"}


@router.get("/bids/{bid_id}/reveal")
async def get_bid_reveal(
    bid_id: str,
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    Phase 2 borrower identity for an accepted bid.

    This is the endpoint InstitutionBids.tsx's BorrowerRevealPanel has always
    called — it never existed, so the panel's query 404'd and, since the
    component treats "no data" as "nothing to show" (`if (!reveal) return
    null`), every accepted bid silently rendered without its reveal section.
    No error was visible anywhere; this is the fix.

    marketplace.bid_acceptance is written once, at acceptance time, by
    accept_bid() (see db/004_accept_bid_reveal.sql) — the same row
    pipeline.py already reads for a pipeline's Phase 2 reveal. This is the
    per-bid equivalent for a caller who only has a bid id, not a pipeline id.
    """
    institution_id = claims.get("institution_id")
    if not institution_id:
        raise HTTPException(status_code=403, detail="No institution context.")

    row = conn.execute(
        text("""
            SELECT full_name, email, phone, address, date_of_birth,
                   document_number, revealed_at
            FROM marketplace.bid_acceptance
            WHERE bid_id = :bid_id AND institution_id = :iid
        """),
        {"bid_id": bid_id, "iid": institution_id},
    ).fetchone()

    if row is None:
        # Distinguish "not accepted yet" from "not your bid" no further than the
        # existing get_bid() above does — same 404 shape either way.
        raise HTTPException(status_code=404, detail="No reveal available for this bid.")

    return _row(row)


# ── GET /marketplace/requests/{request_id}/identity ─────────────────────────
@router.get("/requests/{request_id}/identity")
async def get_disclosed_identity(
    request_id: str,
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    What this bank may know about the client before acceptance: the items every bank sees from
    posting (request_client, db/113) and those sent to it because it bid with its name
    (identity_disclosure, db/107). Which items, and when, is set by Ficium and agreed to by the
    client; a missing item is null. RLS limits both to what the caller may see; 404 when none.
    """
    if not claims.get("institution_id"):
        raise HTTPException(status_code=403, detail="No institution context.")
    try:
        uuid.UUID(request_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="No identity disclosed for this request.") from None
    row = conn.execute(
        text("""
            SELECT r.id AS request_id, d.bid_id,
                   coalesce(d.full_name, c.full_name) AS full_name, coalesce(d.email, c.email) AS email,
                   coalesce(d.phone, c.phone) AS phone, coalesce(d.address, c.address) AS address,
                   coalesce(d.date_of_birth, c.date_of_birth) AS date_of_birth,
                   coalesce(d.document_number, c.document_number) AS document_number,
                   coalesce(d.disclosed_at, c.received_at) AS disclosed_at
              FROM (SELECT CAST(:rid AS uuid) AS id) r
              LEFT JOIN marketplace.identity_disclosure d
                ON d.request_id = r.id AND d.institution_id = CAST(:iid AS uuid)
              LEFT JOIN marketplace.request_client c ON c.request_id = r.id
             WHERE d.request_id IS NOT NULL OR c.request_id IS NOT NULL
        """),
        {"rid": request_id, "iid": claims["institution_id"]},
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="No identity disclosed for this request.")
    return _row(row)


# ── POST /marketplace/requests/{request_id}/reject ──────────────────────────
@router.post("/requests/{request_id}/reject", dependencies=[Depends(require_live)])
async def reject_request(
    request_id: str,
    body: dict = Body(default={}),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """
    This institution declines a request (distinct from simply not bidding).

    Per institution (db/035): the request leaves this institution's queue only and stays open
    to every other one; an institution with a live bid must withdraw it instead. The borrower
    gets an anonymous request.declined event (contract 1.8.0). This used to write straight into
    the borrower database (public.reject_request), which closed the borrower's request and
    cancelled it for every institution on the first decline.
    """
    inst_id = claims.get("institution_id")
    if not inst_id:
        raise HTTPException(status_code=403, detail="No institution context.")
    reason = (body.get("reason") or "").strip() or None
    if reason and len(reason) > 500:
        raise HTTPException(status_code=422, detail="Reason too long (max 500 chars).")

    # RLS-scoped visibility: only a request this institution can see can be declined.
    if conn.execute(text("SELECT 1 FROM marketplace.request WHERE id = CAST(:rid AS uuid)"),
                    {"rid": request_id}).fetchone() is None:
        raise HTTPException(status_code=404, detail="Request not found.")

    errors = {
        "DECLINE_NOT_FOUND": (404, "Request not found."),
        "DECLINE_NOT_OPEN": (409, "This request is no longer open."),
        "DECLINE_HAS_BID": (409, "You have an offer on this request. Withdraw it instead."),
        "DECLINE_ALREADY": (409, "You already declined this request."),
        "DECLINE_REASON_TOO_LONG": (422, "Reason too long (max 500 chars)."),
    }
    try:
        with service_session() as svc:
            svc.execute(
                text("SELECT marketplace.decline_request(CAST(:rid AS uuid), CAST(:iid AS uuid), "
                     "CAST(:actor AS uuid), :reason)"),
                {"rid": request_id, "iid": inst_id, "actor": claims.get("sub"), "reason": reason},
            )
            svc.execute(
                text("""
                    INSERT INTO audit.event
                        (id, occurred_at, actor_id, actor_type, actor_email, actor_role,
                         institution_id, action, resource_type, resource_id, outcome, metadata)
                    VALUES
                        (gen_random_uuid(), now(), CAST(:actor_id AS uuid), 'member', :actor_email, :actor_role,
                         CAST(:inst_id AS uuid), 'request.decline', 'marketplace_request', CAST(:rid AS uuid),
                         'success', jsonb_build_object('reason', CAST(:reason AS text)))
                """),
                {"actor_id": claims.get("sub"), "actor_email": claims.get("email"),
                 "actor_role": claims.get("user_role"), "inst_id": inst_id, "rid": request_id,
                 "reason": reason},
            )
    except DBAPIError as exc:
        msg = str(getattr(exc, "orig", exc))
        hit = next((v for k, v in errors.items() if k in msg), None)
        if hit:
            raise HTTPException(status_code=hit[0], detail=hit[1]) from exc
        raise

    asyncio.create_task(dispatch_event(str(inst_id), "request.rejected", {
        "request_id": request_id,
        "reason": reason,
    }))
    return {"ok": True, "request_id": request_id, "status": "declined"}

# ── Closing expired bid windows (maintenance loop only) ──────────────────────
# Stable id for the transaction-scoped advisory lock: only one caller (any replica, the scheduler
# or this endpoint) closes windows at a time.
_CLOSE_EXPIRED_LOCK_KEY = 7240011


def close_expired_once() -> dict[str, int]:
    """Close every bid window that has passed. Blocking; call via asyncio.to_thread.

    Semantics are those of marketplace.close_expired_windows() (a set-returning function):
      * with active bids  -> request becomes 'closed'  (bids stay alive for the borrower to choose)
      * no active bids    -> request becomes 'expired'
    Nothing is rejected here, so no bid.rejected webhook is sent. (The previous version pre-selected
    bids on requests with status 'open' - a status the portal never uses - so its bid.rejected loop never
    fired; "fixing" that filter to 'bidding' would have sent FALSE rejections for bids that stay alive.)
    """
    with service_session() as conn:
        got = conn.execute(
            text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": _CLOSE_EXPIRED_LOCK_KEY}
        ).scalar()
        if not got:
            return {"closed": 0, "expired": 0, "skipped": 1}
        rows = conn.execute(
            text("SELECT request_id, new_status FROM marketplace.close_expired_windows()")
        ).fetchall()
    return {
        "closed": sum(1 for r in rows if r.new_status == "closed"),
        "expired": sum(1 for r in rows if r.new_status == "expired"),
        "skipped": 0,
    }


# (removed) POST /marketplace/close-expired: a manual trigger guarded by the secret shared with
# the borrower app. The maintenance loop (app/maintenance.py) closes windows on its own.


# ── POST /marketplace/sync-requests ──────────────────────────────────────────
# Phase 1 helpers ─────────────────────────────────────────────────────────────


# (removed) POST /marketplace/sync-requests and GET /marketplace/sync-health, with the phase1
# builders they used. The portal read borrower requests straight out of the App DB. Requests now
# arrive only as contract events (request.published / request.status_changed), applied live by
# integration.apply_request_live (db/034). Phase 1 is built on the borrower side; the contract's
# phase1 schema has no employer field, so that rule is enforced at the boundary.
