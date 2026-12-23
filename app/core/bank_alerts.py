# ruff: noqa: E501  (SQL and message text)
"""Tell a bank's administrators something about their integration: in the portal, and by email."""
from __future__ import annotations

import html
import json
from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.orm import Session

from .mail import EmailNotSent, send_email

log = structlog.get_logger()


@dataclass(frozen=True)
class Alert:
    institution_id: str
    title: str
    body: str
    emails: list[str]


def raise_alert(conn: Session, institution_id: str, title: str, body: str, link: str,
                metadata: dict[str, Any]) -> Alert:
    """The portal notification, in the caller's transaction. Email it with tell() after the commit."""
    conn.execute(text("""
        INSERT INTO public.portal_notifications (institution_id, kind, title, body, link, metadata)
        VALUES (CAST(:i AS uuid), 'system', :t, :b, :l, CAST(:m AS jsonb))
    """), {"i": institution_id, "t": title, "b": body, "l": link, "m": json.dumps(metadata)})
    emails = conn.execute(text("""
        SELECT m.email FROM institution.member m LEFT JOIN institution.system_group g ON g.id = m.group_id
         WHERE m.institution_id = CAST(:i AS uuid) AND m.active AND m.email IS NOT NULL
           AND (m.is_primary_admin OR g.slug = 'institution_admin')
    """), {"i": institution_id}).scalars().all()
    return Alert(institution_id, title, body, list(emails))


async def tell(alert: Alert) -> None:
    """Best effort: the portal already shows it."""
    for to in alert.emails:
        try:
            await send_email(to, alert.title, f"<p>{html.escape(alert.body)}</p>")
        except EmailNotSent:
            log.warning("bank_alert_email_failed", institution_id=alert.institution_id)
