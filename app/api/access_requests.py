"""
Institution applications: the ONLY public way a financial institution asks to join.

    POST /access-requests          submit (record only, 202, same answer every time)
    POST /access-requests/verify   confirm an emailed link (applications made before db/085)

KJ (2026-11-13): the portal is restrictive, SaaS-like. Applying creates NO
institution, NO login and NO member. KJ (2026-12-03): the application goes
straight to Ficium staff on the portal admin site as 'submitted' (db/085), with
no email-confirmation step. Email ownership is still proven before anything is
usable: after the contract, two Ficium admins provision the bank and every
administrator must open their invitation to set a password.

Abuse: 5 submissions/hour per applicant, a honeypot field, and one open application per contact
email. The submit answer is identical whether the email is new, already applying or
invalid, so the endpoint cannot be used to learn who has applied.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import uuid
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from ..core.aio import run_async
from ..core.client_ip import client_ip, forwarded_ip
from ..core.config import settings
from ..core.db import service_session
from ..core.mail import EmailNotSent, send_email
from ..core.ratelimit import limiter

log = structlog.get_logger()
router = APIRouter(prefix="/access-requests", tags=["access-requests"])

INSTITUTION_TYPES = frozenset(
    {"commercial_bank", "fintech", "micro_credit", "leasing", "insurance", "cooperative", "other"}
)
OPEN_STATUSES = ("unverified", "submitted", "in_review", "info_requested", "approved")
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[A-Za-z]{2,}$")

RECEIVED = {
    "status": "received",
    "message": "Thank you. Your application is with the Ficium team, who will be in touch.",
}


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _opt(v: str | None) -> str | None:
    v = (v or "").strip()
    return v or None


class AccessRequestBody(BaseModel):
    institution_name: str = Field(min_length=2, max_length=200)
    institution_type: str = Field(default="commercial_bank")
    country:          str = Field(default="MUS", min_length=2, max_length=3, pattern=r"^[A-Za-z]+$")
    reg_number:       str | None = Field(default=None, max_length=100)
    # A catalog.regulator code (BOM, FSC, ...), from GET /access-requests/regulators (db/097).
    regulator:        str | None = Field(default=None, max_length=10)
    website:          str | None = Field(default=None, max_length=300)
    contact_name:     str = Field(min_length=2, max_length=200)
    contact_email:    str = Field(max_length=254)
    contact_phone:    str | None = Field(default=None, max_length=40)
    contact_role:     str | None = Field(default=None, max_length=100)
    # Optional since 2026-12-03: Ficium staff name the bank's administrators (2 or more) when
    # they create the bank (institution.provision, db/085). Still accepted if a caller sends it.
    second_admin_name:  str | None = Field(default=None, max_length=200)
    second_admin_email: str | None = Field(default=None, max_length=254)
    message:          str | None = Field(default=None, max_length=2000)
    # Honeypot: hidden in the form. People leave it empty; form-filling bots don't.
    company_fax:      str | None = Field(default=None, max_length=200)

    @field_validator("institution_type")
    @classmethod
    def _type(cls, v: str) -> str:
        if v not in INSTITUTION_TYPES:
            raise ValueError(f"institution_type must be one of {sorted(INSTITUTION_TYPES)}")
        return v

    @field_validator("regulator")
    @classmethod
    def _regulator(cls, v: str | None) -> str | None:
        v = _opt(v)
        if v is None:
            return None
        v = v.upper()
        if not re.fullmatch(r"[A-Z]{2,10}", v):
            raise ValueError("Choose your regulator from the list")
        return v

    @field_validator("contact_email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = v.strip().lower()
        if not _EMAIL.match(v):
            raise ValueError("Enter a valid email address")
        return v

    @field_validator("second_admin_email")
    @classmethod
    def _second_email(cls, v: str | None) -> str | None:
        v = _opt(v)
        if v is None:
            return None
        v = v.lower()
        if not _EMAIL.match(v):
            raise ValueError("Enter a valid email address")
        return v

    @field_validator("second_admin_name")
    @classmethod
    def _second_name(cls, v: str | None) -> str | None:
        v = _opt(v)
        if v is not None and len(v) < 2:
            raise ValueError("Too short")
        return v

    @field_validator("country")
    @classmethod
    def _country(cls, v: str) -> str:
        return v.upper()

    @field_validator("website")
    @classmethod
    def _website(cls, v: str | None) -> str | None:
        v = _opt(v)
        if v and not re.match(r"^https?://[^\s]+$", v):
            raise ValueError("Website must start with http:// or https://")
        return v

    @model_validator(mode="after")
    def _two_people(self) -> AccessRequestBody:
        if (self.second_admin_name is None) != (self.second_admin_email is None):
            raise ValueError("Give the second administrator's name and email, or neither")
        if self.second_admin_email is not None and self.second_admin_email == self.contact_email:
            raise ValueError("The second administrator must be a different person with their own email")
        return self

    @field_validator("institution_name", "contact_name")
    @classmethod
    def _trim(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 2:
            raise ValueError("Too short")
        return v


def _audit(conn: Any, action: str, request_id: str, meta: dict[str, Any], ip: str | None) -> None:
    conn.execute(
        text("""
            INSERT INTO audit.event (actor_type, actor_ip, action, resource_type, resource_id,
                                     outcome, metadata)
            VALUES ('public', CAST(:ip AS inet), :action, 'access_request', CAST(:rid AS uuid),
                    'success', CAST(:meta AS jsonb))
        """),
        {"ip": ip, "action": action, "rid": request_id, "meta": _json(meta)},
    )


def _json(d: dict[str, Any]) -> str:
    return json.dumps(d, default=str)


def _applicant(request: Request) -> str:
    """Applications arrive through the borrower site's own proxy, so they share one address.
    Each applicant gets a budget by the address the proxy passes on; the second limit on each
    route, by the real address, stops someone who invents a new one every time."""
    return f"applicant:{forwarded_ip(request)}"


@router.post("", status_code=202)
@limiter.limit("5/hour", key_func=_applicant)
@limiter.limit("100/hour")
def submit(request: Request, response: Response, body: AccessRequestBody) -> dict[str, Any]:
    if body.company_fax:
        log.info("access_request_honeypot")
        return RECEIVED

    ip = client_ip(request)
    reference: str | None = None
    try:
        with service_session() as conn:
            # Checked here, not left to the foreign key: an IntegrityError below means "the same
            # email applied at the same moment" and is answered as received, which would drop
            # the application silently.
            if body.regulator is not None and conn.execute(
                text("SELECT 1 FROM catalog.regulator WHERE code = :c"), {"c": body.regulator},
            ).fetchone() is None:
                raise HTTPException(status_code=422, detail="Choose your regulator from the list.")
            # One open application per contact email: a repeat is answered the same way and
            # changes nothing (no enumeration, no duplicate work for staff).
            if conn.execute(
                text("""
                    SELECT 1 FROM institution.access_request
                     WHERE lower(contact_email) = :e AND status = ANY(CAST(:open AS text[]))
                """),
                {"e": body.contact_email, "open": list(OPEN_STATUSES)},
            ).fetchone() is None:
                rid = str(uuid.uuid4())
                row = conn.execute(
                    text("""
                        INSERT INTO institution.access_request
                          (id, institution_name, institution_type, country, reg_number, regulator,
                           website, contact_name, contact_email, contact_phone, contact_role,
                           second_admin_name, second_admin_email, message, status, submit_ip)
                        VALUES
                          (CAST(:id AS uuid), :name, :type, :country, :reg, :regulator,
                           :website, :cname, :email, :phone, :role,
                           :a2name, :a2email, :message, 'submitted', CAST(:ip AS inet))
                        RETURNING reference
                    """),
                    {"id": rid, "name": body.institution_name, "type": body.institution_type,
                     "country": body.country, "reg": _opt(body.reg_number),
                     "regulator": body.regulator, "website": body.website,
                     "cname": body.contact_name, "email": body.contact_email,
                     "phone": _opt(body.contact_phone), "role": _opt(body.contact_role),
                     "a2name": body.second_admin_name, "a2email": body.second_admin_email,
                     "message": _opt(body.message), "ip": ip},
                ).fetchone()
                reference = row.reference if row is not None else None
                _audit(conn, "access_request.submitted", rid,
                       {"institution_name": body.institution_name, "type": body.institution_type,
                        "reference": reference}, ip)
    except IntegrityError:
        # The same email applied at the same moment: the other request stored it.
        log.info("access_request_concurrent_duplicate")
        return RECEIVED

    if reference is not None:
        run_async(_notify_staff, reference, body.institution_name)
    return RECEIVED


async def _notify_staff(reference: str, institution_name: str) -> None:
    """Best effort: the application is already stored and visible on the admin site."""
    if not settings.access_request_notify_email:
        return
    try:
        await send_email(
            settings.access_request_notify_email,
            f"New institution application {reference}",
            f"<p>{html.escape(institution_name)} applied (reference {html.escape(reference)}). "
            f"Review it on the portal admin site.</p>",
        )
    except EmailNotSent:
        log.error("access_request_notify_failed", reference=reference)


@router.get("/regulators")
@limiter.limit("60/minute", key_func=_applicant)
@limiter.limit("600/minute")
def regulators(request: Request, response: Response) -> list[dict[str, str]]:
    """The picklist for the application form (public, like the form). catalog.regulator."""
    with service_session() as conn:
        rows = conn.execute(text(
            "SELECT code, name, country FROM catalog.regulator ORDER BY country, name"
        )).mappings().all()
    response.headers["Cache-Control"] = "public, max-age=3600"
    return [dict(r) for r in rows]


class VerifyBody(BaseModel):
    token: str = Field(min_length=20, max_length=200)


@router.post("/verify")
@limiter.limit("20/hour", key_func=_applicant)
@limiter.limit("200/hour")
def verify(request: Request, response: Response, body: VerifyBody) -> dict[str, Any]:
    with service_session() as conn:
        row = conn.execute(
            text("""
                UPDATE institution.access_request
                   SET status = 'submitted', verified_at = now(),
                       verify_token_hash = NULL, verify_expires_at = NULL, updated_at = now()
                 WHERE verify_token_hash = :h AND status = 'unverified'
                   AND verify_expires_at > now()
                RETURNING id, reference, institution_name
            """),
            {"h": token_hash(body.token)},
        ).fetchone()
        if row is None:
            raise HTTPException(
                status_code=400,
                detail="This link is invalid or has expired. Submit the application again.",
            )
        _audit(conn, "access_request.submitted", str(row.id), {"reference": row.reference},
               client_ip(request))

    run_async(_notify_staff, row.reference, row.institution_name)

    return {"status": "submitted", "reference": row.reference,
            "institution_name": row.institution_name}
