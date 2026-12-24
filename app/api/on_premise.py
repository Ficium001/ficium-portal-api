"""Setup > On-premise: a bank connects its own database (ADR 0010).

  GET  /on-premise                         is this bank on-premise, and how is its connector
  POST /on-premise/code                    a one-time code for "ficium-connector enrol"; works for an hour
  POST /on-premise/connectors/{id}/stop    nothing more goes to it; one administrator is enough
  POST /on-premise/test                    ask the connector whether it and its database are well

The second administrator approves a new connector in Approvals, like an API key.
"""
from __future__ import annotations

import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core.integration_access import integration_admin, refusal
from ..core.onprem import connectors, queue
from ..deps import tenant_conn

router = APIRouter(prefix="/on-premise", tags=["on-premise"], dependencies=[Depends(integration_admin)])


@router.get("")
def get_status(claims: dict[str, Any] = Depends(integration_admin)) -> dict[str, Any]:
    return connectors.status(str(claims["institution_id"]))


@router.post("/code", status_code=201)
def new_code(conn: Session = Depends(tenant_conn)) -> dict[str, Any]:
    if not queue.ready():
        raise HTTPException(status_code=503, detail="Ficium has not switched on-premise on in this environment yet.")
    code = connectors.new_code()
    try:
        until = conn.execute(text("SELECT institution.new_connector_code(:h)"), {"h": connectors.code_hash(code)}).scalar_one()
    except DBAPIError as exc:
        raise refusal(exc) from exc
    conn.commit()
    return {"code": code, "expires_at": until}


@router.post("/connectors/{connector_id}/stop")
def stop(connector_id: uuid.UUID, conn: Session = Depends(tenant_conn)) -> dict[str, str]:
    try:
        conn.execute(text("SELECT institution.stop_connector(:id)"), {"id": connector_id})
    except DBAPIError as exc:
        raise refusal(exc) from exc
    conn.commit()
    return {"id": str(connector_id), "status": "stopped"}


@router.post("/test")
async def test(claims: dict[str, Any] = Depends(integration_admin)) -> dict[str, Any]:
    """Never fails: what is wrong is the answer."""
    started = time.perf_counter()
    try:
        said, _ = await queue.ask(str(claims["institution_id"]), {"op": "hello"})
    except queue.BankStoreError as e:
        return {"ok": False, "problem": e.said}
    ms = round((time.perf_counter() - started) * 1000)
    waiting = await run_in_threadpool(queue.on_its_way, str(claims["institution_id"]))
    return {"ok": said.get("problem") is None, "problem": said.get("problem"), "database": said.get("database"),
            "version": said.get("version"), "ms": ms, "waiting": waiting}
