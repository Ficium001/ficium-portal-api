# ruff: noqa: E501  (SQL and message text)
"""Tasks on a deal (db/124): how one is read, and how the person it is for hears about it.

A personal notice in the portal is saved with the task. The email goes out after the commit and
carries who asked, by when and a link: what is asked, and about which client, stays in the portal.
"""
from __future__ import annotations

import html
import json
from dataclasses import dataclass
from datetime import date
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.orm import Session

from . import realms
from .db import service_session
from .mail import EmailNotSent, send_email

log = structlog.get_logger()


def name(m: str) -> str:
    """SQL: the name people read for a row of institution.member."""
    return f"COALESCE(NULLIF(btrim({m}.full_name), ''), {m}.email)"


def groups(m: str) -> str:
    """SQL: the two tables that member's access comes from."""
    return (f'LEFT JOIN institution."group" cg ON cg.id = {m}.custom_group_id '
            f"LEFT JOIN institution.system_group sg ON sg.id = {m}.group_id")


def can_act(m: str) -> str:
    """SQL: whether they could act on a deal themselves (deps.may and deps.refuse_viewer)."""
    return (f"({m}.active AND COALESCE({m}.member_role, 'maker') <> 'viewer' "
            f"AND ({m}.is_primary_admin OR COALESCE(sg.slug, '') = 'institution_admin' "
            "OR COALESCE(cg.module_permissions, sg.module_permissions) && ARRAY['*', 'inst:pipeline']))")


_TASKS = f"""
    SELECT t.id, t.pipeline_id, t.stage_id, t.document_id, t.what, t.due_on, t.status, t.answer, t.question, t.turn,
           (SELECT COALESCE(jsonb_agg(jsonb_build_object('by', {name("w")}, 'member_id', x.by_member, 'body', x.body, 'at', x.at) ORDER BY x.id), '[]') FROM marketplace.deal_task_message x
              JOIN institution.member w ON w.id = x.by_member WHERE x.task_id = t.id) AS messages,
           t.created_at, t.closed_at,
           t.assignee_id, {name("who")} AS assignee_name, {can_act("who")} IS TRUE AS assignee_can_act,
           t.asked_by, {name("asker")} AS asked_by_name, {name("closer")} AS closed_by_name,
           CASE WHEN t.stage_id IS NOT NULL THEN 'stage' WHEN r.credit_decision_id IS NOT NULL THEN 'condition'
                WHEN t.document_id IS NOT NULL THEN 'document' ELSE 'deal' END AS about,
           COALESCE(sd.label, r.name) AS about_label,
           (t.status = 'open' AND t.turn IS DISTINCT FROM 'asker' AND t.due_on < (now() AT TIME ZONE i.timezone)::date) IS TRUE AS late,
           UPPER(LEFT(lp.consumer_id::text, 8)) AS consumer_ref, cp.label AS product_label, ba.full_name AS borrower_name
      FROM marketplace.deal_task t
      JOIN institution.institution i ON i.id = t.institution_id
      JOIN marketplace.loan_pipeline lp ON lp.id = t.pipeline_id
      JOIN institution.member who ON who.id = t.assignee_id {groups("who")}
      JOIN institution.member asker ON asker.id = t.asked_by
      LEFT JOIN institution.member closer ON closer.id = t.closed_by
      LEFT JOIN marketplace.pipeline_stage_instance psi ON psi.id = t.stage_id
      LEFT JOIN institution.pipeline_stage_def sd ON sd.id = psi.stage_def_id
      LEFT JOIN marketplace.deal_document dd ON dd.id = t.document_id
      LEFT JOIN institution.doc_requirement r ON r.id = dd.requirement_id
      LEFT JOIN marketplace.request q ON q.id = lp.request_id
      LEFT JOIN catalog.product cp ON cp.id = q.product_id
      LEFT JOIN marketplace.bid_acceptance ba ON ba.request_id = lp.request_id AND ba.institution_id = lp.institution_id
     WHERE t.institution_id = CAST(:iid AS uuid) AND """
_ORDER = " ORDER BY t.status <> 'open', t.closed_at DESC, t.due_on NULLS LAST, t.created_at, t.id LIMIT 200"


def find(conn: Session, institution_id: str, where: str, **params: Any) -> list[dict[str, Any]]:
    """Tasks of one bank, open first (soonest due first), then the last ones closed."""
    # `where` is a constant of the caller; what people send travels in params.
    # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
    rows = conn.execute(text(_TASKS + where + _ORDER), {"iid": institution_id, **params}).mappings()
    return [dict(r) for r in rows]


def day(d: date | None) -> str:
    """Monday 28 December."""
    return f"{d:%A} {d.day} {d:%B}" if d else ""


def _short(words: str, most: int = 140) -> str:
    return words if len(words) <= most else words[: most - 1].rstrip() + "…"


def deal_name(task: dict[str, Any]) -> str:
    return f"{task['product_label'] or 'Deal'}, ref {task['consumer_ref']}"


# ── Telling people ───────────────────────────────────────────────────────────

def notify(conn: Session, institution_id: str, member_id: Any, kind: str, title: str, body: str,
           task: dict[str, Any]) -> None:
    """A notice for one person, in the caller's transaction."""
    conn.execute(text("""
        INSERT INTO public.portal_notifications (institution_id, member_id, kind, title, body, link, metadata)
        VALUES (CAST(:iid AS uuid), CAST(:mid AS uuid), :kind, :title, :body, :link, CAST(:meta AS jsonb))
    """), {"iid": institution_id, "mid": str(member_id), "kind": kind, "title": title, "body": body,
           "link": f"/deals/{task['pipeline_id']}",
           "meta": json.dumps({"task_id": str(task["id"]), "pipeline_id": str(task["pipeline_id"])})})


@dataclass(frozen=True)
class Email:
    to: str
    subject: str
    words: str
    link: str | None


def _email(conn: Session, task: dict[str, Any], subject: str, words: str) -> Email:
    row = conn.execute(text("""
        SELECT m.email, i.portal_slug FROM institution.member m JOIN institution.institution i ON i.id = m.institution_id
         WHERE m.id = CAST(:mid AS uuid)
    """), {"mid": str(task["assignee_id"])}).one()
    return Email(row.email, subject, words, f"{realms.portal_url(row.portal_slug)}/tasks" if row.portal_slug else None)


def tell_assigned(conn: Session, institution_id: str, task: dict[str, Any], by: str) -> Email | None:
    """The person it is now with. None when they gave it to themselves: they know."""
    if str(task["assignee_id"]) == by:
        return None
    asker, what, due = task["asked_by_name"], _short(task["what"]), day(task["due_on"])
    returned = task["assignee_id"] == task["asked_by"]
    notify(conn, institution_id, task["assignee_id"], "task_assigned",
           f"Back with you: {what}" if returned else f"{asker} asked you: {what}",
           f"{deal_name(task)}." + (f" Due {due}." if due else ""), task)
    return _email(conn, task,
                  "A task came back to you in Ficium" if returned else f"{asker} asked you to do something in Ficium",
                  ("A task you had given to somebody else on a deal is back with you." if returned else
                   f"{asker} asked you to do something on a deal.") + (f" It is due on {due}." if due else ""))


def tell_reply(conn: Session, institution_id: str, task: dict[str, Any], by: str, body: str) -> Email | None:
    """The other person of a question, with the reply. Its words stay in the portal, not in the email."""
    to = task["asked_by"] if str(task["assignee_id"]) == by else task["assignee_id"]
    who = task["assignee_name"] if to == task["asked_by"] else task["asked_by_name"]
    if str(to) == by:
        return None
    notify(conn, institution_id, to, "task_reply", f"{who} replied: {_short(body)}", f"About: {_short(task['what'])}. {deal_name(task)}.", task)
    return _email(conn, {**task, "assignee_id": to}, f"{who} replied to you in Ficium", f"{who} replied about a deal.")


def tell_done(conn: Session, institution_id: str, task: dict[str, Any]) -> None:
    """The person who asked, with the answer."""
    if task["assignee_id"] != task["asked_by"]:
        notify(conn, institution_id, task["asked_by"], "task_done",
               f"Done by {task['assignee_name']}: {_short(task['what'])}",
               task["answer"] or f"{deal_name(task)}.", task)


def tell_late() -> list[Email]:
    """Once, on the day after it was due: the person it is with, and who asked."""
    out = []
    with service_session() as conn:
        # The bank's own day decides. It is never more than one ahead of the server's: that
        # first test only keeps the search to what the index holds.
        rows = conn.execute(text("""
            UPDATE marketplace.deal_task t SET late_told_at = now()
             WHERE t.id IN (SELECT d.id FROM marketplace.deal_task d JOIN institution.institution i ON i.id = d.institution_id
                             WHERE d.status = 'open' AND d.turn IS DISTINCT FROM 'asker' AND d.late_told_at IS NULL AND d.due_on < current_date + 1
                               AND d.due_on < (now() AT TIME ZONE i.timezone)::date
                             ORDER BY d.due_on LIMIT 100 FOR UPDATE OF d SKIP LOCKED)
            RETURNING t.id, t.institution_id::text AS institution_id
        """)).all()
        for row in rows:
            task = find(conn, row.institution_id, "t.id = :id", id=row.id)[0]
            title, due = f"Late: {_short(task['what'])}", day(task["due_on"])
            own, can = task["assignee_id"] == task["asked_by"], task["assignee_can_act"]
            if can:   # not somebody who has left the bank, or its deals
                notify(conn, row.institution_id, task["assignee_id"], "task_late", title,
                       (f"Due {due}. " if own else f"{task['asked_by_name']} asked for it by {due}. ") + f"{deal_name(task)}.", task)
                out.append(_email(conn, task, "A task of yours in Ficium is late",
                                  f"A task of yours on a deal was due on {due}. It is still open."))
            if not own:
                notify(conn, row.institution_id, task["asked_by"], "task_late", title,
                       f"With {task['assignee_name']}{'' if can else ', who can no longer work on deals'}, due {due}. "
                       f"{deal_name(task)}.", task)
        conn.commit()
    return out


async def send(email: Email) -> None:
    """Best effort: the portal already shows it."""
    link = (f'<p><a href="{html.escape(email.link)}">Open My tasks</a></p>' if email.link else "")
    try:
        await send_email(email.to, email.subject,
                         f"<p>{html.escape(email.words)}</p>{link}<p>The details are in the portal only, "
                         "to keep the client's information there.</p>")
    except EmailNotSent:
        log.warning("task_email_failed", to_domain=email.to.rsplit("@", 1)[-1])
