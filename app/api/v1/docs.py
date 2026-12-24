"""The bank API's own reference: /v1/docs (pages, reference.py) and /v1/openapi.json (for tools:
Postman, client generators). Only /v1 routes that take an API key, so a bank's developer sees exactly
what a key can do and nothing about how Ficium works inside. Public on purpose: it holds no data."""
from __future__ import annotations

from functools import lru_cache
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.openapi.utils import get_openapi
from fastapi.responses import RedirectResponse, Response

from ...core.config import settings
from ...core.problems import BANK_CODES
from ...core.scopes import SCOPES
from ...core.webhook_events import CATALOG
from . import marketplace, reference
from .spec import GROUPS

router = APIRouter(prefix="/v1", include_in_schema=False)

# This API as a bank reaches it.
BASE = settings.integration_public_base_url.rstrip("/") or "https://portal-api-uat.ficium.net"

# A bank types its key on these pages, so nothing on them comes from, or goes to, another server.
POLICY = ("default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self'; "
          "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
_PAGE_HEADERS = {"Content-Security-Policy": POLICY, "Referrer-Policy": "no-referrer",
                 "Cross-Origin-Opener-Policy": "same-origin", "Cache-Control": "public, max-age=300"}
_FOR_GOOD = {"Cache-Control": "public, max-age=31536000, immutable"}     # the address changes with the content

_ABOUT = f"""\
For a bank's own systems. The guide, samples and a form to try each call: {BASE}/v1/docs

Create a key in the portal under **Developers > API keys**; it works once a second administrator
approves it. Send it with every call:

    Authorization: Bearer fic_live_...

Each key may make 600 calls a minute; answers say what is left in `X-RateLimit-Remaining`, and a
refusal is `429` with `Retry-After`. Every answer carries an `X-Request-Id`: your administrators find
the call by it under **Developers > API calls**.

**Errors** all look like this. Act on `error`; `detail` is for people and may be reworded.

    {{"error": "missing_scope", "detail": "This API key does not have ...", "request_id": "..."}}

| `error` | Status | What it means | What to do |
|---|---|---|---|
""" + "".join(f"| `{c}` | {x.status} | {x.means} | {x.fix} |\n" for c, x in BANK_CODES.items())

_ERROR: dict[str, Any] = {
    "type": "object", "title": "Error", "required": ["error", "detail", "request_id"],
    "properties": {
        "error": {"type": "string", "enum": list(BANK_CODES)},
        "detail": {"type": "string", "examples": ["This API key does not have the scope bids:write."]},
        "request_id": {"type": "string", "examples": ["6f1f0f7e2c0d4b7c9a5e8b3d1c2a4f60"]},
        "fields": {"type": "array", "description": "With invalid_input: what to correct.", "items": {
            "type": "object", "properties": {"field": {"type": "string", "examples": ["rate"]},
                                             "message": {"type": "string", "examples": ["Field required"]}}}},
    },
}


def _webhooks() -> dict[str, Any]:
    return {e.key: {"post": {
        "operationId": e.key.replace(".", "_"), "summary": e.label, "description": e.description, "tags": ["Webhook events"],
        "requestBody": {"content": {"application/json": {
            "schema": {"type": "object"}, "example": reference.event_body(e)}}},
        "responses": {"2XX": {"description": "You have it. Anything else, and we send it again."}},
    }} for e in CATALOG}


@lru_cache(maxsize=1)
def bank_openapi() -> dict[str, Any]:
    routes = marketplace.router.routes
    spec = get_openapi(title="Ficium Bank API", version="1", description=_ABOUT, routes=routes,
                       servers=[{"url": BASE}], tags=[{"name": g} for g in GROUPS])
    spec["webhooks"] = _webhooks()
    spec["components"]["securitySchemes"] = {"ApiKey": {"type": "http", "scheme": "bearer", "bearerFormat": "fic_live_..."}}
    spec["security"] = [{"ApiKey": []}]
    schemas = spec["components"]["schemas"]
    schemas["Error"] = _ERROR
    for unused in ("HTTPValidationError", "ValidationError"):
        schemas.pop(unused, None)
    refused = {"description": "Refused: see `error`", "content": {
        "application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}}
    may = {s.key: s.label for s in SCOPES}
    for path in spec["paths"].values():
        for operation in path.values():
            operation["responses"].pop("422", None)
            operation["responses"] |= {"4XX": refused, "5XX": refused}
            operation["operationId"] = operation["operationId"].split("_v1_")[0]
            # The key is described once, above, not as a text box on every call.
            operation["parameters"] = [{**p, "name": p["name"].title() if p["in"] == "header" else p["name"]}
                                       for p in operation.get("parameters", []) if p["name"] != "authorization"]
            scope = operation["x-permission"]
            operation["description"] = f"{operation['description'].strip()}\n\nPermission: `{scope}` ({may[scope]})."
    return spec


@lru_cache(maxsize=1)
def site() -> reference.Site:
    return reference.build(bank_openapi(), BASE)


@router.get("/openapi.json")
def openapi_json() -> dict[str, Any]:
    return bank_openapi()


@router.get("/docs/assets/{name}")
def asset(name: str) -> Response:
    found = site().assets.get(name)
    if found is None:
        raise HTTPException(404, "No such file.")
    return Response(found[0], media_type=found[1], headers=_FOR_GOOD)


@router.get("/docs")
@router.get("/docs/")
@router.get("/docs/{page}")
def docs(page: str = "") -> Response:
    made = site().pages.get(page)
    if made is None:
        return RedirectResponse(reference.ROOT)
    return Response(made, media_type="text/html", headers=_PAGE_HEADERS)
