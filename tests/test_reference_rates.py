"""Reference rates (db/108) through the API: four-eyes only, readable for the
checker, and every live rule the change would push outside product limits named."""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")

from app.deps import current_claims, tenant_conn  # noqa: E402
from app.main import app  # noqa: E402

INST = "31b3ee32-2864-4875-8920-cc5f27240971"
RULE = {
    "name": "Personal grid",
    "predicate": {"field": "product", "op": "eq", "value": "personal_loan"},
    "action": {
        "reference": {"code": "PLR"},
        "grid": {"amount_bands": [0], "term_bands": [0], "rates": {"A": [[2.0]]}},
        "rate_type": "fixed", "amount": {"mode": "requested"}, "term": {"mode": "requested"},
        "rate_valid_days": 14,
    },
}


class _R:
    def __init__(self, rows: list[Any] | None = None, scalar: Any = None) -> None:
        self.rows, self._scalar = rows or [], scalar

    def mappings(self) -> _R:
        return self

    def all(self) -> list[Any]:
        return self.rows

    def first(self) -> Any:
        return self.rows[0] if self.rows else None

    def scalar(self) -> Any:
        return self._scalar

    def fetchone(self) -> Any:
        from types import SimpleNamespace
        return SimpleNamespace(**self.rows[0]) if self.rows else None


class S:
    """One fake connection for both the tenant session and the service session."""

    def __init__(self, current: dict | None, rules: list[dict], max_rate: float) -> None:
        self.current, self.rules, self.max_rate = current, rules, max_rate
        self.sql: list[str] = []
        self.params: list[Any] = []
        self.committed = False

    def execute(self, stmt: Any, params: Any = None) -> _R:
        q = str(stmt)
        self.sql.append(q)
        self.params.append(params)
        if "FROM institution.reference_rate\n" in q and "WHERE institution_id" in q:
            if "is_active" in q and "SELECT code, rate_pct" in q:
                return _R([("PLR", 6.0)])
            return _R([self.current] if self.current else [])
        if "FROM autobid.rule ar" in q:
            return _R(self.rules)
        if "product_id_for_app_type" in q:
            return _R(scalar="prod-1")
        if "bid_limit_problem" in q:
            over = params["rate"] > self.max_rate
            msg = f"rate above the maximum of {self.max_rate * 100:g} %"
            return _R(scalar=msg if over else None)
        if "submit_for_approval" in q or "FROM governance.action" in q:
            return _R([{"id": "act-1", "status": "pending", "control": "four_eyes"}])
        return _R()

    def commit(self) -> None:
        self.committed = True


@contextmanager
def client(role: str, s: S):
    async def claims() -> dict:
        return {"sub": "u1", "institution_id": INST, "user_role": role, "email": "a@b.mu"}

    @contextmanager
    def svc():
        yield s

    app.dependency_overrides[current_claims] = claims
    app.dependency_overrides[tenant_conn] = lambda: s
    try:
        with patch("app.api.reference_rates.service_session", svc):
            yield TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.clear()


def _payload(s: S) -> dict:
    return json.loads(next(p for q, p in zip(s.sql, s.params, strict=True)
                           if "submit_for_approval" in q)["p"])


def test_needs_admin() -> None:
    s = S(None, [], 0.14)
    with client("maker", s) as c:
        r = c.put("/institution/reference-rates/PLR", json={"label": "Prime", "rate_pct": 6})
    assert r.status_code == 403 and not s.committed


def test_bad_code_refused() -> None:
    s = S(None, [], 0.14)
    with client("institution_admin", s) as c:
        r = c.put("/institution/reference-rates/plr rate", json={"label": "Prime", "rate_pct": 6})
    assert r.status_code == 422 and not s.committed


def test_change_goes_through_four_eyes_with_readable_lines() -> None:
    s = S({"id": "11111111-1111-4111-8111-111111111111", "label": "Prime", "rate_pct": 6.0,
           "is_active": True}, [RULE], 0.14)
    with client("institution_admin", s) as c:
        r = c.put("/institution/reference-rates/PLR", json={"label": "Prime", "rate_pct": 6.5})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending_approval" and r.json()["impact"] == []
    assert not any(q.lstrip().upper().startswith(("UPDATE", "INSERT")) for q in s.sql)
    p = _payload(s)
    assert p["reference_rate"] == {"code": "PLR", "label": "Prime", "rate_pct": "6.5",
                                   "is_active": True}
    assert p["rate"] == "6.5 % (was 6 %)"
    assert p["impact"].startswith("No active autobid rule") and s.committed


def test_change_names_rules_pushed_outside_limits() -> None:
    s = S(None, [RULE], 0.10)
    with client("institution_admin", s) as c:
        r = c.put("/institution/reference-rates/PLR", json={"label": "Prime", "rate_pct": 9})
    assert r.status_code == 200, r.text
    # 9 + 2 margin = 11 % > 10 % maximum
    assert r.json()["impact"] == ["Personal grid: rate above the maximum of 10 %"]
    assert "Personal grid" in _payload(s)["impact"]


def test_switching_off_names_rules_left_unpriced() -> None:
    s = S(None, [RULE], 0.14)
    with client("institution_admin", s) as c:
        r = c.put("/institution/reference-rates/PLR",
                  json={"label": "Prime", "rate_pct": 6, "is_active": False})
    assert r.json()["impact"] == ["Personal grid: can't price without PLR"]
