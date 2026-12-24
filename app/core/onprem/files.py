# ruff: noqa: E501  (prose and SQL read better on one line)
"""Documents of on-premise banks: what core/storage.py does, for a path that starts with onprem/.

A file goes to the bank as one sealed message and is kept in its database (ficium_document). It is never in
Ficium's file storage. Where the browser would get a signed address of that storage, it gets a ticket for
/bank-files here: good for one file, one direction and a few minutes, and sealed, so it says nothing to
whoever sees it.
"""
from __future__ import annotations

import base64
import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import IntegrityError

from .. import sealed
from ..config import settings
from ..db import service_session
from . import queue, refs, wire

UPLOAD_S = 15 * 60
_OWNER = "bank-file"


def is_ours(path: str) -> bool:
    return path.startswith(refs.PATH)


def _bank(path: str) -> str:
    """The bank this file belongs to. A caller that is known gets the files of their own bank only."""
    try:
        bank = refs.bank_of(path)
    except ValueError:
        raise HTTPException(status_code=404, detail="Document not found.") from None
    who = refs.caller.get()
    if who is not None and who.institution_id != bank:
        raise HTTPException(status_code=404, detail="Document not found.")
    return bank


def _failed(e: queue.BankStoreError) -> HTTPException:
    return HTTPException(status_code=503, detail=e.said, headers={"Retry-After": "30"})


# ── To the bank and back ─────────────────────────────────────────────────────

def _deal(path: str) -> str | None:
    """onprem/<bank>/deals/<deal>/..."""
    parts = path.split("/")
    return parts[3] if len(parts) > 4 and parts[2] == "deals" else None


def _kind(path: str) -> str:
    return next((kind for piece, kind in (("/deals/", "client_document"), ("/generated/", "letter"), ("/sealed/", "signed"))
                 if piece in path), "template")


def _store(path: str, data: bytes, media_type: str, file_name: str | None, once: str | None) -> None:
    bank = _bank(path)
    if not data or len(data) > wire.MAX_FILE:
        raise HTTPException(status_code=422, detail="Files must be under 20 MB, and not empty.")
    try:
        with service_session() as conn:
            queue.post(conn, queue.connector_of(conn, bank), "document", {
                "op": "write_file", "path": path, "kind": _kind(path), "deal_id": _deal(path), "media_type": media_type,
                "file_name": file_name, "sha256": hashlib.sha256(data).hexdigest(), "as_of": time.time_ns() // 1000}, data,
                message_id=str(uuid.uuid5(uuid.NAMESPACE_URL, once)) if once else None)
    except queue.BankStoreError as e:
        raise _failed(e) from e
    except IntegrityError as e:
        raise HTTPException(status_code=409, detail="This upload link was already used. Start the upload again.") from e


async def upload(path: str, data: bytes, media_type: str, *, file_name: str | None = None, once: str | None = None) -> None:
    """Queued for the bank, sealed: from here on nothing can lose it, also while the bank is offline.
    `once`: the ticket it came with. It becomes the id of the message, so a ticket works one time."""
    await run_in_threadpool(_store, path, data, media_type, file_name, once)


@dataclass(frozen=True)
class Found:
    data: bytes
    media_type: str
    file_name: str | None


async def fetch(path: str) -> Found:
    bank, who = _bank(path), refs.caller.get()
    try:
        head, data = await queue.look_up(bank, {"op": "read_file", "path": path,
                                                "who": who.who() if who else {"through": "Ficium"}}, seconds=queue.ASK_FILE_S)
    except queue.BankStoreError as e:
        raise _failed(e) from e
    if head.get("missing"):
        raise HTTPException(status_code=404, detail="This document is not in your bank's database.")
    if hashlib.sha256(data).hexdigest() != head["sha256"]:
        raise HTTPException(status_code=502, detail="This document was changed in your bank's database since it was stored.")
    return Found(data, head["media_type"] or "application/octet-stream", head["file_name"])


async def download(path: str) -> bytes:
    return (await fetch(path)).data


# ── Tickets for the browser ──────────────────────────────────────────────────

@dataclass(frozen=True)
class Ticket:
    path: str
    may: str                    # "get" or "put"
    until: int
    caller: refs.Caller | None
    file_name: str | None


def _issue(path: str, may: str, seconds: int, file_name: str | None = None) -> str:
    base = settings.integration_public_base_url.rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Documents are not configured: INTEGRATION_PUBLIC_BASE_URL is not set.")
    _bank(path)
    who = refs.caller.get()
    inside = {"p": path, "m": may, "u": int(time.time()) + seconds, "f": file_name[:300] if file_name else None,
              "w": [who.institution_id, who.id, who.name, who.through] if who else None}
    closed = sealed.seal(json.dumps(inside), _OWNER)
    return f"{base}/bank-files/{base64.urlsafe_b64encode(closed.encode()).decode().rstrip('=')}"


def ticket(raw: str, may: str) -> Ticket:
    """What a ticket says, or 404: made up, for the other direction, or too old."""
    try:
        closed = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
        t: dict[str, Any] = json.loads(sealed.unseal(closed, _OWNER))
    except (ValueError, sealed.SealError):
        raise HTTPException(status_code=404, detail="Document not found.") from None
    if t["m"] != may:
        raise HTTPException(status_code=404, detail="Document not found.")
    if t["u"] < time.time():
        raise HTTPException(status_code=410, detail="This link has expired. Open the document again.")
    return Ticket(t["p"], t["m"], t["u"], refs.Caller(*t["w"]) if t["w"] else None, t["f"])


async def signed_url(path: str, expires_in: int) -> str:
    return _issue(path, "get", expires_in)


async def signed_upload_url(path: str, file_name: str | None) -> dict[str, str]:
    return {"upload_url": _issue(path, "put", UPLOAD_S, file_name), "storage_path": path}
