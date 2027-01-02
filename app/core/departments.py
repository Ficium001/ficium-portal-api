"""Which department of a bank has a request, and who looks after it (db/150).

Only a bank that sends its requests to departments has one; every other gets None. The database
decides and builds the walls (institution.request_section, row-level security). This module only
asks it."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from .autobid_rules import conditions_in
from .client_tiers import add_tiers

REFUSED = "DEPARTMENTS_REFUSED: "


def refusal(exc: DBAPIError) -> HTTPException:
    """The database's own sentence on people, departments and where work goes."""
    said = str(getattr(exc, "orig", exc)).split("\n")[0]
    if REFUSED in said:
        return HTTPException(status_code=409, detail=said.split(REFUSED, 1)[1])
    raise exc


def for_bank(
    conn: Session, institution_id: str, rows: Iterable[Mapping[Any, Any]], key: str = "id",
    member: str | None = None,
) -> list[dict[str, Any]]:
    """The rows as this bank reads them: its tier for the client, the client's net worth in its own
    ranges (db/142), the figures it reads when several people ask (db/148), its department and who
    has the request. With a member, also what that person may do with it."""
    out = add_tiers(conn, institution_id, rows, key)
    ids = sorted({str(r[key]) for r in out})
    found: dict[str, Any] = {}
    if ids:
        found = {str(r[0]): r for r in conn.execute(text("""
            SELECT x.id, institution.request_section(CAST(:iid AS uuid), CAST(:me AS uuid), x.id),
                   institution.net_worth_facts(CAST(:iid AS uuid), x.id),
                   institution.joint_facts(CAST(:iid AS uuid), x.id)
              FROM unnest(CAST(:ids AS uuid[])) AS x(id)
        """), {"iid": institution_id, "me": member, "ids": ids}).fetchall()}
    for r in out:
        seen = found.get(str(r[key]))
        r["department"] = seen[1] if seen else None
        r["joint_facts"] = seen[3] if seen else None
        worth = seen[2] if seen else {}
        r["net_worth"] = worth.get("net_worth")
        if worth and isinstance(r.get("metadata"), dict):
            r["metadata"] = {**r["metadata"], "net_worth_band": worth["net_worth_band"]}
    return out


def no_automatic_offers(department: Mapping[str, Any] | None) -> str | None:
    """Why automatic offers leave this request to a person, or None."""
    return None if department is None or department["auto"] else (
        f"{department['name']} takes no automatic offers, so a person decides.")


def that_take_requests(
    conn: Session, institution_id: str, *, routed: bool = False,
) -> dict[str, str]:
    """{key: name} of the departments that make offers. routed: only if requests go to them."""
    return {r.key: r.name for r in conn.execute(text("""
        SELECT d.key, d.name FROM institution.department d
         WHERE d.institution_id = CAST(:iid AS uuid) AND d.removed_at IS NULL
           AND 'inst:marketplace' = ANY (d.opens)
           AND (NOT :routed OR institution.work_rules(d.institution_id) -> 'requests' <> 'null')
         ORDER BY d.name
    """), {"iid": institution_id, "routed": routed})}


def departments_named(predicate: Any) -> set[str]:
    """Every department an automatic offer rule names."""
    out: set[str] = set()
    for c in conditions_in(predicate):
        if c["field"] == "department":
            out.update(c["value"] if isinstance(c["value"], list) else [c["value"]])
    return out


def unknown_departments(names: Mapping[str, str], used: Iterable[str]) -> str | None:
    """Why a rule can't name these departments, or None."""
    if not set(used) - set(names):
        return None
    if not names:
        return "Your new requests don't go to departments yet. Set that up under Setup › Workflows."
    return f"Choose one of the departments that make offers: {', '.join(names.values())}."
