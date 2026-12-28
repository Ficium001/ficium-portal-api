# =============================================================================
# ficium-portal-api — When this bank works (db/145): deadlines count only that time
#
#   GET /institution/work-calendar   the calendar now, and any change waiting
#   PUT /institution/work-calendar   ask for another (admin; four-eyes, bank.work_calendar)
#
# calendar null: day and night. public: the public holidays of its country are days off; changes: the ones this
# bank takes on another day, or works (null). closed: its own; "2027-02-06" is one day off, "12-25" is every year.
# =============================================================================
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core import four_eyes
from ..core.db import service_session
from ..core.roles import INSTITUTION_ADMIN_ROLES
from ..deps import current_claims, tenant_conn

router = APIRouter(prefix="/institution/work-calendar", tags=["institutions"])

CATEGORY = "bank.work_calendar"


class Calendar(BaseModel):
    """The shape only. institution.work_hours_problem (db/145) checks what is in it."""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    days: list[int] = Field(max_length=7)
    opens: str = Field(alias="from", max_length=5)
    closes: str = Field(alias="to", max_length=5)
    public: bool = Field(default=True, strict=True)
    changes: dict[str, str | None] = Field(default_factory=dict, max_length=100)
    closed: dict[str, str] = Field(default_factory=dict, max_length=100)


class CalendarInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    calendar: Calendar | None     # required: day and night must be said, not implied


def _state(claims: dict[str, Any]) -> dict[str, Any]:
    iid = claims.get("institution_id")
    if not iid:
        raise HTTPException(status_code=403, detail="Not associated with an institution.")
    with service_session() as conn:
        row = conn.execute(text("""
            SELECT i.work_hours AS calendar, i.timezone,
                   (SELECT c.name FROM catalog.country c WHERE c.code = institution.home_market(i.id)) AS country,
                   COALESCE((SELECT jsonb_agg(jsonb_build_object('year', y.year, 'days', y.days, 'checked', y.checked) ORDER BY y.year)
                      FROM catalog.public_holiday_year y
                     WHERE y.country = institution.home_market(i.id) AND y.year >= extract(year FROM now())), '[]') AS holidays,
                   (SELECT a.payload FROM governance.action a
                     WHERE a.institution_id = i.id AND a.category = :c AND a.status = 'pending'
                       AND a.expires_at > now() ORDER BY a.created_at DESC LIMIT 1) AS pending
              FROM institution.institution i WHERE i.id = CAST(:iid AS uuid)
        """), {"iid": iid, "c": CATEGORY}).mappings().one()
    return dict(row)


@router.get("")
def get_work_calendar(claims: dict[str, Any] = Depends(current_claims)) -> dict[str, Any]:
    return _state(claims)


@router.put("")
def set_work_calendar(
    body: CalendarInput = Body(...),
    claims: dict[str, Any] = Depends(current_claims),
    conn: Session = Depends(tenant_conn),
) -> dict[str, Any]:
    if claims.get("user_role", "") not in INSTITUTION_ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Requires institution admin.")
    was = _state(claims)
    if was["pending"]:
        raise HTTPException(status_code=409, detail="A change to your working hours already waits for approval.")
    wanted = body.calendar.model_dump(by_alias=True) if body.calendar else None
    if wanted:
        wanted["days"] = sorted(set(wanted["days"]))
        wanted["closed"] = {day: name.strip() for day, name in wanted["closed"].items()}
    if was["calendar"] == wanted:
        raise HTTPException(status_code=409, detail="Nothing changed.")
    with service_session() as svc:
        problem = svc.execute(text("SELECT institution.work_hours_problem(CAST(:p AS jsonb))"),
                              {"p": body.calendar and json.dumps(wanted)}).scalar()
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    four_eyes.submit(conn, CATEGORY, "institution", str(claims["institution_id"]), {"calendar": wanted})
    conn.commit()
    return _state(claims)
