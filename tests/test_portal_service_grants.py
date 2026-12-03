"""Every auth_portal column portal-api's SQL uses must be granted to portal_service.

service_session() runs as portal_service (db/081), which holds column-level grants on
ficium-auth's tables. 081 missed two columns and provisioning broke in UAT (db/083).
This compares the code with the grants in db/*.sql, so the next gap fails CI.
"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent
SQL_IN_CODE = re.compile(r'(?:"""(.*?)"""|text\("([^"]*)"\))', re.S)


def _granted() -> dict[tuple[str, str], set[str]]:
    out: dict[tuple[str, str], set[str]] = {}
    for f in sorted((ROOT / "db").glob("0*.sql")):
        sql = " ".join(f.read_text().split())
        for priv, cols, table in re.findall(
            r"GRANT (SELECT|INSERT|UPDATE) \(([^)]*)\) ON auth_portal\.(\w+) TO portal_service", sql
        ):
            out.setdefault((priv, table), set()).update(c.strip() for c in cols.split(","))
    return out


def _used() -> dict[tuple[str, str], set[str]]:
    out: dict[tuple[str, str], set[str]] = {}
    for f in (ROOT / "app").rglob("*.py"):
        for a, b in SQL_IN_CODE.findall(f.read_text()):
            sql = " ".join((a or b).split())
            for table, cols in re.findall(r"INSERT INTO auth_portal\.(\w+)\s*\(([^)]*)\)", sql):
                out.setdefault(("INSERT", table), set()).update(c.strip() for c in cols.split(","))
            updates = re.findall(r"UPDATE auth_portal\.(\w+)\s+SET (.*?)(?: WHERE|$)", sql)
            for table, sets in updates:
                out.setdefault(("UPDATE", table), set()).update(
                    s.split("=")[0].strip() for s in sets.split(","))
            m = re.search(r"SELECT (.*?) FROM auth_portal\.(\w+)", sql)
            if m:
                cols = {c.strip().split()[0].split("->")[0].strip()
                        for c in m.group(1).split(",") if not c.strip().startswith("NULL")}
                out.setdefault(("SELECT", m.group(2)), set()).update(cols - {"1"})
            for alias_table, alias in re.findall(r"JOIN auth_portal\.(\w+) (\w+)", sql):
                used = set(re.findall(rf"\b{alias}\.(\w+)", sql))
                out.setdefault(("SELECT", alias_table), set()).update(used)
    return out


def test_every_auth_portal_column_used_by_the_api_is_granted_to_portal_service() -> None:
    granted, used = _granted(), _used()
    assert used, "found no auth_portal SQL in app/: the scanner is broken"
    missing = {k: sorted(v - granted.get(k, set()))
               for k, v in used.items() if v - granted.get(k, set())}
    assert not missing, f"portal_service lacks grants for {missing}; add them in a new migration"


def test_portal_service_never_reads_secrets() -> None:
    for (priv, table), cols in _granted().items():
        if priv == "SELECT" and table == "auth_users":
            assert not cols & {"password_hash", "mfa_secret"}, cols
