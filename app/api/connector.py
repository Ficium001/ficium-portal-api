"""/connector/v1: where the connectors of on-premise banks call (connector/ in this repo, ADR 0010).

  POST /enrol                    a new connector shows its public keys, with a one-time code
  POST /poll                     wait for work: up to 25 seconds, answered as soon as there is some
  GET  /messages/{id}            the sealed bytes of a message too large for the answer to poll
  PUT  /messages/{id}/answer     the sealed answer to a question
  POST /messages/{id}/done       this is in the bank's database now
  POST /messages/{id}/refused    this could not be done, and whether to try again

Every call but the first is signed with the connector's key. Nothing here can be read by Ficium, and
nothing here is for people or for the bank API's keys.
"""
from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, ValidationError

from ..core.onprem import connectors, queue, wire
from ..core.problems import Problem
from ..core.ratelimit import limiter

router = APIRouter(prefix="/connector/v1", tags=["connector"], include_in_schema=False)
_SMALL = 16 * 1024
_MOST_WAIT = 25.0


class Enrol(BaseModel):
    code: str = Field(min_length=10, max_length=100)
    name: str = Field(min_length=1, max_length=120)
    sign_key: str = Field(max_length=60)
    seal_key: str = Field(max_length=60)
    version: str = Field(max_length=40)
    database: str = Field(max_length=80)
    signature: str = Field(max_length=120)


@router.post("/enrol")
@limiter.limit("20/hour")
def enrol(request: Request, body: Annotated[Enrol, Body()]) -> dict[str, Any]:
    if not queue.ready():
        raise Problem(503, "unavailable", "Ficium does not accept connectors in this environment yet.")
    return connectors.enrol(**body.model_dump())


async def _signed(request: Request, most: int) -> tuple[connectors.Connected, bytes]:
    """The connector that sent this, and what it sent."""
    if int(request.headers.get("content-length") or 0) > most:
        raise Problem(413, "too_large", "Too large.")
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > most:
            raise Problem(413, "too_large", "Too large.")
    me = await run_in_threadpool(
        connectors.authenticate, request.headers.get("ficium-connector", ""),
        request.headers.get("ficium-connector-signature", ""), request.method, request.url.path, raw)
    request.state.log = {"institution_id": me.institution_id, "connector_id": me.id}
    return me, raw


async def _small(request: Request) -> tuple[connectors.Connected, bytes]:
    return await _signed(request, _SMALL)


async def _large(request: Request) -> tuple[connectors.Connected, bytes]:
    return await _signed(request, wire.MAX_MESSAGE)


Small = Annotated[tuple[connectors.Connected, bytes], Depends(_small)]
Large = Annotated[tuple[connectors.Connected, bytes], Depends(_large)]


class About(BaseModel):
    version: str | None = Field(default=None, max_length=40)
    database: str | None = Field(default=None, max_length=80)
    trusts: list[str] = Field(default=[], max_length=10)


class Poll(BaseModel):
    wait: float = Field(default=_MOST_WAIT, ge=0, le=_MOST_WAIT)
    room: int = Field(default=1, ge=0, le=64)
    about: About = About()
    fresh: bool = False


class Refused(BaseModel):
    code: str = Field(pattern=r"^[a-z_]{1,40}$")
    final: bool = False


def _read[M: BaseModel](kind: type[M], raw: bytes) -> M:
    try:
        return kind.model_validate_json(raw or b"{}")
    except ValidationError as e:
        raise Problem(422, "invalid_input", "This is not what the connector should send.") from e


def _gone(found: object) -> None:
    if not found:
        raise Problem(404, "not_found", "This message is not waiting for you any more.")


@router.post("/poll")
async def poll(call: Small) -> dict[str, Any]:
    me, raw = call
    body = _read(Poll, raw)
    if body.room == 0:      # "ficium-connector check": may it call? The service itself always has room
        return {"messages": []}
    await run_in_threadpool(connectors.seen, me, body.about.version, body.about.database, body.fresh)
    if body.about.trusts and body.about.trusts != queue.ficium_keys():
        return {"messages": [], "trust": queue.trust(me.id)}
    return {"messages": await queue.wait_for_work(me.id, body.room, body.wait)}


@router.get("/messages/{message_id}", response_class=Response)
async def message(message_id: UUID, call: Small) -> Response:
    found = await run_in_threadpool(queue.content, call[0].id, str(message_id))
    _gone(found)
    return Response(found, media_type="application/octet-stream")


@router.put("/messages/{message_id}/answer")
async def answer(message_id: UUID, call: Large) -> dict[str, bool]:
    _gone(await run_in_threadpool(queue.answered, call[0].id, str(message_id), call[1]))
    return {"ok": True}


@router.post("/messages/{message_id}/done")
async def done(message_id: UUID, call: Small) -> dict[str, bool]:
    _gone(await run_in_threadpool(queue.done, call[0].id, str(message_id)))
    return {"ok": True}


@router.post("/messages/{message_id}/refused")
async def refused(message_id: UUID, call: Small) -> dict[str, bool]:
    body = _read(Refused, call[1])
    _gone(await run_in_threadpool(lambda: queue.refused(call[0].id, str(message_id), body.code, final=body.final)))
    return {"ok": True}
