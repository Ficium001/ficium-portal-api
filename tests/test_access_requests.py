"""Institution applications (/access-requests): a record only, straight to staff (db/085).

Applying must never create an institution, a login or a member; must answer the
same whatever the email's history (no enumeration); and goes to Ficium staff as
'submitted' with no confirmation email to the applicant.
"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.api import access_requests as ar
from app.core.config import settings
from app.core.mail import EmailNotSent
from app.core.ratelimit import limiter
from app.main import app

GOOD = {
    "institution_name": "ZZ Bank", "institution_type": "commercial_bank", "country": "mu",
    "contact_name": "Ada Lovelace", "contact_email": " Ada@ZZBank.mu ",
    "second_admin_name": "Grace Hopper", "second_admin_email": "Grace@ZZBank.mu",
    "regulator": "bom", "website": "https://zzbank.mu",
}
REGULATORS = [{"code": "BOM", "name": "Bank of Mauritius", "country": "MU"},
              {"code": "FSC", "name": "Financial Services Commission", "country": "MU"}]


class Svc:
    def __init__(self, open_row: Any = None, verify_hash: str | None = None) -> None:
        self.open_row = open_row
        self.verify_hash = verify_hash
        self.sql: list[tuple[str, dict[str, Any]]] = []

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
        q, p = " ".join(str(stmt).split()), params or {}
        self.sql.append((q, p))
        row = None
        if q.startswith("SELECT 1 FROM catalog.regulator"):
            row = SimpleNamespace(x=1) if p.get("c") in {r["code"] for r in REGULATORS} else None
        elif q.startswith("SELECT code, name, country FROM catalog.regulator"):
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: REGULATORS))
        elif q.startswith("SELECT 1 FROM institution.access_request"):
            row = self.open_row
        elif q.startswith("INSERT INTO institution.access_request"):
            row = SimpleNamespace(reference="AB12CD34EF")
        elif "SET status = 'submitted'" in q:
            row = (SimpleNamespace(id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                                   reference="AB12CD34EF", institution_name="ZZ Bank")
                   if p.get("h") == self.verify_hash else None)
        return SimpleNamespace(fetchone=lambda: row)

    def writes(self) -> list[str]:
        return [q.split(" (")[0].split(" SET")[0] for q, _ in self.sql
                if q.startswith(("INSERT", "UPDATE", "DELETE"))]


@pytest.fixture(autouse=True)
def _reset_limits() -> Any:
    limiter.reset()
    yield
    limiter.reset()


def _call(
    svc: Svc, path: str, body: dict[str, Any], mail: AsyncMock | None = None,
) -> tuple[Any, AsyncMock]:
    mail = mail or AsyncMock()

    @contextmanager
    def _session():  # noqa: ANN202
        yield svc

    with patch.object(ar, "service_session", _session), patch.object(ar, "send_email", mail):
        r = TestClient(app, raise_server_exceptions=False).post(path, json=body)
    return r, mail


def test_new_application_goes_straight_to_staff_and_creates_nothing_else() -> None:
    svc = Svc()
    r, mail = _call(svc, "/access-requests", GOOD)
    assert r.status_code == 202 and r.json() == ar.RECEIVED
    assert svc.writes() == ["INSERT INTO institution.access_request", "INSERT INTO audit.event"]
    assert not any("institution.institution" in q or "auth_portal" in q or "institution.member" in q
                   for q, _ in svc.sql)
    q, ins = next((q, p) for q, p in svc.sql
                  if q.startswith("INSERT INTO institution.access_request"))
    assert "'submitted'" in q and "verify_token_hash" not in q
    assert ins["email"] == "ada@zzbank.mu" and ins["country"] == "MU"
    assert ins["a2email"] == "grace@zzbank.mu"
    audit_q, audit = next((q, p) for q, p in svc.sql if q.startswith("INSERT INTO audit.event"))
    assert "'public'" in audit_q and audit["action"] == "access_request.submitted"
    assert mail.await_count == 0            # nothing is emailed to the applicant


def test_staff_are_notified_when_an_address_is_configured() -> None:
    with patch.object(settings, "access_request_notify_email", "ops@ficium.test"):
        _, mail = _call(Svc(), "/access-requests", GOOD)
    assert mail.await_args.args[0] == "ops@ficium.test"
    assert "AB12CD34EF" in mail.await_args.args[1]


def test_the_second_administrator_is_optional() -> None:
    svc = Svc()
    body = {k: v for k, v in GOOD.items() if not k.startswith("second_admin")}
    r, _ = _call(svc, "/access-requests", body)
    assert r.status_code == 202
    ins = next(p for q, p in svc.sql if q.startswith("INSERT INTO institution.access_request"))
    assert ins["a2name"] is None and ins["a2email"] is None


@pytest.mark.parametrize("over", [{"second_admin_email": ""}, {"second_admin_name": ""}])
def test_a_half_given_second_administrator_is_refused(over: dict[str, str]) -> None:
    svc = Svc()
    r, _ = _call(svc, "/access-requests", {**GOOD, **over})
    assert r.status_code == 422 and svc.sql == []


def test_honeypot_gets_the_same_answer_and_nothing_happens() -> None:
    svc = Svc()
    r, mail = _call(svc, "/access-requests", {**GOOD, "company_fax": "+230 000"})
    assert r.status_code == 202 and r.json() == ar.RECEIVED
    assert svc.sql == [] and mail.await_count == 0


@pytest.mark.parametrize("status", ["unverified", "submitted", "in_review", "approved"])
def test_an_open_application_for_the_same_email_gets_the_same_answer_and_no_new_row(
    status: str,
) -> None:
    svc = Svc(open_row=SimpleNamespace(status=status))
    r, mail = _call(svc, "/access-requests", GOOD)
    assert r.status_code == 202 and r.json() == ar.RECEIVED
    assert svc.writes() == [] and mail.await_count == 0


def test_a_staff_mail_failure_does_not_change_the_answer() -> None:
    with patch.object(settings, "access_request_notify_email", "ops@ficium.test"):
        r, _ = _call(Svc(), "/access-requests", GOOD,
                     mail=AsyncMock(side_effect=EmailNotSent("down")))
    assert r.status_code == 202 and r.json() == ar.RECEIVED


@pytest.mark.parametrize("field,value", [
    ("contact_email", "not-an-email"),
    ("second_admin_email", "not-an-email"),
    ("second_admin_email", "ada@zzbank.mu"),      # same person as the first admin
    ("second_admin_name", "G"),
    ("institution_type", "casino"),
    ("website", "zzbank.mu"),
    ("institution_name", " "),
    ("country", "M1"),
])
def test_invalid_fields_rejected_before_any_write(field: str, value: str) -> None:
    svc = Svc()
    r, mail = _call(svc, "/access-requests", {**GOOD, field: value})
    assert r.status_code == 422 and svc.sql == [] and mail.await_count == 0


def test_rate_limited_per_ip() -> None:
    codes = [_call(Svc(), "/access-requests", GOOD)[0].status_code for _ in range(6)]
    assert codes[:5] == [202] * 5 and codes[5] == 429


def test_the_link_confirms_once_and_returns_a_reference() -> None:
    token = "t" * 43
    svc = Svc(verify_hash=hashlib.sha256(token.encode()).hexdigest())
    r, _ = _call(svc, "/access-requests/verify", {"token": token})
    assert r.status_code == 200
    assert r.json() == {
        "status": "submitted", "reference": "AB12CD34EF", "institution_name": "ZZ Bank",
    }
    upd = next(q for q, _ in svc.sql if q.startswith("UPDATE"))
    assert "status = 'unverified'" in upd and "verify_expires_at > now()" in upd
    assert "verify_token_hash = NULL" in upd


def test_a_wrong_or_used_link_is_refused() -> None:
    svc = Svc(verify_hash="something-else")
    r, _ = _call(svc, "/access-requests/verify", {"token": "u" * 43})
    assert r.status_code == 400 and "expired" in r.json()["detail"]
    assert not any(q.startswith("INSERT INTO audit.event") for q, _ in svc.sql)


@pytest.mark.parametrize("path", ["/access-requests", "/access-requests/verify"])
def test_the_public_endpoints_grant_no_browser_origin_of_their_own(path: str) -> None:
    """The public site reaches these through its own same-origin proxy (the borrower API's
    /api/institution-apply), so the browser never calls this API cross-origin and no origin is
    allowed beyond the portal's."""
    c = TestClient(app, raise_server_exceptions=False)
    pre = c.options(path, headers={"Origin": "https://site.example",
                                   "Access-Control-Request-Method": "POST"})
    post = c.post(path, json={}, headers={"Origin": "https://site.example"})
    assert "access-control-allow-origin" not in pre.headers
    assert "access-control-allow-origin" not in post.headers


# ── Regulator picklist (db/097) ───────────────────────────────────────────────

def _insert_params(svc: Svc) -> dict[str, Any]:
    return next(p for q, p in svc.sql if q.startswith("INSERT INTO institution.access_request"))


def test_regulator_is_stored_as_its_catalog_code() -> None:
    svc = Svc()
    r, _ = _call(svc, "/access-requests", GOOD)
    assert r.status_code == 202, r.text
    assert _insert_params(svc)["regulator"] == "BOM"


def test_regulator_may_be_left_out() -> None:
    svc = Svc()
    r, _ = _call(svc, "/access-requests", {**GOOD, "regulator": "  "})
    assert r.status_code == 202 and _insert_params(svc)["regulator"] is None


@pytest.mark.parametrize("value", ["Bank of Mauritius", "B0M", "X"])
def test_free_text_regulator_is_refused(value: str) -> None:
    r, _ = _call(Svc(), "/access-requests", {**GOOD, "regulator": value})
    assert r.status_code == 422


def test_unknown_regulator_code_is_refused_not_silently_dropped() -> None:
    # The FK would raise IntegrityError, which this endpoint answers as "received" (duplicate
    # race). The explicit check makes it a clear 422 and nothing is written.
    svc = Svc()
    r, _ = _call(svc, "/access-requests", {**GOOD, "regulator": "ZZZ"})
    assert r.status_code == 422 and "regulator" in r.text
    assert svc.writes() == []


def test_regulator_picklist_is_public_and_cacheable() -> None:
    svc = Svc()

    @contextmanager
    def _session():  # noqa: ANN202
        yield svc

    with patch.object(ar, "service_session", _session):
        r = TestClient(app).get("/access-requests/regulators")
    assert r.status_code == 200 and r.json() == REGULATORS
    assert "max-age=3600" in r.headers["cache-control"]
