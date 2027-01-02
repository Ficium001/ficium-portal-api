"""Changes made in the portal, on a real database: each asks exactly once, and work that goes on
after a save still has its rights. Fakes hid both faults (Dec 2026)."""
# ruff: noqa: E501
from __future__ import annotations

import hashlib
import io
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.api import esign
from app.core import db
from app.core.realms import FLOOR
from tests.test_every_screen_db import full_bank  # noqa: F401

POLICY = {**FLOOR.to_dict(), "password_min_length": 14, "require_special": True}


# ── a session's rights ───────────────────────────────────────────────────────

def test_every_transaction_of_a_session_has_its_role_and_the_login_has_none(bank: Any, api: Any) -> None:
    banks = "SELECT id::text FROM institution.institution"
    with db.tenant_session({"sub": bank.uid["ann"], "role": "authenticated"}) as s:
        for end in (s.commit, s.rollback, s.commit):
            assert s.execute(text("SELECT current_user")).scalar() == "authenticated"
            assert s.execute(text(banks)).scalars().all() == [bank.a], "her own bank and no other"
            end()
        with pytest.raises(DBAPIError), s.begin_nested():
            s.execute(text("SELECT nothing FROM institution.institution"))
        assert s.execute(text(banks)).scalars().all() == [bank.a]
    with db.service_session() as s:
        for _ in range(2):
            assert s.execute(text("SELECT current_user")).scalar() == "portal_service"
            assert set(s.execute(text(banks)).scalars()) == {bank.a, bank.b}
            s.commit()
    with db._engines[1].connect() as raw:       # the same connections, without a session's role
        assert raw.execute(text("SELECT current_user")).scalar() == "portal_api"
        with pytest.raises(DBAPIError):
            raw.execute(text(banks))


# ── one change, one request ──────────────────────────────────────────────────

def test_a_change_asks_once_however_many_requests_there_are(full_bank: Any, api: Any) -> None:  # noqa: F811
    b, ann = full_bank, api("ann")
    b.q("UPDATE institution.institution SET keycloak_realm = 'bank-first', portal_slug = 'first' WHERE id = %s", b.a)
    sam = b.q("SELECT id::text FROM institution.member WHERE auth_user_id = %s", b.uid["sam"])
    category = b.q("INSERT INTO institution.benefit_cat (code, label) VALUES ('gift', 'Gift') RETURNING id::text")
    changes = [
        ("put", f"/institution/product-limits/{b.product}", {"min_rate": 0.05}, 1),
        ("put", "/institution/reference-rates/PLR", {"label": "Prime", "rate_pct": 7.5}, 1),
        ("put", "/institution/security", POLICY, 1),
        ("post", "/benefits", {"cat_id": category, "title": "Free transfer"}, 1),
        ("patch", f"/members/{sam}", {"full_name": "Sam B", "email": "sam.b@bank.test"}, 2),
        ("post", f"/members/{sam}/deactivate", {}, 1),
    ]
    waiting = "SELECT count(*) FROM governance.action WHERE institution_id = %s"
    for n, (method, path, body, asks) in enumerate(changes):
        before = b.q(waiting, b.a)
        r = getattr(ann, method)(path, json=body)
        assert r.status_code == 200, f"{path}: {r.text}"
        assert r.json()["status"] == "pending_approval"
        assert b.q(waiting, b.a) == before + asks, f"{path} with {before} earlier requests"
        assert before >= n
    assert b.q("SELECT count(*) FROM governance.action WHERE institution_id = %s", b.b) == 0


def test_the_standard_offer_setup_installs_with_one_choice(full_bank: Any, api: Any, monkeypatch: Any) -> None:  # noqa: F811
    from app.api.doc_templates import router as templates

    monkeypatch.setattr(templates, "run_async", lambda *_a, **_k: None)      # no file storage here
    b, url = full_bank, "/institution/offer-setup/install"
    b.department("credit", ["inst:pipeline"], sam="works")
    assert api("ann").get("/institution/offer-setup/status").json()["credit_departments"] == [], "nobody there decides yet"
    for body in ({}, {"credit_department": "credit"}):
        r = api("ann").post(url, json=body)
        assert r.status_code == 422 and "department that decides on credit" in r.text
    b.department("credit", ["inst:pipeline"], sam="checks")
    assert api("ann").get("/institution/offer-setup/status").json()["credit_departments"] == [{"key": "credit", "name": "Credit"}]
    r = api("ann").post(url, json={"credit_department": "credit"})
    assert r.status_code == 200, r.text
    assert b.rows("SELECT s.department_key, s.department_role FROM institution.approval_stage_def s JOIN institution.approval_template t ON t.id = s.template_id "
                  "WHERE t.institution_id = %s AND t.name = 'Credit approval (standard)'", b.a) == [["credit", "checks"]]
    assert b.q("SELECT count(*) FROM institution.doa_rule WHERE institution_id = %s", b.a) == 1
    assert b.q("SELECT count(*) FROM institution.doc_template WHERE institution_id = %s", b.a) == 1


# ── signing ──────────────────────────────────────────────────────────────────

def _pdf() -> bytes:
    from reportlab.pdfgen import canvas
    out = io.BytesIO()
    page = canvas.Canvas(out)
    page.drawString(72, 720, "Offer letter")
    page.save()
    return out.getvalue()


def test_the_last_signature_seals_the_document(bank: Any, api: Any, monkeypatch: Any) -> None:
    from pypdf import PdfReader

    files = {"esign/offer.pdf": _pdf()}

    async def download(path: str) -> bytes:
        return files[path]

    async def upload(path: str, data: bytes, _type: str) -> None:
        files[path] = data

    monkeypatch.setattr(esign, "_storage_download", download)
    monkeypatch.setattr(esign, "_storage_upload", upload)
    monkeypatch.setattr(esign.settings, "trust_cf_connecting_ip", True)
    digest = hashlib.sha256(files["esign/offer.pdf"]).hexdigest()
    envelope = bank.q("INSERT INTO institution.esign_envelope (institution_id, entity_type, entity_id, title, document_path, document_sha256, status, expires_at, created_by) "
                      "VALUES (%s, 'offer_letter', %s, 'Offer', 'esign/offer.pdf', %s, 'sent', now() + interval '1 day', %s) RETURNING id::text",
                      bank.a, str(uuid.uuid4()), digest, bank.uid["ann"])
    links = []
    for order, party in enumerate(("borrower", "institution"), 1):
        link, hashed = esign._new_token()
        bank.q("INSERT INTO institution.esign_signer (envelope_id, party, sign_order, display_name, email, token_sha256, otp_verified_at) "
               "VALUES (%s, %s, %s, %s, 'x@y.test', %s, now())", envelope, party, order, party, hashed)
        links.append(link)
    # Each signs from their own address: Cloudflare names it, the connection is only the tunnel.
    where = [{"cf-connecting-ip": "102.119.0.7"}, {"cf-connecting-ip": "41.212.200.9"}]
    first = api().post(f"/esign/public/{links[0]}/sign", headers=where[0])
    assert first.json() == {"envelope_status": "partially_signed"}, first.text
    last = api().post(f"/esign/public/{links[1]}/sign", headers=where[1])
    assert last.json() == {"envelope_status": "completed"}, last.text

    path, sealed = bank.q("SELECT sealed_path, sealed_sha256 FROM institution.esign_envelope WHERE id = %s", envelope)
    assert hashlib.sha256(files[path]).hexdigest() == sealed
    certificate = PdfReader(io.BytesIO(files[path])).pages[-1].extract_text()
    assert "102.119.0.7" in certificate and "41.212.200.9" in certificate, "who signed from where"
    assert bank.rows("SELECT event FROM institution.esign_event WHERE envelope_id = %s ORDER BY id", envelope) == [["signed"], ["countersigned"], ["sealed"]]
