# =============================================================================
# ficium-portal-api — E-Signature router (inst:esign)
#
# Envelope lifecycle for offer letters / mandates, gated on an APPROVED
# approval-engine instance (enforced in SQL — db/008_esign.sql).
#
# Two surfaces:
#   /esign/*          institution side (JWT, tenant_conn)
#   /esign/public/*   signer ceremony (NO JWT — auth is the unguessable
#                     signer token, stored as SHA-256 only; uses
#                     service_session because there is no tenant context
#                     before the token resolves; every state transition
#                     still runs through SECURITY DEFINER functions).
#
# Email: Resend. In production a missing RESEND_API_KEY or a failed send is an
# error the caller sees (502): the envelope is not created / the code is not
# considered sent. Only outside production (settings.env != "production") is the
# message logged instead, so dev works without a mail provider. A signing link
# or one-time code is never written to production logs.
# Storage: Supabase Storage REST, same pattern as documents.py
# (PORTAL_SUPABASE_URL + PORTAL_SUPABASE_SERVICE_KEY), bucket
# `institution-docs` under esign/.
# =============================================================================

from __future__ import annotations

import hashlib
import hmac
import html as _html
import io
import json
import os
import secrets
import time
from typing import Any

import httpx
import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from sqlalchemy import Row, text
from sqlalchemy.orm import Session

from ..core import api_traffic, offer_gate
from ..core.aio import run_async
from ..core.client_ip import client_ip
from ..core.config import settings
from ..core.db import service_session
from ..core.onprem import keep, refs
from ..core.onprem.filling import filled
from ..core.onprem.queue import BankStoreError
from ..core.ratelimit import limiter
from ..core.storage import storage_download as _storage_download
from ..core.storage import storage_signed_url as _storage_signed_url
from ..core.storage import storage_upload as _storage_upload
from ..deps import current_claims as get_claims
from ..deps import for_the_bank, refuse_viewer, service_conn, tenant_conn


def _row_or_500(row: Row[Any] | None, context: str) -> Row[Any]:
    """Narrow Row | None from SQL function calls that must return a row."""
    if row is None:
        log.error("esign_missing_row", context=context)
        raise HTTPException(status_code=500, detail="Internal error.")
    return row


log = structlog.get_logger()

router = APIRouter(prefix="/esign", tags=["esign"])

MODULE_KEY = "inst:esign"
OTP_TTL_MIN = 10
OTP_MAX_ATTEMPTS = 5
# Each new code resets the per-code attempts, so codes themselves are capped per signer: without
# this, anyone holding a signing link could request codes forever (5 guesses each) and flood the
# signer's inbox. 5 codes an hour = at most 25 guesses an hour against a 1-in-a-million code.
OTP_MAX_SENDS_PER_HOUR = 5


# ── helpers ──────────────────────────────────────────────────────────────────

def _require_module(claims: dict) -> None:
    role = claims.get("user_role", "")
    if role in ("super_admin", "institution_super_admin"):
        return
    if MODULE_KEY not in claims.get("module_permissions", []):
        raise HTTPException(status_code=403, detail=f"Requires '{MODULE_KEY}'.")


def _row(r) -> dict:
    return dict(r._mapping)


def _otp_pepper() -> bytes:
    pepper = os.environ.get("ESIGN_OTP_PEPPER", "")
    if not pepper:
        raise HTTPException(status_code=500, detail="ESIGN_OTP_PEPPER not configured.")
    return pepper.encode()


def _otp_hash(otp: str) -> str:
    return hmac.new(_otp_pepper(), otp.encode(), hashlib.sha256).hexdigest()


def _new_token() -> tuple[str, str]:
    raw = f"fic_sign_{secrets.token_hex(32)}"
    return raw, hashlib.sha256(raw.encode()).hexdigest()


class EmailNotSent(Exception):
    """The message did not leave: no provider configured, refused, or unreachable."""


def _e(v: Any) -> str:
    """Escape caller-supplied text for an email body (names, titles)."""
    return _html.escape(str(v), quote=True)


async def _send_email(to: str, subject: str, html: str) -> None:
    if api_traffic.paused("mail.out"):
        api_traffic.record("mail.out", api_traffic.BLOCKED)
        raise EmailNotSent("email sending is paused")
    api_key = os.environ.get("RESEND_API_KEY")
    if not api_key:
        if settings.env == "production":
            log.error("esign_email_not_configured", to_domain=to.rsplit("@", 1)[-1])
            raise EmailNotSent("email is not configured")
        log.warning("esign_email_dev_mode", to=to, subject=subject, body=html)
        return
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "from": os.environ.get("ESIGN_EMAIL_FROM", "Ficium <no-reply@ficium.net>"),
                    "to": [to], "subject": subject, "html": html,
                },
            )
    except httpx.HTTPError as e:
        api_traffic.record("mail.out", api_traffic.NETWORK, started, type(e).__name__)
        log.error("esign_email_unreachable", error=type(e).__name__)
        raise EmailNotSent("email provider unreachable") from e
    api_traffic.record("mail.out", api_traffic.outcome_for_status(resp.status_code), started,
                       f"HTTP {resp.status_code}" if resp.status_code >= 500 else None)
    if resp.status_code not in (200, 201):
        log.error("esign_email_failed", status=resp.status_code, detail=resp.text[:300])
        raise EmailNotSent(f"email provider refused ({resp.status_code})")


def _email_failed(what: str) -> HTTPException:
    return HTTPException(
        status_code=502,
        detail=f"{what} could not be emailed, so nothing was sent. Try again shortly.",
    )


# ── institution side ─────────────────────────────────────────────────────────

@router.post("/envelopes")
def create_envelope(
    body: dict = Body(...),
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    """
    body: { entity_type, entity_id, approval_instance_id, title, document_path,
            expires_hours?, borrower_name, borrower_email, borrower_ref?,
            countersigner_name, countersigner_email, countersigner_ref }
    Approval gate enforced in institution.esign_create_envelope().
    """
    _require_module(claims)
    refuse_viewer(claims)
    iid = claims["institution_id"]

    # The server, not the client's label, decides whether approval is needed:
    # every envelope against a deal needs that deal's approved credit decision.
    if offer_gate.is_deal(conn, iid, body["entity_id"]):
        gate = offer_gate.deal_approval(conn, iid, body["entity_id"])
        if not gate.approved:
            raise HTTPException(status_code=409, detail=gate.message)
        body["approval_instance_id"] = gate.instance_id
        derived = offer_gate.envelope_type_for_generation(
            conn, iid, body.get("doc_generation_id"), body["document_path"])
        if derived:
            body["entity_type"] = derived

    # An on-premise bank: the letter comes from its database, and the client's name and address are
    # stored here as references only. The two emails need them in words.
    if keep.keeps_own(conn, iid) and not str(body["document_path"]).startswith(refs.PATH):
        raise HTTPException(status_code=422, detail="Choose a letter made here from one of your templates.")
    client_name, client_email = filled([body["borrower_name"], body["borrower_email"]], iid)
    doc = run_async(_storage_download, body["document_path"])
    doc_hash = hashlib.sha256(doc).hexdigest()

    b_raw, b_hash = _new_token()
    c_raw, c_hash = _new_token()
    signers = [
        {"party": "borrower", "sign_order": 1,
         "display_name": keep.text(conn, iid, "signer name", body["borrower_name"], deal=body["entity_id"]),
         "email": keep.text(conn, iid, "signer email", body["borrower_email"], deal=body["entity_id"]),
         "user_ref": str(body.get("borrower_ref") or ""), "token_sha256": b_hash},
        {"party": "institution", "sign_order": 2,
         "display_name": body["countersigner_name"], "email": body["countersigner_email"],
         "user_ref": str(body["countersigner_ref"]), "token_sha256": c_hash},
    ]
    try:
        row = conn.execute(text("""
            SELECT institution.esign_create_envelope(
              :iid, :entity_type, :entity_id, :approval_instance, :title,
              :document_path, :doc_hash,
              now() + make_interval(hours => :expires_hours), :uid,
              CAST(:signers AS jsonb)) AS id
        """), {
            "iid": claims["institution_id"], "uid": claims["sub"],
            "entity_type": body["entity_type"], "entity_id": body["entity_id"],
            "approval_instance": body.get("approval_instance_id"),
            "title": body["title"], "document_path": body["document_path"],
            "doc_hash": doc_hash,
            "expires_hours": int(body.get("expires_hours") or 72),
            "signers": json.dumps(signers),
        }).fetchone()
    except Exception as e:  # noqa: BLE001
        if "ESIGN_APPROVAL_NOT_GRANTED" in str(e):
            conn.rollback()
            raise HTTPException(
                status_code=409,
                detail="This document needs an approved credit decision before it "
                       "can be sent. Open the deal's credit stage to see who has it.",
            ) from e
        raise
    row = _row_or_500(row, "esign_create_envelope")
    env_id = str(row.id)
    conn.execute(text(
        "UPDATE institution.esign_envelope SET status = 'sent' WHERE id = :id"
    ), {"id": env_id})
    conn.execute(text(
        "SELECT institution.esign_append_event(:id, NULL, 'sent', CAST(:d AS jsonb))"
    ), {"id": env_id, "d": json.dumps({"to": signers[0]["email"]})})

    # Email first, commit after: an envelope is only 'sent' if both emails left.
    # On failure the transaction is rolled back and the officer gets a 502.
    base = os.environ.get("CLIENT_APP_URL", "https://app.ficium.net")
    ttl = int(body.get("expires_hours") or 72)
    title = _e(body["title"])
    try:
        run_async(
            _send_email,
            client_email, f"Action required: sign {body['title']}",
            f"<p>Dear {_e(client_name)},</p>"
            f"<p>Please review and sign: <a href='{base}/sign/{b_raw}'>{title}</a>."
            f" This link expires in {ttl} hours.</p>",
        )
        run_async(
            _send_email,
            body["countersigner_email"], f"Countersignature pending: {body['title']}",
            f"<p>Dear {_e(body['countersigner_name'])},</p>"
            f"<p>Your countersignature will be required once the borrower signs: "
            f"<a href='{base}/sign/{c_raw}'>{title}</a>.</p>",
        )
    except EmailNotSent as e:
        conn.rollback()
        raise _email_failed("The signing request") from e
    conn.commit()
    _link_generation(iid, body.get("doc_generation_id"), env_id)
    return {"envelope_id": env_id}


def _link_generation(institution_id: str, generation_id: str | None, envelope_id: str) -> None:
    """Mark the generated document as sent, so the deal's document list shows it.
    Best-effort and after commit: the envelope is already sent either way."""
    if not generation_id:
        return
    try:
        with service_session() as s:
            s.execute(text("""
                UPDATE institution.doc_generation SET esign_envelope_id = CAST(:env AS uuid)
                WHERE id = CAST(:gid AS uuid) AND institution_id = CAST(:iid AS uuid)
                  AND esign_envelope_id IS NULL
            """), {"env": envelope_id, "gid": str(generation_id), "iid": str(institution_id)})
            s.commit()
    except Exception:  # noqa: BLE001
        log.warning("esign_generation_link_failed", envelope_id=envelope_id)


@router.get("/envelopes")
def list_envelopes(
    conn: Session = Depends(tenant_conn), claims: dict = Depends(get_claims)
) -> list[dict]:
    _require_module(claims)
    rows = conn.execute(text("""
        SELECT e.id, e.title, e.entity_type, e.entity_id, e.status,
               e.expires_at, e.completed_at, e.sealed_path, e.sealed_sha256,
               COALESCE(jsonb_agg(jsonb_build_object(
                 'party', s.party, 'display_name', s.display_name,
                 'status', s.status, 'signed_at', s.signed_at)
                 ORDER BY s.sign_order), '[]') AS signers
        FROM institution.esign_envelope e
        LEFT JOIN institution.esign_signer s ON s.envelope_id = e.id
        GROUP BY e.id ORDER BY e.created_at DESC
    """)).fetchall()
    return [_row(r) for r in rows]


@router.get("/envelopes/{envelope_id}/events")
def envelope_events(
    envelope_id: str,
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    _require_module(claims)
    rows = conn.execute(text("""
        SELECT event, detail, ip, created_at, prev_hash, hash
        FROM institution.esign_event WHERE envelope_id = :id ORDER BY id
    """), {"id": envelope_id}).fetchall()
    prev, intact = "GENESIS", True
    for r in rows:
        if r.prev_hash != prev:
            intact = False
            break
        prev = r.hash
    return {"chain_intact": intact, "events": [_row(r) for r in rows]}


@router.get("/envelopes/{envelope_id}/sealed-url")
def sealed_url(
    envelope_id: str,
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    _require_module(claims)
    row = conn.execute(text("""
        SELECT sealed_path, sealed_sha256 FROM institution.esign_envelope
        WHERE id = :id AND status = 'completed'
    """), {"id": envelope_id}).fetchone()
    if row is None or not row.sealed_path:
        raise HTTPException(status_code=404, detail="Sealed document not available.")
    url = run_async(_storage_signed_url, row.sealed_path)
    return {"url": url, "sha256": row.sealed_sha256}


# ── public signer ceremony (token auth, no JWT) ──────────────────────────────

def _signer_by_token(conn: Session, raw_token: str):
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    return conn.execute(text("""
        SELECT sg.id, sg.envelope_id, sg.party, sg.sign_order, sg.display_name,
               sg.status, sg.otp_verified_at, sg.email,
               e.title, e.status AS envelope_status, e.expires_at,
               e.document_path, e.institution_id, e.entity_id
        FROM institution.esign_signer sg
        JOIN institution.esign_envelope e ON e.id = sg.envelope_id
        WHERE sg.token_sha256 = :h
    """), {"h": token_hash}).fetchone()


def _live_signer(conn: Session, token: str, request: Request):
    s = _signer_by_token(conn, token)
    if s is None:
        raise HTTPException(status_code=404, detail="Invalid or expired signing link.")
    if s.envelope_status in ("voided", "expired", "declined"):
        raise HTTPException(status_code=410, detail=f"Envelope is {s.envelope_status}.")
    if keep.keeps_own(conn, s.institution_id):
        for_the_bank(request, refs.Caller(str(s.institution_id), str(s.id), None, "signing link"))
    return s


def _of_signer(s: Row[Any], value: str) -> str:
    """The signer's name or address. An on-premise bank keeps them itself; the refusal is for a client."""
    try:
        return str(filled(value, s.institution_id))
    except BankStoreError as e:
        raise HTTPException(status_code=503, headers={"Retry-After": "60"},
                            detail="The bank's system does not answer right now. Try again in a few minutes.") from e


@router.get("/public/{token}")
def ceremony_state(
    token: str, request: Request, conn: Session = Depends(service_conn)
) -> dict:
    s = _live_signer(conn, token, request)
    if s.status == "pending":
        conn.execute(text(
            "UPDATE institution.esign_signer SET status = 'viewed' WHERE id = :id"
        ), {"id": s.id})
    conn.execute(text(
        "SELECT institution.esign_append_event(:e, :s, 'viewed', '{}', "
        "CAST(:ip AS inet), :ua)"
    ), {"e": s.envelope_id, "s": s.id,
        "ip": client_ip(request) or "0.0.0.0", "ua": request.headers.get("user-agent", "")})
    conn.commit()
    doc_url = run_async(_storage_signed_url, s.document_path)
    return {
        "title": s.title, "party": s.party, "display_name": _of_signer(s, s.display_name),
        "signer_status": s.status, "envelope_status": s.envelope_status,
        "expires_at": s.expires_at.isoformat(), "document_url": doc_url,
        "otp_verified": s.otp_verified_at is not None,
    }


@router.post("/public/{token}/otp")
@limiter.limit("10/hour")
def request_otp(
    token: str, request: Request, response: Response, conn: Session = Depends(service_conn),
) -> dict:
    s = _live_signer(conn, token, request)
    if s.status == "signed":
        raise HTTPException(status_code=409, detail="Already signed.")
    sent = conn.execute(text("""
        SELECT count(*) AS n FROM institution.esign_event
         WHERE signer_id = :s AND event = 'otp_sent' AND created_at > now() - interval '1 hour'
    """), {"s": s.id}).fetchone()
    if sent is not None and int(sent.n) >= OTP_MAX_SENDS_PER_HOUR:
        raise HTTPException(status_code=429, detail="Too many codes requested. Try again in an hour.")
    to, name = _of_signer(s, s.email), _of_signer(s, s.display_name)
    otp = f"{secrets.randbelow(1_000_000):06d}"
    conn.execute(text("""
        UPDATE institution.esign_signer
        SET otp_hash = :h, otp_expires_at = now() + make_interval(mins => :ttl),
            otp_attempts = 0, otp_verified_at = NULL
        WHERE id = :id
    """), {"id": s.id, "h": _otp_hash(otp), "ttl": OTP_TTL_MIN})
    conn.execute(text(
        "SELECT institution.esign_append_event(:e, :s, 'otp_sent', '{}')"
    ), {"e": s.envelope_id, "s": s.id})
    conn.commit()
    try:
        run_async(
            _send_email,
            to, "Your Ficium signing code",
            f"<p>Dear {_e(name)},</p><p>Your one-time signing code is "
            f"<strong>{otp}</strong>. It expires in {OTP_TTL_MIN} minutes.</p>",
        )
    except EmailNotSent as e:
        raise _email_failed("Your signing code") from e
    return {"ok": True}


@router.post("/public/{token}/otp/verify")
@limiter.limit("30/hour")
def verify_otp(
    token: str, request: Request, response: Response,
    body: dict = Body(...), conn: Session = Depends(service_conn),
) -> dict:
    s = _live_signer(conn, token, request)
    otp = (body.get("otp") or "").strip()
    row = conn.execute(text("""
        SELECT otp_hash, otp_expires_at, otp_attempts
        FROM institution.esign_signer WHERE id = :id FOR UPDATE
    """), {"id": s.id}).fetchone()
    valid = (
        row is not None and row.otp_hash is not None
        and row.otp_attempts < OTP_MAX_ATTEMPTS
        and bool(getattr(conn.execute(text("SELECT :e > now() AS ok"),
                                      {"e": row.otp_expires_at}).fetchone(),
                         "ok", False))
        and hmac.compare_digest(row.otp_hash, _otp_hash(otp))
    )
    ip, ua = client_ip(request) or "0.0.0.0", request.headers.get("user-agent", "")
    if valid:
        conn.execute(text("""
            UPDATE institution.esign_signer
            SET otp_verified_at = now(), otp_hash = NULL WHERE id = :id
        """), {"id": s.id})
        conn.execute(text(
            "SELECT institution.esign_append_event(:e, :s, 'otp_verified', '{}', "
            "CAST(:ip AS inet), :ua)"
        ), {"e": s.envelope_id, "s": s.id, "ip": ip, "ua": ua})
        conn.commit()
        return {"ok": True}
    conn.execute(text(
        "UPDATE institution.esign_signer SET otp_attempts = otp_attempts + 1 "
        "WHERE id = :id"
    ), {"id": s.id})
    conn.execute(text(
        "SELECT institution.esign_append_event(:e, :s, 'otp_failed', '{}', "
        "CAST(:ip AS inet), :ua)"
    ), {"e": s.envelope_id, "s": s.id, "ip": ip, "ua": ua})
    conn.commit()
    raise HTTPException(status_code=401, detail="Invalid or expired code.")


@router.post("/public/{token}/sign")
def sign(
    token: str, request: Request, conn: Session = Depends(service_conn)
) -> dict:
    s = _live_signer(conn, token, request)
    try:
        row = conn.execute(text(
            "SELECT institution.esign_sign(:id, CAST(:ip AS inet), :ua) AS status"
        ), {"id": s.id, "ip": client_ip(request) or "0.0.0.0",
            "ua": request.headers.get("user-agent", "")}).fetchone()
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        conn.rollback()
        for code, (status, detail) in {
            "ESIGN_OTP_NOT_VERIFIED": (403, "Verify the code sent to your email first."),
            "ESIGN_OUT_OF_ORDER": (409, "Awaiting a prior signature."),
            "ESIGN_ENVELOPE_EXPIRED": (410, "This envelope has expired."),
            "ESIGN_ALREADY_SIGNED": (409, "You have already signed."),
            "ESIGN_ENVELOPE_NOT_SIGNABLE": (409, "Envelope is not open for signing."),
        }.items():
            if code in msg:
                raise HTTPException(status_code=status, detail=detail) from e
        raise
    row = _row_or_500(row, "esign_sign")
    status = row.status
    conn.commit()
    if status == "completed":
        try:
            _seal(conn, str(s.envelope_id))
        except (BankStoreError, HTTPException):
            if not keep.keeps_own(conn, s.institution_id):
                raise
            # Signed is signed. seal_late() makes the sealed copy once the bank's database is back.
            conn.rollback()
            log.warning("esign_sealed_later", envelope_id=str(s.envelope_id))
    return {"envelope_status": status}


@router.post("/public/{token}/decline")
def decline(
    token: str, request: Request,
    body: dict = Body(...), conn: Session = Depends(service_conn),
) -> dict:
    s = _live_signer(conn, token, request)
    reason = (body.get("reason") or "").strip()
    if len(reason) < 3:
        raise HTTPException(status_code=422, detail="A brief reason is required.")
    reason = keep.text(conn, s.institution_id, "signature declined", reason, deal=s.entity_id) or ""
    conn.execute(text(
        "SELECT institution.esign_decline(:id, :reason, CAST(:ip AS inet), :ua)"
    ), {"id": s.id, "reason": reason, "ip": client_ip(request) or "0.0.0.0",
        "ua": request.headers.get("user-agent", "")})
    conn.commit()
    return {"ok": True}


# ── sealing ──────────────────────────────────────────────────────────────────

def seal_late() -> int:
    """Seal what everybody signed while an on-premise bank's database could not be reached. Called every
    minute (core/onprem/upkeep.py)."""
    with service_session() as conn:
        late = conn.execute(text("""
            SELECT e.id::text FROM institution.esign_envelope e JOIN institution.institution i ON i.id = e.institution_id
             WHERE e.status = 'completed' AND e.sealed_path IS NULL AND i.deployment_model = 'on_prem'
             ORDER BY e.completed_at LIMIT 20
        """)).scalars().all()
    done = 0
    for envelope_id in late:
        try:
            with service_session() as conn:
                _seal(conn, envelope_id)
            done += 1
        except (BankStoreError, HTTPException) as e:
            log.warning("esign_not_sealed_yet", envelope_id=envelope_id, reason=str(e))
    return done


def _seal(conn: Session, envelope_id: str) -> None:
    """Append the audit certificate page and store the sealed PDF + its hash. Once: whoever comes
    second waits for the first and leaves it."""
    from pypdf import PdfReader, PdfWriter
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas

    env = _row_or_500(conn.execute(text(
        "SELECT * FROM institution.esign_envelope WHERE id = :id FOR UPDATE"
    ), {"id": envelope_id}).fetchone(), "esign_seal_envelope")
    if env.sealed_path:
        return
    signers = filled([dict(r) for r in conn.execute(text("""
        SELECT sign_order, display_name, email, party, signed_at, signed_ip
        FROM institution.esign_signer WHERE envelope_id = :id ORDER BY sign_order
    """), {"id": envelope_id}).mappings()], env.institution_id)
    events = conn.execute(text("""
        SELECT event, created_at, hash FROM institution.esign_event
        WHERE envelope_id = :id ORDER BY id
    """), {"id": envelope_id}).fetchall()
    chain_tip = events[-1].hash if events else "GENESIS"

    source = run_async(_storage_download, env.document_path)
    if hashlib.sha256(source).hexdigest() != env.document_sha256:
        log.error("esign_source_tampered", envelope_id=envelope_id)
        raise HTTPException(status_code=409, detail="Source document integrity failure.")

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    _, h = A4
    y = h - 25 * mm

    def line(t: str, size: int = 9, dy: float = 5.2 * mm, bold: bool = False):
        nonlocal y
        c.setFont("Helvetica-Bold" if bold else "Helvetica", size)
        c.drawString(20 * mm, y, t[:110])
        y -= dy

    line("Ficium — Certificate of completion", 14, 8 * mm, bold=True)
    line(f"Envelope: {env.id}")
    line(f"Title: {env.title}")
    line(f"Source document SHA-256: {env.document_sha256}")
    line(f"Completed at (UTC): {env.completed_at}")
    y -= 3 * mm
    line("Signers", 11, 7 * mm, bold=True)
    for s in signers:
        line(f"{s['sign_order']}. {s['display_name']} <{s['email']}> — {s['party']} — "
             f"signed {s['signed_at']} — IP {s['signed_ip']}")
    y -= 3 * mm
    line("Event trail (hash-chained)", 11, 7 * mm, bold=True)
    for e in events:
        line(f"{e.created_at}  {e.event:<14}  {e.hash[:16]}…", 8, 4.4 * mm)
        if y < 30 * mm:
            c.showPage()
            y = h - 25 * mm
    y -= 3 * mm
    line(f"Chain tip: {chain_tip}", 9, bold=True)
    c.showPage()
    c.save()

    writer = PdfWriter()
    for page in PdfReader(io.BytesIO(source)).pages:
        writer.add_page(page)
    for page in PdfReader(io.BytesIO(buf.getvalue())).pages:
        writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    sealed = out.getvalue()
    sealed_hash = hashlib.sha256(sealed).hexdigest()
    sealed_path = f"esign/sealed/{envelope_id}.pdf"
    if keep.keeps_own(conn, env.institution_id):    # a file there never changes, so its name says what is in it
        sealed_path = keep.path(conn, env.institution_id, f"esign/sealed/{envelope_id}-{sealed_hash[:16]}.pdf")

    run_async(_storage_upload, sealed_path, sealed, "application/pdf")
    conn.execute(text("""
        UPDATE institution.esign_envelope
        SET sealed_path = :p, sealed_sha256 = :h WHERE id = :id
    """), {"id": envelope_id, "p": sealed_path, "h": sealed_hash})
    conn.execute(text(
        "SELECT institution.esign_append_event(:id, NULL, 'sealed', CAST(:d AS jsonb))"
    ), {"id": envelope_id, "d": json.dumps({"sealed_sha256": sealed_hash})})
    conn.commit()
