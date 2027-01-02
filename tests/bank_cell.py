"""A real bank on a real database, for tests that must not trust a fake one.

CI builds an empty cell from db/ (BID_RULES_DSN). cell() copies it, so these tests can commit,
and signs in to the copy as portal_api, the login the live service uses: after a commit it has no
rights left, exactly as in production. Skipped where there is no such database.
"""
# ruff: noqa: E501  (SQL reads better on one line)
from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg2
import psycopg2.extras

DSN = os.environ.get("BID_RULES_DSN", "")


def _with(dsn: str, *, db: str | None = None, user: str | None = None) -> str:
    parts = urlsplit(dsn)
    netloc = f"{user}@{parts.hostname}:{parts.port or 5432}" if user else parts.netloc
    return urlunsplit(parts._replace(netloc=netloc, path=f"/{db}" if db else parts.path))


class Cell:
    """Two banks. Bank A: administrators ann and bob, staff sam. Bank B: administrator zoe."""

    def __init__(self, admin_dsn: str, app_dsn: str) -> None:
        self.app_dsn = app_dsn
        self.admin_dsn = admin_dsn      # conn.dsn would do, but psycopg2 blanks the password there
        self.conn = psycopg2.connect(admin_dsn)
        self.conn.autocommit = True
        self.a, self.b = str(uuid.uuid4()), str(uuid.uuid4())
        self.uid = {n: str(uuid.uuid4()) for n in ("ann", "bob", "sam", "zoe")}
        self.product = str(uuid.uuid4())
        self._seed()

    def q(self, sql: str, *args: Any) -> Any:
        """First row: the value itself when there is one column."""
        rows = self.rows(sql, *args)
        row = rows[0] if rows else None
        return row[0] if row is not None and len(row) == 1 else row

    def rows(self, sql: str, *args: Any) -> list[Any]:
        with self.conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(sql, args)
            return cur.fetchall() if cur.description else []

    def _seed(self) -> None:
        self.q("INSERT INTO catalog.currency (code, name, symbol) VALUES ('MUR','Rupee','Rs') ON CONFLICT DO NOTHING")
        self.q("INSERT INTO catalog.country (code, name, currency, iso3) VALUES ('MU','Mauritius','MUR','MUS') ON CONFLICT DO NOTHING")
        family = str(uuid.uuid4())
        self.q("INSERT INTO catalog.product_family (id, code, label) VALUES (%s,'cell_family','Loans')", family)
        self.q("INSERT INTO catalog.product (id, family_id, code, label) VALUES (%s,%s,'cell_loan','Personal loan')", self.product, family)
        self.q("INSERT INTO institution.system_group (id, slug, label, module_permissions, created_by) VALUES (%s,'institution_admin','institution_admin','{inst:settings,inst:dual_control}',%s) ON CONFLICT (slug) DO NOTHING", str(uuid.uuid4()), str(uuid.uuid4()))
        admins = self.q("SELECT id::text FROM institution.system_group WHERE slug = 'institution_admin'")
        for bank, name in ((self.a, "Bank A"), (self.b, "Bank B")):
            self.q("INSERT INTO institution.institution (id, name, legal_name, institution_type, country, approved) VALUES (%s,%s,%s,'commercial_bank','MU',true)", bank, name, name)
            self.q("INSERT INTO institution.product_config (institution_id, product_id, enabled) VALUES (%s,%s,true)", bank, self.product)
        for who, bank, group in (("ann", self.a, admins), ("bob", self.a, admins), ("sam", self.a, None), ("zoe", self.b, admins)):
            self.q("INSERT INTO institution.member (institution_id, auth_user_id, email, full_name, active, group_id, member_role) VALUES (%s,%s,%s,%s,true,%s,'maker')",
                   bank, self.uid[who], f"{who}@bank.test", who.capitalize(), group)
        self.department("staff", ["inst:settings"], sam="works")

    def department(self, key: str, opens: list[str], **people: str) -> None:
        """In bank A: what its people open, and who is in it as what (db/150)."""
        self.q("INSERT INTO institution.department (institution_id, key, name, opens) VALUES (%s,%s,%s,%s) ON CONFLICT (institution_id, key) DO UPDATE SET opens = excluded.opens", self.a, key, key.capitalize(), opens)
        for who, role in people.items():
            self.q("INSERT INTO institution.department_member (department_id, institution_id, member_id, role) SELECT d.id, d.institution_id, m.id, %s FROM institution.department d JOIN institution.member m ON m.auth_user_id = %s "
                   "WHERE d.institution_id = %s AND d.key = %s ON CONFLICT (department_id, member_id) DO UPDATE SET role = excluded.role", role, self.uid[who], self.a, key)

    def audit(self, action: str) -> int:
        return self.q("SELECT count(*) FROM audit.event WHERE action = %s", action)


@contextmanager
def cell() -> Iterator[Cell]:
    name = f"cell_{uuid.uuid4().hex[:12]}"
    template = urlsplit(DSN).path.lstrip("/")
    root = psycopg2.connect(_with(DSN, db="postgres"))
    root.autocommit = True
    cur = root.cursor()
    cur.execute(f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
    cur.execute(f'ALTER DATABASE "{name}" SET jit = off')      # as on Supabase
    cur.execute("ALTER ROLE portal_api LOGIN PASSWORD 'ci-only'")
    c = Cell(_with(DSN, db=name), _with(DSN, db=name, user="portal_api:ci-only"))
    try:
        yield c
    finally:
        c.conn.close()
        cur.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
        root.close()


class Receiver:
    """A bank's own server. `answers[path]` is the status it gives (200 unless set)."""

    def __init__(self) -> None:
        self.got: list[tuple[str, dict[str, str], bytes]] = []
        self.answers: dict[str, int] = {}
        self.slow: dict[str, float] = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers["Content-Length"]))
                threading.Event().wait(outer.slow.get(self.path, 0))
                outer.got.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                self.send_response(outer.answers.get(self.path, 200))
                self.end_headers()
                self.wfile.write(b"received")

            def log_message(self, *_: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def paths(self) -> list[str]:
        return [p for p, _, _ in self.got]

    def close(self) -> None:
        self.server.shutdown()
