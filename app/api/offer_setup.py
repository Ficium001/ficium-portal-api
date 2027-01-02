# =============================================================================
# ficium-portal-api — Offer setup: checklist + standard defaults
# Prefix: /institution/offer-setup
#
# A new institution used to face blank Committees / Workflow templates /
# Routing / Doc templates screens before it could send one offer. This gives
# it a checklist and a one-click install of standard defaults:
#
#   - a "Credit approval (standard)" chain for deals: one step, signed by a checker of the
#     department the bank names for it, 48h SLA, as the catch-all routing rule (priority 9999)
#   - a "Standard facility letter" Word template using only canonical merge
#     fields, with a visible legal-review notice in its terms section
#
# Dual control is kept, not bypassed: the chain is installed as
# pending_activation and the template as a draft version, so a DIFFERENT
# admin must activate/approve each before it can be used.
# =============================================================================
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core.db import service_session
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, require_module, tenant_conn
from .doc_templates import starter
from .doc_templates.router import _audit, _member_id, _one, store_version

router = APIRouter(
    prefix="/institution/offer-setup",
    tags=["inst:doctemplates"],
    dependencies=[Depends(require_module("inst:doctemplates"))],
)

STANDARD_CHAIN = "Credit approval (standard)"


class Install(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Who decides on credit: a department by key. Asked only while there is no credit approval chain.
    credit_department: str | None = Field(default=None, max_length=40)


def _iid(claims: dict) -> str:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    return str(iid)


def _item(key: str, label: str, state: str, detail: str, action: str | None = None,
          path: str | None = None) -> dict:
    return {"key": key, "label": label, "state": state, "detail": detail,
            "action": action, "path": path}


def _credit_departments(conn: Session, iid: str) -> list[dict[str, str]]:
    """The departments that could sign a credit decision: with a checker or head, and deals to read."""
    return [{"key": r.key, "name": r.name} for r in conn.execute(text("""
        SELECT d.key, d.name FROM institution.department d
         WHERE d.institution_id = CAST(:iid AS uuid) AND d.removed_at IS NULL AND 'inst:pipeline' = ANY (d.opens)
           AND EXISTS (SELECT 1 FROM institution.department_member dm JOIN institution.member m ON m.id = dm.member_id AND m.active
                        WHERE dm.department_id = d.id AND dm.role IN ('checks', 'head')) ORDER BY d.name
    """), {"iid": iid}).fetchall()]


def setup_status(conn: Session, iid: str) -> dict:
    p = {"iid": iid}
    people = conn.execute(text("SELECT count(*) AS n FROM institution.member WHERE institution_id = CAST(:iid AS uuid) AND active"), p).fetchone()
    n = people.n if people else 0
    signers = _credit_departments(conn, iid)
    chain = conn.execute(text("""
        SELECT t.status FROM institution.doa_rule r
        JOIN institution.approval_template t ON t.id = r.template_id
        WHERE r.institution_id = CAST(:iid AS uuid) AND r.entity_type = 'facility'
          AND r.status = 'active' AND r.priority = 9999
        LIMIT 1
    """), p).fetchone()
    tpl = conn.execute(text("""
        SELECT
          bool_or(t.status = 'active' AND t.current_version > 0) AS live,
          bool_or(EXISTS (SELECT 1 FROM institution.doc_template_version v
                          WHERE v.template_id = t.id
                            AND v.status IN ('draft', 'pending_approval'))) AS waiting
        FROM institution.doc_template t
        WHERE t.institution_id = CAST(:iid AS uuid) AND t.status <> 'retired'
          AND t.doc_category IN ('facility_letter', 'loan_agreement')
    """), p).fetchone()

    items = [
        _item("second_person", "A second team member", "done" if n >= 2 else "todo",
              "Two people are needed: whoever sets something up can't also approve it."
              if n < 2 else f"{n} active team members.",
              None if n >= 2 else "Invite a colleague", "/setup?section=team"),
        _item("credit_department", "A department that decides on credit", "done" if signers else "todo",
              f"With a checker or head: {', '.join(d['name'] for d in signers)}." if signers else
              "Credit is approved by a checker or head of a department. None has one yet.",
              None if signers else "Set up a department", "/setup?section=team"),
    ]

    if chain is None:
        items.append(_item("credit_chain", "Credit approval chain", "todo",
                           "No catch-all credit approval chain yet.", "install"))
    elif chain.status == "active":
        items.append(_item("credit_chain", "Credit approval chain", "done", "Active."))
    elif chain.status == "pending_activation":
        items.append(_item("credit_chain", "Credit approval chain", "waiting",
                           "Installed. A different admin must activate it.",
                           "Review and activate", "/setup?section=credit-approval"))
    else:
        items.append(_item("credit_chain", "Credit approval chain", "todo",
                           f"The chain is {chain.status}. Submit it for activation.",
                           "Open credit approval", "/setup?section=credit-approval"))

    if tpl and tpl.live:
        items.append(_item("offer_template", "Offer letter template", "done", "Approved and live."))
    elif tpl and tpl.waiting:
        items.append(_item("offer_template", "Offer letter template", "waiting",
                           "Uploaded. A different admin must review the wording and approve it.",
                           "Review template", "/setup?section=documents"))
    else:
        items.append(_item("offer_template", "Offer letter template", "todo",
                           "No offer template yet.", "install"))

    return {
        "complete": all(i["state"] == "done" for i in items),
        "can_install": any(i["action"] == "install" for i in items),
        "credit_departments": signers if chain is None else [],
        "items": items,
    }


@router.get("/status")
def get_status(
    conn: Session = Depends(tenant_conn), claims: dict = Depends(current_claims),
) -> dict:
    return setup_status(conn, _iid(claims))


@router.post("/install")
def install_defaults(
    body: Annotated[Install, Body()] = Install(),
    conn: Session = Depends(tenant_conn), claims: dict = Depends(current_claims),
) -> dict:
    """Idempotent: installs only what is missing; never touches existing setup."""
    if claims.get("user_role") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Only an institution admin can install defaults.")
    iid = _iid(claims)

    has_catch_all = conn.execute(text("""
        SELECT 1 FROM institution.doa_rule
        WHERE institution_id = CAST(:iid AS uuid) AND entity_type = 'facility'
          AND priority = 9999
    """), {"iid": iid}).fetchone()
    if has_catch_all is None:
        if body.credit_department not in {d["key"] for d in _credit_departments(conn, iid)}:
            raise HTTPException(status_code=422, detail="Choose the department that decides on credit. It needs a checker or head.")
        # Written by the service: a bank session may not add an approval rule (db/122). Two
        # people all the same: this one approves nothing until another admin activates its chain.
        with service_session() as s:
            # Same ids the approval engine stores for templates (claims["sub"]), so
            # its activate step's maker != checker comparison holds.
            tpl = s.execute(text("""
                INSERT INTO institution.approval_template
                  (institution_id, name, entity_type, status, created_by)
                VALUES (CAST(:iid AS uuid), :name, 'facility', 'pending_activation', :uid)
                ON CONFLICT (institution_id, name, version) DO NOTHING
                RETURNING id
            """), {"iid": iid, "name": STANDARD_CHAIN, "uid": claims["sub"]}).fetchone()
            if tpl is not None:
                s.execute(text("""
                    INSERT INTO institution.approval_stage_def
                      (template_id, seq, name, stage_type, department_key, department_role, sla_hours, on_sla_breach)
                    VALUES (:tid, 1, 'Credit approval', 'single', :department, 'checks', 48, 'notify')
                """), {"tid": tpl.id, "department": body.credit_department})
                s.execute(text("""
                    INSERT INTO institution.doa_rule
                      (institution_id, entity_type, priority, conditions, template_id, created_by)
                    VALUES (CAST(:iid AS uuid), 'facility', 9999, '{}'::jsonb, :tid, :uid)
                """), {"iid": iid, "tid": tpl.id, "uid": claims["sub"]})
                _audit(s, claims=claims, action="approval.standard_chain_installed",
                       resource_type="approval_template", resource_id=tpl.id)
            s.commit()

    has_offer_template = conn.execute(text("""
        SELECT 1 FROM institution.doc_template
        WHERE institution_id = CAST(:iid AS uuid) AND status <> 'retired'
          AND (doc_category IN ('facility_letter', 'loan_agreement') OR code = :code)
    """), {"iid": iid, "code": starter.STARTER_CODE}).fetchone()
    if has_offer_template is None:
        with service_session() as s:
            creator = _member_id(s, claims)
            template = _one(s.execute(text("""
                INSERT INTO institution.doc_template
                    (institution_id, code, name, description, doc_category, created_by)
                VALUES (:iid, :code, :name, :desc, 'facility_letter', :creator)
                RETURNING *
            """), {
                "iid": iid, "code": starter.STARTER_CODE, "name": starter.STARTER_NAME,
                "desc": "Starter template. Replace the terms section with your approved wording.",
                "creator": creator,
            }))
            if template is None:
                raise HTTPException(status_code=500, detail="Could not create the template.")
            store_version(
                s, claims=claims, institution_id=iid, template=template, creator_id=creator,
                file_name=starter.STARTER_FILE, data=starter.build_starter_docx(),
                change_note="Starter template. Legal review of the terms section required.",
            )
            s.commit()

    return setup_status(conn, iid)
