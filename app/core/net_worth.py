"""A bank's own net worth ranges (db/142).

The database keeps the client's figure to itself and answers with the range. This module only asks
for the limits, and whether rules keep to them."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session


def net_worth_limits(conn: Session, institution_id: str) -> list[int]:
    """Where each range starts, lowest first. The bank's own, or Ficium's starting ones."""
    return list(conn.execute(text("SELECT institution.net_worth_limits(CAST(:iid AS uuid))"),
                             {"iid": institution_id}).scalar() or [])


def unknown_net_worth(conn: Session, institution_id: str, rules: Any) -> str | None:
    """Why these rules can't be used, or None: a net worth that isn't one of the bank's limits."""
    return conn.execute(text("""
        SELECT institution.unknown_net_worth(CAST(:iid AS uuid), CAST(:p AS jsonb))
    """), {"iid": institution_id, "p": json.dumps(rules)}).scalar()


def with_limits(fields: list[dict[str, Any]], limits: list[int]) -> list[dict[str, Any]]:
    """The fields a rule can use. Net worth comes with the only amounts it can be compared with."""
    return [{**f, "choices": limits} if f["field"] == "net_worth" else f for f in fields]
