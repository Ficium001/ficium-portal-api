# ruff: noqa: E501  (SQL reads better on one line)
"""The steps of a deal (db/143): what comes next, who has one, who may do what.

The database decides all of it (marketplace.move_on, step_work, step_act, send_back). The portal and
the bank's own system (/v1) both finish a step here, so a deal moves the same way whoever moves it."""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session


def complete_deal(conn: Session, pipeline_id: str) -> None:
    """The last stage is done. The database has the last word on open conditions (db/122)."""
    try:
        conn.execute(text("""
            UPDATE marketplace.loan_pipeline
            SET status = 'completed', completed_at = now(), updated_at = now()
            WHERE id = :pid
        """), {"pid": pipeline_id})
    except DBAPIError as exc:
        conn.rollback()
        if "DEAL_CONDITIONS_OPEN" in str(exc):
            raise HTTPException(status_code=409, detail=(
                "The credit approval still has open conditions. See the Documents tab.")) from exc
        raise


def finish_step(conn: Session, pipeline_id: str, stage_id: str, member: str | None, note: str | None) -> dict[str, Any]:
    """Finish an open step and start what comes next. The caller holds the deal and commits.
    started: a step began now. next_stage_id: the step the deal is at, None once every step is done."""
    # Where one person is enough, this is also where we learn who it was.
    conn.execute(text("""
        UPDATE marketplace.pipeline_stage_instance
           SET status = 'completed', completed_at = now(), rejection_reason = NULL, notes = COALESCE(:note, notes), updated_at = now(),
               submitted_by = COALESCE(submitted_by, CAST(:member AS uuid)),
               submitted_at = CASE WHEN CAST(:member AS uuid) IS NULL THEN submitted_at ELSE COALESCE(submitted_at, now()) END
         WHERE id = CAST(:sid AS uuid)
    """), {"sid": stage_id, "note": note, "member": member})
    moved = conn.execute(text("SELECT marketplace.move_on(CAST(:pid AS uuid))"), {"pid": pipeline_id}).scalar_one()
    if moved["done"]:
        complete_deal(conn, pipeline_id)
        return {"completed": True, "next_stage_id": None, "started": False, "in_department": False}
    at = conn.execute(text("""
        SELECT s.id::text AS id, s.department_key FROM marketplace.loan_pipeline l
          JOIN marketplace.pipeline_stage_instance s ON s.id = l.current_stage_id WHERE l.id = CAST(:pid AS uuid)
    """), {"pid": pipeline_id}).one()
    return {"completed": False, "next_stage_id": at.id, "started": bool(moved["next"]), "in_department": at.department_key is not None}


def work(conn: Session, member_id: str | None, stage_id: str) -> dict[str, Any]:
    """What this person may do with this step."""
    return dict(conn.execute(text("SELECT marketplace.step_work(CAST(:m AS uuid), CAST(:s AS uuid))"),
                             {"m": member_id, "s": stage_id}).scalar() or {})


def refuse_other(w: dict[str, Any]) -> None:
    """In a department only the person who has the step does it."""
    if not w.get("department_key") or w["can_do"]:
        return
    raise HTTPException(status_code=403, detail=(
        f"{w['owner']} in {w['department']} has this step." if w["owner"] and not w["mine"]
        else f"Only people in {w['department']} can do this step." if not w["owner"] else "You can't work on this deal."))


def refuse_checker(w: dict[str, Any]) -> None:
    if w.get("department_key") and not w["checker"]:
        raise HTTPException(status_code=403, detail=f"Only a checker or head of {w['department']} can approve this step.")


def refusal(exc: DBAPIError) -> HTTPException:
    said = str(getattr(exc, "orig", exc)).split("\n")[0]
    if "STEP_NOT_FOUND" in said:
        return HTTPException(status_code=404, detail="Stage not found.")
    if "STEP_REFUSED: " in said:
        return HTTPException(status_code=409, detail=said.split("STEP_REFUSED: ", 1)[1])
    raise exc


def steps_of(conn: Session, institution_id: str, member_id: str | None, deals: list[str]) -> dict[str, dict[str, Any]]:
    """For a list of deals: how many steps each has, and every step under way: with whom, and whether
    it waits for the reader (theirs to do, or for them to check)."""
    return {str(r.id): {"stages_total": r.total, "open_stages": r.open} for r in conn.execute(text("""
        SELECT l.id, (SELECT count(*) FROM marketplace.pipeline_stage_instance x WHERE x.pipeline_id = l.id AND marketplace.left_out(x.id) IS NULL)::int AS total,
               COALESCE((SELECT jsonb_agg(jsonb_build_object(
                    'id', x.id, 'label', d.label, 'status', x.status, 'due_at', t.due, 'late', COALESCE(t.due < now(), false), 'waiting', marketplace.step_waiting(x.id),
                    'department_key', w.work -> 'department_key', 'department', w.work -> 'department', 'owner', w.work -> 'owner',
                    'for_me', CASE WHEN x.status = 'active' THEN w.work -> 'mine'
                                   ELSE to_jsonb(w.work ->> 'department_key' IS NOT NULL AND w.work @> '{"checker": true, "worked": false}') END) ORDER BY x.position)
                   FROM marketplace.pipeline_stage_instance x JOIN institution.pipeline_stage_def d ON d.id = x.stage_def_id
                   CROSS JOIN LATERAL (SELECT marketplace.step_work(CAST(:me AS uuid), x.id) AS work) w
                   CROSS JOIN LATERAL (SELECT marketplace.due_now(x.sla_due_at, x.client_since, x.client_paused, l.institution_id) AS due) t
                  WHERE x.pipeline_id = l.id AND l.status = 'active' AND x.status IN ('active', 'awaiting_approval')), '[]'::jsonb) AS open
          FROM marketplace.loan_pipeline l WHERE l.id = ANY (CAST(:ids AS uuid[])) AND l.institution_id = CAST(:iid AS uuid)
    """), {"ids": deals, "iid": institution_id, "me": member_id}).fetchall()} if deals else {}
