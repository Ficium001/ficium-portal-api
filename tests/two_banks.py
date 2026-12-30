"""Three running bank APIs and the borrower's own server, each a process of its own, on real databases.

    shared   Old Bank, on the database banks share        127.0.0.1:8000
    harbour  its own copy (CELL_BANK), its own database   http://harbour.railway.internal:8000 -> 127.0.0.2
    reef     the same                                     http://reef.railway.internal:8000    -> 127.0.0.3
    borrower Ficium001/ficium's server (dist-server/index.js) on its own App DB, through PostgREST

They only know each other's address and keys, as deployed. Used by test_two_banks.py, which says how to run it.
"""
# ruff: noqa: E501  (SQL reads better on one line)
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import ficium_contract as fc
import httpx
import jwt
import psycopg2
import psycopg2.extras

from app.core.api_keys import generate_api_key
from tests.test_bid_rules_db import World
from tests.throwaway import throwaway_dsn

BANK_DSN = throwaway_dsn("BID_RULES_DSN")            # an empty bank database, built from db/
APP_DSN = throwaway_dsn("TWO_BANKS_APP_DSN")         # an App DB built from ficium's supabase/
SERVER = os.environ.get("TWO_BANKS_SERVER", "")      # ficium's dist-server/index.js
POSTGREST = os.environ.get("TWO_BANKS_POSTGREST", "")
READY = bool(BANK_DSN and APP_DSN and SERVER and POSTGREST)

ROOT, SECRET, CRON = "test-root-" + "x" * 40, "a-secret-only-for-tests-at-least-32-characters", "cron-" + "x" * 30
HOST = {"shared": "127.0.0.1", "harbour": "127.0.0.2", "reef": "127.0.0.3"}
PORT, REST, FRONT, BORROWER = 8000, 41330, 41301, 41302


def bank_key(use: str, bank: str, root: str = ROOT) -> str:
    """As ficium api/_lib/integration/banks.ts and ficium-admin api/_lib/bank-apis.ts work it out."""
    return hmac.new(root.encode(), f"{use}:{bank}".encode(), hashlib.sha256).hexdigest()


def keys(bank: str) -> dict[str, str]:
    if bank == "shared":
        return {"b2i": "shared-b2i", "i2b": "shared-i2b", "accept": "shared-accept", "admin": "shared-admin"}
    return {use: bank_key(use, bank) for use in ("b2i", "i2b", "accept", "admin")}


def until(what: str, check: Callable[[], Any], seconds: float = 20) -> Any:
    end = time.monotonic() + seconds
    while True:
        got = check()
        if got:
            return got
        assert time.monotonic() < end, f"never happened: {what} (last answer: {got!r})"
        time.sleep(0.15)


def _dsn(dsn: str, db: str, user: str | None = None) -> str:
    p = urlsplit(dsn)
    return urlunsplit(p._replace(netloc=f"{user}@{p.hostname}:{p.port or 5432}" if user else p.netloc, path=f"/{db}"))


class Db:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.conn = psycopg2.connect(dsn)
        self.conn.autocommit = True

    def rows(self, sql: str, *args: Any) -> list[Any]:
        with self.conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall() if cur.description else []

    def q(self, sql: str, *args: Any) -> Any:
        r = self.rows(sql, *args)
        return None if not r else r[0][0] if len(r[0]) == 1 else r[0]


class Bank:
    """One running copy of this API and one bank in its database, which works through its API key."""

    def __init__(self, name: str, label: str, db: Db, logs: Path) -> None:
        self.name, self.label, self.db, self.log = name, label, db, logs / f"{name}.log"
        self.url = f"http://{HOST[name]}:{PORT}"
        self.proc: subprocess.Popen[bytes] | None = None
        conn = psycopg2.connect(db.dsn)
        w = World(conn.cursor())
        self.id = w.bank
        self.key = generate_api_key()[0]
        w.q("DELETE FROM marketplace.request")
        w.q("INSERT INTO governance.four_eyes_catalog (category, label, screen, maker_module) VALUES ('bid.improve','Improve','Bids','inst:marketplace') ON CONFLICT DO NOTHING")
        w.q("UPDATE institution.institution SET name = %s, legal_name = %s, portal_slug = %s WHERE id = %s", label, f"{label} Ltd", "old-bank" if name == "shared" else name, w.bank)
        for c in ("bid.submit", "bid.improve"):
            w.q("INSERT INTO governance.four_eyes_policy (institution_id, category, enabled) VALUES (%s, %s, false) ON CONFLICT (institution_id, category) DO UPDATE SET enabled = false", w.bank, c)
        w.q("INSERT INTO institution.api_key (institution_id, label, key_prefix, key_hash, scopes, active, mc_status, requested_by, expires_at) "
            "VALUES (%s, 'LOS', %s, encode(sha256(%s::bytea), 'hex'), '{bids:read,bids:write,requests:read,marketplace:read}', true, 'approved', %s, now() + interval '90 days')",
            w.bank, self.key[:17], self.key, w.uid[w.maker])
        conn.commit()
        conn.close()

    def start(self, staff_issuer: str = "") -> None:
        k = keys(self.name)
        login = urlsplit(self.db.dsn)
        env = {
            "PATH": os.environ["PATH"], "ENV": "test", "DATABASE_URL": _dsn(self.db.dsn, login.path[1:], "portal_api:ci-only"),
            "CELL_BANK": "" if self.name == "shared" else self.name,
            "INTEGRATION_B2I_VERIFY_KEYS": k["b2i"], "INTEGRATION_I2B_SIGNING_KEY": k["i2b"], "INTEGRATION_ACCEPTANCE_VERIFY_KEYS": k["accept"],
            "ADMIN_COMMAND_VERIFY_KEYS": k["admin"], "KEYCLOAK_STAFF_ISSUER": staff_issuer,
            "INTEGRATION_PEER_URL": f"http://127.0.0.1:{BORROWER}/api/internal?op=events" + ("" if self.name == "shared" else f"&bank={self.name}"),
            "INTEGRATION_DISPATCH_INTERVAL_S": "0.3", "INTEGRATION_ACCEPTANCE_ENABLED": "true", "KEYCLOAK_ISSUER": "http://127.0.0.1:1/realms/ficium",
        }
        # Only the database's certificate is not checked: this one has none.
        run = ("import sys, uvicorn; from app.core import db; db.ssl_connect_args = lambda *_: {'sslmode': 'prefer'}; "
               f"uvicorn.run('app.main:app', host='{HOST[self.name]}', port={PORT}, log_level='warning')")
        self.proc = subprocess.Popen([sys.executable, "-c", run], env=env, cwd=Path(__file__).parent.parent, stdout=self.log.open("ab"), stderr=subprocess.STDOUT)
        until(f"{self.name} starts\n{self.log}", lambda: _up(f"{self.url}/health"), 40)

    def stop(self) -> None:
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            self.proc = None

    def call(self, method: str, path: str, *ok: int, **sent: Any) -> Any:
        r = httpx.request(method, f"{self.url}/v1{path}", headers={"Authorization": f"Bearer {self.key}"}, timeout=20, **sent)
        assert r.status_code in (ok or (200, 201)), f"{self.name} {method} {path}: {r.status_code} {r.text}"
        return r.json()

    def bid(self, request: str, rate: float) -> str:
        self.call("POST", "/bids", 201, json={"request_id": request, "rate": rate, "rate_type": "fixed", "amount_offered": 1_000_000, "term_months": 240})
        return str(self.db.q("SELECT id FROM marketplace.bid WHERE request_id = %s AND institution_id = %s", request, self.id))

    def has(self, request: str) -> str | None:
        return self.db.q("SELECT status FROM marketplace.request WHERE id = %s", request)

    def everything(self) -> str:
        """Every row of every table a client's identity could end up in."""
        return json.dumps([self.db.q(f"SELECT coalesce(json_agg(t), '[]') FROM {t} t") for t in (
            "marketplace.bid_acceptance", "marketplace.request", "marketplace.identity_disclosure", "integration.acceptance_log",
            "integration.request_shadow", "integration.outbox", "marketplace.request_client", "public.portal_notifications")], default=str)


def _up(url: str) -> bool:
    try:
        return httpx.get(url, timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


def _token(**claims: Any) -> str:
    return jwt.encode({"aud": "authenticated", "exp": int(time.time()) + 36000, **claims}, SECRET, "HS256")


class Borrower:
    """The borrower's server, with a client who is signed in and may post."""

    def __init__(self, db: Db, logs: Path) -> None:
        self.db, self.log = db, logs / "borrower.log"
        self.proc: subprocess.Popen[bytes] | None = None
        self.me = str(uuid.uuid4())
        self.name = f"Two Banks Client {self.me[:8]}"
        db.q("SELECT vault.create_secret(md5(random()::text), 'borrower_anon_key') WHERE NOT EXISTS (SELECT 1 FROM vault.secrets WHERE name = 'borrower_anon_key')")
        db.q("SET session_replication_role = replica")
        db.q("INSERT INTO auth.users (id, email, aud, role) VALUES (%s, %s, 'authenticated', 'authenticated')", self.me, f"{self.me[:8]}@two.test")
        db.q("INSERT INTO public.clients (id, email, full_name, user_type, kyc_status, phone) VALUES (%s, %s, %s, 'individual', 'verified', '+230 5555 0001')", self.me, f"{self.me[:8]}@two.test", self.name)
        db.q("SET session_replication_role = origin")

    def start(self, own: str) -> None:
        shared, base = keys("shared"), f"http://127.0.0.1:{PORT}/integration/v1"
        env = {
            "PATH": os.environ["PATH"], "PORT": str(BORROWER), "HOST": "127.0.0.1", "CRON_SECRET": CRON,
            "SUPABASE_URL": f"http://127.0.0.1:{FRONT}", "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test", "SUPABASE_SERVICE_ROLE_KEY": _token(role="service_role"),
            "INTEGRATION_PEER_URL": f"{base}/events", "INTEGRATION_B2I_SIGNING_KEY": shared["b2i"], "INTEGRATION_I2B_VERIFY_KEYS": shared["i2b"],
            "INTEGRATION_ACCEPTANCE_ENABLED": "true", "INTEGRATION_ACCEPT_URL": f"{base}/acceptances", "INTEGRATION_ACCEPT_SIGNING_KEY": shared["accept"],
            "BANKS_OWN_API": own, "BANK_API_URL": f"http://{{bank}}.railway.internal:{PORT}", "BANK_KEY_ROOT": ROOT,
        }
        self.proc = subprocess.Popen(["node", SERVER], env=env, cwd=Path(SERVER).parent.parent, stdout=self.log.open("ab"), stderr=subprocess.STDOUT)
        until("the borrower's server starts", lambda: _listens(BORROWER), 30)

    def stop(self) -> None:
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            self.proc = None

    def dispatch(self) -> dict[str, int]:
        """What the database's own clock does every minute. Retries are due at once here."""
        self.db.q("UPDATE integration.delivery SET next_attempt_at = now() WHERE status = 'pending'")
        self.db.q("SELECT integration.settle_windows()")
        r = httpx.post(f"http://127.0.0.1:{BORROWER}/api/internal?op=dispatch", headers={"Authorization": f"Bearer {CRON}"}, timeout=60)
        assert r.status_code == 200, r.text
        return r.json()

    def post(self) -> str:
        rid = str(uuid.uuid4())
        self.db.q("SET session_replication_role = replica")
        self.db.q("INSERT INTO public.requests (id, client_id, product_type, amount, preferred_term_months, purpose, decision_deadline, status) "
                  "VALUES (%s, %s, 'mortgage', 1000000, 240, 'A house', now() + interval '7 days', 'open')", rid, self.me)
        self.db.q("SET session_replication_role = origin")
        self.db.q("SELECT integration.publish_request(%s)", rid)
        return rid

    def call(self, method: str, path: str, **sent: Any) -> httpx.Response:
        return httpx.request(method, f"http://127.0.0.1:{BORROWER}/api/{path}", headers={"Authorization": f"Bearer {_token(sub=self.me, role='authenticated')}"}, timeout=60, **sent)

    def offers(self, rid: str) -> dict[str, float]:
        r = self.call("GET", f"request-bids?requestId={rid}")
        assert r.status_code == 200, r.text
        body = r.json()
        return {b["institution_name"]: float(b["rate"]) for b in body.get("data", body)}

    def told(self, rid: str, kind: str) -> list[str]:
        return [r[0] for r in self.db.rows("SELECT title FROM public.notifications WHERE kind::text = %s AND metadata ->> 'request_id' = %s ORDER BY created_at", kind, rid)]


def send_event(signer: str, says: str, env: dict[str, Any]) -> httpx.Response:
    """An event to the borrower's server: signed with one bank's key, said to come from another."""
    raw = json.dumps(env).encode()
    who = "" if says == "shared" else f"&bank={says}"
    return httpx.post(f"http://127.0.0.1:{BORROWER}/api/internal?op=events{who}", content=raw,
                      headers={"Content-Type": "application/json", fc.SIGNATURE_HEADER: fc.sign(raw, keys(signer)["i2b"].encode())}, timeout=20)


def _listens(port: int) -> bool:
    with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 1):
        return True
    return False


class _Front(BaseHTTPRequestHandler):
    """Supabase's front door: REST to PostgREST, and who a session belongs to."""

    def log_message(self, *_: Any) -> None:
        pass

    def _go(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.startswith("/auth/v1/user"):
            c = jwt.decode(self.headers["Authorization"].split(" ")[1], SECRET, algorithms=["HS256"], audience="authenticated")
            out, status, kind = json.dumps({"id": c["sub"], "aud": "authenticated", "role": "authenticated"}).encode(), 200, "application/json"
        else:
            r = httpx.request(self.command, f"http://127.0.0.1:{REST}{self.path.removeprefix('/rest/v1')}", content=body, timeout=30,
                              headers={k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection", "content-length", "apikey", "accept-encoding")})
            out, status, kind = r.content, r.status_code, r.headers.get("content-type", "application/json")
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST = do_PATCH = do_DELETE = _go  # noqa: N815


class Everybody:
    def __init__(self, borrower: Borrower, banks: dict[str, Bank]) -> None:
        self.borrower, self.banks = borrower, banks
        self.shared, self.harbour, self.reef = banks["shared"], banks["harbour"], banks["reef"]


@contextlib.contextmanager
def world(staff_issuer: str = "") -> Iterator[Everybody]:
    """Everything running, on copies of the two databases. Nobody has a copy of their own yet."""
    assert BANK_DSN and APP_DSN
    tag = uuid.uuid4().hex[:8]
    logs = Path(tempfile.mkdtemp(prefix="two-banks-"))
    roots = {d: Db(_dsn(d, "postgres")) for d in (BANK_DSN, APP_DSN)}
    made: list[tuple[str, str]] = []

    def copy(dsn: str, name: str) -> Db:
        if urlsplit(dsn).path == "/postgres":      # CI's own, thrown away after this: Supabase's image cannot copy it
            return Db(dsn)
        roots[dsn].q(f'CREATE DATABASE "{name}" TEMPLATE "{urlsplit(dsn).path[1:]}"')
        made.append((dsn, name))
        return Db(_dsn(dsn, name))

    stops: list[Callable[[], Any]] = []
    try:
        for login in ("portal_api", "authenticator"):
            roots[BANK_DSN if login == "portal_api" else APP_DSN].q(f"ALTER ROLE {login} LOGIN PASSWORD 'ci-only'")
        banks = {n: Bank(n, label, copy(BANK_DSN, f"two_{n}_{tag}"), logs) for n, label in (("shared", "Old Bank"), ("harbour", "Harbour Bank"), ("reef", "Reef Bank"))}
        app = copy(APP_DSN, f"two_app_{tag}")
        conf = logs / "postgrest.conf"
        conf.write_text(f'db-uri = "{_dsn(app.dsn, urlsplit(app.dsn).path[1:], "authenticator:ci-only")}"\ndb-schemas = "public"\ndb-extra-search-path = "public, extensions"\n'
                        f'db-anon-role = "anon"\njwt-secret = "{SECRET}"\nserver-port = {REST}\n')
        rest = subprocess.Popen([POSTGREST, str(conf)], stdout=(logs / "rest.log").open("ab"), stderr=subprocess.STDOUT)
        stops.append(rest.kill)
        front = ThreadingHTTPServer(("127.0.0.1", FRONT), _Front)
        threading.Thread(target=front.serve_forever, daemon=True).start()
        stops += [front.shutdown, front.server_close]
        until("PostgREST starts", lambda: _listens(REST), 30)
        borrower = Borrower(app, logs)
        for b in banks.values():
            stops.append(b.stop)
            b.start(staff_issuer)
        stops.append(borrower.stop)
        borrower.start(own="")
        yield Everybody(borrower, banks)
    finally:
        for stop in reversed(stops):
            stop()
        for dsn, name in made:
            roots[dsn].q(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
