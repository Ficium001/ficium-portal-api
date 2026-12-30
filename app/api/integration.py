"""POST /integration/v1/events — the institution side's only inbound channel
from the borrower app. Contract v1 (ficium-integration).

Order of checks: integration configured -> signature (B2I keys) -> envelope
valid -> sent by the borrower side -> we have a handler for this type ->
inbox dedupe/ordering and handler run in ONE transaction.

A type with no handler yet returns 501 WITHOUT being recorded, so the sender
keeps retrying and nothing is silently dropped while the migration is under way.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import ficium_contract as fc
import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core import autobid_engine
from ..core.config import settings
from ..core.db import service_session
from ..core.test_requests import announce

log = structlog.get_logger()
router = APIRouter(prefix="/integration/v1", tags=["integration"])

Handler = Callable[[Session, dict[str, Any]], bool | None]  # True: a new request (notify institutions)


def _handle_ping(session: Session, envelope: dict[str, Any]) -> None:
    log.info("integration_ping_received", event_id=envelope["id"], sequence=envelope["sequence"])


def _live(session: Session, envelope: dict[str, Any]) -> bool:
    """Apply the shadow to the live marketplace (db/034). True when the request is new."""
    return bool(session.execute(
        text("SELECT integration.apply_request_live(CAST(:r AS uuid))"),
        {"r": envelope["aggregate_id"]},
    ).scalar_one())


def _handle_request_published(session: Session, envelope: dict[str, Any]) -> bool:
    """A borrower request, new or changed: shadow first, then the live marketplace."""
    left_out = _left_out(session, envelope["aggregate_id"])
    session.execute(
        text("SELECT integration.apply_request_published(CAST(:e AS jsonb))"),
        {"e": json.dumps(envelope)},
    )
    is_new = _live(session, envelope)
    # Contract 1.11.0: did the borrower agree to be named to banks that bid with their name?
    # Absent means no. Set on every publish, so withdrawing consent before bids arrive sticks.
    session.execute(
        text("UPDATE marketplace.request SET named_bidder_consent = :c "
             "WHERE id = CAST(:r AS uuid)"),
        {"c": envelope["data"].get("named_bidder_consent") is True, "r": envelope["aggregate_id"]},
    )
    # Contract 1.13.0: the items Ficium lets banks see from posting and the client agreed to.
    # Absent means anonymous; what was here is replaced either way.
    session.execute(
        text("SELECT marketplace.set_request_client(CAST(:r AS uuid), CAST(:d AS jsonb))"),
        {"r": envelope["aggregate_id"], "d": json.dumps(envelope["data"].get("client_details") or {})},
    )
    if not is_new and (let_in := left_out - _left_out(session, envelope["aggregate_id"])):
        # The client changed their mind about a bank: to that bank the request is new.
        announce(session, envelope["aggregate_id"], only=sorted(let_in))
    return is_new


def _left_out(session: Session, request_id: str) -> set[str]:
    """The banks the client keeps the request from (contract 1.21.0, db/149)."""
    return {str(i) for i in session.execute(
        text("SELECT unnest(excluded_institutions) FROM integration.request_shadow WHERE request_id = CAST(:r AS uuid)"),
        {"r": request_id}).scalars()}


def _handle_identity_disclosed(session: Session, envelope: dict[str, Any]) -> None:
    """A borrower's identity for ONE bank that bid with its name (contract 1.11.0). Stored only
    if the borrower consented and that bank holds a named bid on the request (db/107);
    otherwise refused, logged, nothing stored."""
    outcome = str(session.execute(
        text("SELECT integration.apply_identity_disclosed(CAST(:e AS jsonb))"),
        {"e": json.dumps(envelope)},
    ).scalar_one())
    if outcome != "stored":
        log.warning("identity_disclosed_refused", event_id=envelope.get("id"), outcome=outcome)


def _handle_request_status_changed(session: Session, envelope: dict[str, Any]) -> bool:
    session.execute(
        text("SELECT integration.apply_request_status_changed(CAST(:e AS jsonb))"),
        {"e": json.dumps(envelope)},
    )
    _live(session, envelope)
    d = envelope["data"]
    if d.get("status") == "accepted" and d.get("reason") == "settled":
        # Another bank's yes, from a database we cannot see (db/137).
        session.execute(text("SELECT marketplace.another_offer_won(CAST(:r AS uuid))"), {"r": d["request_id"]})
    return False


def _handle_chat_message(session: Session, envelope: dict[str, Any]) -> None:
    """A borrower's chat message (contract 1.9.1). A structured one must have exactly the body the
    contract gives it; anything else is dropped (logged), not stored. Storing it also tells the
    bank (one unread notification per thread, db/112)."""
    d = envelope["data"]
    if d.get("sender_side") != "borrower":
        log.warning("chat_message_wrong_side", event_id=envelope.get("id"))
        return
    if d.get("template_code"):
        try:
            matches = fc.chat_body_matches(d["template_code"], d.get("params") or {}, "borrower", d.get("body") or "")
        except fc.ContractError as exc:
            log.warning("chat_message_bad_template", event_id=envelope.get("id"), error=str(exc))
            return
        if not matches:
            log.warning("chat_message_body_mismatch", event_id=envelope.get("id"))
            return
    session.execute(text("SELECT integration.apply_chat_message(CAST(:e AS jsonb))"), {"e": json.dumps(envelope)})


def _handle_acceptance_client_update(session: Session, envelope: dict[str, Any]) -> None:
    """After accepting: the client changed their mind, did not sign, or says whether the money
    arrived (contract 1.15.0, db/133)."""
    d = envelope["data"]
    outcome = str(session.execute(
        text("SELECT marketplace.client_update(CAST(:b AS uuid), CAST(:r AS uuid), :o, :a, CAST(:t AS timestamptz))"),
        {"b": d["bid_id"], "r": d["request_id"], "o": d["outcome"], "a": d.get("amount"), "t": d["reported_at"]},
    ).scalar_one())
    if outcome != "stored":
        log.warning("client_update_not_applied", event_id=envelope.get("id"), outcome=outcome)


HANDLERS: dict[str, Handler] = {
    "ping": _handle_ping,
    "request.published": _handle_request_published,
    "request.status_changed": _handle_request_status_changed,
    "chat.message": _handle_chat_message,
    "request.identity_disclosed": _handle_identity_disclosed,
    "acceptance.client_update": _handle_acceptance_client_update,
}


def _record_and_apply(envelope: dict[str, Any]) -> tuple[str, bool]:
    """(inbox outcome, request is new). Commits when the session closes."""
    is_new = False
    with service_session() as s:
        outcome = str(
            s.execute(
                text("SELECT integration.record_inbox(:i, :t, :s, :a, :q)"),
                {
                    "i": envelope["id"],
                    "t": envelope["type"],
                    "s": envelope["source"],
                    "a": envelope["aggregate_id"],
                    "q": envelope["sequence"],
                },
            ).scalar_one()
        )
        if outcome == "apply":
            is_new = bool(HANDLERS[envelope["type"]](s, envelope))
            if is_new:
                announce(s, envelope["aggregate_id"])
    return outcome, is_new


def _err(status: int, code: str, detail: str = "") -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code, "detail": detail})


@router.post("/events", response_model=None)
async def receive_event(request: Request) -> JSONResponse:
    keys = settings.integration_inbound_keys
    if not keys:
        return _err(503, "integration_disabled")
    raw = await request.body()
    try:
        fc.verify(request.headers.get(fc.SIGNATURE_HEADER, ""), raw, keys)
    except fc.ContractError as e:
        log.warning("integration_bad_signature", reason=str(e))
        return _err(401, "bad_signature")
    try:
        envelope = json.loads(raw)
        fc.validate_event(envelope)
    except (ValueError, fc.ContractError) as e:
        return _err(422, "contract_violation", str(e)[:500])
    if envelope["source"] != "borrower":
        return _err(403, "wrong_source")
    if envelope["type"] not in HANDLERS:
        return _err(501, "not_handled_yet", envelope["type"])
    outcome, is_new = await asyncio.to_thread(_record_and_apply, envelope)
    if is_new:
        # Banks that switched autobid on decide now (in the background; the sweep catches misses).
        autobid_engine.schedule(envelope["aggregate_id"])
    return JSONResponse(status_code=200, content={"status": outcome, "id": envelope["id"]})
