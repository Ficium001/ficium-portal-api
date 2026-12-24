"""/bank-files/{ticket}: documents of on-premise banks, to and from a browser.

For every other bank a browser gets a signed address of Ficium's file storage. These files are not there: this
route asks the bank's own database while the browser waits. The ticket (core/onprem/files.py) is the whole
permission: one file, one direction, a few minutes.
"""
from __future__ import annotations

import urllib.parse

from fastapi import APIRouter, HTTPException, Request, Response

from ..core.onprem import files, refs, wire

router = APIRouter(prefix="/bank-files", tags=["bank-files"], include_in_schema=False)

# What a browser may show by itself. Anything else is saved, never run on this address.
_SHOWN = {"application/pdf", "image/jpeg", "image/png", "image/webp"}


@router.get("/{raw}", response_class=Response)
async def get_file(raw: str) -> Response:
    ticket = files.ticket(raw, "get")
    refs.caller.set(ticket.caller)
    found = await files.fetch(ticket.path)
    how = "inline" if found.media_type in _SHOWN else "attachment"
    name = urllib.parse.quote(found.file_name or ticket.path.rsplit("/", 1)[-1])
    return Response(found.data, media_type=found.media_type, headers={
        "Content-Disposition": f"{how}; filename*=UTF-8''{name}",
        "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"})


@router.put("/{raw}")
async def put_file(raw: str, request: Request) -> dict[str, bool]:
    ticket = files.ticket(raw, "put")
    if int(request.headers.get("content-length") or 0) > wire.MAX_FILE:
        raise HTTPException(status_code=413, detail="Files must be under 20 MB.")
    data = b""
    async for chunk in request.stream():
        data += chunk
        if len(data) > wire.MAX_FILE:
            raise HTTPException(status_code=413, detail="Files must be under 20 MB.")
    kind = request.headers.get("content-type", "").split(";")[0].strip() or "application/octet-stream"
    await files.upload(ticket.path, data, kind, file_name=ticket.file_name, once=raw)
    return {"stored": True}
