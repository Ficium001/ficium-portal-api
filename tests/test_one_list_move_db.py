# ruff: noqa: E501 — SQL reads better on one line
"""From groups to departments (db/150), on a database as it was the day before: everybody opens exactly what they
opened, and the way back gives each of them the same again. Goes with the old tables, in the next release."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg2
import pytest
from psycopg2.extensions import make_dsn, parse_dsn

ROOT = Path(__file__).resolve().parent.parent
ADMIN = os.environ.get("MIGRATE_TEST_PG", "")
if not ADMIN:
    if os.environ.get("CI"):
        raise RuntimeError("MIGRATE_TEST_PG is not set in CI: the move to departments would not be tested")
    pytest.skip("MIGRATE_TEST_PG not set", allow_module_level=True)

SELLS = ["inst:dashboard", "inst:marketplace", "inst:bids"]
ADMINS = [*SELLS, "inst:bid_approval", "inst:team", "inst:sections", "inst:departments", "inst:pipeline", "inst:approvals"]


class Bank:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.conn = psycopg2.connect(dsn)
        self.conn.autocommit = True
        self.id, self.uid = str(uuid.uuid4()), {}
        self._seed()

    def rows(self, sql: str, *args: Any) -> list[Any]:
        with self.conn.cursor() as cur:
            cur.execute(sql, args or None)
            return cur.fetchall() if cur.description else []

    def q(self, sql: str, *args: Any) -> Any:
        got = self.rows(sql, *args)
        return got[0][0] if got else None

    def _seed(self) -> None:
        q = self.q
        for slug, pages in (("institution_admin", ADMINS), ("bank_officer", [*SELLS, "inst:pipeline"])):
            q("INSERT INTO institution.system_group (id, slug, label, module_permissions, created_by) VALUES (gen_random_uuid(), %s, %s, %s, gen_random_uuid()) ON CONFLICT (slug) DO UPDATE SET module_permissions = excluded.module_permissions",
              slug, slug.replace("_", " ").title(), pages)
        q("INSERT INTO institution.institution (id, name, legal_name, institution_type, country, approved) VALUES (%s, 'Moving Bank', 'Moving Bank', 'bank', 'MU', true)", self.id)
        family, self.car = str(uuid.uuid4()), str(uuid.uuid4())
        q("INSERT INTO catalog.product_family (id, code, label) VALUES (%s, 'move', 'Loans')", family)
        q("INSERT INTO catalog.product (id, family_id, code, label) VALUES (%s, %s, 'move_car', 'Car loan')", self.car, family)
        for code, page in (("SECTIONS", "inst:sections"), ("DEPARTMENTS", "inst:departments")):
            q("INSERT INTO entitlements.module (module_code, name, billing_model, portal_module, status) VALUES (%s, %s, 'flat', %s, 'active') ON CONFLICT (module_code) DO UPDATE SET status = 'active', portal_module = excluded.portal_module", code, code.title(), page)
        q("INSERT INTO entitlements.institution_entitlement (institution_id, module_code, status) VALUES (%s, 'SECTIONS', 'active')", self.id)
        groups = {"sales-team": ("Sales Team", [*SELLS, "inst:bid_approval", "inst:approvals"], None), "sales2": ("sales team", SELLS, None), "audit": ("Internal audit", ["inst:audit", "inst:bids"], None),
                  "legal": ("Legal", ["inst:pipeline"], None), "cars": ("Cars", [*SELLS, "inst:sections"], [self.car]), "empty": ("Nobody yet", ["inst:products"], None)}
        ids = {slug: q('INSERT INTO institution."group" (institution_id, slug, label, module_permissions, product_scope) VALUES (%s, %s, %s, %s, %s::uuid[]) RETURNING id', self.id, slug, *what) for slug, what in groups.items()}
        for name, group, system, role, active in (
                ("Ann", None, "institution_admin", "maker", True), ("Bob", None, "institution_admin", "viewer", True), ("Cho", "sales-team", None, "maker", True), ("Dev", "sales2", None, "maker", True),
                ("Eve", "audit", None, "viewer", True), ("Fay", "legal", None, "checker", True), ("Gus", "cars", "bank_officer", "maker", True), ("Hal", None, "bank_officer", "maker", True),
                ("Ivy", "sales-team", None, "maker", False)):
            self.uid[name] = str(uuid.uuid4())
            member = q("INSERT INTO institution.member (institution_id, auth_user_id, email, full_name, member_role, active, custom_group_id) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                       self.id, self.uid[name], f"{name}@move.test", name, role, active, ids.get(group or ""))
            if system:
                q("UPDATE institution.member SET group_id = (SELECT id FROM institution.system_group WHERE slug = %s) WHERE id = %s", system, member)
        ann = q("SELECT id FROM institution.member WHERE auth_user_id = %s", self.uid["Ann"])
        for category, payload in (("group.create", {}), ("user.create", {"email": "old@form.test"}), ("bid.submit", {})):
            q("INSERT INTO governance.action (scope, category, label, resource_type, institution_id, maker_id, payload, expires_at) VALUES ('institution', %s, 'x', 'x', %s, %s, %s, now() + interval '3 days')", category, self.id, ann, json.dumps(payload))

    def opens(self) -> dict[str, tuple[bool, list[str], list[str] | None]]:
        """What the portal lets each person open, asked as they would. Pages that only the two old set-ups had are left out."""
        out = {}
        for name, uid in self.uid.items():
            with self.conn.cursor() as cur:
                cur.execute("SELECT set_config('request.jwt.claims', %s, false)", (json.dumps({"sub": uid}),))
                cur.execute("SELECT is_admin, modules, products::text[] FROM institution.current_member_ctx_v2()")
                got = cur.fetchone()
            if got:
                out[name] = (got[0], sorted(set(got[1]) - {"inst:sections", "inst:departments"}), got[2])
        return out

    def migrate(self, *more: str) -> None:
        done = subprocess.run([sys.executable, "scripts/migrate.py", "--apply", *more], cwd=ROOT, env={**os.environ, "PORTAL_DB_DSN": self.dsn}, capture_output=True, text=True, check=False)
        assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]


@pytest.fixture(scope="module")
def b() -> Iterator[Bank]:
    name = "move_" + uuid.uuid4().hex[:12]
    admin = psycopg2.connect(ADMIN)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{name}"')
    dsn = make_dsn(**{**parse_dsn(ADMIN), "dbname": name})
    try:
        Bank.migrate(type("_", (), {"dsn": dsn})(), "--fresh", "--upto", "149_choose_banks.sql")
        bank = Bank(dsn)
        yield bank
        bank.conn.close()
    finally:
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()


def test_everybody_opens_the_same_after_and_after_going_back(b: Bank) -> None:
    before = b.opens()
    assert len(before) == 8 and before["Cho"][1] != before["Dev"][1] and before["Gus"][2] == [b.car], "the seed covers the cases"
    roles = dict(b.rows("SELECT full_name, member_role FROM institution.member WHERE institution_id = %s", b.id))
    b.migrate()

    assert b.opens() == before, "the same pages and the same products, person by person"
    who = {n: (d, r) for n, d, r in b.rows("SELECT m.full_name, d.name, dm.role FROM institution.department_member dm JOIN institution.department d ON d.id = dm.department_id JOIN institution.member m ON m.id = dm.member_id WHERE dm.institution_id = %s", b.id)}
    assert who == {"Cho": ("Sales Team", "checks"), "Ivy": ("Sales Team", "checks"), "Dev": ("sales team 2", "works"), "Eve": ("Internal audit", "looks"), "Fay": ("Legal", "checks"),
                   "Gus": ("Cars", "works"), "Hal": ("Bank Officer", "works")}, "administrators need no department"
    assert b.q("SELECT count(*) FROM institution.department WHERE institution_id = %s", b.id) == 7, "a group without people is kept too"
    assert dict(b.rows("SELECT full_name, member_role FROM institution.member WHERE full_name IN ('Bob', 'Cho')")) == {"Bob": "maker", "Cho": "checker"}
    assert b.q("SELECT institution.licensed_modules(%s) @> '{inst:departments}'", b.id), "a bank that had either add-on has the one"
    assert dict(b.rows("SELECT category, status FROM governance.action WHERE institution_id = %s", b.id)) == {"group.create": "cancelled", "user.create": "cancelled", "bid.submit": "pending"}
    assert b.rows("SELECT institution.department_problems(%s)", b.id) == []

    with b.conn.cursor() as cur:
        cur.execute("BEGIN;" + (ROOT / "db/rollback/150_rollback.sql").read_text() + "COMMIT;")
    assert b.opens() == before
    assert dict(b.rows("SELECT full_name, member_role FROM institution.member WHERE institution_id = %s", b.id)) == roles
