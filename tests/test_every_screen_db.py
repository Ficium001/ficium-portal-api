"""Every read of the portal and of the bank API answers, on a real database.

A right taken away or a column renamed in db/ breaks a query that a fake database never notices.
In December 2026 that closed the portal to every bank: GET /institutions/me lost a function it
was no longer allowed to call. So: call every GET route as an administrator of a bank with every
module, as staff, and (the bank API) with a key that has every scope.
"""
# ruff: noqa: E501
from __future__ import annotations

import re
import uuid
from typing import Any

import pytest

from app import deps, main
from app.api.v1.marketplace import router as bank_api
from app.core.scopes import SCOPE_KEYS
from tests.test_api_keys_db import _live_key

# Required query parameters.
VALUES = {"entity_type": "bid", "state": "pending", "stage": "won", "product": "personal_loan"}
BANK_API = {route.path for route in bank_api.routes}


def _reads() -> list[tuple[str, dict[str, str]]]:
    out = []
    for path, operations in main.app.openapi()["paths"].items():
        if "get" in operations and not path.startswith(("/integration/", "/health/sign-in")):  # no Keycloak here
            needed = [p["name"] for p in operations["get"].get("parameters", [])
                      if p["in"] == "query" and p.get("required")]
            out.append((path, {n: VALUES[n] for n in needed}))
    return sorted(out)


@pytest.fixture()
def full_bank(bank: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Bank A with every module there is, and administrators who may open all of them."""
    bank.q("INSERT INTO entitlements.module (module_code, name, billing_model) "
           "VALUES ('AUTOBID', 'Automatic bids', 'flat') ON CONFLICT DO NOTHING")
    bank.q("INSERT INTO entitlements.institution_entitlement (institution_id, module_code) "
           "SELECT %s, module_code FROM entitlements.module ON CONFLICT DO NOTHING", bank.a)
    bank.q("UPDATE institution.system_group SET module_permissions = '{*,inst:esign}' WHERE slug = 'institution_admin'")
    monkeypatch.setattr(deps, "_modules_cache", {})
    return bank


def test_somebody_who_only_looks_changes_nothing(full_bank: Any, api: Any) -> None:
    """Every route that writes, asked by a person whose department only lets them look. Refused before
    anything else is read, except what is their own or changes nothing."""
    full_bank.department("staff", ["inst:settings", "inst:marketplace", "inst:pipeline", "inst:team"], sam="looks")
    allowed, asked = [], 0
    try:
        for path, operations in main.app.openapi()["paths"].items():
            if path in BANK_API or path.startswith(("/integration/", "/internal/", "/health", "/esign/public/", "/access-requests")):
                continue
            url = re.sub(r"\{(\w+)\}", lambda m: "PLR" if m[1] == "code" else str(uuid.uuid4()), path)
            for method in {"post", "put", "patch", "delete"} & set(operations):
                r = api("sam").delete(url) if method == "delete" else getattr(api("sam"), method)(url, json={})
                asked += 1
                if not (r.status_code == 403 and "You only look" in r.text):
                    allowed.append(path)
    finally:
        full_bank.department("staff", ["inst:settings"], sam="works")
    assert asked > 110
    assert sorted(set(allowed)) == [
        "/approval-engine/doa-rules/simulate", "/institution/client-tiers/preview", "/institution/departments/check", "/institution/work/preview",
        "/marketplace/quote", "/notifications/emails", "/notifications/mark-all-read", "/notifications/{notification_id}/mark-read", "/v1/autobid/rules/preview"]


def test_every_read_answers(full_bank: Any, api: Any) -> None:
    reads = _reads()
    assert len(reads) > 80, "the route list came out short"
    key = _live_key(api, scopes=sorted(SCOPE_KEYS))["raw_key"]
    broken, opened = [], 0
    for path, query in reads:
        url = re.sub(r"\{(\w+)\}", lambda m: "PLR" if m[1] == "code" else str(uuid.uuid4()), path)
        callers = {"a key": api(key=key)} if path in BANK_API else {w: api(w) for w in ("ann", "sam")}
        for who, caller in callers.items():
            r = caller.get(url, params=query)
            # 409: an answer too ("Your bank isn't licensed for this product").
            fine = {200, 409} if "{" not in path and who != "sam" else {200, 403, 404, 409}
            opened += r.status_code == 200
            if r.status_code not in fine:
                broken.append(f"{who}: GET {path} -> {r.status_code} {r.text[:200]}")
    assert not broken, "\n".join(broken)
    assert opened > 100
