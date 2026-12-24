# =============================================================================
# ficium-portal-api — Database core (psycopg2 + SQLAlchemy)
#
# Uses psycopg2 (sync) via SQLAlchemy connection pool.
# Connects via Supabase transaction pooler (port 6543, pgbouncer).
#
# RLS contract: every transaction of a tenant_session() starts with
#   1. set_config('request.jwt.claims', ...) so auth.uid() / auth.jwt()
#      resolve for RLS policies.
#   2. SET LOCAL ROLE authenticated, so RLS is actually evaluated. The API
#      logs in as portal_api (db/081), which has no rights of its own: a
#      statement without a role fails instead of seeing every bank.
#
# Both are SET LOCAL / transaction-scoped, auto-resetting on COMMIT or
# ROLLBACK, which is required and safe under pgbouncer transaction-mode
# pooling (session state resets between transactions anyway). _session()
# takes them again when the next transaction starts.
#
# `authenticated` must hold USAGE + table grants on every schema/table the
# routers touch (institution, marketplace, catalog, governance, audit,
# portal_admin, admin) — verified current as of 2026-06-30.
#
# INCIDENT (2026-06-30): the SET LOCAL ROLE step was missing entirely.
# Every tenant_conn-based endpoint ran as `postgres` (BYPASSRLS=true),
# so all RLS policies — not just product/institution scoping added that
# day, every pre-existing one too — were never enforced; only each
# endpoint's own explicit WHERE clauses provided any isolation, and at
# least one endpoint (GET /marketplace/requests) had none. Restored the
# role switch and granted the few tables that were missing `authenticated`
# grants as a result (institution.doc, institution.doc_type,
# institution.compliance, marketplace.bid_benefit).
# =============================================================================

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, Literal

import structlog
from sqlalchemy import TextClause, create_engine, event, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session, SessionTransaction, sessionmaker

from .config import settings

log = structlog.get_logger()

# Pools, so that a request can never wait for itself.
#   held   connections a dependency keeps for a whole request (tenant_conn, service_conn).
#          At most one per slot; take_slot() waits for a slot on the event loop, so a
#          waiting request keeps no worker thread and those that hold a connection always
#          find one to finish on.
#   short  sessions opened and closed inside one function. A request that already holds a
#          connection takes these too (audit, four-eyes, webhooks): out of one shared pool,
#          enough requests doing that at once would each hold one and wait for another.
#   bank   what goes to and from the connectors of on-premise banks (core/onprem/queue.py) and
#          nothing else: one slow connector cannot use up what the other banks' requests need.
Pool = Literal["held", "short", "bank"]
BANK_POOL = 4
_engines: list[Engine] = []
_held: sessionmaker | None = None
_short: sessionmaker | None = None
_bank: sessionmaker | None = None
_slots: asyncio.Semaphore | None = None
SLOT_WAIT_S = 10.0

# There is deliberately no engine for the borrower (App) database: all traffic
# with the borrower app goes through the integration contract (Oct 2026).


_SSLMODES = ("verify-full", "verify-ca", "require")


def ssl_connect_args(root_cert: str, mode_override: str = "") -> dict[str, str]:
    """libpq TLS arguments for the Portal DB.

    With Supabase's CA the server is authenticated (verify-full); without it the link is
    only encrypted (require), which a man in the middle can still answer. The CA may be
    given as PEM text (convenient as a Railway variable) or as a file path.
    """
    cert = (root_cert or "").strip()
    mode = (mode_override or "").strip().lower()
    if mode and mode not in _SSLMODES:
        raise ValueError(f"DB_SSLMODE must be one of {', '.join(_SSLMODES)}")
    if not cert:
        if mode and mode != "require":
            raise ValueError(f"DB_SSLMODE={mode} needs DB_SSL_ROOT_CERT")
        return {"sslmode": "require"}
    if "BEGIN CERTIFICATE" in cert:
        fd, path = tempfile.mkstemp(prefix="portal-db-ca-", suffix=".crt")
        with os.fdopen(fd, "w") as f:
            f.write(cert if cert.endswith("\n") else cert + "\n")
        os.chmod(path, 0o600)
    else:
        if not os.path.isfile(cert):
            raise ValueError("DB_SSL_ROOT_CERT is neither PEM text nor an existing file")
        path = cert
    return {"sslmode": mode or "verify-full", "sslrootcert": path}


def _make_engine(tls: dict[str, str], size: int) -> Engine:
    return create_engine(
        settings.database_url,
        # Opened when first needed, then kept: opening one (TLS, sign-in) costs more than most
        # requests, and SQLAlchemy closes "overflow" connections as soon as they are free.
        pool_size=size,
        max_overflow=0,
        pool_pre_ping=True,
        # Error text and logs show the SQL but never its values (secrets, personal data).
        hide_parameters=True,
        # Recycle connections before Supabase's pooler drops idle ones
        # (default server idle timeout is ~10 min). Without this, a
        # connection can go stale in the pool and the next request eats a
        # "server closed the connection unexpectedly" before pre_ping
        # replaces it. 5 min stays safely under the server timeout.
        pool_recycle=300,
        connect_args={
            **tls,
            # TCP keepalives keep long-lived pooled connections from being
            # silently reaped by intermediate NAT/load balancers.
            "keepalives": 1,
            "keepalives_idle": 30,
            "keepalives_interval": 10,
            "keepalives_count": 5,
        },
    )


def init_pool() -> None:
    global _held, _short, _bank, _slots
    if _engines:
        return
    tls = ssl_connect_args(settings.db_ssl_root_cert, settings.db_sslmode)
    if tls["sslmode"] == "require":
        log.warning("db_tls_unverified",
                    detail="Portal DB server certificate is not checked: set DB_SSL_ROOT_CERT")
    total = max(settings.db_pool_max, 2)
    held, short = total // 2, total - total // 2
    _engines[:] = [_make_engine(tls, size) for size in (held, short, BANK_POOL)]
    _held, _short, _bank = (
        sessionmaker(bind=e, autocommit=False, autoflush=False) for e in _engines)
    _slots = asyncio.Semaphore(held)
    log.info("db_pool_ready", held=held, short=short, sslmode=tls["sslmode"])


def close_pool() -> None:
    global _held, _short, _bank, _slots
    if _engines:
        for engine in _engines:
            engine.dispose()
        _engines.clear()
        _held = _short = _bank = _slots = None
        log.info("db_pool_closed")


def _session_or_raise(pool: Pool) -> sessionmaker:
    maker = {"held": _held, "short": _short, "bank": _bank}[pool]
    if maker is None:
        raise RuntimeError("DB pool not initialised — call init_pool() at startup.")
    return maker


async def take_slot() -> asyncio.Semaphore:
    """Wait for the right to hold one connection for a whole request; release() what this
    returns. Raises TimeoutError after SLOT_WAIT_S: better a clear "busy" than a hang."""
    if _slots is None:
        raise RuntimeError("DB pool not initialised — call init_pool() at startup.")
    slots = _slots
    async with asyncio.timeout(SLOT_WAIT_S):
        await slots.acquire()
    return slots


# Both kinds also undo two settings a pooled connection can carry over from an earlier client
# (pg_dump sets both for its session, and Supabase's pooler does not reset them): row_security
# off makes every RLS query fail, and restrict_nonsystem_relation_kind (Postgres 17+) blocks views.
_CLEAN = ("set_config('row_security', 'on', true), "
          "CASE WHEN current_setting('restrict_nonsystem_relation_kind', true) IS NOT NULL "
          "THEN set_config('restrict_nonsystem_relation_kind', '', true) END")
# set_config('role', ..., true) is SET LOCAL ROLE. One statement each: every API call pays each
# round trip to the database. Constant SQL; the claims are a bound value.
# nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
_AS_TENANT = text("SELECT set_config('request.jwt.claims', :c, true), "
                  f"set_config('role', 'authenticated', true), {_CLEAN}")
# nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
_AS_SERVICE = text(f"SELECT set_config('role', 'portal_service', true), {_CLEAN}")


@contextmanager
def _session(pool: Pool, take_role: TextClause, params: dict[str, Any]) -> Generator[Session]:
    """A session that takes its role at the start of every transaction.

    The role lasts for one transaction (SET LOCAL), which keeps it from leaking to the next user
    of a pooled connection. So it is taken again after each commit or rollback: code that saves
    and carries on keeps its caller's rights, and no statement ever runs without a role. It used
    to be taken once, when the session was opened; whatever came after a commit then failed
    ("permission denied"), so a document signed by everyone was never sealed."""
    session = _session_or_raise(pool)()

    @event.listens_for(session, "after_begin")
    def _take_role(_session: Session, tx: SessionTransaction, connection: Connection) -> None:
        if not tx.nested:       # a savepoint is still the same transaction
            connection.execute(take_role, params)

    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def tenant_session(claims: dict[str, Any], *, held: bool = False) -> Generator[Session]:
    """
    A DB session scoped to ONE request's identity, with RLS ENFORCED.

    At the start of each transaction:
      1. set_config('request.jwt.claims', ...) so auth.uid() / auth.jwt()
         resolve for the RLS policies.
      2. SET LOCAL ROLE authenticated so Postgres actually APPLIES those
         policies: a forgotten filter cannot leak across tenants. The login
         itself (portal_api, db/081) has no rights at all.

    NOTE: `authenticated` must hold USAGE + the necessary table grants on
    every schema the routers touch (catalog, institution, marketplace,
    governance, billing, audit). Migrations establish these grants and the
    read policies. Privileged work that must
    bypass RLS uses service_session() instead.
    """
    claims_json = json.dumps(claims, separators=(",", ":"))
    with _session("held" if held else "short", _AS_TENANT, {"c": claims_json}) as session:
        yield session


@contextmanager
def service_session(*, held: bool = False) -> Generator[Session]:
    """
    Privileged session for platform work outside one tenant's RLS scope.

    SET LOCAL ROLE portal_service (db/081): reads and writes Ficium tables and
    bypasses RLS, but owns nothing and cannot change structure. The login
    (portal_api) holds no rights of its own.
    """
    with _session("held" if held else "short", _AS_SERVICE, {}) as session:
        yield session


@contextmanager
def connector_session() -> Generator[Session]:
    """service_session() on connections of its own, for core/onprem/ (see the pools above)."""
    with _session("bank", _AS_SERVICE, {}) as session:
        yield session
