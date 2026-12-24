# ruff: noqa: E501  (SQL)
"""Giving a bank its own data to keep.

Each function returns what to store here: for an on-premise bank a reference, for every other bank the value it
was given, unchanged. The value itself is queued for the bank, sealed, in the caller's transaction. So a caller
writes one line and needs to know nothing about where a bank keeps its data:

    notes = keep.text(conn, bank, "stage note", body.notes, deal=pipeline_id)

If a caller forgets, the database refuses the plain value (db/130): a mistake is an error, not a leak.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any

from sqlalchemy import text as sql
from sqlalchemy.orm import Session

from ..config import settings
from . import queue, refs

_TTL_S = 30.0
_known: dict[str, tuple[float, bool]] = {}


def keeps_own(conn: Session, institution_id: Any) -> bool:
    """Is this an on-premise bank? Remembered for half a minute. Works in the bank's own session too."""
    bank, now = str(institution_id), time.monotonic()
    hit = _known.get(bank)
    if hit is None or now - hit[0] > _TTL_S:
        hit = _known[bank] = (now, bool(conn.execute(sql(
            "SELECT deployment_model = 'on_prem' FROM institution.institution WHERE id = CAST(:i AS uuid)"), {"i": bank}).scalar()))
    return hit[1]


def forget(institution_id: Any) -> None:
    """This bank was moved: ask again."""
    _known.pop(str(institution_id), None)


def _write(conn: Session, bank: str, about: str, *rows: tuple[str, str, dict[str, Any]]) -> None:
    as_of = time.time_ns() // 1000
    queue.post(conn, queue.connector_of(conn, bank), about, {"op": "write", "rows": [
        {"table": table, "id": row, "as_of": as_of, "values": {k: None if v is None else str(v) for k, v in values.items()}}
        for table, row, values in rows]})


# ── Clients ──────────────────────────────────────────────────────────────────

def client(conn: Session, institution_id: Any, request_id: str, identity: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """What to store here for this client, and their row at the bank (None: not an on-premise bank). Once that is
    stored, give the bank the client itself with send_client(), in the same transaction."""
    if not keeps_own(conn, institution_id):
        return identity, None
    queue.connector_of(conn, str(institution_id))       # fails now, not after the acceptance
    # A bank that bid with its name may know them already (db/107): then it is the same row.
    row = conn.execute(sql("""
        SELECT replace(bank_record::text, '-', '') FROM marketplace.identity_disclosure
         WHERE request_id = CAST(:r AS uuid) AND institution_id = CAST(:i AS uuid)
    """), {"r": request_id, "i": str(institution_id)}).scalar() or refs.new_row()
    # The birth date's column takes dates only: birth_date() puts its reference back when the row is read.
    return {**{c: refs.ref("client", row, c) if identity.get(c) else None for c in refs.CLIENT_COLUMNS},
            "date_of_birth": None, "bank_record": row}, row


def send_client(conn: Session, institution_id: Any, row: str, identity: dict[str, Any], **about: Any) -> None:
    # Only what was given: a detail the bank had before stays.
    _write(conn, str(institution_id), "client",
           ("client", row, {**{c: identity[c] for c in refs.CLIENT_COLUMNS if identity.get(c)}, **about}))


def birth_date(row: dict[str, Any]) -> dict[str, Any]:
    """A client's row as read from here (with bank_record), with the reference for the birth date in it."""
    record = row.pop("bank_record", None)
    if record is not None:
        row["date_of_birth"] = refs.ref("client", str(record).replace("-", ""), "date_of_birth")
    return row


# ── What staff write about a client ──────────────────────────────────────────

def text(conn: Session, institution_id: Any, kind: str, body: str | None, *, deal: Any = None, least: int = 1) -> str | None:
    """A note, a reason, a comment. `least`: a shorter one is given back as it is, for the database to refuse in
    its own words ("Give a reason (at least 5 characters)")."""
    if body is None or len(body.strip()) < least or refs.is_ref(body) or not keeps_own(conn, institution_id):
        return body
    return _text(conn, str(institution_id), kind, body.strip(), refs.new_row(), deal)


def inside[T](conn: Session, institution_id: Any, kind: str, value: T, *, deal: Any = None) -> T:
    """text() on every text inside a list or a dict: for what has no fixed shape."""
    def each(v: Any) -> Any:
        if isinstance(v, str):
            return text(conn, institution_id, kind, v, deal=deal)
        if isinstance(v, dict):
            return {k: each(x) for k, x in v.items()}
        return [each(x) for x in v] if isinstance(v, list) else v

    out: T = each(value)
    return out


def number(conn: Session, institution_id: Any, kind: str, body: str, *, deal: Any = None) -> str:
    """An account or file number of the bank's own systems. The same number always gives the same reference, so
    the rule that no two deals share one goes on working. Keyed: from the reference nobody can try numbers out."""
    if not body.strip() or refs.is_ref(body) or not keeps_own(conn, institution_id):
        return body
    row = hmac.new(settings.secrets_key.encode(), f"{institution_id}|{kind}|{body.strip()}".encode(), hashlib.sha256)
    return _text(conn, str(institution_id), kind, body.strip(), row.hexdigest()[:32], deal)


def _text(conn: Session, bank: str, kind: str, body: str, row: str, deal: Any) -> str:
    who = refs.caller.get()
    _write(conn, bank, "text", ("text", row, {
        "deal_id": str(deal) if deal else None, "kind": kind, "author": who.name if who else None, "body": body}))
    return refs.ref("text", row, "body")


# ── Documents ────────────────────────────────────────────────────────────────

def path(conn: Session, institution_id: Any, name: str) -> str:
    """Where a file goes: at the bank when it keeps its own. The bank's id leads the path, so one is no use to another."""
    return f"{refs.PATH}{institution_id}/{name.removeprefix(f'{institution_id}/')}" if keeps_own(conn, institution_id) else name


def file_name(conn: Session, institution_id: Any, stored_at: str | None, name: str | None, **about: Any) -> str | None:
    """A file's own name often says whose it is ("Payslip Ann Li.pdf")."""
    if not name or not stored_at or not stored_at.startswith(refs.PATH) or refs.is_ref(name):
        return name
    row = refs.document_row(stored_at)
    _write(conn, str(institution_id), "document", ("document", row, {"path": stored_at, "file_name": name[:300], **about}))
    return refs.ref("document", row, "file_name")


# ── Deals: a copy for the bank's own reports ─────────────────────────────────

_DEAL = sql("""
    SELECT replace(ba.bank_record::text, '-', '') AS client_id, lp.request_id, lp.bid_id,
           upper(left(lp.consumer_id::text, 8)) AS reference, p.label AS product, r.currency::text AS currency,
           lp.deal_amount AS amount, lp.deal_rate AS rate, lp.deal_term_months AS term_months, lp.status::text AS status,
           d.label AS stage, lp.started_at, lp.completed_at, lp.closed_at, b.booked_on, b.disbursed_amount,
           (SELECT c.outcome FROM marketplace.credit_decision c WHERE c.pipeline_id = lp.id ORDER BY c.created_at DESC LIMIT 1) AS credit_outcome
      FROM marketplace.loan_pipeline lp
      JOIN marketplace.request r ON r.id = lp.request_id
      JOIN catalog.product p ON p.id = r.product_id
      LEFT JOIN marketplace.bid_acceptance ba ON ba.request_id = lp.request_id AND ba.institution_id = lp.institution_id
      LEFT JOIN marketplace.pipeline_stage_instance s ON s.id = lp.current_stage_id
      LEFT JOIN institution.pipeline_stage_def d ON d.id = s.stage_def_id
      LEFT JOIN marketplace.loan_booking b ON b.pipeline_id = lp.id
     WHERE lp.id = CAST(:d AS uuid) AND lp.institution_id = CAST(:i AS uuid)
""")


def deal(conn: Session, institution_id: Any, deal_id: Any) -> None:
    """The deal as it is now, for the bank's own reports. Sent whenever something about it is announced
    (core/webhooks.queue_event)."""
    if not deal_id or not keeps_own(conn, institution_id):
        return
    row = conn.execute(_DEAL, {"d": str(deal_id), "i": str(institution_id)}).mappings().first()
    if row is not None:
        _write(conn, str(institution_id), "deal", ("deal", str(deal_id), dict(row)))
