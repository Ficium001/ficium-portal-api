"""One shape for every error (app/core/problems.py)."""
# ruff: noqa: E501
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.v1.docs import bank_openapi
from app.core.problems import BANK_CODES, BY_STATUS
from app.main import app

APP = Path(__file__).resolve().parent.parent / "app"


@pytest.mark.parametrize("method,path,status,code", [
    ("get", "/no/such/thing", 404, "not_found"),
    ("delete", "/health", 405, "method_not_allowed"),
    ("get", "/v1/bids", 401, "missing_api_key"),
    ("get", "/institutions/me", 401, "not_signed_in"),
])
def test_every_refusal_has_the_same_shape(method: str, path: str, status: int, code: str) -> None:
    r = getattr(TestClient(app), method)(path)
    assert r.status_code == status
    body: dict[str, Any] = r.json()
    assert body["error"] == code and isinstance(body["detail"], str)
    assert body["request_id"] == r.headers["x-request-id"]


def test_input_that_cannot_be_read_names_the_fields_and_repeats_nothing() -> None:
    from app.deps import api_key_claims
    app.dependency_overrides[api_key_claims] = lambda: {
        "institution_id": "i", "key_id": "k", "scopes": ["marketplace:read"]}
    try:
        r = TestClient(app).get("/v1/requests?limit=5000&amount_min=secret-text")
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 422 and r.json()["error"] == "invalid_input"
    assert {f["field"] for f in r.json()["fields"]} == {"limit", "amount_min"}
    assert "limit: " in r.json()["detail"] and "secret-text" not in r.text


def test_every_code_a_bank_can_get_is_in_its_reference() -> None:
    raised = set(BY_STATUS[s] for s in (403, 404, 405, 409, 422, 429, 500, 503))
    for f in APP.rglob("*.py"):
        if any(p in str(f) for p in ("api/webhooks", "api/autobid", "api/connector", "core/onprem")):
            continue        # for people in the portal, or for the Ficium connector
        raised |= set(re.findall(r'Problem\(\s*\d+,\s*"(\w+)"', f.read_text()))
    keys = (APP / "core/api_keys.py").read_text()
    raised |= set(re.findall(r'return \(?"(\w+)"', keys))
    assert raised <= set(BANK_CODES), raised - set(BANK_CODES)


def test_the_reference_describes_errors_once() -> None:
    spec = bank_openapi()
    assert "HTTPValidationError" not in spec["components"]["schemas"]
    for path in spec["paths"].values():
        for op in path.values():
            assert op["responses"]["4XX"]["content"]["application/json"]["schema"]["$ref"].endswith("/Error")
