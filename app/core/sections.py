"""Which section of a bank has a request, and who looks after it (db/141).

An add-on: a bank without it, or that has not set it up, gets None everywhere. The database decides
and builds the walls (institution.request_section, row-level security). This module only asks it."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from .autobid_rules import conditions_in
from .client_tiers import add_tiers


def for_bank(
    conn: Session, institution_id: str, rows: Iterable[Mapping[Any, Any]], key: str = "id",
    member: str | None = None,
) -> list[dict[str, Any]]:
    """The rows as this bank reads them: its tier for the client, the client's net worth in its own
    ranges (db/142), the figures it reads when several people ask (db/148), its section and who
    has the request. With a member,
    also what that person may do with it."""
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
        r["section"] = seen[1] if seen else None
        r["joint_facts"] = seen[3] if seen else None
        worth = seen[2] if seen else {}
        r["net_worth"] = worth.get("net_worth")
        if worth and isinstance(r.get("metadata"), dict):
            r["metadata"] = {**r["metadata"], "net_worth_band": worth["net_worth_band"]}
    return out


def no_automatic_offers(section: Mapping[str, Any] | None) -> str | None:
    """Why automatic offers leave this request to a person, or None."""
    return None if section is None or section["auto"] else (
        f"{section['name']} takes no automatic offers, so a person decides.")


def section_names(conn: Session, institution_id: str) -> dict[str, str]:
    """{key: name}, in the bank's order. Empty: it has no sections."""
    policy = conn.execute(text("SELECT institution.live_section_policy(CAST(:iid AS uuid))"),
                          {"iid": institution_id}).scalar()
    return {s["key"]: s["name"] for s in (policy or {}).get("sections", [])}


def sections_named(predicate: Any) -> set[str]:
    """Every section an automatic offer rule names."""
    out: set[str] = set()
    for c in conditions_in(predicate):
        if c["field"] == "section":
            out.update(c["value"] if isinstance(c["value"], list) else [c["value"]])
    return out


def unknown_sections(names: Mapping[str, str], used: Iterable[str]) -> str | None:
    """Why a rule can't name these sections, or None."""
    if not set(used) - set(names):
        return None
    if not names:
        return "Your bank has no sections yet. Set them under Setup › Sections."
    return f"Your bank has no such section. Its sections are {', '.join(names.values())}."
