"""Emails to bank staff about clients, new requests (db/135) and the steps of deals (db/143).

The database decides who gets what and when; this writes the words and sends. No client detail,
rate or amount is ever in an email: it says that something happened and links to the portal.
"""

from __future__ import annotations

import asyncio
import html
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import text

from . import realms
from .db import service_session
from .mail import EmailNotSent, send_email

log = structlog.get_logger()

_ZONE = ZoneInfo("Indian/Mauritius")


def _day(at: datetime | None) -> str:
    """Mon 11 Jan, as the client sees it."""
    if at is None:
        return ""
    d = at.astimezone(_ZONE)
    return f"{d:%a} {d.day} {d:%b}"


def compose(e: dict[str, Any]) -> tuple[str, list[str], str, str]:
    """Subject, sentences, button and the portal page it opens."""
    due, product = _day(e["answer_due_at"]), (e["product"] or "loan").lower()
    offer = f"/bids/{e['bid_id']}" if e["bid_id"] else "/bids"
    by = f" by {due}" if due else ""
    match e["alert"]:
        case "accepted":
            return (
                f"A client accepted your offer: answer{by}"
                if due
                else "A client accepted your offer",
                [
                    f"A client accepted your offer for a {product}.",
                    f"Say whether you will lend{by}. If we hear nothing by then, "
                    "the client can take another offer.",
                ],
                "Answer the client",
                offer,
            )
        case "answer_due":
            return (
                "Answer your client by tomorrow",
                [
                    f"A client who accepted your offer for a {product} is waiting to hear "
                    f"whether you will lend. Your answer is due{by}."
                ],
                "Answer the client",
                offer,
            )
        case "answer_late":
            return (
                "Your answer to a client is late",
                [
                    f"A client accepted your offer for a {product}, and your answer was due{by}. "
                    "We have told the client, who can now take another offer."
                ],
                "Answer the client",
                offer,
            )
        case "client_update":
            return (
                "News from a client who accepted your offer",
                [f"A client told you something about your offer for a {product}."],
                "See what they said",
                offer,
            )
        case "new_request":
            return (
                f"New request: {product}",
                [f"A client asked for a {product}, and your bank can make an offer."],
                "See the request",
                "/marketplace",
            )
        case "step_given":
            return (
                f"A step for you: {product}",
                [f"A deal for a {product} has reached your department, and a step is yours."],
                "See your steps",
                "/tasks",
            )
        case "step_to_check":
            return (
                f"A step to check: {product}",
                [f"A colleague finished a step of a deal for a {product}. It has to be checked."],
                "See what to check",
                "/tasks",
            )
        case "step_back":
            return (
                f"Sent back to you: {product}",
                [
                    f"A step of a deal for a {product} was sent back, with the reason. "
                    "It has to be done again."
                ],
                "See your steps",
                "/tasks",
            )
        case "client_done":
            return (
                f"A client sent everything: {product}",
                [f"A client sent the last paper you need for a {product}. It has to be checked."],
                "See your steps",
                "/tasks",
            )
        case "client_slow":
            return (
                f"A client is slow: {product}",
                [f"A deal for a {product} has waited for papers from the client for some days."],
                "See your steps",
                "/tasks",
            )
        case "step_late":
            return (
                f"A step is late: {product}",
                [f"A step of a deal for a {product} is past its time. You have it, or lead it."],
                "See the deals",
                "/deals",
            )
        case _:
            n = e["how_many"] or 0
            some = "1 new request" if n == 1 else f"{n} new requests"
            return (
                f"{some} you can bid on",
                [f"There {'is' if n == 1 else 'are'} {some} your bank can make an offer on."],
                "See the requests",
                "/marketplace",
            )


_TEXT = "margin:0 0 16px;font-size:16px;line-height:1.55;color:#0A0A1A;"
_BUTTON = (
    "display:inline-block;margin:8px 0 24px;background:#2A1FE6;color:#fff;font-weight:700;"
    "font-size:16px;padding:12px 24px;border-radius:10px;text-decoration:none;"
)
_SMALL = (
    "margin:0;padding-top:16px;border-top:1px solid #E8E8F0;font-size:14px;line-height:1.5;"
    "color:#5A5A72;"
)
_FRAME = "max-width:520px;margin:0 auto;padding:32px 16px;font-family:system-ui,sans-serif;"
_BRAND = "margin:0 0 24px;font-size:20px;font-weight:800;color:#2A1FE6;"


def render(e: dict[str, Any]) -> tuple[str, str]:
    subject, sentences, button, page = compose(e)
    hello = f"Hello {e['first_name']}," if e["first_name"] else "Hello,"
    body = "".join(f'<p style="{_TEXT}">{html.escape(s)}</p>' for s in [hello, *sentences])
    foot = "The client's details are only in the portal, never in an email."
    if e["portal_slug"]:
        base = html.escape(realms.portal_url(e["portal_slug"]))
        body += f'<a href="{base}{page}" style="{_BUTTON}">{html.escape(button)}</a>'
        foot += f' <a href="{base}/notifications">Choose your emails</a>.'
    else:  # a bank still on the shared sign-in has no address of its own to link to
        body += f'<p style="{_TEXT}">Open it in the Ficium portal.</p>'
    return subject, (
        f'<div style="{_FRAME}"><p style="{_BRAND}">Ficium for banks</p>{body}'
        f'<p style="{_SMALL}">{foot}</p></div>'
    )


def _claim() -> list[dict[str, Any]]:
    with service_session() as conn:
        conn.execute(text("SELECT marketplace.queue_request_emails()"))
        rows = conn.execute(text("SELECT * FROM public.claim_portal_emails(50)")).mappings().all()
        conn.commit()
    return [dict(r) for r in rows]


def _finish(email_id: Any, sent: bool) -> None:
    with service_session() as conn:
        conn.execute(
            text("SELECT public.finish_portal_email(CAST(:id AS uuid), :ok)"),
            {"id": str(email_id), "ok": sent},
        )
        conn.commit()


async def run_once() -> None:
    """Send what is due. Never raises: the portal already shows it all."""
    try:
        for e in await asyncio.to_thread(_claim):
            try:
                await send_email(e["email"], *render(e))
                sent = True
            except EmailNotSent:
                sent = False
            await asyncio.to_thread(_finish, e["id"], sent)
    except Exception:  # noqa: BLE001 - a DB blip must not kill the loop
        log.exception("bank_emails_error")
