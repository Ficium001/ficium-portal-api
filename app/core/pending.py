"""Pending four-eyes changes for the caller's bank, read from governance.action.

User and group changes are submitted through governance.submit (db/040) and wait
in governance.action. The Users and Groups screens used to list
institution.pending_actions, an older table nothing writes to any more, so a
bank never saw its own pending changes (found 2026-12-04, phase B). The rows are
returned in the shape those screens already read; RLS (tenant session) limits
them to the caller's bank.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

_SQL = text("""
    SELECT id, category AS action_category, status AS action_status,
           maker_id, maker_role, institution_id, created_at AS initiated_at,
           resource_type, resource_id, resource_label, label, risk,
           payload, payload_before, change,
           checker_id, checker_role, checker_note, checked_at,
           expires_at, executed_at, execution_error, created_at
      FROM governance.action
     WHERE scope = 'institution' AND status = 'pending'
       AND category LIKE :prefix
     ORDER BY created_at DESC
""")

_IDS = ("id", "maker_id", "institution_id", "checker_id", "resource_id")
_TIMES = ("initiated_at", "checked_at", "expires_at", "executed_at", "created_at")


CATEGORY_PREFIXES = frozenset({"user.", "group."})


def pending_actions(conn: Session, category_prefix: str) -> list[dict[str, Any]]:
    """Pending changes whose category starts with category_prefix ("user." or "group.")."""
    if category_prefix not in CATEGORY_PREFIXES:
        raise ValueError(f"unknown category prefix {category_prefix!r}")
    out = []
    for r in conn.execute(_SQL, {"prefix": category_prefix + "%"}).fetchall():
        m = dict(r._mapping)
        for k in _IDS:
            if m.get(k) is not None:
                m[k] = str(m[k])
        for k in _TIMES:
            if m.get(k) is not None:
                m[k] = m[k].isoformat()
        out.append(m)
    return out
