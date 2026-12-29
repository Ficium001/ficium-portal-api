# =============================================================================
# ficium-portal-api — Nav badge counts in one request
#
#   GET /portal/badges
#
# The portal shell shows a count beside each nav item. It used to fetch nine
# full lists (marketplace, bids, active and completed deals, envelopes, two
# pending-action queues, the approval inbox) on every page, several re-polled
# every 30 s, and browsers allow 6 requests per host at a time — so the page
# the user opened waited behind them.
#
# This calls the SAME list functions in-process, on one tenant connection, and
# returns only their counts. The filters, RLS scoping and permission checks are
# therefore identical to the list screens by construction; nothing is
# re-implemented that could drift. A count the caller may not see is null.
# =============================================================================
from __future__ import annotations

from collections.abc import Callable
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..deps import _institution_modules, current_claims, may, tenant_conn
from . import (
    approval_engine,
    approvals,
    deal_tasks,
    esign,
    marketplace,
    pipeline,
    request_chat,
)

log = structlog.get_logger()

router = APIRouter(prefix="/portal", tags=["portal"])


def _count(
    conn: Session, name: str,
    fn: Callable[[], list[dict]], keep: Callable[[dict], bool],
) -> int | None:
    # Savepoint per count: a DB error in one queue would otherwise abort the
    # shared transaction and take every later count down with it.
    sp = conn.begin_nested()
    try:
        rows = fn()
        sp.commit()
    except HTTPException:
        sp.rollback()
        return None  # not licensed / not permitted: same answer the list would give
    except Exception:  # one broken queue must not blank every badge
        sp.rollback()
        log.exception("badge_count_failed", badge=name)
        return None
    return sum(1 for r in rows if keep(r))


@router.get("/badges")
def badges(
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, int | None]:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    has_pipeline = "pipeline" in _institution_modules(str(iid))

    def deals(status: str) -> list[dict]:
        if not has_pipeline:
            raise HTTPException(status_code=403)
        return pipeline.list_pipelines(status=status, claims=claims, conn=conn)

    seen: dict[str, list[dict]] = {}

    def active_deals() -> list[dict]:      # counted twice below, read once
        if "active" not in seen:
            seen["active"] = deals("active")
        return seen["active"]

    def tasks() -> list[dict]:
        if not has_pipeline or not may(claims, "inst:pipeline"):
            raise HTTPException(status_code=403)
        return deal_tasks.my_open_tasks(conn, claims)

    def submitted(r: dict) -> bool:
        return r.get("status") == "submitted"

    def pending(r: dict) -> bool:
        # Only what THIS user may decide: four-eyes bars approving your own, so
        # your own submissions are waiting on someone else, not on you.
        return r.get("action_status") == "pending" and not r.get("is_mine")

    return {
        "open_requests": _count(
            conn, "open_requests",
            lambda: marketplace.list_requests(product_type=None, claims=claims, conn=conn),
            lambda r: True),  # the list already keeps open, in-window requests
        "client_messages": _count(
            conn, "client_messages",
            lambda: request_chat.list_threads(waiting=True, claims=claims, conn=conn),
            lambda r: True),  # threads where the client waits for an answer
        "live_bids": _count(
            conn, "live_bids",
            lambda: marketplace.list_my_bids(status=None, claims=claims, conn=conn),
            submitted),
        "active_deals": _count(conn, "active_deals", active_deals, lambda r: True),
        "awaiting_booking": _count(
            conn, "awaiting_booking", lambda: deals("completed"), lambda r: not r.get("booked")),
        "awaiting_signature": _count(
            conn, "awaiting_signature",
            lambda: esign.list_envelopes(conn=conn, claims=claims),
            lambda r: r.get("status") in ("sent", "partially_signed")),
        "pending_bid_actions": _count(
            conn, "pending_bid_actions",
            lambda: approvals.list_pending_actions(scope="bids", conn=conn, claims=claims),
            pending),
        "pending_internal": _count(
            conn, "pending_internal",
            lambda: approvals.list_pending_actions(scope="internal", conn=conn, claims=claims),
            pending),
        "awaiting_my_vote": _count(
            conn, "awaiting_my_vote",
            lambda: approval_engine.my_inbox(conn=conn, claims=claims),
            lambda r: not r.get("my_vote")),
        "my_tasks": _count(conn, "my_tasks", tasks, lambda r: True),
        # Deals with a step for me to do or to check (db/143), not those that wait for the client.
        "my_steps": _count(
            conn, "my_steps", active_deals,
            lambda r: any(s["for_me"] and not (s["waiting"] or {}).get("client") for s in r["open_stages"])),
    }
