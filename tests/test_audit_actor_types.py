"""Every audit.event insert in app/ uses an actor_type the database accepts.

access_requests.py wrote actor_type 'public' while the check constraint allowed
only consumer/member/admin/system/api, so every institution application failed
with a 500 at the audit insert (db/084). Static check, no database needed: the
allowed list comes from the newest migration that defines event_actor_type_check
(or the baseline), the used values from the literal in each INSERT statement.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECK = re.compile(r"CONSTRAINT event_actor_type_check\s+CHECK\s*\(([^;\n]*)")
INSERT = re.compile(r"INSERT\s+INTO\s+audit\.event\s*\((.*?)\)\s*VALUES\s*\(", re.S | re.I)


def _allowed() -> set[str]:
    migrations = sorted((ROOT / "db").glob("[0-9][0-9][0-9]_*.sql"))
    sources = [ROOT / "db/baseline/schema.sql", *migrations]
    found: set[str] | None = None
    for path in sources:
        for m in CHECK.finditer(path.read_text()):
            found = set(re.findall(r"'([a-z_]+)'", m.group(1)))
    assert found, "event_actor_type_check not found in db/"
    return found


def _values(sql: str, start: int) -> list[str]:
    """Split the VALUES (...) tuple starting at `start` on top-level commas."""
    depth, quote, cur, out = 0, False, "", []
    for ch in sql[start:]:
        if ch == "'":
            quote = not quote
        if not quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    out.append(cur.strip())
                    return out
                depth -= 1
            elif ch == "," and depth == 0:
                out.append(cur.strip())
                cur = ""
                continue
        cur += ch
    return out


def _used() -> list[tuple[str, str]]:
    used = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        src = path.read_text()
        for m in INSERT.finditer(src):
            cols = [c.strip() for c in m.group(1).split(",")]
            if "actor_type" not in cols:
                continue
            value = _values(src, m.end())[cols.index("actor_type")]
            lit = re.fullmatch(r"'([a-z_]+)'", value)
            if lit:
                line = src[: m.start()].count("\n") + 1
                used.append((f"{path.relative_to(ROOT)}:{line}", lit.group(1)))
    return used


def test_the_check_is_found_and_includes_public() -> None:
    assert "public" in _allowed()


def test_every_literal_actor_type_is_allowed() -> None:
    allowed, used = _allowed(), _used()
    assert len(used) >= 5, f"scan found too few audit inserts: {used}"
    bad = [f"{where}: '{value}'" for where, value in used if value not in allowed]
    assert not bad, f"actor_type values the database refuses (allowed {sorted(allowed)}): {bad}"
