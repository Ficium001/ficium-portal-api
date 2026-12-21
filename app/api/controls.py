# =============================================================================
# ficium-portal-api — Controls (four-eyes switches), Setup > Controls
#
#   GET  /controls/four-eyes                     every action, its screen, on/off,
#                                                 locked? by whom (platform / Ficium
#                                                 for this bank), pending switch-off,
#                                                 can_change (the DB's own admin rule)
#   POST /controls/four-eyes/{category}/enable   immediate (admins)
#   POST /controls/four-eyes/{category}/disable  queues four_eyes.disable for a
#                                                 second admin (locked four-eyes)
#   POST /controls/four-eyes/enable-all          every control on, at once (admins)
#   POST /controls/four-eyes/disable             {categories: [...]}: ONE request for a
#                                                 second admin covering all of them (db/109)
#
# Enforcement lives in the database (db/040): governance.submit consults the
# switch on every action, locked categories can never be switched off, and
# only institution admins can change a switch. This router is a thin surface.
# =============================================================================
from __future__ import annotations

import json
import re
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, tenant_conn

router = APIRouter(prefix="/controls", tags=["controls"])

_CATEGORY = re.compile(r"^[a-z_]+\.[a-z_]+$")


def _require_admin(claims: dict[str, Any]) -> None:
    if claims.get("user_role") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Only institution admins can change controls.")


def _category(category: str) -> str:
    if not _CATEGORY.match(category):
        raise HTTPException(status_code=404, detail="Unknown control.")
    return category


def _db_error(e: DBAPIError) -> HTTPException:
    msg = str(getattr(e.orig, "pgerror", None) or e.orig).split("\n")[0]
    msg = msg.removeprefix("ERROR:").strip()
    return HTTPException(status_code=409, detail=msg or "The change was refused.")


@router.get("/four-eyes")
async def list_four_eyes(conn: Session = Depends(tenant_conn)) -> list[dict[str, Any]]:
    rows = conn.execute(text("""
        SELECT c.category, c.label, c.screen, c.sort_order,
               governance.four_eyes_locked(ctx.institution_id, c.category) AS locked,
               governance.four_eyes_lock_reason(ctx.institution_id, c.category) AS locked_reason,
               CASE WHEN c.locked THEN 'platform'
                    WHEN EXISTS (SELECT 1 FROM governance.four_eyes_bank_lock l
                                  WHERE l.institution_id = ctx.institution_id
                                    AND l.category = c.category) THEN 'ficium'
               END AS locked_by,
               governance.four_eyes_required(ctx.institution_id, c.category) AS enabled,
               ctx.is_admin AS can_change,
               p.changed_at,
               (SELECT a.id FROM governance.action a
                 WHERE a.institution_id = ctx.institution_id
                   AND a.category = 'four_eyes.disable' AND a.status = 'pending'
                   AND c.category = ANY (governance.four_eyes_targets(a.payload))
                 ORDER BY a.created_at DESC LIMIT 1) AS pending_disable_action_id
          FROM governance.four_eyes_catalog c
          CROSS JOIN institution.current_member_ctx() ctx
          LEFT JOIN governance.four_eyes_policy p
                 ON p.institution_id = ctx.institution_id AND p.category = c.category
         WHERE c.category <> 'four_eyes.disable'
         ORDER BY c.sort_order, c.category
    """)).fetchall()
    out = []
    for r in rows:
        d = dict(r._mapping)
        d["changed_at"] = d["changed_at"].isoformat() if d["changed_at"] else None
        d["pending_disable_action_id"] = (
            str(d["pending_disable_action_id"]) if d["pending_disable_action_id"] else None
        )
        out.append(d)
    return out


@router.post("/four-eyes/{category}/enable")
async def enable_four_eyes(
    category: str,
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    _require_admin(claims)
    try:
        conn.execute(text("SELECT governance.enable_four_eyes(:c)"), {"c": _category(category)})
    except DBAPIError as e:
        conn.rollback()
        raise _db_error(e) from None
    conn.commit()
    return {"category": category, "enabled": True}


@router.post("/four-eyes/{category}/disable")
async def request_disable_four_eyes(
    category: str,
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    _require_admin(claims)
    try:
        row = conn.execute(
            text("""
                SELECT institution.submit_for_approval(
                  'four_eyes.disable', 'four_eyes_policy', NULL, CAST(:p AS jsonb)) AS id
            """),
            {"p": json.dumps({"category": _category(category)})},
        ).fetchone()
    except DBAPIError as e:
        conn.rollback()
        raise _db_error(e) from None
    conn.commit()
    return {
        "category": category,
        "status": "pending_approval",
        "action_id": str(row.id) if row else None,
    }


class DisableMany(BaseModel):
    categories: list[str] = Field(..., min_length=1, max_length=60)


@router.post("/four-eyes/enable-all")
async def enable_all_four_eyes(
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    """Every control on, straight away. Turning a control on never needs a second person:
    it only makes the bank stricter. Each one is audited as its own change."""
    _require_admin(claims)
    rows = conn.execute(text("""
        SELECT c.category FROM governance.four_eyes_catalog c
         CROSS JOIN institution.current_member_ctx() ctx
         WHERE c.category <> 'four_eyes.disable'
           AND NOT governance.four_eyes_required(ctx.institution_id, c.category)
         ORDER BY c.sort_order, c.category
    """)).fetchall()
    turned_on = [r.category for r in rows]
    try:
        for c in turned_on:
            conn.execute(text("SELECT governance.enable_four_eyes(:c)"), {"c": c})
    except DBAPIError as e:
        conn.rollback()
        raise _db_error(e) from None
    conn.commit()
    return {"enabled": turned_on}


@router.post("/four-eyes/disable")
async def request_disable_many(
    body: DisableMany = Body(...),
    claims: dict = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    """Ask to switch several controls off in one request: a second admin approves (or
    rejects) all of them together. Locked controls and duplicates are refused whole."""
    _require_admin(claims)
    cats = [_category(c) for c in body.categories]
    if len(set(cats)) != len(cats):
        raise HTTPException(status_code=422, detail="A control is named twice.")
    payload = {"category": cats[0]} if len(cats) == 1 else {"categories": cats}
    try:
        row = conn.execute(
            text("""
                SELECT institution.submit_for_approval(
                  'four_eyes.disable', 'four_eyes_policy', NULL, CAST(:p AS jsonb)) AS id
            """),
            {"p": json.dumps(payload)},
        ).fetchone()
    except DBAPIError as e:
        conn.rollback()
        raise _db_error(e) from None
    conn.commit()
    return {
        "categories": cats,
        "status": "pending_approval",
        "action_id": str(row.id) if row else None,
    }
