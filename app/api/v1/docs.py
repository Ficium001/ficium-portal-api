"""The bank API's own reference: /v1/docs (pages) and /v1/openapi.json (for tools: Postman,
client generators). Only /v1 routes that take an API key, so a bank's developer sees exactly what
a key can do and nothing about how Ficium works inside. Public on purpose: it holds no data."""
from __future__ import annotations

from functools import lru_cache
from typing import Any

from fastapi import APIRouter
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse

from . import marketplace

router = APIRouter(prefix="/v1", include_in_schema=False)

_ABOUT = """\
For a bank's own systems. Create a key in the portal under **Setup > Institution > API keys**; it
works once a second administrator approves it. Send it with every call:

    Authorization: Bearer fic_live_...

Each key may make 600 calls a minute; answers say what is left in `X-RateLimit-Remaining`, and a
refusal is `429` with `Retry-After`. Every answer carries an `X-Request-Id`: quote it to Ficium
support and we find the call at once. Errors are `{"detail": "..."}`.
"""


@lru_cache(maxsize=1)
def bank_openapi() -> dict[str, Any]:
    spec = get_openapi(title="Ficium Bank API", version="1", description=_ABOUT, routes=marketplace.router.routes)
    spec["components"]["securitySchemes"] = {"ApiKey": {"type": "http", "scheme": "bearer", "bearerFormat": "fic_live_..."}}
    spec["security"] = [{"ApiKey": []}]
    for path in spec["paths"].values():
        for operation in path.values():
            # The key is described once, above, not as a text box on every call.
            operation["parameters"] = [p for p in operation.get("parameters", []) if p["name"] != "authorization"]
    return spec


@router.get("/openapi.json")
def openapi_json() -> dict[str, Any]:
    return bank_openapi()


@router.get("/docs")
def docs() -> HTMLResponse:
    return get_swagger_ui_html(openapi_url="/v1/openapi.json", title="Ficium Bank API")
