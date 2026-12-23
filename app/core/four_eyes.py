"""Four-eyes for maker-checker steps that live in their own modules (db/109).

Most four-eyes actions go through governance.submit, which reads the bank's switch
itself. A few modules run their own two-step flow (submit, then approve): autobid
rules and settings, deal stages, document templates, approval chains, API keys.
Each one asks here, at the approve step, whether the maker may also be the checker:

    allow_self_approval(institution_id, "deal.stage_approve")

True only when the bank switched that control off in Setup › Controls and neither the
platform nor Ficium locked it on for the bank (governance.four_eyes_required). When
the maker does approve their own step, record_single_control() writes the same audit
marker governance.submit writes ("<category>.executed_single_control"), so a
one-person approval is always visible in the audit trail.

The answer comes from the database on every call: a switch flipped or a lock set a
second ago applies to the next approval.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.orm import Session

from .db import service_session

log = structlog.get_logger(__name__)

CATEGORIES = frozenset({
    "autobid.rule_approve",
    "autobid.settings_change",
    "deal.stage_approve",
    "deal.document_verify",
    "doc_template.publish",
    "approval.template_activate",
    "api_key.create",
})


@contextmanager
def _session(conn: Session | None) -> Generator[Session]:
    """The caller's service session if it has one open. A second one inside it would take
    two connections at once, and enough of those at a time wait for each other."""
    if conn is not None:
        yield conn
        return
    with service_session() as own:
        yield own


def required(institution_id: str, category: str, conn: Session | None = None) -> bool:
    """Whether a second person must approve. Unknown categories, and any error, say yes."""
    if category not in CATEGORIES:
        raise ValueError(f"not a module four-eyes category: {category}")
    try:
        with _session(conn) as s:
            v = s.execute(
                text("SELECT governance.four_eyes_required(CAST(:iid AS uuid), :c)"),
                {"iid": str(institution_id), "c": category},
            ).scalar()
    except Exception:  # fail closed: a control we cannot read is a control that is on
        log.exception("four_eyes_check_failed", institution_id=str(institution_id),
                      category=category)
        return True
    return v is not False


@dataclass(frozen=True)
class Submitted:
    action_id: str
    executed: bool      # the bank switched four-eyes off for this: it already took effect

    @property
    def status(self) -> str:
        return "executed" if self.executed else "pending_approval"


def submit(conn: Session, category: str, resource_type: str, resource_id: str | None,
           payload: dict[str, Any]) -> Submitted:
    """Ask for a change through governance.submit, as the signed-in person. The caller commits.

    Two statements on purpose. `SELECT ... FROM governance.action WHERE id = submit(...)` calls
    the function once for each request the bank already has, and cannot see the row it adds: every
    try then sent many copies, or none, and ended in an error."""
    action = conn.execute(
        text("SELECT institution.submit_for_approval(:cat, :rtype, CAST(:rid AS uuid), "
             "CAST(:p AS jsonb)) AS id"),
        {"cat": category, "rtype": resource_type, "rid": resource_id,
         "p": json.dumps(payload, default=str)},
    ).fetchone()
    if action is None:
        raise RuntimeError("submit_for_approval returned nothing")
    now = conn.execute(text("SELECT status, control FROM governance.action WHERE id = :id"),
                       {"id": action.id}).fetchone()
    return Submitted(str(action.id), now is not None and now.control == "single"
                     and now.status == "approved")


def allow_self_approval(institution_id: str, category: str, conn: Session | None = None) -> bool:
    return not required(institution_id, category, conn)


def record_single_control(
    institution_id: str,
    category: str,
    resource_type: str,
    resource_id: str | None,
    actor_sub: str | None,
    actor_role: str | None = None,
    metadata: dict[str, Any] | None = None,
    conn: Session | None = None,
) -> None:
    """Audit a step the maker approved alone because the bank switched four-eyes off. With the
    caller's session, the record and the approval are saved together or not at all."""
    with _session(conn) as s:
        s.execute(
            text("""
                INSERT INTO audit.event
                    (id, occurred_at, actor_id, actor_type, actor_role, institution_id,
                     action, resource_type, resource_id, outcome, metadata)
                VALUES (gen_random_uuid(), now(), CAST(:actor AS uuid), 'member', :role,
                        CAST(:iid AS uuid), :action, :rtype, CAST(:rid AS uuid), 'success',
                        CAST(:meta AS jsonb))
            """),
            {
                "actor": actor_sub,
                "role": actor_role,
                "iid": str(institution_id),
                "action": f"{category}.executed_single_control",
                "rtype": resource_type,
                "rid": resource_id,
                "meta": json.dumps({"control": "single", **(metadata or {})}, default=str),
            },
        )
    log.info("four_eyes_single_control", institution_id=str(institution_id), category=category,
             resource_id=resource_id)
