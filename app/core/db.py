# =============================================================================
# ficium-portal-api — Database core (psycopg2 + SQLAlchemy)
#
# Uses psycopg2 (sync) via SQLAlchemy connection pool.
# Connects via Supabase transaction pooler (port 6543, pgbouncer).
#
# RLS contract: every request, inside tenant_session():
#   1. set_config('request.jwt.claims', ...) so auth.uid() / auth.jwt()
#      resolve for RLS policies.
#   2. SET LOCAL ROLE authenticated, so RLS is actually evaluated. The
#      pooler connects as `postgres`, which carries BYPASSRLS — without
#      this role switch every RLS policy on every table is silently
#      inert, regardless of how correct the policy itself is. (This was
#      previously omitted — see incident notes below.)
#
# Both are SET LOCAL / transaction-scoped, auto-resetting on COMMIT or
# ROLLBACK, which is required and safe under pgbouncer transaction-mode
# pooling (session state resets between transactions anyway).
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

import json
import os
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

import structlog
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from .config import settings

log = structlog.get_logger()

_engine = None
_SessionLocal = None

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


def init_pool() -> None:
    global _engine, _SessionLocal
    if _engine is None:
        tls = ssl_connect_args(settings.db_ssl_root_cert, settings.db_sslmode)
        if tls["sslmode"] == "require":
            log.warning("db_tls_unverified",
                        detail="Portal DB server certificate is not checked: set DB_SSL_ROOT_CERT")
        _engine = create_engine(
            settings.database_url,
            pool_size=settings.db_pool_min,
            max_overflow=settings.db_pool_max - settings.db_pool_min,
            pool_pre_ping=True,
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
        _SessionLocal = sessionmaker(bind=_engine, autocommit=False, autoflush=False)
        log.info("db_pool_ready", min=settings.db_pool_min, max=settings.db_pool_max,
                 sslmode=tls["sslmode"])


def close_pool() -> None:
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
        _engine = None
        _SessionLocal = None
        log.info("db_pool_closed")


def _session_or_raise() -> sessionmaker:
    if _SessionLocal is None:
        raise RuntimeError("DB pool not initialised — call init_pool() at startup.")
    return _SessionLocal




@contextmanager
def tenant_session(claims: dict[str, Any]) -> Generator[Session]:
    """
    Yield a DB session scoped to ONE request's identity, with RLS ENFORCED.

    Two steps inside the transaction, in this order:
      1. set_config('request.jwt.claims', ...) so auth.uid() / auth.jwt()
         resolve for the RLS policies.
      2. SET LOCAL ROLE authenticated so Postgres actually APPLIES those
         policies. The pooler logs in as the `postgres` role, which carries
         BYPASSRLS — without this role switch, RLS never fires and tenant
         isolation depends entirely on each query remembering its WHERE
         clause. Switching to `authenticated` (no BYPASSRLS) makes RLS the
         real backstop: a forgotten filter can no longer leak across tenants.

    Both are SET LOCAL / transaction-scoped, so they auto-reset on COMMIT or
    ROLLBACK — safe under pgbouncer transaction-mode pooling, which resets
    session state between transactions anyway.

    NOTE: `authenticated` must hold USAGE + the necessary table grants on
    every schema the routers touch (admin, catalog, identity, institution,
    marketplace, governance, portal_admin). Migrations 09 and 10 establish
    these grants and the catalog read policies. Privileged work that must
    bypass RLS uses service_session() instead.
    """
    SessionLocal = _session_or_raise()
    claims_json = json.dumps(claims, separators=(",", ":"))
    session = SessionLocal()
    try:
        # One round trip for both steps (was two): set_config('role', ...,
        # true) is SET LOCAL ROLE. Verified on the Portal DB that it leaves
        # current_user = authenticated with rolbypassrls = false. Every API
        # call pays each DB round trip, so this matters when the API and
        # the database are in different regions.
        # The same statement also undoes two settings a pooled connection can
        # carry over from an earlier client (pg_dump sets both for its
        # session, and Supabase's pooler does not reset them): row_security
        # off makes every RLS query fail, and restrict_nonsystem_relation_kind
        # (Postgres 17+) blocks views. Both reset with the transaction.
        session.execute(
            text("SELECT set_config('request.jwt.claims', :c, true), "
                 "set_config('role', 'authenticated', true), "
                 "set_config('row_security', 'on', true), "
                 "CASE WHEN current_setting('restrict_nonsystem_relation_kind', true) IS NOT NULL "
                 "THEN set_config('restrict_nonsystem_relation_kind', '', true) END"),
            {"c": claims_json},
        )
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def service_session() -> Generator[Session]:
    """
    Privileged session for platform work outside one tenant's RLS scope.

    SET LOCAL ROLE portal_service (db/081): reads and writes Ficium tables and
    bypasses RLS, but owns nothing and cannot change structure. The login
    (portal_api) holds no rights of its own, so a session that skipped this
    switch would fail rather than run as the table owner. Transaction-scoped,
    like tenant_session(), so it resets on COMMIT or ROLLBACK.
    """
    SessionLocal = _session_or_raise()
    session = SessionLocal()
    try:
        # One round trip: the role switch, plus the same carried-over settings as in
        # tenant_session() (views would otherwise be refused).
        session.execute(text(
            "SELECT set_config('role', 'portal_service', true), "
            "set_config('row_security', 'on', true), "
            "CASE WHEN current_setting('restrict_nonsystem_relation_kind', true) IS NOT NULL "
            "THEN set_config('restrict_nonsystem_relation_kind', '', true) END"
        ))
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
