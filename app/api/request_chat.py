# =============================================================================
# Request chat — institution side
#
# Per-lender threads through the contract only (1.9.1, 1.12):
#
#   - Threads live in marketplace.request_message (db/036), this side's copy.
#     Client messages arrive as chat.message events (integration.py); ours leave
#     as chat.message events from marketplace.send_institution_message().
#   - Templates come from the contract (ficium_contract.chat_templates), only the
#     ones that fit the request's product, and bodies are rendered with its
#     renderer, the same one the client side uses.
#   - The rules come from this side's own data (marketplace.chat_thread_state,
#     db/112): a thread is open while the bank has a live offer, and for good once
#     that offer is accepted; free text only once it is accepted.
#
# Who may do what:
#   - Read: Marketplace access (inst:marketplace) and the request inside the
#     member's product scope, like the offers themselves.
#   - Write: the same, and not a viewer. What a bank tells a client about a rate or
#     a fee binds it as much as an offer does, so it takes the access an offer takes.
#
# Invariants kept:
#   1. Thread isolation: every query filters on the CALLER's institution_id
#      from the JWT, never a client-supplied value.
#   2. No person's identity crosses: chat.message carries no staff or client id.
#      Which colleague wrote is shown on this side only.
# =============================================================================
from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import ficium_contract as fc
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core.db import service_session
from ..core.live import require_live
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, tenant_conn

router = APIRouter(prefix="/marketplace", tags=["marketplace"])

MODULE_KEY = "inst:marketplace"
MAX_BODY_LEN = 2000
_ERRORS = {
    "CHAT_REQUEST_NOT_FOUND": (404, "Request not found."),
    "CHAT_CLOSED": (409, "This conversation is closed: the client accepted another bank's offer."),
    "CHAT_OFFER_ENDED": (409, "This conversation is closed: your offer is no longer live."),
    "CHAT_NO_OFFER": (409, "You can message this client once your offer is live."),
    "CHAT_FREE_TEXT_NOT_ALLOWED": (409, "Free text opens once the client accepts your offer."),
}


def _institution_id(claims: dict) -> str:
    inst_id = claims.get("institution_id")
    if not inst_id:
        raise HTTPException(status_code=403, detail="No institution context.")
    return str(inst_id)


def _require_module(claims: dict) -> None:
    if claims.get("user_role") in INSTITUTION_ADMIN_ROLES or MODULE_KEY in (claims.get("module_permissions") or []):
        return
    raise HTTPException(status_code=403, detail="Client messages need access to Marketplace.")


def _shown(m: Any, claims: dict) -> dict:
    """A message as this bank sees it: which colleague wrote it, never anyone's id."""
    row = m._mapping if hasattr(m, "_mapping") else m
    ours = row["sender_side"] == "institution"
    if not ours:
        label = "Client"
    elif str(row["member_id"]) == str(claims.get("sub")):
        label = "You"
    else:
        label = row["sender_name"] or "Your bank"
    return {
        "id": str(row["id"]),
        "request_id": str(row["request_id"]),
        "sender_type": "institution" if ours else "client",
        "sender_label": label,
        "body": row["body"],
        "kind": row["kind"],
        "template_code": row["template_code"],
        "params": row["params"],
        "created_at": row["created_at"],
    }


def _member(conn: Session, request_id: str) -> tuple[bool, bool]:
    """(may write, this bank has an offer the member may see). Under the member's own RLS."""
    row = conn.execute(
        text("""
            SELECT coalesce(ctx.member_role, '') <> 'viewer' AS writes,
                   EXISTS (SELECT 1 FROM marketplace.bid b WHERE b.request_id = CAST(:r AS uuid)) AS in_scope
              FROM institution.current_member_ctx_v2() ctx
        """),
        {"r": request_id},
    ).first()
    return (bool(row.writes), bool(row.in_scope)) if row else (False, False)


def _state(svc: Any, request_id: str, institution_id: str) -> Any:
    return svc.execute(
        text("""
            SELECT s.is_open, s.is_winner, s.closed_reason,
                   (SELECT r.currency::text FROM marketplace.request r WHERE r.id = CAST(:r AS uuid)) AS currency,
                   EXISTS (SELECT 1 FROM marketplace.identity_disclosure d
                            WHERE d.request_id = CAST(:r AS uuid) AND d.institution_id = CAST(:i AS uuid))
                   OR EXISTS (SELECT 1 FROM marketplace.request r
                               WHERE r.id = CAST(:r AS uuid) AND r.client_name IS NOT NULL) AS disclosed
              FROM marketplace.chat_thread_state(CAST(:r AS uuid), CAST(:i AS uuid)) s
        """),
        {"r": request_id, "i": institution_id},
    ).one()


@router.get("/messages")
async def list_threads(
    waiting: bool = Query(default=False),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> list[dict]:
    """The bank's conversations: the ones waiting for an answer first, longest wait first,
    then the most recent. waiting=true returns only those waiting."""
    _institution_id(claims)
    _require_module(claims)
    rows = conn.execute(text("SELECT * FROM marketplace.my_chat_threads(:w)"), {"w": waiting}).mappings().all()
    return [{**r, "request_id": str(r["request_id"])} for r in rows]


@router.get("/requests/message-templates")
async def list_message_templates(
    request_id: UUID | None = Query(default=None),
    claims: dict = Depends(current_claims),
) -> list[dict]:
    """Structured messages this bank may send (from the contract). With request_id, only the
    ones that make sense for that request's product."""
    _institution_id(claims)
    _require_module(claims)
    product: str | None = None
    if request_id:
        with service_session() as svc:
            product = svc.execute(
                text("""SELECT integration.app_type_for_product(p.code)
                          FROM marketplace.request r JOIN catalog.product p ON p.id = r.product_id
                         WHERE r.id = CAST(:r AS uuid)"""),
                {"r": str(request_id)},
            ).scalar()
    return [{k: t[k] for k in ("code", "label", "body_template", "params_schema", "sort_order")}
            for t in fc.chat_templates("institution", product)]


@router.get("/requests/{request_id}/messages")
async def list_messages(
    request_id: UUID,
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """This bank's thread on one request, and whether the caller may write in it."""
    inst_id, rid = _institution_id(claims), str(request_id)
    _require_module(claims)
    writes, in_scope = _member(conn, rid)
    with service_session() as svc:
        st = _state(svc, rid, inst_id)
        if not in_scope and st.closed_reason not in ("no_offer", "other_accepted"):
            raise HTTPException(status_code=404, detail="Request not found.")  # outside the member's products
        rows = svc.execute(
            text("""
                SELECT m.id, m.request_id, m.sender_side, m.body, m.kind, m.template_code, m.params, m.created_at,
                       m.member_id, coalesce(nullif(btrim(mb.full_name), ''), mb.email) AS sender_name
                  FROM marketplace.request_message m
                  LEFT JOIN institution.member mb
                    ON mb.auth_user_id = m.member_id AND mb.institution_id = m.institution_id
                 WHERE m.request_id = CAST(:rid AS uuid) AND m.institution_id = CAST(:iid AS uuid)
                 ORDER BY m.created_at, m.id
            """),
            {"rid": rid, "iid": inst_id},
        ).fetchall() if in_scope else []
    return {
        "messages": [_shown(r, claims) for r in rows],
        "is_open": bool(st.is_open),
        "is_winner": bool(st.is_winner),
        "closed_reason": st.closed_reason,
        "can_send": bool(st.is_open and writes),
        "can_send_free_text": bool(st.is_open and st.is_winner and writes),
        # The bank knows who the client is (anonymity off, named offer with the client's consent,
        # or accepted): the screens must not call the client anonymous.
        "knows_client": bool(st.is_winner or st.disclosed),
        "currency": st.currency,
    }


@router.post("/requests/{request_id}/messages", status_code=201, dependencies=[Depends(require_live)])
async def send_message(
    request_id: UUID,
    body: dict = Body(...),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict:
    """Post a message onto this bank's thread.

    institution_id and the member's id come from the JWT, never the body. Structured
    messages are rendered with the contract renderer (what the client side re-renders
    and checks); when a thread is open is decided in send_institution_message.
    """
    inst_id, rid = _institution_id(claims), str(request_id)
    _require_module(claims)
    sub = claims.get("sub")
    if not sub:
        raise HTTPException(status_code=403, detail="No member context.")

    kind = (body.get("kind") or "structured").strip()
    if kind not in ("structured", "free"):
        raise HTTPException(status_code=422, detail="kind must be 'structured' or 'free'.")

    template_code: str | None = body.get("template_code")
    params: dict = body.get("params") or {}
    if kind == "structured":
        if not template_code:
            raise HTTPException(status_code=422, detail="template_code is required for a structured message.")
        try:
            text_body, params = fc.render_chat_message(template_code, params, "institution")
        except fc.ContractError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    else:
        text_body = (body.get("body") or "").strip()
        if not text_body:
            raise HTTPException(status_code=422, detail="body is required for a free-text message.")
        if len(text_body) > MAX_BODY_LEN:
            raise HTTPException(status_code=422, detail=f"body too long (max {MAX_BODY_LEN} chars).")
        template_code, params = None, {}

    writes, in_scope = _member(conn, rid)
    if not writes:
        raise HTTPException(status_code=403, detail="Your role can read client messages but not send them.")
    try:
        with service_session() as svc:
            if not in_scope and _state(svc, rid, inst_id).closed_reason not in ("no_offer", "other_accepted"):
                raise HTTPException(status_code=404, detail="Request not found.")  # outside the member's products
            row = svc.execute(
                text("""
                    SELECT id, request_id, sender_side, body, kind, template_code, params, created_at, member_id,
                           NULL::text AS sender_name
                      FROM marketplace.send_institution_message(
                        CAST(:rid AS uuid), CAST(:iid AS uuid), CAST(:mid AS uuid),
                        :tpl, CAST(:params AS jsonb), :body)
                """),
                {"rid": rid, "iid": inst_id, "mid": str(sub),
                 "tpl": template_code, "params": json.dumps(params), "body": text_body},
            ).one()
    except DBAPIError as exc:
        msg = str(getattr(exc, "orig", exc))
        hit = next((v for k, v in _ERRORS.items() if k in msg), None)
        if hit:
            raise HTTPException(status_code=hit[0], detail=hit[1]) from exc
        raise
    return _shown(row, claims)
