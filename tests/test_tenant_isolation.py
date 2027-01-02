"""Bank A can never see or change bank B: checked on a database built the way a
new bank cell is built (db/baseline + every migration), on real Postgres.

Two layers, both required by TARGET_ARCHITECTURE.md ("cross-bank tests in CI"):
- structural: every table with an institution_id that the API's database role
  can touch has row-level security and only bank-scoped policies, so a new
  table without one fails here before it ships;
- behavioural: with two seeded banks, bank A's session reads zero of bank B's
  rows, cannot write into bank B, and a login or email cannot join two banks
  (db/099).

Needs MIGRATE_TEST_PG, a superuser DSN to a scratch server (CI starts one).
"""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg2
import pytest
from psycopg2 import errors
from psycopg2.extensions import make_dsn, parse_dsn

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import migrate  # noqa: E402

ADMIN_DSN = os.environ.get("MIGRATE_TEST_PG", "")
if not ADMIN_DSN:
    if os.environ.get("CI"):
        raise RuntimeError(
            "MIGRATE_TEST_PG is not set in CI: the tenant isolation tests would not run"
        )
    pytest.skip("MIGRATE_TEST_PG not set", allow_module_level=True)

# Local runs on an older Postgres may point this at a patched copy of db/; CI uses db/.
MIGRATIONS_DIR = os.environ.get("ISOLATION_MIGRATIONS_DIR", str(ROOT / "db"))


class Session:
    """A connection that answers execute() itself."""

    def __init__(self, dsn: str, *, autocommit: bool = False) -> None:
        self.conn = psycopg2.connect(dsn)
        self.conn.autocommit = autocommit

    def execute(self, sql: str, args: tuple = ()) -> Any:
        cur = self.conn.cursor()
        cur.execute(sql, args or None)
        return cur

    def rollback(self) -> None:
        self.conn.rollback()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


@pytest.fixture(scope="module")
def cell() -> Iterator[str]:
    """A fresh bank cell: db/baseline + every migration, exactly as migrate.py builds one."""
    name = "iso_" + uuid.uuid4().hex[:12]
    admin = Session(ADMIN_DSN, autocommit=True)
    admin.execute(f'CREATE DATABASE "{name}"')
    dsn = make_dsn(**{**parse_dsn(ADMIN_DSN), "dbname": name})
    try:
        rc = migrate.main(
            ["--apply", "--fresh"], {"MIGRATIONS_DIR": MIGRATIONS_DIR, "PORTAL_DB_DSN": dsn}
        )
        assert int(rc) == 0, "building the cell failed"
        yield dsn
    finally:
        admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s", (name,)
        )
        admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin.close()


@pytest.fixture(scope="module")
def banks(cell: str) -> dict[str, dict[str, str]]:
    """Two banks, each with one member, one department, one committee and one audit event."""
    out: dict[str, dict[str, str]] = {}
    with Session(cell, autocommit=True) as c:
        for key in ("a", "b"):
            iid, uid = str(uuid.uuid4()), str(uuid.uuid4())
            c.execute(
                "INSERT INTO institution.institution"
                " (id, name, legal_name, institution_type, country)"
                " VALUES (%s, %s, %s, 'bank', 'MU')",
                (iid, f"Bank {key.upper()}", f"Bank {key.upper()} Ltd"),
            )
            mid = c.execute(
                "INSERT INTO institution.member"
                " (institution_id, auth_user_id, email, full_name, member_role)"
                " VALUES (%s, %s, %s, %s, 'maker') RETURNING id::text",
                (iid, uid, f"user@bank-{key}.test", f"User {key.upper()}"),
            ).fetchone()[0]
            c.execute(
                "INSERT INTO institution.department (institution_id, key, name)"
                " VALUES (%s, 'sales', %s)",
                (iid, f"Sales {key.upper()}"),
            )
            c.execute(
                "INSERT INTO institution.approval_committee (institution_id, name, quorum_type,"
                " quorum_value, created_by) VALUES (%s, 'Credit', 'count', 1, %s)",
                (iid, uid),
            )
            c.execute(
                "INSERT INTO audit.event (actor_type, institution_id, action, outcome, metadata)"
                " VALUES ('member', %s, 'test.seed', 'success', '{}'::jsonb)",
                (iid,),
            )
            out[key] = {"institution_id": iid, "sub": uid, "member_id": mid}
    return out


@contextmanager
def as_member(cell: str, who: dict[str, str]) -> Iterator[Session]:
    """A session exactly as portal-api's tenant session sets it: claims + role authenticated.
    Everything is rolled back."""
    import json

    with Session(cell) as c:
        claims = {
            "sub": who["sub"],
            "institution_id": who["institution_id"],
            "member_id": who["member_id"],
            "role": "authenticated",
            "user_role": "member",
        }
        c.execute("SELECT set_config('request.jwt.claims', %s, true)", (json.dumps(claims),))
        c.execute("SET LOCAL ROLE authenticated")
        try:
            yield c
        finally:
            c.rollback()


# Its policy reads the parent row, which has row-level security of its own.
THROUGH = {"marketplace.bid_version": "marketplace.bid"}

BANK_TABLES = """
    SELECT c.oid, n.nspname || '.' || c.relname AS tbl, c.relrowsecurity AS rls
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
      JOIN pg_attribute a
        ON a.attrelid = c.oid AND a.attname = 'institution_id' AND NOT a.attisdropped
     WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition
       AND has_table_privilege('authenticated', c.oid, 'SELECT,INSERT,UPDATE,DELETE')
"""


def test_every_bank_table_the_api_can_touch_is_bank_scoped(cell: str) -> None:
    with Session(cell) as c:
        tables = c.execute(BANK_TABLES).fetchall()
        assert tables, "no bank tables found: the cell was not built"
        problems = []
        for oid, tbl, rls in tables:
            if not rls:
                problems.append(f"{tbl}: row-level security is off")
                continue
            for name, expr in c.execute(
                "SELECT polname, coalesce(pg_get_expr(polqual, polrelid), '') || ' '"
                "       || coalesce(pg_get_expr(polwithcheck, polrelid), '')"
                "  FROM pg_policy WHERE polrelid = %s AND polpermissive"
                "   AND (0 = ANY (polroles) OR 'authenticated'::regrole = ANY (polroles))",
                (oid,),
            ).fetchall():
                # A permissive policy must tie rows to the caller's bank (institution_id) or to
                # the caller themself (auth_user_id); a policy that is merely true opens the table.
                if tbl in THROUGH and f"FROM {THROUGH[tbl]} " in expr:
                    continue
                if "institution_id" not in expr and "auth_user_id" not in expr:
                    problems.append(f"{tbl}: policy {name} is not scoped to the bank")
        assert not problems, "\n".join(problems)


@pytest.mark.parametrize("table", [
    "institution.member", "institution.department", "institution.approval_committee",
    "audit.event"])
def test_another_banks_rows_are_invisible(cell: str, banks: dict, table: str) -> None:
    a, b = banks["a"], banks["b"]
    with as_member(cell, a) as c:
        theirs = c.execute(
            f"SELECT count(*) FROM {table} WHERE institution_id = %s", (b["institution_id"],)
        ).fetchone()[0]
        assert theirs == 0, f"bank A sees {theirs} of bank B's rows in {table}"


def test_own_bank_is_visible_so_the_isolation_check_is_not_vacuous(cell: str, banks: dict) -> None:
    a = banks["a"]
    with as_member(cell, a) as c:
        assert c.execute("SELECT count(*) FROM institution.member").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM institution.department").fetchone()[0] == 1


def test_cannot_insert_into_another_bank(cell: str, banks: dict) -> None:
    a, b = banks["a"], banks["b"]
    with as_member(cell, a) as c, pytest.raises(errors.InsufficientPrivilege):
        c.execute(
            "INSERT INTO institution.approval_committee (institution_id, name, quorum_type,"
            " quorum_value, created_by) VALUES (%s, 'x', 'count', 1, %s)",
            (b["institution_id"], a["sub"]),
        )


def test_cannot_change_or_delete_another_banks_rows(cell: str, banks: dict) -> None:
    a, b = banks["a"], banks["b"]
    with as_member(cell, a) as c:
        n = c.execute(
            "UPDATE institution.approval_committee SET name = 'hijacked' WHERE institution_id = %s",
            (b["institution_id"],),
        ).rowcount
        assert n == 0
    # Members are never deleted through the API's role: refused outright, stricter than 0 rows.
    with as_member(cell, a) as c, pytest.raises(errors.InsufficientPrivilege):
        c.execute(
            "DELETE FROM institution.member WHERE institution_id = %s", (b["institution_id"],)
        )
    with as_member(cell, a) as c:
        n = c.execute(
            "DELETE FROM institution.approval_committee WHERE institution_id = %s",
            (b["institution_id"],),
        ).rowcount
        assert n == 0


def test_a_bank_cannot_move_its_member_into_another_bank(cell: str, banks: dict) -> None:
    a, b = banks["a"], banks["b"]
    with as_member(cell, a) as c, pytest.raises(errors.InsufficientPrivilege):
        c.execute(
            "UPDATE institution.member SET institution_id = %s WHERE id = %s",
            (b["institution_id"], a["member_id"]),
        )


def test_one_login_belongs_to_one_bank(cell: str, banks: dict) -> None:
    a, b = banks["a"], banks["b"]
    with Session(cell) as c, pytest.raises(errors.UniqueViolation):
        c.execute(
            "INSERT INTO institution.member (institution_id, auth_user_id, email, member_role)"
            " VALUES (%s, %s, 'other@bank-b.test', 'maker')",
            (b["institution_id"], a["sub"]),
        )


def test_one_email_belongs_to_one_bank_whatever_the_case(cell: str, banks: dict) -> None:
    b = banks["b"]
    with Session(cell) as c, pytest.raises(errors.UniqueViolation):
        c.execute(
            "INSERT INTO institution.member (institution_id, auth_user_id, email, member_role)"
            " VALUES (%s, %s, 'USER@BANK-A.TEST', 'maker')",
            (b["institution_id"], str(uuid.uuid4())),
        )


def test_bank_sessions_cannot_run_owner_rights_marketplace_functions(cell: str) -> None:
    """db/100: SECURITY DEFINER functions in marketplace run as their owner and some take the
    acting consumer or bank as a parameter; a bank session (authenticated) must not run them.
    portal-api calls them as portal_service only."""
    with Session(cell, autocommit=True) as c:
        rows = c.execute(
            "SELECT p.oid::regprocedure::text,"
            "       has_function_privilege('authenticated', p.oid, 'EXECUTE'),"
            "       has_function_privilege('portal_service', p.oid, 'EXECUTE')"
            "  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
            " WHERE n.nspname = 'marketplace' AND p.prosecdef"
        ).fetchall()
    assert rows, "no owner-rights marketplace functions found: the check would be vacuous"
    # my_chat_threads asks who is signed in; due_now only counts working hours.
    safe = ("marketplace.my_chat_threads(", "marketplace.due_now(")
    assert [r[0] for r in rows if r[1] and not r[0].startswith(safe)] == [], (
        "callable by bank sessions"
    )
    names = {r[0].split("(")[0] for r in rows if r[2]}
    assert {"marketplace.accept_bid", "marketplace.close_expired_windows"} <= names, (
        "portal_service lost access"
    )
