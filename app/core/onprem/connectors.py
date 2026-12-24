# ruff: noqa: E501  (SQL and sentences)
"""A bank's connector: how it introduces itself, how each of its calls is checked, what its bank sees of it, and
how the bank hears that something is wrong. The messages themselves: queue.py.

Two people at the bank are needed to connect one (db/130). An administrator makes a code in the portal; the
connector, on the bank's machine, sends that code with its public keys and shows their fingerprint; a second
administrator sees the same fingerprint in Approvals and compares. The code also holds the fingerprint of
Ficium's own key, so the connector knows Ficium the same way: over the portal, not over the line it is checking.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..bank_alerts import Alert, raise_alert
from ..db import connector_session, service_session, tenant_session
from ..integration_access import refusal
from ..problems import Problem
from . import queue, wire

log = structlog.get_logger()

_LETTERS = "ABCDEFGHJKMNPQRSTVWXYZ23456789"         # none that look like another
_SIGNATURE = re.compile(r"t=(\d{1,12}),v1=([A-Za-z0-9+/=]{80,100})")
WARN_AFTER = "15 minutes"
_LINK = "/setup?section=institution&tab=on-premise"
LATEST = "1.0.0"            # the newest published connector: what the portal tells banks to install


# ── Enrolling ────────────────────────────────────────────────────────────────

def new_code() -> str:
    """FIC-, 98 random bits, and the fingerprint of Ficium's key: FIC-7KQ2M-…-4F2A-91C0-7B3D-55E1-09AC."""
    secret = "".join(secrets.choice(_LETTERS) for _ in range(20))
    ours = wire.fingerprint(wire.unb64(queue.ficium_keys()[0]))
    return "-".join(["FIC", *(secret[i:i + 5] for i in range(0, 20, 5)), *ours.split(" ")])


def code_hash(code: str) -> str:
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


def enrol(code: str, name: str, sign_key: str, seal_key: str, version: str, database: str, signature: str) -> dict[str, Any]:
    """A connector introduces itself. It can do nothing until a second administrator approves it."""
    try:
        keys = [wire.unb64(k) for k in (sign_key, seal_key)]
    except wire.WireError:
        keys = []
    if [len(k) for k in keys] != [32, 32] or not wire.signed_by(keys[0], signature, *wire.enrol_parts(code, sign_key, seal_key)):
        raise Problem(400, "bad_signature", "These keys are not signed with their private key.")
    with service_session() as conn:
        made_by = conn.execute(text("""
            SELECT created_by::text FROM institution.connector_code
             WHERE code_hash = :h AND used_at IS NULL AND expires_at > now()
        """), {"h": code_hash(code)}).scalar()
    if made_by is None:
        raise Problem(403, "code_not_valid", "This code is wrong, used, or more than an hour old. Make a new one in the portal.")
    try:
        # As the administrator who made the code: the request for approval is theirs.
        with tenant_session({"sub": made_by, "role": "authenticated"}) as conn:
            made = conn.execute(text("SELECT institution.request_connector(:h, :n, :sign, :seal, :f, :v, :d)"), {
                "h": code_hash(code), "n": name, "sign": sign_key, "seal": seal_key, "f": wire.fingerprint(*keys),
                "v": version, "d": database}).scalar_one()
    except DBAPIError as e:
        raise refusal(e) from e
    log.info("connector_enrolled", connector_id=made["id"], version=version)
    return {"connector_id": made["id"], "bank": made["bank"], "ficium_keys": queue.ficium_keys(), "next": (
        f"One step is left. A second administrator of {made['bank']} opens Approvals in the portal, compares the fingerprint "
        "with the one above and approves. You can start the connector now: it waits until then.")}


# ── Checking a call ──────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Connected:
    id: str
    institution_id: str
    version: str | None


_FIND = text("""
    SELECT c.id::text, c.institution_id::text, c.status, c.sign_key, c.version,
           c.status = 'replaced' AND EXISTS (SELECT 1 FROM integration.connector_message m
                                              WHERE m.connector_id = c.id AND m.status = 'waiting') AS still_needed
      FROM institution.connector c WHERE c.id = CAST(:id AS uuid)
""")


def authenticate(connector_id: str, signature: str, method: str, path: str, body: bytes) -> Connected:
    """The connector that signed this call, or a Problem whose sentence is for the bank's IT."""
    given = _SIGNATURE.fullmatch(signature)
    try:
        cid = str(uuid.UUID(connector_id))
    except ValueError:
        given = None
    if given is None:
        raise Problem(401, "not_a_connector", "This address is for the Ficium connector.")
    at = int(given[1])
    with connector_session() as conn:
        c = conn.execute(_FIND, {"id": cid}).first()
    if c is None or not wire.signed_by(wire.unb64(c.sign_key), given[2], *wire.request_parts(cid, at, method, path, body)):
        raise Problem(401, "not_a_connector", "Ficium does not know this connector, or its key file is another one's.")
    if (off := at - int(time.time())) and abs(off) > wire.CLOCK_S:
        raise Problem(401, "clock_wrong", f"The clock of this machine is {abs(off)} seconds {'ahead' if off > 0 else 'behind'}. Set it, then it goes on by itself.")
    if c.status == "pending":
        raise Problem(403, "connector_pending", "Waiting for a second administrator to approve this connector in the portal, under Approvals.")
    if c.status == "replaced" and not c.still_needed:
        raise Problem(403, "connector_replaced", "Another connector took over, and nothing waits for this one any more. You can switch it off.")
    if c.status not in ("active", "replaced"):
        raise Problem(403, "connector_stopped", "This connector was stopped or refused in the portal. To connect again, enrol with a new code.")
    return Connected(c.id, c.institution_id, c.version)


def seen(me: Connected, version: str | None, database: str | None, fresh: bool) -> None:
    """It called. Written every 10 seconds at most. When it has just started, whatever it was given before is due
    again at once; a new version also gets what an older one did not understand."""
    newer = bool(version) and version != me.version
    with connector_session() as conn:
        conn.execute(text("""
            UPDATE institution.connector SET last_seen_at = now(), version = coalesce(:v, version), database = coalesce(:d, database)
             WHERE id = CAST(:c AS uuid) AND (:changed OR last_seen_at IS NULL OR last_seen_at < now() - interval '10 seconds')
        """), {"c": me.id, "v": version, "d": database, "changed": newer or fresh})
        if fresh:
            conn.execute(text("""
                UPDATE integration.connector_message SET next_try_at = now()
                 WHERE connector_id = CAST(:c AS uuid) AND status = 'waiting' AND next_try_at > now()
            """), {"c": me.id})
        if newer:
            conn.execute(text("""
                UPDATE integration.connector_message SET status = 'waiting', ended_at = NULL, next_try_at = now()
                 WHERE connector_id = CAST(:c AS uuid) AND status = 'refused' AND reply_key IS NULL AND problem = 'not_known_here'
            """), {"c": me.id})


# ── What the bank sees ───────────────────────────────────────────────────────

_WAITING = """
    LEFT JOIN LATERAL (
        SELECT count(*) FILTER (WHERE m.status = 'waiting')::int AS waiting,
               count(*) FILTER (WHERE m.status = 'refused')::int AS refused,
               min(m.created_at) FILTER (WHERE m.status = 'waiting') AS waiting_since,
               (array_agg(m.problem ORDER BY m.created_at DESC) FILTER (WHERE m.problem IS NOT NULL))[1] AS problem
          FROM integration.connector_message m
         WHERE m.connector_id = c.id AND m.reply_key IS NULL AND m.status <> 'done') q ON true
"""
# nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL)
_STATUS = text(f"""
    SELECT c.id::text, c.name, c.status, c.fingerprint, c.version, c.database, c.created_at, c.approved_at, c.ended_at, c.rejection_note,
           institution.user_display_name(c.institution_id, c.requested_by) AS requested_by,
           institution.user_display_name(c.institution_id, c.approved_by) AS approved_by,
           (SELECT coalesce(nullif(btrim(m.full_name), ''), m.email) FROM institution.member m WHERE m.id = c.ended_by) AS ended_by,
           c.last_seen_at, coalesce(c.status = 'active' AND c.last_seen_at > now() - make_interval(secs => :online), false) AS online,
           q.waiting, q.refused, q.waiting_since, q.problem
      FROM institution.connector c {_WAITING}
     WHERE c.institution_id = CAST(:i AS uuid)
     ORDER BY c.status = 'active' DESC, c.status = 'pending' DESC, c.created_at DESC LIMIT 20
""")
PROBLEMS = {
    "database": "Your database refused it. The connector's log says why.",
    "not_known_here": "The connector is too old for this. Install the newest version.",
    "does_not_open": "It was sealed for another key file. Call Ficium.",
    "file_damaged": "A file arrived damaged. Call Ficium.",
    "file_exists": "A file with this name is already there with other content. Call Ficium.",
}


def status(institution_id: str) -> dict[str, Any]:
    with service_session() as conn:
        bank = conn.execute(text("""
            SELECT deployment_model = 'on_prem' AS on_premise, institution.client_records(id) AS records
              FROM institution.institution WHERE id = CAST(:i AS uuid)
        """), {"i": institution_id}).one()
        rows = conn.execute(_STATUS, {"i": institution_id, "online": queue.ONLINE_S}).mappings().all()
    return {"on_premise": bank.on_premise, "available": queue.ready(), "latest_version": LATEST, "connectors": [
        {**r, "problem": PROBLEMS.get(r["problem"], r["problem"])} for r in rows]}


# nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL)
_OVERVIEW = text(f"""
    SELECT i.id::text AS bank, c.name, c.version, c.database, c.last_seen_at,
           coalesce(c.last_seen_at > now() - make_interval(secs => :online), false) AS online,
           coalesce(q.waiting, 0) AS waiting, coalesce(q.refused, 0) AS refused, q.problem
      FROM institution.institution i
      LEFT JOIN institution.connector c ON c.institution_id = i.id AND c.status = 'active' {_WAITING}
     WHERE i.deployment_model = 'on_prem'
""")


def overview(conn: Session) -> dict[str, dict[str, Any]]:
    """Every on-premise bank's connector, for Ficium's own staff. Without a name: none is connected."""
    return {r.pop("bank"): r for r in map(dict, conn.execute(_OVERVIEW, {"online": queue.ONLINE_S}).mappings())}


# ── When something is wrong ──────────────────────────────────────────────────

_LATE = f"""EXISTS (SELECT 1 FROM integration.connector_message m WHERE m.connector_id = c.id AND m.reply_key IS NULL
                     AND (m.status = 'refused' OR m.status = 'waiting' AND m.created_at < now() - interval '{WARN_AFTER}'))"""
_AWAY = f"coalesce(c.last_seen_at, c.approved_at) < now() - interval '{WARN_AFTER}'"
# nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL)
_WELL_AGAIN = text(f"UPDATE institution.connector c SET warned_at = NULL WHERE c.status = 'active' AND c.warned_at IS NOT NULL AND NOT {_AWAY} AND NOT {_LATE}")
# nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text  (constant SQL)
_WARN = text(f"""
    UPDATE institution.connector c SET warned_at = now()
     WHERE c.status = 'active' AND c.warned_at IS NULL AND ({_AWAY} OR {_LATE})
    RETURNING c.id::text, c.institution_id::text, c.name, {_AWAY} AS away
""")


def watch() -> list[Alert]:
    """Tell a bank once when its connector has been silent for a while, or cannot store something. Safe on
    several replicas: each notice is taken once."""
    with service_session() as conn:
        conn.execute(_WELL_AGAIN)
        out = []
        for c in conn.execute(_WARN).all():
            log.warning("connector_away" if c.away else "connector_cannot_keep", connector_id=c.id, institution_id=c.institution_id)
            title, body = (
                ("Your database is not connected to Ficium", f"The connector {c.name} has not called for {WARN_AFTER}. Client details "
                 "cannot be shown until it is back. Nothing is lost: what is new waits, sealed, until it can be stored.") if c.away else
                ("Something could not be stored in your database", f"The connector {c.name} is connected, but your database has not "
                 "taken everything. See Setup, On-premise. Nothing is lost: it waits, sealed."))
            out.append(raise_alert(conn, c.institution_id, title, body, _LINK, {"connector_id": c.id}))
        return out


def tidy_codes() -> None:
    with service_session() as conn:
        conn.execute(text("DELETE FROM institution.connector_code WHERE expires_at < now() - interval '1 day'"))
