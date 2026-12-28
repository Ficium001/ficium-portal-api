"""
Admin command channel: the ONLY way the portal admin site reads or changes portal data.

The admin site has its own database and never connects to this one. It calls two
endpoints here, both POST with a JSON body:

    POST /internal/admin/v1/query     read-only ops (one row set per call)
    POST /internal/admin/v1/commands  changes; idempotent by command_id

Ops: compliance.overview, documents.list, document.download, document.upload_url,
doc_types.list, institutions.list, entitlements.catalog, groups.list, audit.search,
access_requests.list, commission.rules, commission.statement, commission.preview (queries);
document.review, document.register, access_request.review (one person); waiver.grant,
waiver.revoke, institution.approve, institution.suspend, entitlement.set,
institution.provision, institution.invite_admin, doc_type.set, four_eyes.lock,
four_eyes.unlock, institution.set_products (four-eyes). four_eyes.controls and
institution.products (queries) list one bank's controls and products.

Every call must pass BOTH checks, so neither a leaked signing key nor a stolen
staff token is enough on its own:

  1. Ficium-Signature: HMAC-SHA256 over the raw body (same scheme and 300 s window
     as the integration contract), with a key only the admin site's backend holds.
     The op is inside the signed body, so a captured call cannot be re-aimed.
  2. X-Ficium-Actor: the acting staff member's access token from the Keycloak staff
     realm (ADR 0008 step 3): from the portal-admin site's client (azp), signed in
     with a passkey (amr "hwk"), verified staff email. A bank realm token is never
     accepted here.

Four-eyes is decided in the admin database; this side re-checks what it can see:
for four-eyes ops the maker must differ from the actor (the approver). Every
command writes an audit.event and an append-only integration.admin_command_log
row; replaying a command_id returns the stored result and changes nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import ficium_contract as fc
import structlog
from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core import api_traffic, call_report, cell
from ..core.aio import run_async
from ..core.config import settings
from ..core.db import service_session
from ..core.identity import IdentityError, directory, directory_for, realm_of_institution
from ..core.realms import realm_admin, realm_for_slug, suggest_slug, validate_slug
from ..core.security import IDP_KEYCLOAK_STAFF, TokenError, verify_token
from ..core.storage import DOC_UPLOAD_TYPES
from .v1.operations import explain

log = structlog.get_logger()
router = APIRouter(prefix="/internal/admin/v1", tags=["internal-admin"], include_in_schema=False)

MAX_BODY = 64_000
ACTOR_HEADER = "X-Ficium-Actor"
FOUR_EYES_OPS = frozenset({
    "waiver.grant", "waiver.revoke",
    "institution.approve", "institution.suspend", "entitlement.set",
    "institution.set_bid_disclosure", "institution.set_anonymous_bids", "institution.set_products",
    "institution.set_answer_days",
    "four_eyes.lock", "four_eyes.unlock",
    "commission.set", "commission.end",
    "institution.provision", "institution.invite_admin", "institution.move_to_own_realm",
    "api_channel.resume",
    "doc_type.set",
    "market.set",
    "holidays.set",
})
MAX_WAIVER_DAYS = 180


class ChannelError(Exception):
    def __init__(self, status: int, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.status, self.code, self.detail = status, code, detail


def _err(status: int, code: str, detail: str = "") -> JSONResponse:
    body: dict[str, Any] = {"error": code}
    if detail:
        body["detail"] = detail
    return JSONResponse(status_code=status, content=body)


def _jsonable(v: Any) -> Any:
    return json.loads(json.dumps(v, default=str))


def _uuid(v: Any, field: str) -> str:
    try:
        return str(uuid.UUID(str(v)))
    except (ValueError, TypeError) as e:
        raise ChannelError(422, "invalid_field", f"{field} must be a UUID") from e


def _reason(v: Any, minimum: int = 10) -> str:
    r = str(v or "").strip()
    if not minimum <= len(r) <= 500:
        raise ChannelError(422, "invalid_field", f"reason must be {minimum}-500 characters")
    return r


# ── Authentication ────────────────────────────────────────────────────────────

async def _authenticate(request: Request) -> tuple[bytes, dict[str, Any], dict[str, Any]]:
    keys = settings.admin_command_keys
    if not keys:
        raise ChannelError(503, "admin_channel_disabled")
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise ChannelError(413, "body_too_large")
    try:
        fc.verify(request.headers.get(fc.SIGNATURE_HEADER, ""), raw, keys)
    except fc.ContractError as e:
        log.warning("admin_channel_bad_signature", reason=str(e))
        raise ChannelError(401, "bad_signature") from e

    token = request.headers.get(ACTOR_HEADER, "")
    if not token:
        raise ChannelError(401, "actor_required")
    try:
        claims = await verify_token(token, staff=True)
    except TokenError as e:
        log.warning("admin_channel_bad_actor", reason=str(e))
        raise ChannelError(401, "bad_actor") from e
    _check_staff(claims)
    claims["sub"] = _uuid(claims.get("sub"), "actor sub")

    try:
        body = json.loads(raw)
    except ValueError as e:
        raise ChannelError(422, "invalid_json") from e
    if not isinstance(body, dict) or not isinstance(body.get("op"), str):
        raise ChannelError(422, "op_required")
    args = body.get("args", {})
    if not isinstance(args, dict):
        raise ChannelError(422, "invalid_field", "args must be an object")
    body["args"] = args
    return raw, body, claims


def _check_staff(claims: dict[str, Any]) -> None:
    """Who may act on this channel: Keycloak staff realm only. Raises ChannelError 403."""
    amr = claims.get("amr")
    amr = amr if isinstance(amr, list) else []
    if claims.get("idp") != IDP_KEYCLOAK_STAFF:
        raise ChannelError(403, "not_staff")
    if claims.get("azp") != settings.keycloak_staff_client:
        raise ChannelError(403, "not_staff", "signed in through another site")
    if claims.get("email_verified") is not True:
        raise ChannelError(403, "not_staff", "email not verified")
    email = str(claims.get("email", "")).strip().lower()
    domains = [d.strip().lower() for d in settings.staff_email_domains.split(",") if d.strip()]
    if not any(email.endswith("@" + d) for d in domains):
        raise ChannelError(403, "not_staff")
    if "hwk" not in amr:
        raise ChannelError(403, "passkey_required")


def _audit(conn: Session, actor: str, action: str, resource_type: str, resource_id: str | None,
           institution_id: str | None, meta: dict[str, Any], outcome: str = "success") -> None:
    conn.execute(
        text("""
            INSERT INTO audit.event (actor_id, actor_type, institution_id, action,
                                     resource_type, resource_id, outcome, metadata)
            VALUES (CAST(:actor AS uuid), 'admin', CAST(:iid AS uuid), :action,
                    :rtype, CAST(:rid AS uuid), :outcome, CAST(:meta AS jsonb))
        """),
        {"actor": actor, "iid": institution_id, "action": action, "rtype": resource_type,
         "rid": resource_id, "outcome": outcome,
         "meta": json.dumps({**meta, "via": "admin-portal"}, default=str)},
    )


# ── Queries ───────────────────────────────────────────────────────────────────

def _q_compliance_overview(conn: Session, args: dict, actor: str) -> list[dict]:
    rows = conn.execute(text("""
        SELECT i.id AS institution_id, i.name, i.institution_type, i.onboarding_stage,
               c.is_approved, c.is_compliant, c.can_bid, c.missing_docs, c.waived_until,
               w.reason AS waiver_reason, w.granted_at AS waiver_granted_at,
               w.revoked_at AS waiver_revoked_at,
               (SELECT count(*) FROM institution.doc d
                 WHERE d.institution_id = i.id AND d.status = 'pending') AS docs_pending
          FROM institution.institution i
          JOIN institution.compliance c ON c.institution_id = i.id
          LEFT JOIN institution.compliance_waiver w ON w.institution_id = i.id
         ORDER BY c.can_bid, i.name
         LIMIT 500
    """)).fetchall()
    out = []
    for r in rows:
        d = dict(r._mapping)
        d["missing_docs"] = list(d["missing_docs"] or [])
        out.append(d)
    return out


def _q_documents_list(conn: Session, args: dict, actor: str) -> list[dict]:
    iid = _uuid(args["institution_id"], "institution_id") if args.get("institution_id") else None
    status = args.get("status")
    if status is not None and status not in ("pending", "approved", "rejected", "expired"):
        raise ChannelError(422, "invalid_field", "status is not valid")
    rows = conn.execute(text("""
        SELECT d.id, d.institution_id, i.name AS institution_name,
               dt.code AS doc_type_code, dt.label AS doc_type_label, dt.is_mandatory,
               d.file_name, d.mime_type, d.status, d.expiry_date, d.rejection_reason,
               d.uploaded_at, d.reviewed_at, d.reviewed_by_staff, d.uploaded_by_staff
          FROM institution.doc d
          JOIN institution.institution i ON i.id = d.institution_id
          JOIN institution.doc_type dt   ON dt.id = d.doc_type_id
         WHERE (CAST(:iid AS uuid) IS NULL OR d.institution_id = CAST(:iid AS uuid))
           AND (CAST(:status AS text) IS NULL OR d.status = :status)
         ORDER BY CASE d.status WHEN 'pending' THEN 0 WHEN 'rejected' THEN 1 ELSE 2 END,
                  d.uploaded_at DESC
         LIMIT 500
    """), {"iid": iid, "status": status}).fetchall()
    return [dict(r._mapping) for r in rows]


def _q_document_download(conn: Session, args: dict, actor: str) -> dict:
    from ..core.storage import storage_signed_url

    doc_id = _uuid(args.get("doc_id"), "doc_id")
    row = conn.execute(text(
        "SELECT institution_id, storage_path, file_name FROM institution.doc WHERE id = CAST(:id AS uuid)"
    ), {"id": doc_id}).fetchone()
    if row is None or not row.storage_path:
        raise ChannelError(404, "not_found", "Document not found.")
    # Viewing a bank's compliance document is itself recorded.
    _audit(conn, actor, "compliance.document_viewed", "institution_doc", doc_id,
           str(row.institution_id), {})
    return {"url": run_async(storage_signed_url, row.storage_path, 300), "file_name": row.file_name}


# ── Required documents and staff uploads (db/087) ─────────────────────────────

DOC_CODE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
INSTITUTION_TYPES = ("commercial_bank", "fintech", "micro_credit", "leasing", "insurance",
                     "cooperative", "other")
UPLOAD_TYPES = DOC_UPLOAD_TYPES


def _q_doc_types_list(conn: Session, args: dict, actor: str) -> list[dict]:
    rows = conn.execute(text("""
        SELECT id, code, label, description, is_mandatory, applies_to, countries, sort_order,
               retired_at, updated_at, updated_by,
               (SELECT count(*) FROM institution.doc d WHERE d.doc_type_id = dt.id) AS documents
          FROM institution.doc_type dt
         ORDER BY retired_at NULLS FIRST, sort_order, code
    """)).fetchall()
    return [dict(r._mapping) for r in rows]


def _active_doc_type(conn: Session, doc_type_id: str) -> Any:
    row = conn.execute(text("""
        SELECT id, code FROM institution.doc_type
         WHERE id = CAST(:id AS uuid) AND retired_at IS NULL
    """), {"id": doc_type_id}).fetchone()
    if row is None:
        raise ChannelError(422, "invalid_field", "That document type does not exist or is retired.")
    return row


def _institution_exists(conn: Session, iid: str) -> None:
    if conn.execute(text("SELECT 1 FROM institution.institution WHERE id = CAST(:i AS uuid)"),
                    {"i": iid}).fetchone() is None:
        raise ChannelError(404, "not_found", "Institution not found.")


def _file_name(v: Any) -> str:
    name = str(v or "").strip()
    if not 1 <= len(name) <= 200 or "/" in name or "\\" in name or name.startswith("."):
        raise ChannelError(422, "invalid_field", "file_name is not valid")
    return name


def _staff_upload_prefix(iid: str, doc_type_id: str) -> str:
    return f"{iid}/staff/{doc_type_id}/"


def _q_document_upload_url(conn: Session, args: dict, actor: str) -> dict:
    """A one-time link for Ficium staff to upload a bank's document straight to storage.
    Nothing is recorded as the bank's document until document.register."""
    from ..core.storage import storage_signed_upload_url

    iid = _uuid(args.get("institution_id"), "institution_id")
    dt = _uuid(args.get("doc_type_id"), "doc_type_id")
    _file_name(args.get("file_name"))
    ext = UPLOAD_TYPES.get(str(args.get("mime_type") or ""))
    if ext is None:
        raise ChannelError(422, "invalid_field", "Upload a PDF, PNG or JPEG file.")
    _institution_exists(conn, iid)
    _active_doc_type(conn, dt)
    path = f"{_staff_upload_prefix(iid, dt)}{uuid.uuid4()}.{ext}"
    return run_async(storage_signed_upload_url, path, upsert=False)


def _q_institutions_list(conn: Session, args: dict, actor: str) -> list[dict]:
    rows = conn.execute(text("""
        SELECT i.id AS institution_id, i.name, i.legal_name, i.institution_type, i.country,
               i.onboarding_stage, i.approved, i.approved_at, i.suspended_at, i.suspension_reason,
               i.primary_contact_name, i.primary_contact_email, i.created_at,
               i.portal_slug, i.keycloak_realm, i.bid_disclosure, i.answer_days,
               (SELECT count(*) FROM institution.member m
                 WHERE m.institution_id = i.id AND m.deactivated_at IS NULL) AS active_members,
               (SELECT count(*) FROM institution.member m
                  LEFT JOIN institution.system_group g ON g.id = m.group_id
                 WHERE m.institution_id = i.id AND m.active AND m.deactivated_at IS NULL
                   AND (m.role = 'admin' OR g.slug = 'institution_admin')) AS active_admins,
               (SELECT count(*) FROM institution.product_config pc
                  JOIN catalog.product p ON p.id = pc.product_id AND p.active
                 WHERE pc.institution_id = i.id AND pc.enabled) AS products_on,
               COALESCE((SELECT jsonb_agg(jsonb_build_object(
                          'module_code', e.module_code, 'status', e.status, 'plan_tier', e.plan_tier,
                          'valid_to', e.valid_to) ORDER BY e.module_code)
                   FROM entitlements.institution_entitlement e
                  WHERE e.institution_id = i.id), '[]'::jsonb) AS entitlements
          FROM institution.institution i
         ORDER BY i.approved, i.name
         LIMIT 500
    """)).fetchall()
    return [dict(r._mapping) for r in rows]


def _q_entitlements_catalog(conn: Session, args: dict, actor: str) -> list[dict]:
    rows = conn.execute(text("""
        SELECT module_code, name, description, billing_model, in_every_package
          FROM entitlements.module WHERE status = 'active' ORDER BY module_code
    """)).fetchall()
    return [dict(r._mapping) for r in rows]


def _q_groups_list(conn: Session, args: dict, actor: str) -> list[dict]:
    """Platform role templates for bank users (read-only: system groups change by migration)."""
    rows = conn.execute(text("""
        SELECT g.id, g.slug, g.label, g.description, g.user_type, g.is_system,
               (SELECT count(*) FROM institution.member m
                 WHERE m.group_id = g.id AND m.deactivated_at IS NULL) AS active_members,
               COALESCE((SELECT jsonb_agg(jsonb_build_object('key', k, 'label', COALESCE(cm.label, k))
                                          ORDER BY k)
                           FROM unnest(g.module_permissions) k
                           LEFT JOIN catalog.module cm ON cm.key = k), '[]'::jsonb) AS modules
          FROM institution.system_group g
         ORDER BY g.user_type, g.slug
    """)).fetchall()
    return [dict(r._mapping) for r in rows]


def _q_audit_search(conn: Session, args: dict, actor: str) -> list[dict]:
    """The portal's own audit trail, newest first, paged by (occurred_at, id)."""
    iid = _uuid(args["institution_id"], "institution_id") if args.get("institution_id") else None
    prefix = args.get("action_prefix")
    if prefix is not None and (not isinstance(prefix, str) or not prefix
                               or len(prefix) > 64 or not prefix.replace(".", "").replace("_", "").isalnum()):
        raise ChannelError(422, "invalid_field", "action_prefix is not valid")
    before = args.get("before")
    if before is not None:
        try:
            before = datetime.fromisoformat(str(before).replace("Z", "+00:00"))
        except ValueError as e:
            raise ChannelError(422, "invalid_field", "before must be an ISO timestamp") from e
    try:
        limit = max(1, min(int(args.get("limit", 100)), 200))
    except (TypeError, ValueError) as e:
        raise ChannelError(422, "invalid_field", "limit must be a number") from e
    rows = conn.execute(text("""
        SELECT e.id, e.occurred_at, e.actor_type, e.actor_email, e.actor_role, e.actor_ip,
               e.institution_id, i.name AS institution_name, e.action, e.resource_type,
               e.resource_label, e.outcome, e.outcome_note, e.metadata
          FROM audit.event e
          LEFT JOIN institution.institution i ON i.id = e.institution_id
         WHERE (CAST(:iid AS uuid) IS NULL OR e.institution_id = CAST(:iid AS uuid))
           AND (CAST(:prefix AS text) IS NULL OR e.action LIKE :prefix || '%')
           AND (CAST(:before AS timestamptz) IS NULL OR e.occurred_at < CAST(:before AS timestamptz))
         ORDER BY e.occurred_at DESC, e.id DESC
         LIMIT :limit
    """), {"iid": iid, "prefix": prefix, "before": before, "limit": limit}).fetchall()
    return [dict(r._mapping) for r in rows]


def _q_commission_rules(conn: Session, args: dict, actor: str) -> list[dict]:
    rows = conn.execute(text("""
        SELECT r.id AS rule_id, r.institution_id, i.name AS institution_name, r.product_code,
               p.label AS product_name, r.rate, r.basis, r.params, r.min_fee, r.max_fee, r.currency,
               r.clawback_months, r.clawback_mode, r.effective_from, r.ended_on, r.reason,
               r.set_by, r.approved_by, r.created_at,
               (r.effective_from <= (now() AT TIME ZONE 'Indian/Mauritius')::date
                AND (r.ended_on IS NULL
                     OR r.ended_on > (now() AT TIME ZONE 'Indian/Mauritius')::date)) AS in_force
          FROM billing.commission_rule r
          LEFT JOIN institution.institution i ON i.id = r.institution_id
          LEFT JOIN catalog.product p ON p.code = r.product_code
         ORDER BY (r.ended_on IS NULL) DESC, i.name NULLS FIRST, r.product_code NULLS FIRST,
                  r.effective_from DESC
         LIMIT 1000
    """)).fetchall()
    return [dict(r._mapping) for r in rows]


_MONTH = re.compile(r"^(20[2-9][0-9])-(0[1-9]|1[0-2])$")


def _q_commission_statement(conn: Session, args: dict, actor: str) -> dict:
    """One institution's commission for one calendar month (Mauritius time), line by line.

    Read-only: the amounts are exactly what each booking recorded (db/025, db/058), so a
    statement re-run later shows the same lines. A line's month is the month it was booked.
    """
    iid = args.get("institution_id")
    month = str(args.get("month") or "")
    try:
        iid = str(uuid.UUID(str(iid)))
    except (ValueError, TypeError) as e:
        raise ChannelError(422, "invalid_field", "institution_id must be a uuid") from e
    if not _MONTH.match(month):
        raise ChannelError(422, "invalid_field", "month must be YYYY-MM")
    inst = conn.execute(text(
        "SELECT id, name, reg_number, country FROM institution.institution WHERE id = CAST(:i AS uuid)"
    ), {"i": iid}).fetchone()
    if inst is None:
        raise ChannelError(404, "not_found", "institution not found")
    rows = conn.execute(text("""
        SELECT e.id AS commission_id, e.pipeline_id, e.request_id,
               (e.created_at AT TIME ZONE 'Indian/Mauritius')::date AS booked_on,
               p.code AS product_code, p.label AS product_name,
               e.deal_amount, e.commission_rate, e.commission_amt, e.currency,
               e.basis, e.fee_base, e.calc, e.clawback_until,
               e.status, e.invoice_ref, e.invoiced_at, e.paid_at
          FROM billing.commission_event e
          LEFT JOIN marketplace.request r ON r.id = e.request_id
          LEFT JOIN catalog.product p ON p.id = r.product_id
         WHERE e.institution_id = CAST(:i AS uuid)
           AND e.created_at >= (CAST(:m || '-01' AS date)::timestamp AT TIME ZONE 'Indian/Mauritius')
           AND e.created_at <  ((CAST(:m || '-01' AS date) + interval '1 month')::timestamp
                                AT TIME ZONE 'Indian/Mauritius')
         ORDER BY e.created_at, e.id
         LIMIT 5000
    """), {"i": iid, "m": month}).fetchall()
    lines = [dict(r._mapping) for r in rows]
    # Clawback credits fall in the month the account closed, whatever month it was booked in.
    adj_rows = conn.execute(text("""
        SELECT a.id AS adjustment_id, a.commission_id, a.pipeline_id, a.kind, a.amount, a.currency,
               a.effective_on, a.reason, a.calc, p.code AS product_code, p.label AS product_name
          FROM billing.commission_adjustment a
          JOIN billing.commission_event e ON e.id = a.commission_id
          LEFT JOIN marketplace.request r ON r.id = e.request_id
          LEFT JOIN catalog.product p ON p.id = r.product_id
         WHERE a.institution_id = CAST(:i AS uuid)
           AND a.effective_on >= CAST(:m || '-01' AS date)
           AND a.effective_on <  CAST(:m || '-01' AS date) + interval '1 month'
         ORDER BY a.effective_on, a.id
         LIMIT 5000
    """), {"i": iid, "m": month}).fetchall()
    adjustments = [dict(r._mapping) for r in adj_rows]
    by_status: dict[str, Decimal] = {}
    total = Decimal("0")
    for ln in lines:
        amt = Decimal(str(ln["commission_amt"] or 0))
        total += amt
        by_status[ln["status"]] = by_status.get(ln["status"], Decimal("0")) + amt
    adj_total = sum((Decimal(str(a["amount"])) for a in adjustments), Decimal("0"))
    currencies = sorted({ln["currency"] for ln in lines if ln["currency"]}
                        | {a["currency"] for a in adjustments if a["currency"]})
    return {
        "institution": dict(inst._mapping), "month": month, "lines": lines,
        "adjustments": adjustments,
        "totals": {"deals": len(lines), "commission": total, "by_status": by_status,
                   "adjustments": adj_total, "net": total + adj_total,
                   "currencies": currencies or ["MUR"]},
    }


def _q_products_list(conn: Session, args: dict, actor: str) -> list[dict]:
    rows = conn.execute(text(
        "SELECT code AS product_code, label AS name FROM catalog.product ORDER BY label"
    )).fetchall()
    return [dict(r._mapping) for r in rows]


# Institution applications (db/060, db/085). New ones arrive as 'submitted'; the few left
# 'unverified' by the pre-085 flow are not shown.
ACCESS_VISIBLE = ("submitted", "in_review", "info_requested", "approved", "rejected", "provisioned")
ACCESS_FILTERS = {
    "open": ("submitted", "in_review", "info_requested", "approved"),
    "closed": ("rejected", "provisioned"),
    **{s: (s,) for s in ACCESS_VISIBLE},
}


def _q_access_requests_list(conn: Session, args: dict, actor: str) -> list[dict]:
    which = args.get("status") or "open"
    if which not in ACCESS_FILTERS:
        raise ChannelError(422, "invalid_field", f"status must be one of {sorted(ACCESS_FILTERS)}")
    rows = conn.execute(text("""
        SELECT id AS request_id, reference, institution_name, institution_type, country,
               reg_number, regulator,
               (SELECT r.name FROM catalog.regulator r WHERE r.code = access_request.regulator)
                 AS regulator_name,
               website, contact_name, contact_email, contact_phone,
               contact_role, second_admin_name, second_admin_email, provisioned_admins,
               message, status, verified_at, reviewed_by, reviewed_at, review_note,
               provisioned_by, provisioned_at, contract_reference, institution_id,
               created_at, updated_at
          FROM institution.access_request
         WHERE status = ANY(CAST(:st AS text[]))
         ORDER BY CASE status WHEN 'submitted' THEN 0 WHEN 'info_requested' THEN 1
                              WHEN 'in_review' THEN 2 WHEN 'approved' THEN 3 ELSE 4 END,
                  coalesce(verified_at, created_at) DESC
         LIMIT 300
    """), {"st": list(ACCESS_FILTERS[which])}).fetchall()
    return [{**dict(r._mapping), "admin_domain_warning": _admin_domain_warning(dict(r._mapping))}
            for r in rows]


def _site_domain(website: str | None) -> str | None:
    host = re.sub(r"^https?://", "", (website or "").strip().lower()).split("/")[0].split(":")[0]
    return host[4:] if host.startswith("www.") else (host or None)


def _admin_domain_warning(req: dict) -> str | None:
    """For staff, not a block: admins whose email domain is not the bank's website domain."""
    site = _site_domain(req.get("website"))
    if not site:
        return None
    off = [e for e in (req.get("contact_email"), req.get("second_admin_email"))
           if e and not e.lower().rsplit("@", 1)[-1].endswith(site)]
    return f"Not on {site}: {', '.join(off)}" if off else None


def _q_traffic_overview(conn: Session, args: dict, actor: str) -> dict:
    return api_traffic.overview(conn)


def _q_traffic_banks(conn: Session, args: dict, actor: str) -> list[dict]:
    """How each bank's own calls and webhooks are doing."""
    return call_report.banks(conn)


def _q_traffic_calls(conn: Session, args: dict, actor: str) -> dict:
    """The banks' call logs: the call a bank quotes (q, its request id), or one bank's calls."""
    bank = _uuid(args["institution_id"], "institution_id") if args.get("institution_id") else None
    q = args.get("q")
    if q is not None and (not isinstance(q, str) or not 1 <= len(q.strip()) <= 300):
        raise ChannelError(422, "invalid_field", "q must be 1 to 300 characters")
    if not bank and not q:
        raise ChannelError(422, "invalid_field", "Give a bank or a request id")
    page: dict[str, Any] = {}
    if args.get("next"):
        try:
            page = {"until": datetime.fromisoformat(args["next"]["until"]), "before": int(args["next"]["before"])}
        except (KeyError, TypeError, ValueError) as e:
            raise ChannelError(422, "invalid_field", "next is not valid") from e
    rows, more = call_report.calls(conn, bank=bank, q=q, failed=args.get("failed") is True, **page)
    names = {str(r.id): r.name for r in conn.execute(
        text("SELECT id, name FROM institution.institution WHERE id = ANY (:ids)"),
        {"ids": list({r["institution_id"] for r in rows})})}
    return {"calls": [{**explain(r), "bank": names[str(r["institution_id"])]} for r in rows], "next": more}


SYNC_QUERIES: dict[str, Callable[[Session, dict, str], Any]] = {
    "compliance.overview": _q_compliance_overview,
    "documents.list": _q_documents_list,
    "doc_types.list": _q_doc_types_list,
    "institutions.list": _q_institutions_list,
    "access_requests.list": _q_access_requests_list,
    "entitlements.catalog": _q_entitlements_catalog,
    "groups.list": _q_groups_list,
    "audit.search": _q_audit_search,
    "commission.rules": _q_commission_rules,
    "commission.statement": _q_commission_statement,
    "products.list": _q_products_list,
    "traffic.overview": _q_traffic_overview,
    "traffic.banks": _q_traffic_banks,
    "traffic.calls": _q_traffic_calls,
    "document.download": _q_document_download,
    "document.upload_url": _q_document_upload_url,
}


def _run_query(op: str, args: dict, actor: str) -> Any:
    handler = SYNC_QUERIES.get(op)
    if handler is None:
        raise ChannelError(404, "unknown_op")
    with service_session() as conn:
        return handler(conn, args, actor)


@router.post("/query", response_model=None)
async def query(request: Request) -> JSONResponse:
    try:
        _, body, claims = await _authenticate(request)
        # An AnyIO worker thread (not asyncio.to_thread): the document queries call run_async.
        result = await run_in_threadpool(_run_query, body["op"], body["args"], claims["sub"])
        return JSONResponse(status_code=200, content={"data": _jsonable(result)})
    except ChannelError as e:
        return _err(e.status, e.code, e.detail)


# ── Commands ──────────────────────────────────────────────────────────────────

def _compliance(conn: Session, iid: str) -> dict:
    row = conn.execute(text("""
        SELECT c.institution_id, c.can_bid, c.missing_docs, c.waived_until
          FROM institution.compliance c WHERE c.institution_id = CAST(:iid AS uuid)
    """), {"iid": iid}).fetchone()
    if row is None:
        raise ChannelError(404, "not_found", "Institution not found.")
    d = dict(row._mapping)
    d["missing_docs"] = list(d["missing_docs"] or [])
    return d


def _c_document_review(conn: Session, args: dict, ctx: dict) -> dict:
    doc_id = _uuid(args.get("doc_id"), "doc_id")
    decision = args.get("decision")
    if decision not in ("approve", "reject"):
        raise ChannelError(422, "invalid_field", "decision must be approve or reject")
    reason = _reason(args.get("rejection_reason"), 5) if decision == "reject" else None
    expiry = args.get("expiry_date")
    if expiry is not None:
        try:
            expiry = date.fromisoformat(str(expiry))
        except ValueError as e:
            raise ChannelError(422, "invalid_field", "expiry_date must be YYYY-MM-DD") from e
    up = conn.execute(text(
        "SELECT uploaded_by_staff FROM institution.doc WHERE id = CAST(:id AS uuid)"
    ), {"id": doc_id}).fetchone()
    uploader = getattr(up, "uploaded_by_staff", None) if up is not None else None
    if uploader is not None and str(uploader) == ctx["checker"]:
        raise ChannelError(409, "four_eyes", "You uploaded this document, so someone else must review it.")
    row = conn.execute(text("""
        UPDATE institution.doc
           SET status = :status, rejection_reason = :reason,
               expiry_date = COALESCE(CAST(:expiry AS date), expiry_date),
               reviewed_by_staff = CAST(:by AS uuid), reviewed_at = now()
         WHERE id = CAST(:id AS uuid)
        RETURNING id, institution_id, status, rejection_reason, expiry_date, reviewed_at
    """), {"status": "approved" if decision == "approve" else "rejected", "reason": reason,
           "expiry": expiry, "by": ctx["checker"], "id": doc_id}).fetchone()
    if row is None:
        raise ChannelError(404, "not_found", "Document not found.")
    out = dict(row._mapping)
    _audit(conn, ctx["checker"], f"compliance.document_{out['status']}", "institution_doc", doc_id,
           str(out["institution_id"]),
           {"command_id": ctx["command_id"], "rejection_reason": reason})
    out["compliance"] = _compliance(conn, str(out["institution_id"]))
    return out


def _c_document_register(conn: Session, args: dict, ctx: dict) -> dict:
    """Record a file Ficium staff uploaded for a bank (document.upload_url first). It is the
    bank's document for that type from now on, pending review by someone else."""
    iid = _uuid(args.get("institution_id"), "institution_id")
    dt = _uuid(args.get("doc_type_id"), "doc_type_id")
    name = _file_name(args.get("file_name"))
    mime = str(args.get("mime_type") or "")
    if mime not in UPLOAD_TYPES:
        raise ChannelError(422, "invalid_field", "Upload a PDF, PNG or JPEG file.")
    path = str(args.get("storage_path") or "")
    prefix = _staff_upload_prefix(iid, dt)
    if not re.fullmatch(re.escape(prefix) + r"[0-9a-f-]{36}\.(pdf|png|jpg)", path):
        raise ChannelError(422, "invalid_field", "storage_path does not belong to this upload.")
    expiry = args.get("expiry_date")
    if expiry is not None:
        try:
            expiry = date.fromisoformat(str(expiry))
        except ValueError as e:
            raise ChannelError(422, "invalid_field", "expiry_date must be YYYY-MM-DD") from e
    _institution_exists(conn, iid)
    code = _active_doc_type(conn, dt).code
    row = conn.execute(text("""
        INSERT INTO institution.doc
            (institution_id, doc_type_id, storage_path, file_name, mime_type, status,
             expiry_date, uploaded_by, uploaded_by_staff, uploaded_at)
        VALUES (CAST(:iid AS uuid), CAST(:dt AS uuid), :path, :name, :mime, 'pending',
                CAST(:expiry AS date), NULL, CAST(:by AS uuid), now())
        ON CONFLICT (institution_id, doc_type_id) DO UPDATE SET
            storage_path = EXCLUDED.storage_path, file_name = EXCLUDED.file_name,
            mime_type = EXCLUDED.mime_type, status = 'pending', expiry_date = EXCLUDED.expiry_date,
            uploaded_by = NULL, uploaded_by_staff = EXCLUDED.uploaded_by_staff, uploaded_at = now(),
            rejection_reason = NULL, reviewed_by_staff = NULL, reviewed_at = NULL
        RETURNING id, institution_id, status, file_name, expiry_date, uploaded_at
    """), {"iid": iid, "dt": dt, "path": path, "name": name, "mime": mime,
           "expiry": expiry, "by": ctx["checker"]}).fetchone()
    if row is None:
        raise ChannelError(500, "register_failed", "The document could not be recorded.")
    out = dict(row._mapping)
    _audit(conn, ctx["checker"], "compliance.document_uploaded_by_staff", "institution_doc",
           str(out["id"]), iid,
           {"command_id": ctx["command_id"], "doc_type": code, "file_name": name})
    out["compliance"] = _compliance(conn, iid)
    return out


def _c_doc_type_set(conn: Session, args: dict, ctx: dict) -> dict:
    """Create or change a required-document type, or retire / restore it. Four-eyes: it
    changes what every bank of that type must hold to bid (institution.compliance)."""
    code = str(args.get("code") or "").strip()
    if not DOC_CODE.fullmatch(code):
        raise ChannelError(422, "invalid_field",
                           "code must be 3-41 lower-case letters, digits or _ and start with a letter")
    label = str(args.get("label") or "").strip()
    if not 2 <= len(label) <= 120:
        raise ChannelError(422, "invalid_field", "label must be 2-120 characters")
    description = str(args.get("description") or "").strip() or None
    if description is not None and len(description) > 500:
        raise ChannelError(422, "invalid_field", "description must be at most 500 characters")
    mandatory = args.get("is_mandatory")
    if not isinstance(mandatory, bool):
        raise ChannelError(422, "invalid_field", "is_mandatory must be true or false")
    applies = args.get("applies_to")
    if applies is not None:
        if (not isinstance(applies, list) or not applies
                or any(a not in INSTITUTION_TYPES for a in applies) or len(set(applies)) != len(applies)):
            raise ChannelError(422, "invalid_field",
                               f"applies_to must be null or a list of {', '.join(INSTITUTION_TYPES)}")
    countries = args.get("countries")
    if countries is not None:
        if (not isinstance(countries, list) or not countries or len(set(map(str, countries))) != len(countries)
                or conn.execute(text("SELECT count(*) FROM catalog.country WHERE code = ANY (CAST(:c AS text[]))"),
                                {"c": [str(x) for x in countries]}).scalar() != len(countries)):
            raise ChannelError(422, "invalid_field", "countries must be null or a list of 2-letter country codes")
        countries = sorted(countries)
    order = args.get("sort_order", 0)
    if not isinstance(order, int) or isinstance(order, bool) or not 0 <= order <= 1000:
        raise ChannelError(422, "invalid_field", "sort_order must be 0-1000")
    retired = args.get("retired", False)
    if not isinstance(retired, bool):
        raise ChannelError(422, "invalid_field", "retired must be true or false")

    existing = conn.execute(text(
        "SELECT id, retired_at FROM institution.doc_type WHERE code = :c FOR UPDATE"
    ), {"c": code}).fetchone()
    params = {"c": code, "l": label, "d": description, "m": mandatory, "a": applies,
              "cs": countries, "o": order, "by": ctx["checker"]}
    if existing is None:
        if retired:
            raise ChannelError(422, "invalid_field", "A new document type cannot start retired.")
        row = conn.execute(text("""
            INSERT INTO institution.doc_type
                (code, label, description, is_mandatory, applies_to, countries, sort_order, updated_by)
            VALUES (:c, :l, :d, :m, CAST(:a AS text[]), CAST(:cs AS text[]), :o, CAST(:by AS uuid))
            RETURNING *
        """), params).fetchone()
        action = "created"
    else:
        row = conn.execute(text("""
            UPDATE institution.doc_type
               SET label = :l, description = :d, is_mandatory = :m,
                   applies_to = CAST(:a AS text[]), countries = CAST(:cs AS text[]), sort_order = :o,
                   retired_at = CASE WHEN :r THEN coalesce(retired_at, now()) ELSE NULL END,
                   updated_at = now(), updated_by = CAST(:by AS uuid)
             WHERE code = :c
            RETURNING *
        """), {**params, "r": retired}).fetchone()
        action = ("retired" if retired and existing.retired_at is None
                  else "restored" if not retired and existing.retired_at is not None else "updated")
    if row is None:
        raise ChannelError(500, "doc_type_failed", "The document type could not be saved.")
    out = dict(row._mapping)
    # Which banks it now holds back from bidding (compliance is computed, nothing to rewrite).
    out["banks_missing_it"] = conn.execute(text("""
        SELECT count(*) FROM institution.compliance c WHERE :c = ANY (c.missing_docs)
    """), {"c": code}).scalar()
    _audit(conn, ctx["checker"], f"compliance.doc_type_{action}", "doc_type", str(out["id"]), None,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "code": code,
            "label": label, "is_mandatory": mandatory, "applies_to": applies, "countries": countries, "retired": retired})
    return out


def _c_waiver_grant(conn: Session, args: dict, ctx: dict) -> dict:
    iid = _uuid(args.get("institution_id"), "institution_id")
    reason = _reason(args.get("reason"))
    try:
        until = datetime.fromisoformat(str(args.get("waived_until")).replace("Z", "+00:00"))
    except ValueError as e:
        raise ChannelError(422, "invalid_field", "waived_until must be an ISO timestamp") from e
    until = until if until.tzinfo else until.replace(tzinfo=UTC)
    now = datetime.now(UTC)
    if until <= now:
        raise ChannelError(422, "invalid_field", "The waiver must end in the future.")
    if until > now + timedelta(days=MAX_WAIVER_DAYS):
        raise ChannelError(422, "invalid_field", f"A waiver can last at most {MAX_WAIVER_DAYS} days.")
    _compliance(conn, iid)
    conn.execute(text("""
        INSERT INTO institution.compliance_waiver
          (institution_id, reason, waived_until, granted_by, granted_at)
        VALUES (CAST(:iid AS uuid), :reason, :until, CAST(:by AS uuid), now())
        ON CONFLICT (institution_id) DO UPDATE SET
          reason = excluded.reason, waived_until = excluded.waived_until,
          granted_by = excluded.granted_by, granted_at = now(),
          revoked_at = NULL, revoked_by = NULL
    """), {"iid": iid, "reason": reason, "until": until, "by": ctx["checker"]})
    _audit(conn, ctx["checker"], "compliance.waiver_granted", "institution", iid, iid,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "reason": reason,
            "waived_until": until.isoformat()})
    return _compliance(conn, iid)


def _c_waiver_revoke(conn: Session, args: dict, ctx: dict) -> dict:
    iid = _uuid(args.get("institution_id"), "institution_id")
    reason = _reason(args.get("reason"))
    hit = conn.execute(text("""
        UPDATE institution.compliance_waiver
           SET revoked_at = now(), revoked_by = CAST(:by AS uuid)
         WHERE institution_id = CAST(:iid AS uuid) AND revoked_at IS NULL
        RETURNING institution_id
    """), {"iid": iid, "by": ctx["checker"]}).fetchone()
    if hit is None:
        raise ChannelError(404, "not_found", "No active waiver for this institution.")
    _audit(conn, ctx["checker"], "compliance.waiver_revoked", "institution", iid, iid,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "reason": reason})
    return _compliance(conn, iid)


def _institution_row(conn: Session, iid: str) -> dict:
    row = conn.execute(text("""
        SELECT id AS institution_id, name, approved, onboarding_stage, approved_at,
               suspended_at, suspension_reason
          FROM institution.institution WHERE id = CAST(:iid AS uuid)
    """), {"iid": iid}).fetchone()
    if row is None:
        raise ChannelError(404, "not_found", "Institution not found.")
    return dict(row._mapping)


def _c_institution_approve(conn: Session, args: dict, ctx: dict) -> dict:
    iid = _uuid(args.get("institution_id"), "institution_id")
    before = _institution_row(conn, iid)
    if before["approved"] and before["onboarding_stage"] == "approved":
        raise ChannelError(409, "already_approved", "This bank is already approved.")
    conn.execute(text("""
        UPDATE institution.institution
           SET approved = true, onboarding_stage = 'approved',
               approved_at = COALESCE(approved_at, now()), approved_by = CAST(:by AS uuid),
               suspended_at = NULL, suspended_by = NULL, suspension_reason = NULL,
               updated_at = now()
         WHERE id = CAST(:iid AS uuid)
    """), {"iid": iid, "by": ctx["checker"]})
    _audit(conn, ctx["checker"], "institution.approved", "institution", iid, iid,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "before": before})
    return _institution_row(conn, iid)


def _c_institution_suspend(conn: Session, args: dict, ctx: dict) -> dict:
    iid = _uuid(args.get("institution_id"), "institution_id")
    reason = _reason(args.get("reason"))
    before = _institution_row(conn, iid)
    if before["onboarding_stage"] == "suspended":
        raise ChannelError(409, "already_suspended", "This bank is already suspended.")
    conn.execute(text("""
        UPDATE institution.institution
           SET approved = false, onboarding_stage = 'suspended', suspended_at = now(),
               suspended_by = CAST(:by AS uuid), suspension_reason = :reason, updated_at = now()
         WHERE id = CAST(:iid AS uuid)
    """), {"iid": iid, "by": ctx["checker"], "reason": reason})
    _audit(conn, ctx["checker"], "institution.suspended", "institution", iid, iid,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "reason": reason,
            "before": before})
    return _institution_row(conn, iid)


BID_DISCLOSURES = frozenset({"named", "anonymous"})


def _c_institution_set_bid_disclosure(conn: Session, args: dict, ctx: dict) -> dict:
    """Ficium decides whether a bank bids with its name (db/107). Its next bids only: a bid
    placed keeps the mode it was placed with."""
    iid = _uuid(args.get("institution_id"), "institution_id")
    mode = args.get("bid_disclosure")
    if mode not in BID_DISCLOSURES:
        raise ChannelError(422, "invalid_field", "bid_disclosure must be named or anonymous")
    reason = _reason(args.get("reason"))
    row = conn.execute(text(
        "SELECT bid_disclosure FROM institution.institution WHERE id = CAST(:iid AS uuid) FOR UPDATE"
    ), {"iid": iid}).fetchone()
    if row is None:
        raise ChannelError(404, "not_found", "Institution not found.")
    before = row.bid_disclosure
    if before == mode:
        raise ChannelError(409, "unchanged", f"This bank already bids {mode}.")
    conn.execute(text(
        "UPDATE institution.institution SET bid_disclosure = :m, updated_at = now() "
        "WHERE id = CAST(:iid AS uuid) -- bid disclosure"
    ), {"iid": iid, "m": mode})
    _audit(conn, ctx["checker"], "institution.bid_disclosure_set", "institution", iid, iid,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "reason": reason,
            "before": before, "after": mode})
    return {**_institution_row(conn, iid), "bid_disclosure": mode}


def _c_institution_set_answer_days(conn: Session, args: dict, ctx: dict) -> dict:
    """How many working days a bank has to say yes or no after a client accepts (db/133). From its
    next acceptance: a date a client has already seen never moves."""
    iid = _uuid(args.get("institution_id"), "institution_id")
    days = args.get("answer_days")
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 30:
        raise ChannelError(422, "invalid_field", "answer_days must be a whole number from 1 to 30")
    reason = _reason(args.get("reason"))
    row = conn.execute(text(
        "SELECT answer_days FROM institution.institution WHERE id = CAST(:iid AS uuid) FOR UPDATE"
    ), {"iid": iid}).fetchone()
    if row is None:
        raise ChannelError(404, "not_found", "Institution not found.")
    before = row.answer_days
    if before == days:
        raise ChannelError(409, "unchanged", f"This bank already has {days} working days.")
    conn.execute(text(
        "UPDATE institution.institution SET answer_days = :d, updated_at = now() "
        "WHERE id = CAST(:iid AS uuid) -- answer days"
    ), {"iid": iid, "d": days})
    _audit(conn, ctx["checker"], "institution.answer_days_set", "institution", iid, iid,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "reason": reason,
            "before": before, "after": days})
    return {**_institution_row(conn, iid), "answer_days": days}


def _q_marketplace_settings(conn: Session, args: dict, actor: str) -> dict:
    row = conn.execute(text(
        "SELECT anonymous_bids_allowed, updated_at FROM marketplace.setting")).fetchone()
    if row is None:  # pragma: no cover - db/113 creates the one row
        raise ChannelError(500, "setting_missing")
    return dict(row._mapping)


def _c_institution_set_anonymous_bids(conn: Session, args: dict, ctx: dict) -> dict:
    """One switch for every bank (db/113). Off: new bids carry the bank's name whatever its own
    mode is. Bids already placed, and each bank's mode, are left as they are."""
    allowed = args.get("allowed")
    if not isinstance(allowed, bool):
        raise ChannelError(422, "invalid_field", "allowed must be true or false")
    reason = _reason(args.get("reason"))
    row = conn.execute(text(
        "SELECT anonymous_bids_allowed FROM marketplace.setting FOR UPDATE")).fetchone()
    if row is None:  # pragma: no cover - db/113 creates the one row
        raise ChannelError(500, "setting_missing")
    before = bool(row.anonymous_bids_allowed)
    if before is allowed:
        raise ChannelError(409, "unchanged", f"Anonymous bids are already {'on' if allowed else 'off'}.")
    conn.execute(text(
        "UPDATE marketplace.setting SET anonymous_bids_allowed = :a, updated_at = now(), "
        "updated_by = CAST(:by AS uuid)"), {"a": allowed, "by": ctx["checker"]})
    _audit(conn, ctx["checker"], "marketplace.anonymous_bids_set", "marketplace_setting", None, None,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "reason": reason,
            "before": before, "after": allowed})
    return {"anonymous_bids_allowed": allowed}


# ── Products a bank may bid on (institution.product_config.enabled) ─────────────

PRODUCT_CODE = re.compile(r"[a-z][a-z0-9_]{1,59}")
MAX_PRODUCTS = 100


def _q_institution_products(conn: Session, args: dict, actor: str) -> list[dict]:
    """Every product, and whether this bank may bid on it. A product no longer offered is
    listed only while the bank still has it on, so that it can be switched off."""
    iid = _uuid(args.get("institution_id"), "institution_id")
    _institution_row(conn, iid)
    return [dict(r) for r in conn.execute(text("""
        SELECT p.code, p.label, p.pricing, p.active, coalesce(pc.enabled, false) AS enabled,
               (pc.min_rate IS NOT NULL OR pc.max_rate IS NOT NULL OR pc.min_amount IS NOT NULL
                OR pc.max_amount IS NOT NULL OR pc.min_term_months IS NOT NULL
                OR pc.max_term_months IS NOT NULL) AS has_limits,
               (SELECT count(*) FROM marketplace.bid b JOIN marketplace.request r ON r.id = b.request_id
                 WHERE b.institution_id = CAST(:iid AS uuid) AND r.product_id = p.id
                   AND b.status IN ('submitted', 'under_review')) AS live_offers
          FROM catalog.product p
          JOIN catalog.product_family f ON f.id = p.family_id
          LEFT JOIN institution.product_config pc
                 ON pc.product_id = p.id AND pc.institution_id = CAST(:iid AS uuid)
         WHERE p.active OR pc.enabled
         ORDER BY f.sort_order, p.sort_order, p.label
    """), {"iid": iid}).mappings().all()]


def _codes(args: dict, field: str) -> list[str]:
    v = args.get(field) or []
    if not isinstance(v, list) or len(v) > MAX_PRODUCTS or not all(
            isinstance(c, str) and PRODUCT_CODE.fullmatch(c) for c in v):
        raise ChannelError(422, "invalid_field", f"{field} must be a list of product codes")
    if len(set(v)) != len(v):
        raise ChannelError(422, "invalid_field", f"{field} lists a product twice")
    return sorted(v)


def _c_institution_set_products(conn: Session, args: dict, ctx: dict) -> dict:
    """Switch products on or off for one bank, several at once. Four-eyes.

    Off stops new and improved offers on every channel (marketplace.bid_market_problem) and
    keeps the bank's own limits for when it comes back. Offers already made stand: the client
    was shown them and can still accept.
    """
    iid = _uuid(args.get("institution_id"), "institution_id")
    on, off = _codes(args, "enable"), _codes(args, "disable")
    if not on and not off:
        raise ChannelError(422, "invalid_field", "Choose at least one product to change")
    if set(on) & set(off):
        raise ChannelError(422, "invalid_field", "A product can't be switched on and off together")
    reason = _reason(args.get("reason"))
    # One change per bank at a time, so the check below holds until the write.
    if conn.execute(text("SELECT 1 FROM institution.institution WHERE id = CAST(:iid AS uuid) FOR UPDATE"),
                    {"iid": iid}).first() is None:
        raise ChannelError(404, "not_found", "Institution not found.")
    known = {r["code"]: r for r in conn.execute(text("""
        SELECT p.id, p.code, p.label, p.active, coalesce(pc.enabled, false) AS enabled
          FROM catalog.product p
          LEFT JOIN institution.product_config pc
                 ON pc.product_id = p.id AND pc.institution_id = CAST(:iid AS uuid)
         WHERE p.code = ANY (:codes)
    """), {"iid": iid, "codes": on + off}).mappings()}
    for code in on + off:
        p = known.get(code)
        if p is None:
            raise ChannelError(404, "not_found", f"Unknown product {code}.")
        if p["enabled"] == (code in on):
            raise ChannelError(409, "unchanged",
                               f"{p['label']} is already {'on' if p['enabled'] else 'off'} for this bank.")
        if code in on and not p["active"]:
            raise ChannelError(409, "product_retired", f"{p['label']} is no longer offered on Ficium.")
    for code in on + off:
        conn.execute(text("""
            INSERT INTO institution.product_config (institution_id, product_id, enabled)
            VALUES (CAST(:iid AS uuid), :pid, :on)
            ON CONFLICT (institution_id, product_id) DO UPDATE SET enabled = EXCLUDED.enabled
        """), {"iid": iid, "pid": known[code]["id"], "on": code in on})
    _audit(conn, ctx["checker"], "institution.products_set", "institution", iid, iid,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "reason": reason,
            "switched_on": on, "switched_off": off})
    return {"institution_id": iid, "switched_on": on, "switched_off": off}


# ── Four-eyes locks per bank (db/109) ───────────────────────────────────────────


def _q_four_eyes_controls(conn: Session, args: dict, actor: str) -> list[dict]:
    """One bank's controls: its own switch, the platform lock, and any Ficium lock."""
    iid = _uuid(args.get("institution_id"), "institution_id")
    rows = conn.execute(text("""
        SELECT c.category, c.label, c.screen, c.sort_order,
               c.locked AS platform_locked, c.locked_reason AS platform_reason,
               l.reason AS ficium_reason, l.locked_at AS ficium_locked_at,
               governance.four_eyes_required(CAST(:iid AS uuid), c.category) AS enabled
          FROM governance.four_eyes_catalog c
          LEFT JOIN governance.four_eyes_bank_lock l
                 ON l.institution_id = CAST(:iid AS uuid) AND l.category = c.category
         WHERE c.category <> 'four_eyes.disable'
         ORDER BY c.sort_order, c.category
    """), {"iid": iid}).mappings().all()
    return [{**dict(r), "ficium_locked": r["ficium_reason"] is not None} for r in rows]


APR_METHODS = ("nominal", "effective")


def _q_markets_list(conn: Session, args: dict, actor: str) -> list[dict]:
    """Every country with its rules (catalog.market_rule, db/111; every country since db/147)."""
    return [dict(r) for r in conn.execute(text("""
        SELECT c.code AS country, c.name, c.currency, c.timezone, m.status, m.apr_label, m.apr_note, m.apr_method,
               m.acceptance_days, m.max_improvements, m.default_validity_days, m.max_validity_days,
               m.disclosure, m.late_charges_required, m.reference_required, m.locale, m.id_document_label,
               m.reviewed_by, m.reviewed_at, m.updated_at,
               (SELECT count(*) FROM marketplace.bid b JOIN marketplace.request r ON r.id = b.request_id
                 WHERE r.country = c.code AND b.status IN ('submitted', 'under_review')) AS live_offers,
               (SELECT count(*) FROM institution.institution i
                 WHERE upper(btrim(i.country)) IN (c.code::text, c.iso3::text)) AS banks
          FROM catalog.market_rule m JOIN catalog.country c ON c.code = m.country
         ORDER BY (m.status = 'live') DESC, c.name
    """)).mappings().all()]


# What one country's rules are made of. (kind, lowest or shortest, highest or longest) or the words allowed.
MARKET_FIELDS: dict[str, tuple[str, int, int] | tuple[str, ...] | type[bool]] = {
    "status": ("draft", "live"),
    "apr_label": ("text", 2, 30), "apr_note": ("text", 0, 300), "apr_method": APR_METHODS,
    "acceptance_days": ("number", 0, 60), "max_improvements": ("number", 0, 10),
    "default_validity_days": ("number", 1, 365), "max_validity_days": ("number", 1, 365),
    "disclosure": ("bank_choice", "named_only"),
    "late_charges_required": bool, "reference_required": bool,
    "locale": ("text", 2, 35), "id_document_label": ("text", 2, 40), "timezone": ("text", 3, 60),
}
_LOCALE = re.compile(r"[a-z]{2,3}(-[A-Z][a-z]{3})?(-[A-Z]{2})?")


def _market_value(key: str, v: Any) -> Any:
    rule = MARKET_FIELDS[key]
    if rule is bool:
        if not isinstance(v, bool):
            raise ChannelError(422, "invalid_field", f"{key} must be true or false")
        return v
    assert isinstance(rule, tuple)
    if rule[0] == "number":
        low, high = int(rule[1]), int(rule[2])
        if not isinstance(v, int) or isinstance(v, bool) or not low <= v <= high:
            raise ChannelError(422, "invalid_field", f"{key} must be a whole number from {low} to {high}")
        return v
    if rule[0] == "text":
        low, high = int(rule[1]), int(rule[2])
        v = str(v or "").strip()
        if not low <= len(v) <= high or not v.isprintable():
            raise ChannelError(422, "invalid_field", f"{key} must be {low}-{high} characters on one line")
        if key == "locale" and not _LOCALE.fullmatch(v):
            raise ChannelError(422, "invalid_field", "locale must look like en-MU")
        return v
    if v not in rule:
        raise ChannelError(422, "invalid_field", f"{key} must be {' or '.join(map(str, rule))}")
    return v


def _c_market_set(conn: Session, args: dict, ctx: dict) -> dict:
    """The rules of one country: only the fields sent change. Four-eyes.

    Offers already made keep the name and figure they were made with (both are stored in the
    offer), so this never changes what a borrower was shown. Opening a country (status live)
    needs who reviewed it, which is kept with the date. Closing it stops new offers there; the
    ones made stand. The time zone is what new banks start with; a bank keeps its own.
    """
    country = str(args.get("country") or "")
    if not re.fullmatch(r"[A-Z]{2}", country):
        raise ChannelError(422, "invalid_field", "country must be a 2-letter code")
    after = {k: _market_value(k, args[k]) for k in MARKET_FIELDS if k in args}
    reason = _reason(args.get("reason"))
    row = conn.execute(text("""
        SELECT m.*, c.timezone FROM catalog.market_rule m JOIN catalog.country c ON c.code = m.country
         WHERE m.country = :c FOR UPDATE
    """), {"c": country}).mappings().first()
    if row is None:
        raise ChannelError(404, "not_found", "Country not found.")
    before = {k: row[k] for k in after}
    if before == after:
        raise ChannelError(409, "unchanged", "Nothing would change.")
    whole = {**{k: row[k] for k in MARKET_FIELDS}, **after}
    if whole["default_validity_days"] > whole["max_validity_days"]:
        raise ChannelError(422, "invalid_field", "An offer's usual validity cannot be longer than the longest one.")
    if "timezone" in after and conn.execute(
            text("SELECT 1 FROM pg_timezone_names WHERE name = :z"), {"z": after["timezone"]}).first() is None:
        raise ChannelError(422, "invalid_field", "That time zone does not exist.")
    reviewer = str(args.get("reviewed_by") or "").strip()
    opens = after.get("status") == "live" and row["status"] != "live"
    if opens and not (3 <= len(reviewer) <= 120 and reviewer.isprintable()):
        raise ChannelError(422, "invalid_field", "To open a country, say who reviewed its rules (3-120 characters).")
    conn.execute(text("""
        UPDATE catalog.market_rule
           SET status = :status, apr_label = :apr_label, apr_note = :apr_note, apr_method = :apr_method,
               acceptance_days = :acceptance_days, max_improvements = :max_improvements,
               default_validity_days = :default_validity_days, max_validity_days = :max_validity_days,
               disclosure = :disclosure, late_charges_required = :late_charges_required,
               reference_required = :reference_required, locale = :locale, id_document_label = :id_document_label,
               reviewed_by = CASE WHEN :opens THEN :reviewer ELSE reviewed_by END,
               reviewed_at = CASE WHEN :opens THEN now() ELSE reviewed_at END,
               updated_at = now(), updated_by = CAST(:by AS uuid)
         WHERE country = :c
    """), {**whole, "opens": opens, "reviewer": reviewer, "by": ctx["checker"], "c": country})
    if "timezone" in after:
        conn.execute(text("UPDATE catalog.country SET timezone = :z WHERE code = :c"), {"z": after["timezone"], "c": country})
    _audit(conn, ctx["checker"], "market.changed", "market_rule", None, None,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "reason": reason,
            "country": country, "before": before, "after": after, **({"reviewed_by": reviewer} if opens else {})})
    return {"country": country, **after}


def _q_holidays_list(conn: Session, args: dict, actor: str) -> list[dict]:
    """The public holidays of every country, from this year on (db/145). online: what the source says, where it differs."""
    return [dict(r) for r in conn.execute(text("""
        SELECT c.code || ':' || y.year AS id, c.code AS country, c.name, y.year, y.days, y.source, y.checked, y.online, y.online_at, y.updated_at,
               (SELECT count(*) FROM institution.institution i
                 WHERE (i.work_hours ->> 'public')::boolean AND institution.home_market(i.id) = c.code)::int AS banks
          FROM catalog.public_holiday_year y JOIN catalog.country c ON c.code = y.country
         WHERE y.year >= extract(year FROM now()) ORDER BY c.name, y.year
    """)).mappings().all()]


def _c_holidays_set(conn: Session, args: dict, ctx: dict) -> dict:
    """The public holidays of one country and year, checked by Ficium. Four-eyes. Every bank there gets them."""
    country, year, days = str(args.get("country") or ""), args.get("year"), args.get("days")
    if not re.fullmatch(r"[A-Z]{2}", country) or not isinstance(year, int) or isinstance(year, bool) or not isinstance(days, dict):
        raise ChannelError(422, "invalid_field", "country (2 letters), year and days are required")
    reason = _reason(args.get("reason"))
    if conn.execute(text("SELECT 1 FROM catalog.country WHERE code = :c"), {"c": country}).first() is None:
        raise ChannelError(404, "not_found", "Country not found.")
    problem = conn.execute(text("SELECT catalog.public_holidays_problem(:y, CAST(:d AS jsonb))"), {"y": year, "d": json.dumps(days)}).scalar()
    if problem:
        raise ChannelError(422, "invalid_field", problem)
    before = conn.execute(text("SELECT days, checked FROM catalog.public_holiday_year WHERE country = :c AND year = :y FOR UPDATE"),
                          {"c": country, "y": year}).mappings().first()
    if before and before["checked"] and before["days"] == days:
        raise ChannelError(409, "unchanged", "Nothing would change.")
    conn.execute(text("SELECT catalog.set_public_holidays(:c, :y, CAST(:d AS jsonb), 'Checked by Ficium', true, CAST(:by AS uuid))"),
                 {"c": country, "y": year, "d": json.dumps(days), "by": ctx["checker"]})
    _audit(conn, ctx["checker"], "holidays.changed", "public_holiday_year", None, None,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "reason": reason, "country": country, "year": year,
            "before": before["days"] if before else None, "after": days})
    return {"country": country, "year": year, "days": len(days)}


def _lockable(conn: Session, category: Any) -> dict:
    cat = str(category or "")
    if not re.fullmatch(r"[a-z_]+\.[a-z_]+", cat) or cat.startswith("four_eyes."):
        raise ChannelError(422, "invalid_field", "category must be a four-eyes control")
    row = conn.execute(text(
        "SELECT category, label, locked FROM governance.four_eyes_catalog WHERE category = :c"
    ), {"c": cat}).mappings().first()
    if row is None:
        raise ChannelError(404, "not_found", "Unknown control.")
    return dict(row)


def _c_four_eyes_lock(conn: Session, args: dict, ctx: dict) -> dict:
    """Ficium locks a control ON for one bank: the bank's switch is set on, any pending
    request to switch it off is withdrawn, and the bank cannot ask again until unlocked."""
    iid = _uuid(args.get("institution_id"), "institution_id")
    cat = _lockable(conn, args.get("category"))
    reason = _reason(args.get("reason"))
    if cat["locked"]:
        raise ChannelError(409, "unchanged", f"{cat['label']} is already locked for every bank.")
    if conn.execute(text("SELECT 1 FROM institution.institution WHERE id = CAST(:iid AS uuid)"),
                    {"iid": iid}).first() is None:
        raise ChannelError(404, "not_found", "Institution not found.")
    done = conn.execute(text("""
        INSERT INTO governance.four_eyes_bank_lock
          (institution_id, category, reason, maker_sub, checker_sub, command_id)
        VALUES (CAST(:iid AS uuid), :c, :r, CAST(:m AS uuid), CAST(:k AS uuid), CAST(:cmd AS uuid))
        ON CONFLICT (institution_id, category) DO NOTHING
        RETURNING category
    """), {"iid": iid, "c": cat["category"], "r": reason, "m": ctx["maker"],
           "k": ctx["checker"], "cmd": ctx["command_id"]}).first()
    if done is None:
        raise ChannelError(409, "unchanged", f"{cat['label']} is already locked for this bank.")
    conn.execute(text("""
        INSERT INTO governance.four_eyes_policy (institution_id, category, enabled, changed_at)
        VALUES (CAST(:iid AS uuid), :c, true, now())
        ON CONFLICT (institution_id, category) DO UPDATE
          SET enabled = true, changed_at = now(), changed_by = NULL, via_action_id = NULL
    """), {"iid": iid, "c": cat["category"]})
    withdrawn = conn.execute(text("""
        UPDATE governance.action SET status = 'cancelled', updated_at = now()
         WHERE institution_id = CAST(:iid AS uuid) AND category = 'four_eyes.disable'
           AND status = 'pending' AND :c = ANY (governance.four_eyes_targets(payload))
        RETURNING id
    """), {"iid": iid, "c": cat["category"]}).fetchall()
    _audit(conn, ctx["checker"], "four_eyes.locked_by_ficium", "four_eyes_policy", None, iid,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "reason": reason,
            "category": cat["category"],
            "withdrawn_requests": [str(r.id) for r in withdrawn]})
    return {"institution_id": iid, "category": cat["category"], "ficium_locked": True,
            "enabled": True, "withdrawn_requests": len(withdrawn)}


def _c_four_eyes_unlock(conn: Session, args: dict, ctx: dict) -> dict:
    """Lift Ficium's lock. The control stays ON; the bank may then ask to switch it off."""
    iid = _uuid(args.get("institution_id"), "institution_id")
    cat = _lockable(conn, args.get("category"))
    reason = _reason(args.get("reason"))
    gone = conn.execute(text("""
        DELETE FROM governance.four_eyes_bank_lock
         WHERE institution_id = CAST(:iid AS uuid) AND category = :c
        RETURNING reason
    """), {"iid": iid, "c": cat["category"]}).first()
    if gone is None:
        raise ChannelError(409, "unchanged", f"{cat['label']} isn't locked for this bank.")
    _audit(conn, ctx["checker"], "four_eyes.unlocked_by_ficium", "four_eyes_policy", None, iid,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "reason": reason,
            "category": cat["category"], "lock_reason_was": gone.reason})
    return {"institution_id": iid, "category": cat["category"], "ficium_locked": False}


ENTITLEMENT_STATUSES = frozenset({"active", "trial", "suspended", "expired"})
PLAN_TIERS = frozenset({"trial", "standard", "professional", "enterprise"})


def _c_entitlement_set(conn: Session, args: dict, ctx: dict) -> dict:
    iid = _uuid(args.get("institution_id"), "institution_id")
    code = str(args.get("module_code") or "")
    status = args.get("status")
    tier = args.get("plan_tier", "standard")
    if status not in ENTITLEMENT_STATUSES:
        raise ChannelError(422, "invalid_field", "status is not valid")
    if tier not in PLAN_TIERS:
        raise ChannelError(422, "invalid_field", "plan_tier is not valid")
    valid_to = args.get("valid_to")
    if valid_to is not None:
        try:
            valid_to = datetime.fromisoformat(str(valid_to).replace("Z", "+00:00"))
        except ValueError as e:
            raise ChannelError(422, "invalid_field", "valid_to must be an ISO timestamp") from e
        if valid_to.tzinfo is None:
            valid_to = valid_to.replace(tzinfo=UTC)
        if valid_to <= datetime.now(UTC):
            raise ChannelError(422, "invalid_field", "valid_to must be in the future")
    _institution_row(conn, iid)
    module = conn.execute(text("""
        SELECT name, in_every_package FROM entitlements.module WHERE module_code = :c AND status = 'active'
    """), {"c": code}).fetchone()
    if module is None:
        raise ChannelError(422, "invalid_field", "Unknown or retired module.")
    if module.in_every_package:
        raise ChannelError(422, "in_every_package",
                           f"{module.name} is in every package. It can't be changed for one bank.")
    before = conn.execute(text("""
        SELECT status, plan_tier, valid_to FROM entitlements.institution_entitlement
         WHERE institution_id = CAST(:iid AS uuid) AND module_code = :c
    """), {"iid": iid, "c": code}).fetchone()
    row = conn.execute(text("""
        INSERT INTO entitlements.institution_entitlement
          (institution_id, module_code, plan_tier, status, valid_to, created_by)
        VALUES (CAST(:iid AS uuid), :c, :tier, :status, :valid_to, CAST(:by AS uuid))
        ON CONFLICT (institution_id, module_code) DO UPDATE SET
          plan_tier = excluded.plan_tier, status = excluded.status,
          valid_to = excluded.valid_to, updated_at = now()
        RETURNING institution_id, module_code, plan_tier, status, valid_from, valid_to
    """), {"iid": iid, "c": code, "tier": tier, "status": status, "valid_to": valid_to,
           "by": ctx["checker"]}).fetchone()
    if row is None:  # pragma: no cover - an upsert always returns its row
        raise ChannelError(500, "entitlement_not_saved")
    out = dict(row._mapping)
    _audit(conn, ctx["checker"], "entitlement.set", "institution", iid, iid,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "module_code": code,
            "before": dict(before._mapping) if before else None, "after": out})
    return out


# ── Commission schedule (db/058) ─────────────────────────────────────────────
# The rules and their invariants live in billing.set_commission_rule() /
# billing.end_commission_rule(); this validates shape first so the common
# mistakes get a clear message, then maps the functions' COMMISSION_* errors.

COMMISSION_MAX_RATE = Decimal("0.05")
FEE_BASES = ("booked_amount", "annualised", "amount_x_term", "tiered", "flat")
RATED_BASES = ("booked_amount", "annualised", "amount_x_term")
CLAWBACK_MODES = ("none", "full", "pro_rata")
_COMMISSION_ERRORS = {
    "COMMISSION_FOUR_EYES": (403, "four_eyes", "The person who asked for this cannot approve it."),
    "COMMISSION_RATE_INVALID": (422, "invalid_field", "rate must be between 0 and 5%."),
    "COMMISSION_DATE_IN_PAST": (422, "invalid_field", "The date must be today or later."),
    "COMMISSION_UNKNOWN_INSTITUTION": (422, "invalid_field", "Unknown institution."),
    "COMMISSION_UNKNOWN_PRODUCT": (422, "invalid_field", "Unknown product."),
    "COMMISSION_LATER_RULE_EXISTS": (409, "later_rule_exists",
                                     "A rule for this scope already starts on or after that date."),
    "COMMISSION_RULE_NOT_OPEN": (404, "not_found", "No open rule with that id."),
    "COMMISSION_DEFAULT_CANNOT_END": (422, "default_cannot_end",
                                      "The platform default can be replaced, not ended."),
}
_RULE_INVALID = "COMMISSION_RULE_INVALID: "


def _db_message(e: DBAPIError) -> str:
    orig = getattr(e, "orig", e)
    diag = getattr(orig, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag is not None else None
    return str(primary or orig)


def _commission_db(conn: Session, sql: str, params: dict) -> dict:
    try:
        row = conn.execute(text(sql), params).fetchone()
    except DBAPIError as e:
        msg = _db_message(e)
        if _RULE_INVALID in msg:
            detail = msg.split(_RULE_INVALID, 1)[1].splitlines()[0].strip()
            raise ChannelError(422, "invalid_field", detail[:300]) from e
        for key, (status, code, detail) in _COMMISSION_ERRORS.items():
            if key in msg:
                raise ChannelError(status, code, detail) from e
        raise
    if row is None:  # pragma: no cover - the functions always return a row or raise
        raise ChannelError(500, "commission_not_saved")
    return dict(row._mapping)


def _date(v: Any, field: str) -> date:
    try:
        return date.fromisoformat(str(v))
    except ValueError as e:
        raise ChannelError(422, "invalid_field", f"{field} must be YYYY-MM-DD") from e


def _fraction(v: Any, field: str) -> Decimal:
    try:
        d = Decimal(str(v))
    except InvalidOperation as e:
        raise ChannelError(422, "invalid_field", f"{field} must be a decimal fraction") from e
    if not d.is_finite() or d < 0 or d > COMMISSION_MAX_RATE \
            or d.as_tuple().exponent < -4:  # type: ignore[operator]
        raise ChannelError(422, "invalid_field",
                           f"{field} must be a fraction between 0 and 0.05 with at most 4 decimals")
    return d


def _money(v: Any, field: str) -> Decimal | None:
    if v in (None, ""):
        return None
    try:
        d = Decimal(str(v))
    except InvalidOperation as e:
        raise ChannelError(422, "invalid_field", f"{field} must be an amount") from e
    if not d.is_finite() or d < 0 or d > Decimal("100000000") \
            or d.as_tuple().exponent < -2:  # type: ignore[operator]
        raise ChannelError(422, "invalid_field", f"{field} must be 0 to 100,000,000 with at most 2 decimals")
    return d


def _fee_model(args: dict) -> dict[str, Any]:
    """Shape check of a fee model; the full rules are billing.rule_shape_error() (db/072),
    which the database applies again, so this only exists to fail early and clearly."""
    basis = args.get("basis") or "booked_amount"
    if basis not in FEE_BASES:
        raise ChannelError(422, "invalid_field", f"basis must be one of {', '.join(FEE_BASES)}")
    rate = args.get("rate")
    if basis in RATED_BASES:
        rate = _fraction(rate, "rate")
    elif rate not in (None, ""):
        raise ChannelError(422, "invalid_field", f"a {basis} rule has no single rate")
    else:
        rate = None
    params = args.get("params") or {}
    if not isinstance(params, dict) or len(json.dumps(params)) > 2000:
        raise ChannelError(422, "invalid_field", "params must be a small object")
    claw_months = args.get("clawback_months") or 0
    if isinstance(claw_months, bool) or not isinstance(claw_months, int) or not 0 <= claw_months <= 36:
        raise ChannelError(422, "invalid_field", "clawback_months must be a whole number from 0 to 36")
    claw_mode = args.get("clawback_mode") or ("none" if claw_months == 0 else None)
    if claw_mode not in CLAWBACK_MODES:
        raise ChannelError(422, "invalid_field", "clawback_mode must be none, full or pro_rata")
    return {"basis": basis, "rate": rate, "params": params,
            "min_fee": _money(args.get("min_fee"), "min_fee"),
            "max_fee": _money(args.get("max_fee"), "max_fee"),
            "clawback_months": claw_months, "clawback_mode": claw_mode}


def _str(v: Decimal | None) -> str | None:
    return None if v is None else str(v)


def _q_commission_preview(conn: Session, args: dict, actor: str) -> dict:
    """What a fee model would charge for given inputs. Same function the booking uses."""
    m = _fee_model(args)
    raw_in = args.get("inputs") or {}
    if not isinstance(raw_in, dict):
        raise ChannelError(422, "invalid_field", "inputs must be an object")
    inputs: dict[str, Any] = {}
    for key, kind in (("amount", "money"), ("monthly_amount", "money"), ("term_months", "int")):
        v = raw_in.get(key)
        if v in (None, ""):
            continue
        if kind == "int":
            if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 600:
                raise ChannelError(422, "invalid_field", "term_months must be 1 to 600")
            inputs[key] = v
        else:
            amt = _money(v, key)
            inputs[key] = float(amt) if amt is not None else None
    try:
        err = conn.execute(text(
            "SELECT billing.rule_shape_error(:b, CAST(:r AS numeric), CAST(:p AS jsonb), "
            "CAST(:mn AS numeric), CAST(:mx AS numeric), :cm, :cmo)"
        ), {"b": m["basis"], "r": _str(m["rate"]), "p": json.dumps(m["params"]),
            "mn": _str(m["min_fee"]), "mx": _str(m["max_fee"]),
            "cm": m["clawback_months"], "cmo": m["clawback_mode"]}).scalar()
        if err:
            raise ChannelError(422, "invalid_field", str(err))
        calc = conn.execute(text(
            "SELECT billing.compute_fee(:b, CAST(:r AS numeric), CAST(:p AS jsonb), "
            "CAST(:mn AS numeric), CAST(:mx AS numeric), CAST(:i AS jsonb))"
        ), {"b": m["basis"], "r": _str(m["rate"]), "p": json.dumps(m["params"]),
            "mn": _str(m["min_fee"]), "mx": _str(m["max_fee"]), "i": json.dumps(inputs)}).scalar()
    except DBAPIError as e:
        msg = _db_message(e)
        if "FEE_INPUT_MISSING:" in msg:
            field = msg.split("FEE_INPUT_MISSING:", 1)[1].split()[0]
            raise ChannelError(422, "input_missing", f"Enter {field.replace('_', ' ')} to preview this model") from e
        raise
    return {"calc": calc}


SYNC_QUERIES["commission.preview"] = _q_commission_preview
SYNC_QUERIES["four_eyes.controls"] = _q_four_eyes_controls
SYNC_QUERIES["marketplace.settings"] = _q_marketplace_settings
SYNC_QUERIES["markets.list"] = _q_markets_list
SYNC_QUERIES["holidays.list"] = _q_holidays_list
SYNC_QUERIES["institution.products"] = _q_institution_products


def _c_commission_set(conn: Session, args: dict, ctx: dict) -> dict:
    iid = args.get("institution_id")
    iid = None if iid in (None, "") else _uuid(iid, "institution_id")
    product = args.get("product_code")
    if product in (None, ""):
        product = None
    elif not isinstance(product, str) or not product.replace("_", "").isalnum() or len(product) > 40:
        raise ChannelError(422, "invalid_field", "product_code is not valid")
    m = _fee_model(args)
    start = _date(args.get("effective_from"), "effective_from")
    reason = _reason(args.get("reason"))
    out = _commission_db(conn, """
        SELECT * FROM billing.set_commission_rule(
          CAST(:iid AS uuid), :product, CAST(:rate AS numeric), CAST(:start AS date), :reason,
          CAST(:cmd AS uuid), CAST(:maker AS uuid), CAST(:checker AS uuid),
          :basis, CAST(:params AS jsonb), CAST(:min_fee AS numeric), CAST(:max_fee AS numeric),
          :claw_months, :claw_mode)
    """, {"iid": iid, "product": product, "rate": _str(m["rate"]), "start": start.isoformat(),
          "reason": reason, "cmd": ctx["command_id"], "maker": ctx["maker"], "checker": ctx["checker"],
          "basis": m["basis"], "params": json.dumps(m["params"]), "min_fee": _str(m["min_fee"]),
          "max_fee": _str(m["max_fee"]), "claw_months": m["clawback_months"],
          "claw_mode": m["clawback_mode"]})
    _audit(conn, ctx["checker"], "commission.set", "commission_rule", str(out["id"]), iid,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "product_code": product,
            "basis": m["basis"], "rate": _str(m["rate"]), "params": m["params"],
            "min_fee": _str(m["min_fee"]), "max_fee": _str(m["max_fee"]),
            "clawback_months": m["clawback_months"], "clawback_mode": m["clawback_mode"],
            "effective_from": start.isoformat(), "reason": reason})
    return out


def _c_commission_end(conn: Session, args: dict, ctx: dict) -> dict:
    rid = _uuid(args.get("rule_id"), "rule_id")
    ended_on = _date(args.get("ended_on"), "ended_on")
    reason = _reason(args.get("reason"))
    out = _commission_db(conn, """
        SELECT * FROM billing.end_commission_rule(
          CAST(:rid AS uuid), CAST(:ended AS date), CAST(:cmd AS uuid),
          CAST(:maker AS uuid), CAST(:checker AS uuid))
    """, {"rid": rid, "ended": ended_on.isoformat(), "cmd": ctx["command_id"],
          "maker": ctx["maker"], "checker": ctx["checker"]})
    _audit(conn, ctx["checker"], "commission.ended", "commission_rule", rid,
           str(out["institution_id"]) if out.get("institution_id") else None,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"],
            "ended_on": ended_on.isoformat(), "reason": reason})
    return out


# ── Institution applications and provisioning (db/060) ─────

# Who may move an application where. One reviewer decides (the review is the check);
# nothing is created until two admins provision it.
REVIEW_TRANSITIONS: dict[str, frozenset[str]] = {
    "submitted": frozenset({"in_review", "info_requested", "approved", "rejected"}),
    "in_review": frozenset({"info_requested", "approved", "rejected"}),
    "info_requested": frozenset({"in_review", "approved", "rejected"}),
    "approved": frozenset({"in_review", "rejected"}),   # e.g. contract talks fell through
}
DEPLOYMENT_MODELS = frozenset({"saas", "paas", "on_prem"})


def _access_request(conn: Session, rid: str) -> dict:
    row = conn.execute(text("""
        SELECT * FROM institution.access_request WHERE id = CAST(:id AS uuid) FOR UPDATE
    """), {"id": rid}).fetchone()
    if row is None:
        raise ChannelError(404, "not_found", "Application not found.")
    d = dict(row._mapping)
    if d["status"] in ("unverified", "expired"):
        raise ChannelError(404, "not_found", "Application not found.")
    return d


def _c_access_request_review(conn: Session, args: dict, ctx: dict) -> dict:
    rid = _uuid(args.get("request_id"), "request_id")
    to = args.get("status")
    req = _access_request(conn, rid)
    allowed = REVIEW_TRANSITIONS.get(req["status"], frozenset())
    if to not in allowed:
        raise ChannelError(409, "invalid_transition",
                           f"An application that is {req['status']} cannot become {to}.")
    note = _reason(args.get("note"), 10) if to in ("rejected", "info_requested") \
        else (str(args.get("note") or "").strip()[:500] or None)
    conn.execute(text("""
        UPDATE institution.access_request
           SET status = :to, reviewed_by = CAST(:by AS uuid), reviewed_at = now(),
               review_note = :note, updated_at = now()
         WHERE id = CAST(:id AS uuid)
    """), {"to": to, "by": ctx["checker"], "note": note, "id": rid})
    _audit(conn, ctx["checker"], f"access_request.{to}", "access_request", rid, None,
           {"command_id": ctx["command_id"], "from": req["status"], "note": note,
            "reference": req["reference"]})
    return {"request_id": rid, "reference": req["reference"], "status": to, "review_note": note}


def _email_in_use(conn: Session, email: str) -> bool:
    return conn.execute(text("""
        SELECT 1 FROM institution.member WHERE lower(email) = :e LIMIT 1
    """), {"e": email}).fetchone() is not None


def _create_bank_admin(conn: Session, iid: str, email: str, name: str, primary: bool) -> str:
    """A bank administrator: a Keycloak user (its id becomes member.auth_user_id) that cannot
    sign in until its owner sets a password from the emailed link, and an active member in
    the institution_admin group. This API emails the set-password link once the command has
    committed (see commands()). Returns the login id."""
    try:
        login_id, _ = directory(realm_of_institution(conn, iid)).create_user(email, name)
    except IdentityError as e:
        raise ChannelError(e.status if e.status < 500 else 503, e.code, e.detail) from None
    _insert_bank_admin_member(conn, iid, login_id, email, name, primary)
    return login_id


def _insert_bank_admin_member(conn: Session, iid: str, login_id: str, email: str, name: str,
                              primary: bool) -> None:
    conn.execute(text("""
        INSERT INTO institution.member
          (institution_id, auth_user_id, email, full_name, role, is_primary_admin, active,
           group_id, invited_at)
        VALUES (CAST(:iid AS uuid), CAST(:uid AS uuid), :email, :name, 'admin', :primary, true,
                (SELECT id FROM institution.system_group WHERE slug = 'institution_admin' LIMIT 1),
                now())
    """), {"iid": iid, "uid": login_id, "email": email, "name": name, "primary": primary})


def _c_institution_resend_invite(conn: Session, args: dict, ctx: dict) -> dict:
    """Email a bank admin's set-password link again, while it is still unused."""
    iid = _uuid(args.get("institution_id"), "institution_id")
    email = _valid_email(args.get("email"), "email")
    m = conn.execute(text("""
        SELECT auth_user_id::text AS uid FROM institution.member
         WHERE institution_id = CAST(:iid AS uuid) AND lower(email) = :e AND active
           AND auth_user_id IS NOT NULL
    """), {"iid": iid, "e": email}).fetchone()
    if m is None:
        raise ChannelError(404, "not_found", "No active member with that email at this bank.")
    try:
        bank_dir = directory(realm_of_institution(conn, iid))
        state = bank_dir.login_state(m.uid)
        if state.password_set:
            raise ChannelError(409, "already_active", "That person has already set a password.")
        bank_dir.send_setup_email(m.uid, new_user=True)
    except IdentityError as e:
        raise ChannelError(e.status if e.status < 500 else 503, e.code, e.detail) from None
    _audit(conn, ctx["checker"], "institution.admin_invite_resent", "institution", iid, iid,
           {"command_id": ctx["command_id"], "admin_email": email})
    return {"institution_id": iid, "admin_email": email, "email_sent": True}


def _valid_email(raw: Any, field: str) -> str:
    email = str(raw or "").strip().lower()
    if not (3 <= len(email) <= 254 and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)):
        raise ChannelError(422, "invalid_field", f"{field} is not valid")
    return email


def _valid_name(raw: Any, field: str) -> str:
    name = str(raw or "").strip()
    if not 2 <= len(name) <= 200:
        raise ChannelError(422, "invalid_field", f"{field} must be 2-200 characters")
    return name


def _c_institution_provision(conn: Session, args: dict, ctx: dict) -> dict:
    rid = _uuid(args.get("request_id"), "request_id")
    contract = str(args.get("contract_reference") or "").strip()
    if not 3 <= len(contract) <= 100:
        raise ChannelError(422, "invalid_field", "contract_reference must be 3-100 characters")
    model = args.get("deployment_model") or "saas"
    if model not in DEPLOYMENT_MODELS:
        raise ChannelError(422, "invalid_field", f"deployment_model must be one of {sorted(DEPLOYMENT_MODELS)}")

    req = _access_request(conn, rid)
    if req["status"] != "approved":
        raise ChannelError(409, "not_approved", "Only an approved application can be provisioned.")
    admins = _provision_admins(args, req)
    for a in admins:
        if _email_in_use(conn, a["email"]):
            raise ChannelError(409, "email_in_use", f"{a['email']} already has a portal account.")
    if conn.execute(text("""
        SELECT 1 FROM institution.institution
         WHERE lower(name) = lower(:n)
            OR (CAST(:reg AS text) IS NOT NULL AND lower(reg_number) = lower(:reg) AND country = :c)
         LIMIT 1
    """), {"n": req["institution_name"], "reg": req["reg_number"], "c": req["country"]}).fetchone():
        raise ChannelError(409, "institution_exists", "An institution with this name or registration already exists.")
    slug = _portal_slug(conn, args.get("portal_slug") or suggest_slug(req["institution_name"]))

    inst = conn.execute(text("""
        INSERT INTO institution.institution
          (name, legal_name, institution_type, country, reg_number, regulator, website,
           deployment_model, modules, onboarding_stage, compliance_status, approved,
           primary_contact_email, primary_contact_name, primary_contact_phone, metadata,
           portal_slug, keycloak_realm)
        VALUES
          (:name, :name, :type, :country, :reg, :regulator, :website,
           :model, '["marketplace"]'::jsonb, 'registered', 'not_submitted', false,
           :email, :cname, :phone, CAST(:meta AS jsonb), :slug, :realm)
        RETURNING id
    """), {"slug": slug, "realm": realm_for_slug(slug),"name": req["institution_name"], "type": req["institution_type"],
           "country": req["country"], "reg": req["reg_number"], "regulator": req["regulator"],
           "website": req["website"], "model": model, "email": admins[0]["email"],
           "cname": admins[0]["name"],
           "phone": req["contact_phone"] if admins[0]["email"] == req["contact_email"].strip().lower()
           else None,
           "meta": json.dumps({"access_request_id": rid, "access_reference": req["reference"],
                               "contract_reference": contract, "provisioned_by": ctx["checker"],
                               "requested_by": ctx["maker"]})}).fetchone()
    if inst is None:
        raise ChannelError(500, "provision_failed", "The institution could not be created.")
    iid = str(inst.id)
    # The bank's own realm (ADR 0009), before its admins, who are created inside it. If
    # anything after this fails, the realm goes too, so a retry starts clean.
    realm = _create_realm(slug, req["institution_name"], iid)
    try:
        created = [{**a, "login_id": _create_bank_admin(conn, iid, a["email"], a["name"],
                                                        a["primary"])}
                   for a in admins]
    except Exception:
        realm_admin().delete(realm)
        raise
    # second_admin_* records the first created admin other than the contact (082 requires one
    # on a provisioned application); provisioned_admins records all of them.
    contact = req["contact_email"].strip().lower()
    second = next(a for a in admins if a["email"] != contact)
    conn.execute(text("""
        UPDATE institution.access_request
           SET status = 'provisioned', provisioned_by = CAST(:by AS uuid), provisioned_at = now(),
               contract_reference = :contract, institution_id = CAST(:iid AS uuid),
               second_admin_name = :a2name, second_admin_email = :a2email,
               provisioned_admins = CAST(:admins AS jsonb),
               updated_at = now()
         WHERE id = CAST(:id AS uuid)
    """), {"by": ctx["checker"], "contract": contract, "iid": iid, "id": rid,
           "a2name": second["name"], "a2email": second["email"], "admins": json.dumps(admins)})

    emails = [a["email"] for a in admins]
    meta = {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "reference": req["reference"],
            "contract_reference": contract, "deployment_model": model, "admin_email": emails[0],
            "admin_emails": emails}
    _audit(conn, ctx["checker"], "institution.provisioned", "institution", iid, iid,
           {**meta, "access_request_id": rid})
    _audit(conn, ctx["checker"], "access_request.provisioned", "access_request", rid, iid, meta)
    return {"institution_id": iid, "institution_name": req["institution_name"],
            "portal_slug": slug, "keycloak_realm": realm,
            "admin_email": emails[0], "admin_login_id": created[0]["login_id"],
            "admins": [{"email": c["email"], "name": c["name"], "login_id": c["login_id"],
                        "primary": c["primary"]} for c in created],
            "reference": req["reference"],
            "deployment_model": model, "onboarding_stage": "registered"}


MAX_PROVISION_ADMINS = 10


def _portal_slug(conn: Session, raw: Any) -> str:
    """The bank's address part: absa -> absa.portal.ficium.net, realm bank-absa (ADR 0009)."""
    try:
        slug = validate_slug(str(raw or ""))
    except ValueError as e:
        raise ChannelError(422, "invalid_field", f"portal_slug: {e}") from None
    if not cell.serves(slug):
        raise ChannelError(409, "other_bank", f"This is the API of {settings.cell_bank} alone.")
    if conn.execute(text("SELECT 1 FROM institution.institution WHERE portal_slug = :s"),
                    {"s": slug}).fetchone():
        raise ChannelError(409, "slug_taken", f"The address '{slug}' is already used by another bank.")
    return slug


def _create_realm(slug: str, display: str, iid: str) -> str:
    try:
        return realm_admin().create_bank_realm(slug, display, iid)
    except IdentityError as e:
        raise ChannelError(e.status if e.status < 500 else 503, e.code, e.detail) from None


def _c_institution_move_to_own_realm(conn: Session, args: dict, ctx: dict) -> dict:
    """Move a bank that signs in through the shared realm to its own (ADR 0009). Each active
    member gets a new login in the bank's realm and an email to set a password and second
    factor; their old login is disabled once this commits. Four-eyes. For test users only
    before go-live: people must set their password again."""
    iid = _uuid(args.get("institution_id"), "institution_id")
    inst = conn.execute(text("""
        SELECT id, name, keycloak_realm FROM institution.institution
         WHERE id = CAST(:iid AS uuid) FOR UPDATE
    """), {"iid": iid}).fetchone()
    if inst is None:
        raise ChannelError(404, "not_found", "Institution not found.")
    if inst.keycloak_realm:
        raise ChannelError(409, "already_moved", f"This bank already signs in through {inst.keycloak_realm}.")
    slug = _portal_slug(conn, args.get("portal_slug") or suggest_slug(inst.name))
    realm = _create_realm(slug, inst.name, iid)
    members = conn.execute(text("""
        SELECT id::text AS id, email, full_name, auth_user_id::text AS old_uid, is_primary_admin
          FROM institution.member
         WHERE institution_id = CAST(:iid AS uuid) AND active AND auth_user_id IS NOT NULL
         ORDER BY is_primary_admin DESC, created_at
    """), {"iid": iid}).fetchall()
    moved: list[dict[str, Any]] = []
    try:
        bank_dir = directory(realm)
        for m in members:
            new_uid, _ = bank_dir.create_user(m.email, m.full_name or m.email)
            conn.execute(text("""
                UPDATE institution.member SET auth_user_id = CAST(:uid AS uuid), activated_at = NULL,
                       updated_at = now()
                 WHERE id = CAST(:mid AS uuid)
            """), {"uid": new_uid, "mid": m.id})
            moved.append({"email": m.email, "name": m.full_name, "login_id": new_uid,
                          "old_login_id": m.old_uid, "primary": m.is_primary_admin})
        conn.execute(text("""
            UPDATE institution.institution SET portal_slug = :s, keycloak_realm = :r, updated_at = now()
             WHERE id = CAST(:iid AS uuid)
        """), {"s": slug, "r": realm, "iid": iid})
    except IdentityError as e:
        realm_admin().delete(realm)
        raise ChannelError(e.status if e.status < 500 else 503, e.code, e.detail) from None
    except Exception:
        realm_admin().delete(realm)
        raise
    _audit(conn, ctx["checker"], "institution.moved_to_own_realm", "institution", iid, iid,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "portal_slug": slug,
            "keycloak_realm": realm, "members": [m["email"] for m in moved]})
    return {"institution_id": iid, "institution_name": inst.name, "portal_slug": slug,
            "keycloak_realm": realm, "admins": moved}


def _provision_admins(args: dict, req: dict) -> list[dict]:
    """The bank's administrators to create: args.admins [{name, email}] if staff gave the list
    (first = primary), otherwise the application's two (staff may still correct the second via
    second_admin_*). 2-10 different people: a bank needs two because user changes are
    four-eyes (db/082). Non-admin users are added later by the bank's own admins."""
    raw = args.get("admins")
    if raw is None:
        raw = [
            {"name": req["contact_name"], "email": req["contact_email"]},
            {"name": args.get("second_admin_name") or req.get("second_admin_name"),
             "email": args.get("second_admin_email") or req.get("second_admin_email")},
        ]
    if not isinstance(raw, list) or not 2 <= len(raw) <= MAX_PROVISION_ADMINS:
        raise ChannelError(422, "invalid_field",
                           f"admins must list 2 to {MAX_PROVISION_ADMINS} administrators")
    admins: list[dict] = []
    for i, a in enumerate(raw):
        if not isinstance(a, dict):
            raise ChannelError(422, "invalid_field", f"admins[{i}] is not valid")
        admins.append({"name": _valid_name(a.get("name"), f"admins[{i}].name"),
                       "email": _valid_email(a.get("email"), f"admins[{i}].email"),
                       "primary": i == 0})
    if len({a["email"] for a in admins}) != len(admins):
        raise ChannelError(422, "same_admin", "Each administrator must be a different person.")
    return admins


def _c_institution_invite_admin(conn: Session, args: dict, ctx: dict) -> dict:
    """An administrator for an EXISTING bank that has fewer than two (db/082).

    A bank needs two admins because user changes are four-eyes; with one, it cannot add
    anyone. Refused once two are active, so staff can never add themselves to a working
    bank: from then on the bank's own admins invite their users. The new admin becomes the
    primary admin only when the bank has none. Same Keycloak login + set-password email as
    institution.provision.
    """
    iid = _uuid(args.get("institution_id"), "institution_id")
    if iid == settings.platform_institution_id:
        raise ChannelError(422, "invalid_field", "Ficium staff are invited from the Team page.")
    email = _valid_email(args.get("email"), "email")
    name = _valid_name(args.get("full_name"), "full_name")
    reason = _reason(args.get("reason"))

    inst = conn.execute(text("""
        SELECT id, name FROM institution.institution WHERE id = CAST(:iid AS uuid) FOR UPDATE
    """), {"iid": iid}).fetchone()
    if inst is None:
        raise ChannelError(404, "not_found", "Institution not found.")
    admins = conn.execute(text("""
        SELECT count(*) AS n, coalesce(bool_or(m.is_primary_admin), false) AS has_primary
          FROM institution.member m
          LEFT JOIN institution.system_group g ON g.id = m.group_id
         WHERE m.institution_id = CAST(:iid AS uuid) AND m.active AND m.deactivated_at IS NULL
           AND (m.role = 'admin' OR g.slug = 'institution_admin')
    """), {"iid": iid}).fetchone()
    if admins is not None and admins.n >= 2:
        raise ChannelError(409, "has_admins",
                           "This bank already has two active administrators; they invite their own users.")
    if _email_in_use(conn, email):
        raise ChannelError(409, "email_in_use", "That email already has a portal account.")

    primary = not (admins is not None and admins.has_primary)
    login_id = _create_bank_admin(conn, iid, email, name, primary=primary)
    _audit(conn, ctx["checker"], "institution.admin_invited", "institution", iid, iid,
           {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "admin_email": email,
            "primary": primary, "admins_before": admins.n if admins is not None else 0,
            "reason": reason})
    return {"institution_id": iid, "institution_name": inst.name, "admin_email": email,
            "admin_login_id": login_id, "primary": primary}

def _c_api_channel(state: str):
    def run(conn: Session, args: dict, ctx: dict) -> dict:
        try:
            out = api_traffic.apply_policy(conn, {**args, "state": state}, ctx["checker"])
        except api_traffic.PolicyError as e:
            raise ChannelError(e.status, e.code, e.detail) from None
        _audit(conn, ctx["checker"], f"api_channel.{'paused' if state == 'paused' else 'resumed'}",
               "api_channel", None, None,
               {"command_id": ctx["command_id"], "maker_sub": ctx["maker"], "channel": out["channel"],
                "version": out["version"], "applied": out["applied"], "reason": args.get("reason")})
        return out
    return run


COMMANDS: dict[str, Callable[[Session, dict, dict], dict]] = {
    "document.review": _c_document_review,
    "document.register": _c_document_register,
    "doc_type.set": _c_doc_type_set,
    "market.set": _c_market_set,
    "holidays.set": _c_holidays_set,
    "waiver.grant": _c_waiver_grant,
    "waiver.revoke": _c_waiver_revoke,
    "institution.approve": _c_institution_approve,
    "institution.suspend": _c_institution_suspend,
    "entitlement.set": _c_entitlement_set,
    "institution.set_bid_disclosure": _c_institution_set_bid_disclosure,
    "institution.set_answer_days": _c_institution_set_answer_days,
    "institution.set_anonymous_bids": _c_institution_set_anonymous_bids,
    "institution.set_products": _c_institution_set_products,
    "four_eyes.lock": _c_four_eyes_lock,
    "four_eyes.unlock": _c_four_eyes_unlock,
    "commission.set": _c_commission_set,
    "commission.end": _c_commission_end,
    "access_request.review": _c_access_request_review,
    "institution.provision": _c_institution_provision,
    "institution.invite_admin": _c_institution_invite_admin,
    "institution.resend_invite": _c_institution_resend_invite,
    "institution.move_to_own_realm": _c_institution_move_to_own_realm,
    "api_channel.pause": _c_api_channel("paused"),
    "api_channel.resume": _c_api_channel("enabled"),
}


# Commands that create bank-admin logins: in Keycloak mode their set-password emails go out
# after the command has committed, once (a replay of the same command_id sends nothing).
_INVITING_OPS = frozenset({"institution.provision", "institution.invite_admin",
                           "institution.move_to_own_realm"})


def _send_invites(payload: dict) -> None:
    """Keycloak mode, after commit: email each new admin their set-password link. A failure
    leaves that admin re-invitable (institution.resend_invite); it never undoes the bank."""
    data = payload.get("data") or {}
    logins = data.get("admins") or ([{"email": data.get("admin_email"),
                                      "login_id": data.get("admin_login_id")}]
                                    if data.get("admin_login_id") else [])
    invites = []
    for a in logins:
        try:
            iid = data.get("institution_id")
            bank_dir = directory_for(str(iid)) if iid else directory()
            bank_dir.send_setup_email(str(a["login_id"]), new_user=True)
            invites.append({"email": a["email"], "email_sent": True})
        except IdentityError as e:
            log.warning("invite_email_failed", email=a["email"], code=e.code)
            invites.append({"email": a["email"], "email_sent": False, "error": e.code})
    data["identity"] = "keycloak"
    data["invites"] = invites
    # institution.move_to_own_realm: the old logins in the shared realm stop working.
    for a in logins:
        if a.get("old_login_id"):
            try:
                directory().set_enabled(str(a["old_login_id"]), False)
                directory().logout(str(a["old_login_id"]))
            except IdentityError as e:
                log.warning("old_login_not_disabled", email=a.get("email"), code=e.code)


def _run_command(raw: bytes, body: dict, actor: str) -> tuple[int, dict]:
    status, payload, fresh = _run_command_once(raw, body, actor)
    if fresh and status == 200 and body.get("op") in _INVITING_OPS:
        _send_invites(payload)
    return status, payload


def _run_command_once(raw: bytes, body: dict, actor: str) -> tuple[int, dict, bool]:
    op = body["op"]
    if op not in COMMANDS:
        raise ChannelError(404, "unknown_op")
    command_id = _uuid(body.get("command_id"), "command_id")
    maker = _uuid(body.get("maker_sub"), "maker_sub")
    if op in FOUR_EYES_OPS and maker == actor:
        raise ChannelError(403, "four_eyes", "The person who asked for this cannot approve it.")
    if op not in FOUR_EYES_OPS and maker != actor:
        raise ChannelError(422, "invalid_field", "maker_sub must be the actor for this op")
    body_hash = hashlib.sha256(raw).hexdigest()

    with service_session() as conn:
        # Serialise per command_id so two deliveries of one command cannot both run.
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": command_id})
        prev = conn.execute(text(
            "SELECT body_sha256, status_code, response FROM integration.admin_command_log "
            "WHERE command_id = CAST(:k AS uuid)"
        ), {"k": command_id}).fetchone()
        if prev is not None:
            if prev.body_sha256 != body_hash:
                raise ChannelError(409, "command_id_reused", "Same command_id, different body.")
            return int(prev.status_code), dict(prev.response), False

        nested = conn.begin_nested()
        try:
            result = COMMANDS[op](conn, body["args"], {
                "command_id": command_id, "maker": maker, "checker": actor})
            nested.commit()
            status, payload = 200, {"data": _jsonable(result)}
        except ChannelError as e:
            nested.rollback()
            if e.status >= 500:
                raise
            # A refused command is recorded too, so a retry gets the same answer.
            status, payload = e.status, {"error": e.code, **({"detail": e.detail} if e.detail else {})}

        conn.execute(text("""
            INSERT INTO integration.admin_command_log
              (command_id, op, body_sha256, maker_sub, checker_sub, status_code, response)
            VALUES (CAST(:k AS uuid), :op, :h, CAST(:m AS uuid), CAST(:c AS uuid), :s, CAST(:r AS jsonb))
        """), {"k": command_id, "op": op, "h": body_hash, "m": maker, "c": actor,
               "s": status, "r": json.dumps(payload)})
    return status, payload, True


@router.post("/commands", response_model=None)
async def commands(request: Request) -> JSONResponse:
    try:
        raw, body, claims = await _authenticate(request)
        status, payload = await asyncio.to_thread(_run_command, raw, body, claims["sub"])
        return JSONResponse(status_code=status, content=payload)
    except ChannelError as e:
        return _err(e.status, e.code, e.detail)
