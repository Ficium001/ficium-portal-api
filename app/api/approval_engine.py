# =============================================================================
# ficium-portal-api — Approval Engine router (inst:approvals)
#
# Configurable approval chains: committees (quorum), dual control, single
# approver, checklist, external hold — composed per institution, routed by a
# delegation-of-authority matrix (app/core/doa.py). The SAME pure evaluator
# serves POST /doa-rules/simulate and live routing: what you simulate is what
# will happen.
#
# COEXISTS with app/api/approvals.py (governance.action maker-checker) —
# existing dual-control flows are untouched. Prefix is /approval-engine to
# avoid any route collision.
#
# All state transitions run inside SECURITY DEFINER functions installed by
# db/007_approval_engine.sql; this router resolves DoA routing, shapes
# responses, and maps engine error codes to HTTP.
#
# Who approves credit is changed by two administrators (db/122): adding a rule,
# seating someone on a committee or taking them off it, and letting someone decide
# for a colleague are requests (core/four_eyes.submit) that another administrator
# approves in the Inbox, unless the bank switched that control off. A chain is
# still activated by a second administrator (activate_template). What changes no
# approval by itself, and what only takes a right away, is done at once by one
# person: a new, empty committee; a draft chain; ending cover. All of it is audited.
# =============================================================================

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Row, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core import doa, four_eyes, offer_gate
from ..core.approval_errors import NO_APPROVER_MESSAGE, pg_detail
from ..core.client_tiers import FICIUM_TIERS, BankTiers, bank_tiers, unknown_tiers
from ..core.db import service_session
from ..core.departments import that_take_requests, unknown_departments
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..core.webhooks import queue_event
from ..deps import current_claims as get_claims
from ..deps import tenant_conn
from .pipeline import queue_stage_changed


def _row_or_500(row: Row[Any] | None) -> Row[Any]:
    """Narrow Row | None from INSERT ... RETURNING / SQL function calls."""
    if row is None:
        raise HTTPException(status_code=500, detail="Internal error.")
    return row

log = structlog.get_logger()
router = APIRouter(prefix="/approval-engine", tags=["approval-engine"])

MODULE_KEY = "inst:approvals"

# Engine error code -> (status, user-facing message)
ENGINE_ERRORS: dict[str, tuple[int, str]] = {
    "APPROVALS_MAKER_RECUSED": (409, "Makers cannot approve their own submissions."),
    "APPROVALS_NOT_ELIGIBLE": (403, "You are not an eligible approver for this stage."),
    "APPROVALS_STAGE_NOT_ACTIVE": (409, "This stage is no longer active."),
    "APPROVALS_COMMENT_REQUIRED": (422, "A comment is required for this action."),
    "APPROVALS_DELEGATION_INVALID": (403, "No valid delegation covers this action."),
    "APPROVALS_TEMPLATE_NOT_ACTIVE": (409, "Routed template is not active."),
    "APPROVALS_NOT_WITHDRAWABLE": (409, "Only in-progress approvals can be withdrawn."),
    "APPROVALS_NO_APPROVER": (409, NO_APPROVER_MESSAGE),
}


def _engine_call(conn: Session, sql: str, params: dict) -> Any:
    """Execute an engine function, mapping engine RAISEs to HTTP errors."""
    try:
        return conn.execute(text(sql), params)
    except Exception as e:  # noqa: BLE001 — engine codes mapped explicitly below
        msg = str(e)
        for code, (status, detail) in ENGINE_ERRORS.items():
            if code in msg:
                conn.rollback()
                if code == "APPROVALS_NO_APPROVER" and (why := pg_detail(e)):
                    detail = f"{why} {detail}"
                raise HTTPException(status_code=status, detail=detail) from e
        if "uq_one_vote_per_actor" in msg or "duplicate key" in msg:
            conn.rollback()
            raise HTTPException(
                status_code=409,
                detail="You have already cast a decisive vote at this stage.",
            ) from e
        raise


def _institution_id(claims: dict) -> str:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="No institution context.")
    return iid


def _require_module(claims: dict) -> None:
    role = claims.get("user_role", "")
    if role in INSTITUTION_ADMIN_ROLES:
        return
    if MODULE_KEY not in claims.get("module_permissions", []):
        raise HTTPException(
            status_code=403, detail=f"Requires module permission '{MODULE_KEY}'."
        )

def takes_part(conn: Session, claims: dict, instance_id: str) -> bool:
    """Approval-chain admins, or the people in this decision: its maker, anyone who
    acted on it, or anyone eligible at one of its stages."""
    role = claims.get("user_role", "")
    if role in INSTITUTION_ADMIN_ROLES or MODULE_KEY in claims.get("module_permissions", []):
        return True
    return bool(conn.execute(text("""
        SELECT EXISTS (
          SELECT 1 FROM institution.approval_instance i
           WHERE i.id = :id AND (
             i.entity_maker_id = :uid
             OR EXISTS (SELECT 1 FROM institution.approval_stage_instance si
                          JOIN institution.approval_action a ON a.stage_instance_id = si.id
                         WHERE si.instance_id = i.id
                           AND :uid IN (a.actor_id, a.acting_as))
             OR EXISTS (SELECT 1 FROM institution.approval_stage_instance si
                         WHERE si.instance_id = i.id
                           AND institution.approvals_is_eligible(si.id, :uid))))
    """), {"id": instance_id, "uid": claims["sub"]}).scalar())


def _require_module_or_participant(conn: Session, claims: dict, instance_id: str) -> None:
    if not takes_part(conn, claims, instance_id):
        raise HTTPException(status_code=403, detail=f"Requires module permission '{MODULE_KEY}'.")



def _require_admin(claims: dict) -> None:
    # Shared with documents.py, institutions.py, marketplace.py — see
    # app/core/roles.py for the live set of role strings ficium-auth
    # actually issues. "institution_admin" (bank-side admins, e.g. MCB)
    # was previously missing from this check entirely.
    if claims.get("user_role", "") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Requires institution admin.")


def _row(r) -> dict:
    return dict(r._mapping)


def _request_change(conn: Session, claims: dict, category: str, resource_type: str,
                    resource_id: str | None, payload: dict[str, Any]) -> dict:
    """Ask for a change to who approves credit (db/122). A second administrator approves it,
    or it takes effect now if the bank switched that control off."""
    _require_admin(claims)
    _institution_id(claims)
    try:
        sent = four_eyes.submit(conn, category, resource_type, resource_id, payload)
    except DBAPIError as exc:
        conn.rollback()
        msg = str(getattr(exc, "orig", exc))
        if "APPROVAL_REFUSED: " in msg:
            raise HTTPException(
                status_code=409, detail=msg.split("APPROVAL_REFUSED: ", 1)[1].split("\n")[0],
            ) from exc
        raise
    conn.commit()
    return {"status": sent.status, "pending": not sent.executed, "action_id": sent.action_id}


def _record(conn: Session, claims: dict, action: str, resource_type: str, resource_id: Any,
            label: str | None = None) -> None:
    """The audit entry of a step one person takes alone, saved with the step."""
    conn.execute(text("""
        INSERT INTO audit.event (actor_id, actor_type, actor_email, actor_role, institution_id,
                                 action, resource_type, resource_id, resource_label, outcome)
        VALUES (CAST(:uid AS uuid), 'member', :email, :role, CAST(:iid AS uuid),
                :action, :rtype, CAST(:rid AS uuid), :label, 'success')
    """), {"uid": claims["sub"], "email": claims.get("email"), "role": claims.get("user_role"),
           "iid": _institution_id(claims), "action": action, "rtype": resource_type,
           "rid": str(resource_id), "label": label})


# ── Committees ────────────────────────────────────────────────────────────────

class CommitteeSeat(BaseModel):
    member_id: UUID
    role: Literal["chair", "vice_chair", "member", "secretary", "observer"] = "member"
    is_voting: bool = True
    valid_from: date | None = None
    valid_to: date | None = None


@router.get("/committees")
def list_committees(
    conn: Session = Depends(tenant_conn), claims: dict = Depends(get_claims)
) -> list[dict]:
    _require_module(claims)
    rows = conn.execute(text("""
        SELECT c.*, COALESCE(jsonb_agg(jsonb_build_object(
                 'id', m.id, 'member_id', m.member_id, 'role', m.role,
                 'is_voting', m.is_voting, 'valid_from', m.valid_from,
                 'valid_to', m.valid_to) ORDER BY m.role, m.valid_from)
                 FILTER (WHERE m.id IS NOT NULL), '[]') AS members
        FROM institution.approval_committee c
        LEFT JOIN institution.committee_member m ON m.committee_id = c.id
        GROUP BY c.id ORDER BY c.name
    """)).fetchall()
    return [_row(r) for r in rows]


@router.post("/committees")
def create_committee(
    body: dict = Body(...),
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    _require_admin(claims)
    row = conn.execute(text("""
        INSERT INTO institution.approval_committee
          (institution_id, name, description, quorum_type, quorum_value,
           tie_break, allow_abstain, created_by)
        VALUES (:iid, :name, :description, :quorum_type, :quorum_value,
                COALESCE(:tie_break, 'chair'), COALESCE(:allow_abstain, true), :uid)
        RETURNING id
    """), {
        "iid": _institution_id(claims), "uid": claims["sub"],
        "name": body["name"], "description": body.get("description"),
        "quorum_type": body["quorum_type"], "quorum_value": body.get("quorum_value"),
        "tie_break": body.get("tie_break"), "allow_abstain": body.get("allow_abstain"),
    }).fetchone()
    committee = str(_row_or_500(row).id)
    _record(conn, claims, "approval.committee_created", "approval_committee", committee, body["name"])
    conn.commit()
    return {"id": committee}


@router.post("/committees/{committee_id}/members")
def add_committee_member(
    committee_id: UUID,
    body: CommitteeSeat = Body(...),
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    return _request_change(conn, claims, "approval.member_add", "approval_committee", str(committee_id), {
        "committee_id": str(committee_id), **body.model_dump(mode="json", exclude_none=True)})


@router.delete("/committees/{committee_id}/members/{member_row_id}")
def end_committee_membership(
    committee_id: UUID,
    member_row_id: UUID,
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    return _request_change(conn, claims, "approval.member_end", "approval_committee", str(committee_id),
                           {"committee_id": str(committee_id), "seat_id": str(member_row_id)})


# ── Delegations ────────────────────────────────────────────────────────────────
# Lets one person ("to_member") act on another's ("from_member") behalf for a
# scoped, time-bounded window — checked live in approvals_cast() via p_acting_as
# whenever a vote is cast on someone else's behalf.

@router.get("/delegations")
def list_delegations(
    conn: Session = Depends(tenant_conn), claims: dict = Depends(get_claims)
) -> list[dict]:
    _require_module(claims)
    rows = conn.execute(text("""
        SELECT id, from_member, to_member, scope, reason,
               valid_from, valid_to, approved_by, created_at
        FROM institution.approval_delegation
        ORDER BY valid_from DESC
    """)).fetchall()
    return [_row(r) for r in rows]


@router.post("/delegations")
def create_delegation(
    body: dict = Body(...),
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    _require_admin(claims)

    from_member = body.get("from_member")
    to_member   = body.get("to_member")
    reason      = (body.get("reason") or "").strip()
    valid_from  = body.get("valid_from")
    valid_to    = body.get("valid_to")

    if not from_member or not to_member:
        raise HTTPException(status_code=422, detail="from_member and to_member are required.")
    if from_member == to_member:
        raise HTTPException(status_code=422, detail="A person cannot delegate to themselves.")
    if not reason:
        raise HTTPException(status_code=422, detail="A reason is required.")
    if not valid_from or not valid_to:
        raise HTTPException(status_code=422, detail="valid_from and valid_to are required.")
    try:
        vf = datetime.fromisoformat(str(valid_from).replace("Z", "+00:00"))
        vt = datetime.fromisoformat(str(valid_to).replace("Z", "+00:00"))
    except ValueError as err:
        raise HTTPException(status_code=422, detail="valid_from/valid_to must be valid ISO datetimes.") from err
    if vt <= vf:
        raise HTTPException(status_code=422, detail="valid_to must be after valid_from.")

    return _request_change(conn, claims, "approval.cover_add", "approval_delegation", None, {
        "from_member": str(from_member), "to_member": str(to_member),
        "scope": body.get("scope") or "all", "reason": reason,
        "valid_from": vf.isoformat(), "valid_to": vt.isoformat(),
    })


@router.delete("/delegations/{delegation_id}")
def revoke_delegation(delegation_id: UUID, claims: dict = Depends(get_claims)) -> dict:
    """Ends a delegation immediately by pulling valid_to back to now. It only takes a right
    away, so one administrator is enough. The service writes it: a bank session no longer may."""
    _require_admin(claims)
    with service_session() as svc:
        ended = svc.execute(text("""
            UPDATE institution.approval_delegation
            SET valid_to = GREATEST(now(), valid_from + interval '1 microsecond')
            WHERE id = CAST(:did AS uuid) AND institution_id = CAST(:iid AS uuid) AND valid_to > now()
            RETURNING id
        """), {"did": str(delegation_id), "iid": _institution_id(claims)}).fetchone()
        if ended is not None:
            _record(svc, claims, "approval.cover_ended", "approval_delegation", delegation_id)
        svc.commit()
    return {"ok": True}


# ── Templates ─────────────────────────────────────────────────────────────────

@router.get("/templates")
def list_templates(
    conn: Session = Depends(tenant_conn), claims: dict = Depends(get_claims)
) -> list[dict]:
    _require_module(claims)
    # Who signs is read on the service's session: a bank's own may not ask for the words (db/150).
    with service_session() as svc:
        rows = svc.execute(text("""
        SELECT t.*, COALESCE(jsonb_agg(jsonb_build_object(
                 'seq', s.seq, 'name', s.name, 'stage_type', s.stage_type,
                 'committee_id', s.committee_id, 'department_key', s.department_key, 'department_role', s.department_role,
                 'signers', institution.signer_words(s, t.institution_id),
                 'sla_hours', s.sla_hours, 'on_sla_breach', s.on_sla_breach)
                 ORDER BY s.seq) FILTER (WHERE s.id IS NOT NULL), '[]') AS stages
        FROM institution.approval_template t
        LEFT JOIN institution.approval_stage_def s ON s.template_id = t.id
        WHERE t.institution_id = CAST(:iid AS uuid)
        GROUP BY t.id ORDER BY t.name, t.version DESC
    """), {"iid": _institution_id(claims)}).fetchall()
    return [_row(r) for r in rows]


class ChainStage(BaseModel):
    """Who signs: a committee, or the checkers or the head of one department ('@offer': of whoever made
    the offer). Never a role in the whole bank: somebody who checks offers in Sales decided on credit."""
    model_config = ConfigDict(extra="forbid")

    seq: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=120)
    stage_type: Literal["single", "dual", "committee", "checklist", "external_hold"]
    committee_id: UUID | None = None
    department_key: str | None = Field(default=None, max_length=40)
    department_role: Literal["checks", "head"] | None = None
    checklist: Any = None
    sla_hours: int | None = None
    on_sla_breach: str | None = None
    escalate_to_template_id: UUID | None = None

    @model_validator(mode="after")
    def _somebody_signs(self) -> ChainStage:
        if self.stage_type in ("single", "dual") and not (self.department_key and self.department_role):
            raise ValueError(f'Choose the department that signs "{self.name}", and whether its checkers or its head do.')
        return self


class Chain(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    entity_type: str
    stages: list[ChainStage] = Field(min_length=1, max_length=20)


@router.post("/templates")
def create_template(
    body: Chain = Body(...),
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    _require_admin(claims)
    stages = [s.model_dump(mode="json") for s in body.stages]
    if sorted(s["seq"] for s in stages) != list(range(1, len(stages) + 1)):
        raise HTTPException(status_code=422, detail="Stage seq must be contiguous from 1.")

    tpl = _row_or_500(conn.execute(text("""
        INSERT INTO institution.approval_template
          (institution_id, name, entity_type, created_by)
        VALUES (:iid, :name, :entity_type, :uid) RETURNING id
    """), {
        "iid": _institution_id(claims), "uid": claims["sub"],
        "name": body.name, "entity_type": body.entity_type,
    }).fetchone())
    for s in stages:
        conn.execute(text("""
            INSERT INTO institution.approval_stage_def
              (template_id, seq, name, stage_type, committee_id, department_key, department_role,
               checklist, sla_hours, on_sla_breach, escalate_to_template_id)
            VALUES (:tid, :seq, :name, :stage_type, :committee_id, :department_key, :department_role,
                    CAST(:checklist AS jsonb), :sla_hours,
                    COALESCE(:on_sla_breach, 'notify'), :escalate_to_template_id)
        """), {
            "tid": tpl.id, "seq": s["seq"], "name": s["name"],
            "stage_type": s["stage_type"], "committee_id": s.get("committee_id"),
            "department_key": s.get("department_key"), "department_role": s.get("department_role"),
            "checklist": json.dumps(s["checklist"]) if s.get("checklist") else None,
            "sla_hours": s.get("sla_hours"), "on_sla_breach": s.get("on_sla_breach"),
            "escalate_to_template_id": s.get("escalate_to_template_id"),
        })
    _record(conn, claims, "approval.template_created", "approval_template", tpl.id, body.name)
    conn.commit()
    return {"id": str(tpl.id), "status": "draft"}


@router.post("/templates/{template_id}/activate")
def activate_template(
    template_id: str,
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    """Dual control on governance changes: creator submits (draft ->
    pending_activation); a DIFFERENT admin activates."""
    _require_admin(claims)
    tpl = conn.execute(text("""
        SELECT id, status, created_by FROM institution.approval_template
        WHERE id = :tid
    """), {"tid": template_id}).fetchone()
    if tpl is None:
        raise HTTPException(status_code=404, detail="Template not found.")
    with service_session() as svc:
        if why := svc.execute(text("SELECT institution.cannot_sign(CAST(:iid AS uuid), CAST(:tid AS uuid)) LIMIT 1"),
                              {"iid": _institution_id(claims), "tid": template_id}).scalar():
            raise HTTPException(status_code=409, detail=why)
    if tpl.status == "draft":
        conn.execute(text("""
            UPDATE institution.approval_template
            SET status = 'pending_activation' WHERE id = :tid
        """), {"tid": template_id})
        _record(conn, claims, "approval.template_submitted", "approval_template", template_id)
        conn.commit()
        return {"status": "pending_activation"}
    if tpl.status == "pending_activation":
        alone = str(tpl.created_by) == str(claims["sub"])
        if alone and not four_eyes.allow_self_approval(
                str(claims.get("institution_id")), "approval.template_activate"):
            raise HTTPException(
                status_code=409,
                detail="Activation requires a different admin (dual control).",
            )
        if alone:
            four_eyes.record_single_control(str(claims.get("institution_id")),
                                            "approval.template_activate", "approval_template",
                                            template_id, claims["sub"], claims.get("user_role"))
        conn.execute(text("""
            UPDATE institution.approval_template
            SET status = 'active', approved_by = :uid WHERE id = :tid
        """), {"tid": template_id, "uid": claims["sub"]})
        _record(conn, claims, "approval.template_activated", "approval_template", template_id)
        conn.commit()
        return {"status": "active"}
    raise HTTPException(status_code=409, detail=f"Template is {tpl.status}.")


# ── DoA rules + simulator ─────────────────────────────────────────────────────

class RuleConditions(BaseModel):
    """What core/doa.py understands. A condition it does not know would be ignored, and the rule
    would then cover everything, so one is refused here."""
    model_config = ConfigDict(extra="forbid")

    amount_min: int | float | None = Field(default=None, ge=0)
    amount_max: int | float | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    risk_tiers: list[Literal["A", "B", "C", "D", "E", "F"]] | None = None
    # Who made the offer: the bank's own departments (db/150), by key.
    departments: list[str] | None = None
    product_types: list[str] | None = None
    secured: bool | None = None
    tenor_months_max: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _in_order(self) -> RuleConditions:
        if self.amount_min is not None and self.amount_max is not None and self.amount_min > self.amount_max:
            raise ValueError("The lowest amount is above the highest.")
        return self


class RuleInput(BaseModel):
    entity_type: str
    priority: int = Field(ge=1, le=9999, description="Lowest number first. 9999: the catch-all.")
    conditions: RuleConditions = Field(default_factory=RuleConditions)
    template_id: UUID


def _load_rules(conn: Session, entity_type: str) -> list[doa.DoaRule]:
    rows = conn.execute(text("""
        SELECT id, entity_type, priority, conditions, template_id
        FROM institution.doa_rule
        WHERE entity_type = :et AND status = 'active'
    """), {"et": entity_type}).fetchall()
    return [
        doa.DoaRule(
            id=str(r.id), entity_type=r.entity_type, priority=r.priority,
            conditions=r.conditions if isinstance(r.conditions, dict)
            else json.loads(r.conditions),
            template_id=str(r.template_id),
        )
        for r in rows
    ]


def _params_from(body: dict, tiers: BankTiers = FICIUM_TIERS) -> doa.EntityParams:
    amount = body.get("amount")
    figures: dict[str, Any] = {
        "amount": Decimal(str(amount)) if amount is not None else None,
        "currency": body.get("currency"), "risk_tier": body.get("risk_tier"), "department": body.get("department"),
        "product_type": body.get("product_type"), "secured": body.get("secured"),
        "tenor_months": body.get("tenor_months"),
    }
    if body["entity_type"] == "facility":      # read exactly as a real deal is
        return doa.facility(**figures, weakest=tiers.codes[-1])
    return doa.EntityParams(entity_type=body["entity_type"], **figures)


@router.get("/doa-rules")
def list_doa_rules(
    entity_type: str,
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> list[dict]:
    _require_module(claims)
    rows = conn.execute(text("""
        SELECT r.*, t.name AS template_name
        FROM institution.doa_rule r
        JOIN institution.approval_template t ON t.id = r.template_id
        WHERE r.entity_type = :et AND r.status = 'active'
        ORDER BY r.priority
    """), {"et": entity_type}).fetchall()
    return [_row(r) for r in rows]


@router.post("/doa-rules")
def create_doa_rule(
    body: RuleInput = Body(...),
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    if named := body.conditions.risk_tiers:
        with service_session() as svc:
            if why := unknown_tiers(bank_tiers(svc, _institution_id(claims)), named):
                raise HTTPException(status_code=422, detail=why)
    if named_departments := body.conditions.departments:
        with service_session() as svc:
            if why := unknown_departments(that_take_requests(svc, _institution_id(claims)), named_departments):
                raise HTTPException(status_code=422, detail=why)
    return _request_change(conn, claims, "approval.rule_add", "doa_rule", None,
                           body.model_dump(mode="json", exclude_none=True))


@router.post("/doa-rules/simulate")
def simulate_routing(
    body: dict = Body(...),
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    """Dry-run the DoA matrix. Uses the exact evaluator live routing uses."""
    _require_module(claims)
    try:
        with service_session() as svc:
            tiers = bank_tiers(svc, claims["institution_id"])
        rule = doa.evaluate(_load_rules(conn, body["entity_type"]), _params_from(body, tiers))
    except doa.NoMatchingRule as exc:
        raise HTTPException(
            status_code=409,
            detail="No DoA rule matched — the catch-all rule is missing.",
        ) from exc
    tpl = conn.execute(text("""
        SELECT t.id, t.name, t.version,
               jsonb_agg(jsonb_build_object(
                 'seq', s.seq, 'name', s.name, 'stage_type', s.stage_type,
                 'sla_hours', s.sla_hours) ORDER BY s.seq) AS stages
        FROM institution.approval_template t
        JOIN institution.approval_stage_def s ON s.template_id = t.id
        WHERE t.id = :tid GROUP BY t.id
    """), {"tid": rule.template_id}).fetchone()
    return {
        "rule_id": rule.id, "rule_priority": rule.priority,
        "template": _row(tpl) if tpl else None,
    }


# ── Runtime: route / inbox / cast / withdraw / timeline / analytics ───────────

@router.post("/route")
def route_entity(
    body: dict = Body(...),
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    """For things that have no page of their own yet. The caller gives the figures, so a deal is
    refused: its own figures decide who approves it (pipeline.py), and its approval opens the
    offer letter (offer_gate.py)."""
    _require_module(claims)
    if body["entity_type"] == "facility" or offer_gate.is_deal(
            conn, _institution_id(claims), body["entity_id"]):
        raise HTTPException(status_code=422,
                            detail="Send a deal for credit approval from the deal itself.")
    params = body.get("params") or {"entity_type": body["entity_type"]}
    params["entity_type"] = body["entity_type"]
    try:
        rule = doa.evaluate(_load_rules(conn, body["entity_type"]), _params_from(params))
    except doa.NoMatchingRule as exc:
        raise HTTPException(
            status_code=409,
            detail="No DoA rule matched — the catch-all rule is missing.",
        ) from exc
    row = _engine_call(conn, """
        SELECT institution.approvals_route(
          :iid, :entity_type, :entity_id, :maker,
          CAST(:snapshot AS jsonb), :template_id, :rule_id) AS id
    """, {
        "iid": _institution_id(claims),
        "entity_type": body["entity_type"], "entity_id": body["entity_id"],
        "maker": body.get("entity_maker_id") or claims["sub"],
        "snapshot": json.dumps(body.get("entity_snapshot") or {}),
        "template_id": rule.template_id, "rule_id": rule.id,
    }).fetchone()
    conn.commit()
    return {"instance_id": str(row.id)}


@router.get("/inbox")
def my_inbox(
    conn: Session = Depends(tenant_conn), claims: dict = Depends(get_claims)
) -> list[dict]:
    # No module gate: the list is filtered to stages the caller is eligible for
    # (approvals_is_eligible), so an approver needs no configuration rights to see it.
    rows = conn.execute(text("""
        WITH active AS (
          SELECT si.id AS stage_instance_id, si.instance_id, si.started_at, si.due_at,
                 sd.name AS stage_name, sd.stage_type, sd.committee_id,
                 i.entity_type, i.entity_snapshot, i.entity_maker_id
          FROM institution.approval_stage_instance si
          JOIN institution.approval_stage_def sd ON sd.id = si.stage_def_id
          JOIN institution.approval_instance i ON i.id = si.instance_id
          WHERE si.status = 'active' AND i.status = 'in_progress'
            AND i.entity_maker_id <> :uid
        )
        SELECT a.*,
          (SELECT count(*) FROM institution.approval_action x
            WHERE x.stage_instance_id = a.stage_instance_id
              AND x.action = 'approve') AS approvals_in,
          (SELECT ac.quorum_value FROM institution.approval_committee ac
            WHERE ac.id = a.committee_id) AS quorum_value,
          (SELECT ac.quorum_type FROM institution.approval_committee ac
            WHERE ac.id = a.committee_id) AS quorum_type,
          (SELECT x.action FROM institution.approval_action x
            WHERE x.stage_instance_id = a.stage_instance_id
              AND COALESCE(x.acting_as, x.actor_id) = :uid
              AND x.action IN ('approve','reject','abstain')) AS my_vote,
          institution.approvals_is_eligible(a.stage_instance_id, :uid) AS eligible
        FROM active a
        ORDER BY a.due_at NULLS LAST, a.started_at
    """), {"uid": claims["sub"]}).fetchall()
    return [_row(r) for r in rows if r.eligible]


@router.post("/instances/{instance_id}/actions")
def cast_action(
    instance_id: str,
    body: dict = Body(...),
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    # No module gate: approvals_cast enforces who may act (eligibility for the stage,
    # maker recusal, valid delegation). inst:approvals is for configuring chains, not
    # for voting; requiring it locked out approvers assigned by role (golden path).
    action = body.get("action")
    if action in ("reject", "recuse") and not (body.get("comment") or "").strip():
        raise HTTPException(status_code=422, detail="A comment is required for this action.")
    row = _engine_call(conn, """
        SELECT institution.approvals_cast(
          :sid, :uid, :action, :comment,
          CAST(:checklist AS jsonb), :acting_as) AS status
    """, {
        "sid": body["stage_instance_id"], "uid": claims["sub"],
        "action": action, "comment": body.get("comment"),
        "checklist": json.dumps(body["checklist_state"])
        if body.get("checklist_state") else None,
        "acting_as": body.get("acting_as"),
    }).fetchone()
    conn.commit()
    _after_facility_decision(str(claims["institution_id"]), body["stage_instance_id"])
    return {"stage_status": row.status}


def _after_facility_decision(institution_id: str, stage_instance_id: str) -> None:
    """A facility's credit decision moves its deal in the DB (db/026 trigger). Here: tell the
    bank's systems. In a session of the service, because a bank session may not queue events."""
    try:
        _announce_facility_decision(institution_id, stage_instance_id)
    except Exception:  # noqa: BLE001 - the vote counts whatever happens here
        log.exception("facility_decision_not_announced", stage_instance_id=stage_instance_id)


def _announce_facility_decision(institution_id: str, stage_instance_id: str) -> None:
    with service_session() as svc:
        r = svc.execute(text("""
            SELECT ai.status, ai.entity_id::text AS deal_id, lp.status AS deal_status, lp.closed_reason,
                   psi.id::text AS stage_id
              FROM institution.approval_stage_instance asi
              JOIN institution.approval_instance ai ON ai.id = asi.instance_id
              JOIN marketplace.loan_pipeline lp ON lp.id = ai.entity_id
              LEFT JOIN marketplace.pipeline_stage_instance psi ON psi.approval_instance_id = ai.id
             WHERE asi.id = CAST(:sid AS uuid) AND ai.institution_id = CAST(:iid AS uuid)
               AND ai.entity_type = 'facility' AND ai.status IN ('approved', 'rejected')
        """), {"sid": stage_instance_id, "iid": institution_id}).fetchone()
        if r is None:
            return
        if r.status == "approved" and r.stage_id:
            queue_stage_changed(svc, institution_id, r.deal_id, r.stage_id, "completed",
                                pipeline_completed=r.deal_status == "completed")
        elif r.status == "rejected":
            queue_event(svc, institution_id, "deal.closed", {
                "loan_id": r.deal_id, "outcome": "declined", "reason": r.closed_reason,
                "source": "credit_approval"})


@router.post("/instances/{instance_id}/withdraw")
def withdraw_instance(
    instance_id: str,
    body: dict = Body(...),
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    _require_module(claims)
    if not (body.get("reason") or "").strip():
        raise HTTPException(status_code=422, detail="A reason is required.")
    _engine_call(conn, """
        SELECT institution.approvals_withdraw(:iid_instance, :uid, :reason)
    """, {"iid_instance": instance_id, "uid": claims["sub"], "reason": body["reason"]})
    conn.commit()
    return {"ok": True}


@router.get("/instances/{instance_id}")
def instance_timeline(
    instance_id: str,
    conn: Session = Depends(tenant_conn),
    claims: dict = Depends(get_claims),
) -> dict:
    _require_module_or_participant(conn, claims, instance_id)
    inst = conn.execute(text("""
        SELECT i.*, t.name AS template_name, r.priority AS rule_priority, r.conditions
        FROM institution.approval_instance i
        JOIN institution.approval_template t ON t.id = i.template_id
        JOIN institution.doa_rule r ON r.id = i.doa_rule_id
        WHERE i.id = :id
    """), {"id": instance_id}).fetchone()
    if inst is None:
        raise HTTPException(status_code=404, detail="Instance not found.")
    stages = conn.execute(text("""
        SELECT si.seq, si.status, si.started_at, si.due_at, si.resolved_at,
               sd.name, sd.stage_type,
               COALESCE(jsonb_agg(jsonb_build_object(
                 'actor_id', a.actor_id, 'acting_as', a.acting_as,
                 'action', a.action, 'comment', a.comment,
                 'created_at', a.created_at) ORDER BY a.created_at)
                 FILTER (WHERE a.id IS NOT NULL), '[]') AS actions
        FROM institution.approval_stage_instance si
        JOIN institution.approval_stage_def sd ON sd.id = si.stage_def_id
        LEFT JOIN institution.approval_action a ON a.stage_instance_id = si.id
        WHERE si.instance_id = :id
        GROUP BY si.id, sd.name, sd.stage_type
        ORDER BY si.seq
    """), {"id": instance_id}).fetchall()
    return {"instance": _row(inst), "stages": [_row(s) for s in stages]}


@router.get("/analytics")
def approval_analytics(
    conn: Session = Depends(tenant_conn), claims: dict = Depends(get_claims)
) -> dict:
    _require_module(claims)
    cycle = conn.execute(text("""
        SELECT t.name AS template, sd.name AS stage,
               percentile_cont(0.5) WITHIN GROUP
                 (ORDER BY extract(epoch FROM si.resolved_at - si.started_at)/3600)
                 AS median_hours,
               count(*) FILTER (WHERE si.status = 'expired') AS sla_breaches,
               count(*) AS total
        FROM institution.approval_stage_instance si
        JOIN institution.approval_stage_def sd ON sd.id = si.stage_def_id
        JOIN institution.approval_instance i ON i.id = si.instance_id
        JOIN institution.approval_template t ON t.id = i.template_id
        WHERE si.resolved_at IS NOT NULL
        GROUP BY t.name, sd.name ORDER BY median_hours DESC NULLS LAST
    """)).fetchall()
    lost = conn.execute(text("""
        SELECT count(*) AS deals_lost,
               COALESCE(sum(coalesce(entity_snapshot->>'home_amount', entity_snapshot->>'amount')::numeric), 0) AS amount_lost
        FROM institution.approval_instance
        WHERE status = 'withdrawn' AND withdraw_reason = 'market_expired'
    """)).fetchone()
    return {
        "stage_cycle_times": [_row(r) for r in cycle],
        "lost_in_committee": _row(lost) if lost else {},
    }
