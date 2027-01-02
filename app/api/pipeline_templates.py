# =============================================================================
# ficium-portal-api — Deal workflows (Setup > Workflows)
#
#   GET  /pipelines/templates        the bank's workflows, any change waiting, and the last one made
#   GET  /pipelines/templates/choices  departments, and what a stage can depend on
#   GET  /pipelines/templates/{id}   one workflow whole: stages, their documents, and its version
#   POST /pipelines/templates        ask for a new workflow
#   PUT  /pipelines/templates/{id}   ask for a change: the whole workflow as it should be
#
# A change is one request (workflow.change, db/126): a second administrator approves it, or it takes
# effect at once if the bank switched that control off. The rules live in the database
# (institution.workflow_change_problem), where they are asked again at approval; this file only
# makes sure the request has the right shape. The deal engine reads the same tables
# (marketplace.create_pipeline_from_acceptance).
# =============================================================================
from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core import four_eyes
from ..core.db import service_session
from ..core.net_worth import net_worth_limits, with_limits
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, require_module, tenant_conn
from .departments import shares_work

router = APIRouter(
    prefix="/pipelines/templates",
    tags=["pipeline-templates"],
    dependencies=[Depends(require_module("pipeline"))],   # the licence; who may edit is _admin_only
)

CATEGORY = "workflow.change"
REFUSED = "WORKFLOW_REFUSED: "

StageKey = Literal["credit_docs", "offer_letter", "legal_review", "board_approval", "disbursement", "custom"]
DocumentType = Literal[
    "payslip", "employment_letter", "tax_return", "bank_statement", "loan_statement", "credit_card_statement",
    "title_deed", "valuation_report", "land_registry_extract", "brn_certificate", "audited_accounts",
    "insurance_policy", "nic", "passport", "birth_certificate", "driving_licence", "other"]


def _blank_is_none(v: object) -> object:
    return None if isinstance(v, str) and not v.strip() else v


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
OptionalName = Annotated[Name | None, BeforeValidator(_blank_is_none)]
Note = Annotated[Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None,
                 BeforeValidator(_blank_is_none)]


class _Strict(BaseModel):
    # Nothing is dropped in silence: a field the approver would not be shown is refused.
    model_config = ConfigDict(extra="forbid")


class DocumentIn(_Strict):
    id: UUID | None = None           # none: a new one
    name: Name
    description: Note = None
    provided_by: Literal["borrower", "bank", "third_party"] = "borrower"
    mandatory: bool = True
    document_type: DocumentType | None = None      # lets the client reuse a copy they already have
    max_age_days: int | None = Field(default=None, ge=1, le=3650)


class DepartmentRule(_Strict):
    department: str = Field(max_length=40)
    when: list[dict[str, Any]] = Field(max_length=12)


class StageIn(_Strict):
    id: UUID | None = None
    stage_key: StageKey = "custom"
    label: Name
    description: Note = None
    sla_hours: int = Field(default=48, ge=1, le=8760)
    requires_maker_checker: bool = False
    approval_route: bool = False
    decision_source: Literal["internal", "external"] = "internal"
    borrower_label: OptionalName = None
    borrower_visible: bool = True
    # One of the bank's departments by key, or "@offer": whoever made the offer (db/150). None: anyone who works on deals.
    department: Annotated[str | None, BeforeValidator(_blank_is_none)] = Field(default=None, max_length=40)
    department_rules: list[DepartmentRule] | None = Field(default=None, max_length=10)   # the first that fits does the stage instead
    alongside: bool = False                         # starts together with the stage before it
    only_when: list[dict[str, Any]] | None = Field(default=None, max_length=12)   # none: always needed
    documents: list[DocumentIn] = Field(default_factory=list, max_length=50)


class WorkflowIn(_Strict):
    name: Name
    description: Note = None
    is_active: bool
    stages: list[StageIn] = Field(max_length=30)
    documents: list[DocumentIn] = Field(default_factory=list, max_length=50)   # needed, at no one stage


class NewWorkflow(WorkflowIn):
    product_code: Annotated[str | None, BeforeValidator(_blank_is_none)] = None   # none: covers every product without its own


class ChangedWorkflow(WorkflowIn):
    version: str = Field(pattern=r"^[0-9a-f]{32}$")     # of the workflow these edits started from


def _institution(claims: dict) -> str:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    return str(iid)


def _admin_only(claims: dict = Depends(current_claims)) -> None:
    if claims.get("user_role", "") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Requires institution admin.")


@router.get("")
def list_workflows(claims: dict = Depends(current_claims), conn: Session = Depends(tenant_conn)) -> dict:
    """The bank's workflows, and new ones still waiting for approval (they have no row yet)."""
    iid = {"iid": _institution(claims)}
    rows = conn.execute(text("""
        SELECT t.id, t.name, t.description, t.product_code, t.is_default, t.is_active, t.created_at, t.updated_at,
               cp.label AS product_label,
               (SELECT count(*)::int FROM institution.pipeline_stage_def s WHERE s.template_id = t.id) AS stage_count,
               w.action_id AS waiting_id, w.asked_by, w.mine AS asked_by_me,
               l.at AS last_changed_at, l.asked_by AS last_changed_by, l.approved_by AS last_approved_by
          FROM institution.pipeline_template t
          LEFT JOIN catalog.product cp ON cp.code = t.product_code
          LEFT JOIN LATERAL (
              SELECT a.id AS action_id, m.full_name AS asked_by, a.maker_id = (SELECT (institution.current_member_ctx()).member_id) AS mine
                FROM governance.action a LEFT JOIN institution.member m ON m.id = a.maker_id
               WHERE a.category = 'workflow.change' AND a.resource_id = t.id AND a.institution_id = t.institution_id
                 AND a.status = 'pending' AND a.expires_at > now()
               ORDER BY a.created_at DESC LIMIT 1) w ON true
          LEFT JOIN LATERAL (
              SELECT a.executed_at AS at, m.full_name AS asked_by, c.full_name AS approved_by
                FROM governance.action a LEFT JOIN institution.member m ON m.id = a.maker_id
                LEFT JOIN institution.member c ON c.id = a.checker_id
               WHERE a.category = 'workflow.change' AND a.resource_id = t.id AND a.institution_id = t.institution_id
                 AND a.execution_status = 'executed'
               ORDER BY a.executed_at DESC LIMIT 1) l ON true
         WHERE t.institution_id = CAST(:iid AS uuid)
         ORDER BY t.is_default DESC, cp.label NULLS LAST, t.created_at
    """), iid).mappings().all()
    new = conn.execute(text("""
        SELECT a.id AS waiting_id, a.payload ->> 'name' AS name, m.full_name AS asked_by,
               a.maker_id = (SELECT (institution.current_member_ctx()).member_id) AS asked_by_me
          FROM governance.action a LEFT JOIN institution.member m ON m.id = a.maker_id
         WHERE a.institution_id = CAST(:iid AS uuid) AND a.category = 'workflow.change' AND a.resource_id IS NULL
           AND a.status = 'pending' AND a.expires_at > now()
         ORDER BY a.created_at
    """), iid).mappings().all()
    return {"workflows": [dict(r) for r in rows], "waiting_new": [dict(r) for r in new]}


@router.get("/choices")
def stage_choices(claims: dict = Depends(current_claims)) -> dict:
    """What a stage can be given: the departments whose people open deals, and what it can depend on.
    gives_steps: the bank has the add-on that gives stages to departments."""
    iid = _institution(claims)
    with service_session() as conn:
        departments = conn.execute(text("""
            SELECT key, name, 'inst:marketplace' = ANY (opens) AS offers, 'inst:pipeline' = ANY (opens) AS deals FROM institution.department
             WHERE institution_id = CAST(:iid AS uuid) AND removed_at IS NULL ORDER BY name
        """), {"iid": iid}).mappings().all()
        fields = conn.execute(text("SELECT institution.step_fields(CAST(:iid AS uuid))"), {"iid": iid}).scalar() or []
        return {"departments": [dict(d) for d in departments], "gives_steps": shares_work(conn, iid),
                "fields": with_limits(fields, net_worth_limits(conn, iid))}


@router.get("/{template_id}")
def get_workflow(template_id: UUID, claims: dict = Depends(current_claims)) -> dict:
    with service_session() as conn:
        row = conn.execute(text("""
            SELECT t.id, t.product_code, cp.label AS product_label, t.is_default,
                   institution.workflow_snapshot(t.id) AS workflow, institution.workflow_version(t.id) AS version
              FROM institution.pipeline_template t LEFT JOIN catalog.product cp ON cp.code = t.product_code
             WHERE t.id = :tid AND t.institution_id = CAST(:iid AS uuid)
        """), {"tid": template_id, "iid": _institution(claims)}).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    r = dict(row)
    return {**r.pop("workflow"), **r}


def _ask(conn: Session, template_id: str | None, body: NewWorkflow | ChangedWorkflow) -> dict:
    payload = {"template_id": template_id, **body.model_dump(mode="json")}
    try:
        sent = four_eyes.submit(conn, CATEGORY, "workflow", template_id, payload)
    except DBAPIError as exc:
        conn.rollback()
        msg = str(getattr(exc, "orig", exc))
        if REFUSED in msg:
            raise HTTPException(status_code=409, detail=msg.split(REFUSED, 1)[1].split("\n")[0]) from exc
        raise
    conn.commit()
    return {"pending": not sent.executed, "action_id": sent.action_id}


@router.post("", status_code=202, dependencies=[Depends(_admin_only)])
def create_workflow(body: NewWorkflow, claims: dict = Depends(current_claims),
                    conn: Session = Depends(tenant_conn)) -> dict:
    _institution(claims)
    return _ask(conn, None, body)


@router.put("/{template_id}", status_code=202, dependencies=[Depends(_admin_only)])
def change_workflow(template_id: UUID, body: ChangedWorkflow, claims: dict = Depends(current_claims),
                    conn: Session = Depends(tenant_conn)) -> dict:
    _institution(claims)
    return _ask(conn, str(template_id), body)
