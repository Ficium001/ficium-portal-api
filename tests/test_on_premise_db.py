# ruff: noqa: E501  (SQL and sentences)
"""An on-premise bank, from connecting its database to a closed account (ADR 0010).

Everything is real except the client's app and the mail: the whole API on a real portal database, and the real
connector on a second database that stands at the bank. The question asked at the end is the one that matters:
is anything about the client in Ficium's database? The answer is read from every column of every table.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import ficium_contract as fc
import psycopg2
import pytest
from docx import Document
from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool
from pypdf import PdfReader

from app import deps, main
from app.api import esign, internal_admin
from app.api.doc_templates import merge_engine
from app.api.doc_templates import router as letters
from app.api.doc_templates.starter import build_starter_docx
from app.core import bank_alerts, db, sealed, webhooks
from app.core.config import settings
from app.core.onprem import connectors, files, filling, keep, queue, refs, upkeep
from app.core.scopes import SCOPE_KEYS
from app.core.ssrf import Target
from tests.bank_cell import Receiver
from tests.bank_machine import Keys, LinkError, Machine, link, worker
from tests.test_api_keys_db import _live_key

SIGN_KEY = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVphYmNkZWY="
B2I, ACCEPT = "b2i-test-key", "accept-test-key"
CLIENT = {"full_name": "Zéphyrine Quarkbottom", "email": "zephyrine@quarkbottom.example", "phone": "+230 5987 6543",
          "address": "77 Quarkbottom Lane, Curepipe", "date_of_birth": "1987-03-29", "document_number": "Q2903870042424"}


@pytest.fixture(scope="module")
def machine(tmp_path_factory: pytest.TempPathFactory) -> Machine:
    return Machine(tmp_path_factory.mktemp("bank"))


@pytest.fixture()
def site(bank: Any, api: Any, machine: Machine, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Bank A is on-premise and has every module. Its connector is enrolled and approved, and runs."""
    monkeypatch.setattr(settings, "connector_signing_key", SIGN_KEY)
    monkeypatch.setattr(settings, "integration_public_base_url", "https://api.ficium.test")
    monkeypatch.setattr(settings, "integration_b2i_verify_keys", B2I)
    monkeypatch.setattr(settings, "integration_acceptance_enabled", True)
    monkeypatch.setattr(settings, "integration_acceptance_verify_keys", ACCEPT)
    monkeypatch.setattr(settings, "integration_documents_enabled", True)
    monkeypatch.setattr(deps, "_modules_cache", {})
    monkeypatch.setattr(keep, "_known", {})
    if not bank.q("SELECT count(*) FROM institution.connector"):
        _set_up(bank)
        _connect(api, machine)
    machine.start(api.client)
    _until(lambda: bank.q("SELECT last_seen_at > now() - interval '30 seconds' FROM institution.connector WHERE status = 'active'"))
    yield api
    machine.stop()


def _until(true: Any, seconds: float = 15) -> Any:
    end = time.monotonic() + seconds
    while not (found := true()):
        assert time.monotonic() < end, "this never became true"
        time.sleep(0.05)
    return found


def _set_up(bank: Any) -> None:
    bank.q("UPDATE institution.institution SET deployment_model = 'on_prem' WHERE id = %s", bank.a)
    bank.q("UPDATE catalog.product SET code = 'home_loan', label = 'Home loan', pricing = 'instalment_loan' WHERE id = %s", bank.product)
    bank.q("INSERT INTO entitlements.institution_entitlement (institution_id, module_code) SELECT %s, module_code FROM entitlements.module", bank.a)
    bank.q("UPDATE institution.system_group SET module_permissions = '{*,inst:esign}' WHERE slug = 'institution_admin'")
    bank.q("INSERT INTO billing.commission_rule (institution_id, rate, effective_from, reason, command_id, set_by, approved_by) "
           "VALUES (%s, 0.005, current_date - 1, 'On-premise test rate', gen_random_uuid(), gen_random_uuid(), gen_random_uuid())", bank.a)
    bank.q("INSERT INTO catalog.market_rule (country, status, disclosure) VALUES ('MU', 'live', 'bank_choice') ON CONFLICT (country) DO UPDATE SET status = 'live'")
    # A product that is switched on gets its workflow.
    bank.q("UPDATE institution.product_config SET enabled = false")
    bank.q("UPDATE institution.product_config SET enabled = true")


def _connect(api: Any, machine: Machine) -> None:
    code = api("ann").post("/on-premise/code").json()["code"]
    machine.enrol(api.client, code)
    [waiting] = [a for a in api("bob").get("/approvals/pending").json() if a["action_category"] == "connector.approve"]
    assert machine.keys.fingerprint in json.dumps(waiting)
    assert api("bob").post(f"/approvals/{waiting['id']}/approve", json={}).status_code == 200


# ── The client's app ─────────────────────────────────────────────────────────

def _signed(api: Any, method: str, path: str, body: Any, key: str = ACCEPT, **headers: str) -> Any:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return api.client.request(method, path, content=raw, headers={
        fc.SIGNATURE_HEADER: fc.sign(raw, key.encode()), "Content-Type": "application/json", **headers})


def _asks(api: Any, **data: Any) -> dict[str, Any]:
    """A client publishes a request."""
    e = json.load(open("tests/fixtures/request-published.json"))
    now = datetime.now(UTC)
    rid = str(uuid.uuid4())
    e |= {"id": f"evt_{uuid.uuid4().hex[:16]}", "aggregate_id": rid, "occurred_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    e["data"] |= {"request_id": rid, "anon_borrower_id": str(uuid.uuid4()), "created_at": e["occurred_at"],
                  "decision_deadline": (now + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ"), **data}
    r = _signed(api, "POST", "/integration/v1/events", e, B2I)
    assert r.status_code == 200, r.text
    return e["data"]


def _accepts(api: Any, asked: dict[str, Any], bid: str, status: int = 200, client: dict[str, str] | None = None) -> dict[str, Any]:
    r = _signed(api, "POST", "/integration/v1/acceptances", {
        "bid_id": bid, "request_id": asked["request_id"], "anon_borrower_id": asked["anon_borrower_id"],
        "consent_ref": "consent_1", "released_identity": client or CLIENT}, **{"Idempotency-Key": f"idem-{bid}"})
    assert r.status_code == status, r.text
    return r.json()


def _ok(r: Any, *codes: int) -> Any:
    assert r.status_code in (codes or (200, 201)), f"{r.request.method} {r.request.url}: {r.status_code} {r.text}"
    return r.json()


MAILS: list[tuple[str, str, str]] = []


@pytest.fixture(autouse=True)
def _outside(monkeypatch: pytest.MonkeyPatch) -> None:
    """The mail and LibreOffice are not here. Ficium's file storage is not either, so any use of it fails: only the
    bank's letter template is kept there."""
    async def mail(to: str, subject: str, html: str) -> None:
        MAILS.append((to, subject, html))

    def to_pdf(docx: Path, folder: Path, timeout_s: int = 60) -> Path:
        from reportlab.pdfgen import canvas
        out = folder / (docx.stem + ".pdf")
        page = canvas.Canvas(str(out))
        for n, line in enumerate(x for p in Document(str(docx)).paragraphs for x in p.text.splitlines()):
            page.drawString(40, 800 - 14 * n, line)
        page.save()
        return out

    real = letters._storage_download

    async def download(path: str) -> bytes:
        return build_starter_docx() if path == "the-template" else await real(path)

    monkeypatch.setattr(esign, "_send_email", mail)
    monkeypatch.setenv("ESIGN_OTP_PEPPER", "test-pepper-0123456789abcdef")
    monkeypatch.setattr(merge_engine, "convert_to_pdf", to_pdf)
    monkeypatch.setattr(letters, "_storage_download", download)


@pytest.fixture()
def key(site: Any) -> Any:
    return site(key=_live_key(site, scopes=sorted(SCOPE_KEYS))["raw_key"])


def _bid(site: Any, key: Any, asked: dict[str, Any]) -> str:
    """The bank's system bids, a colleague approves."""
    sent = _ok(key.post("/v1/bids", json={"request_id": asked["request_id"], "rate": 0.0825, "rate_type": "fixed",
                                          "amount_offered": 3000000, "term_months": 240}), 202)
    _ok(site("bob").post(f"/approvals/{sent['action_id']}/approve", json={}))
    [mine] = [b for b in _ok(key.get("/v1/bids?status=submitted"))["bids"] if b["request_id"] == asked["request_id"]]
    return mine["id"]


# ── What is where ────────────────────────────────────────────────────────────

def _everything(bank: Any) -> str:
    """Every value in every column of Ficium's database, as text."""
    out = []
    for schema, table in bank.rows("SELECT schemaname, tablename FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema')"):
        out += [f"{schema}.{table}: {r[0]}" for r in bank.rows(f'SELECT to_jsonb(t)::text FROM "{schema}"."{table}" t')]
    return "\n".join(out)


def _found_at_ficium(bank: Any, words: list[str]) -> list[str]:
    """Where one of these stands in Ficium's database, in the open or inside bytes."""
    everything = _everything(bank)
    lines = everything.lower().split("\n")
    return [line[:300] for line in lines for w in words
            if w.lower() in line or w.lower() in line.encode().decode("unicode_escape", "ignore") or w.encode().hex() in line]


def test_connecting_a_database(bank: Any, machine: Machine, site: Any) -> None:
    assert _ok(site("ann").get("/on-premise"))["latest_version"] == connectors.LATEST
    said = site("ann").get("/on-premise").json()
    assert said["on_premise"] is True
    [c] = said["connectors"]
    assert (c["status"], c["online"], c["waiting"], c["refused"]) == ("active", True, 0, 0)
    assert (c["requested_by"], c["approved_by"]) == ("Ann", "Bob")
    tested = site("ann").post("/on-premise/test").json()
    assert tested["ok"] is True, tested


def test_a_deal_from_the_request_to_the_closed_account(bank: Any, machine: Machine, site: Any, key: Any) -> None:
    asked = _asks(site)
    bid = _bid(site, key, asked)
    deal = _accepts(site, asked, bid)["pipeline_id"]

    # Ficium holds references; the bank holds the client; the bank's staff and systems see the client.
    row = bank.q("SELECT full_name, email, phone, address, date_of_birth, document_number, bank_record FROM marketplace.bid_acceptance WHERE bid_id = %s", bid)
    assert all(v is None or str(v).startswith("[[bank:client:") for v in row[:6]), row
    [at_bank] = _until(lambda: machine.rows("client"))
    assert {k: str(at_bank[k])[:len(v)] for k, v in CLIENT.items()} == CLIENT
    assert at_bank["deal_id"] == deal and at_bank["bid_id"] == bid
    seen = _ok(site("ann").get(f"/pipelines/{deal}"))
    assert (seen["borrower_name"], seen["borrower_email"], seen["borrower_address"]) == (CLIENT["full_name"], CLIENT["email"], CLIENT["address"])
    revealed = _ok(site("ann").get(f"/marketplace/bids/{bid}/reveal"))
    assert {k: revealed[k] for k in CLIENT} == CLIENT
    by_system = _ok(key.get(f"/v1/bids/{bid}/client"))
    assert {k: by_system[k] for k in CLIENT} == CLIENT

    # Its lists and approvals too, and only this bank's.
    [listed] = [d for d in _ok(site("ann").get("/tasks/people")) if d["name"] == "Ann"]
    assert site("zoe").get(f"/pipelines/{deal}").status_code in (403, 404)
    assert site("zoe").get(f"/marketplace/bids/{bid}/reveal").status_code == 404

    _documents(bank, machine, site, asked, deal)
    _staff_words(bank, site, deal, listed["id"])
    _credit(bank, site, key, deal)
    _letter_and_signatures(bank, machine, site, deal)
    _to_the_end(bank, machine, site, key, deal)

    # The one question: is anything of the client at Ficium?
    _until(lambda: site("ann").get("/on-premise").json()["connectors"][0]["waiting"] == 0)
    assert _found_at_ficium(bank, ["quarkbottom", "5987 6543", "Q2903870042424", "1987-03-29", "LN-QB-77", "CR-QB-1"]) == []
    assert _found_at_ficium(bank, ["page 2 is missing"]), "the search does find what is there: this was written to the client"


PDF = b"%PDF-1.4 payslip of Z. Quarkbottom"


def _path(url: str) -> str:
    assert url.startswith("https://api.ficium.test/bank-files/"), url
    return url.removeprefix("https://api.ficium.test")


def _documents(bank: Any, machine: Machine, site: Any, asked: dict[str, Any], deal: str) -> None:
    papers = _ok(site("ann").get(f"/pipelines/{deal}/documents"))
    first, second, third = [p for p in papers if p["provided_by"] == "borrower"][:3]

    # Uploaded in the portal by the bank's staff.
    at = f"/pipelines/{deal}/documents/{first['id']}"
    name = "Payslip Zéphyrine Quarkbottom.pdf"
    slot = _ok(site("ann").post(f"{at}/upload-url", json={"file_name": name, "mime_type": "application/pdf", "file_size": len(PDF)}))
    assert slot["storage_path"].startswith(f"onprem/{bank.a}/deals/{deal}/")
    put = site.client.put(_path(slot["upload_url"]), content=PDF, headers={"Content-Type": "application/pdf"})
    assert put.status_code == 200, put.text
    assert site.client.put(_path(slot["upload_url"]), content=b"%PDF-another").status_code == 409, "a ticket works once"
    assert site.client.get(_path(slot["upload_url"])).status_code == 404, "and in one direction"
    file = {"storage_path": slot["storage_path"], "file_name": name, "mime_type": "application/pdf", "file_size": len(PDF)}
    assert _ok(site("ann").post(f"{at}/receive", json=file))["file_name"] == name
    assert _ok(site("bob").post(f"{at}/verify", json={"note": "Same name as on the ID of Ms Quarkbottom"}))["status"] == "verified"
    [shown] = [p for p in _ok(site("ann").get(f"/pipelines/{deal}/documents")) if p["id"] == first["id"]]
    assert (shown["file_name"], shown["review_note"]) == (name, "Same name as on the ID of Ms Quarkbottom")
    opened = site.client.get(_path(_ok(site("ann").get(f"{at}/file"))["url"]))
    assert opened.content == PDF and opened.headers["content-type"] == "application/pdf"
    assert "Quarkbottom" in opened.headers["content-disposition"]
    assert site("zoe").get(f"{at}/file").status_code in (403, 404)

    # Uploaded by the client in the Ficium app, then sent back: that note is for the client.
    body = {"pipeline_id": deal, "anon_borrower_id": asked["anon_borrower_id"], "requirement_id": second["requirement_id"],
            "file_name": "zephyrine quarkbottom ID.pdf", "mime_type": "application/pdf", "size_bytes": len(PDF), "source": "new"}
    made = _signed(site, "POST", "/integration/v1/deal-documents/uploads", body)
    assert made.status_code == 201, made.text
    up = made.json()["upload_id"]
    sent = _signed(site, "PUT", f"/integration/v1/deal-documents/uploads/{up}/content", PDF, **{"Content-Type": "application/pdf"})
    assert sent.status_code == 200, sent.text
    done = _signed(site, "POST", f"/integration/v1/deal-documents/uploads/{up}/complete", {
        "upload_id": up, "pipeline_id": deal, "anon_borrower_id": asked["anon_borrower_id"], "sha256": hashlib.sha256(PDF).hexdigest()})
    assert done.status_code == 200 and "[[" not in done.text, done.text
    [theirs] = [p for p in _ok(site("ann").get(f"/pipelines/{deal}/documents")) if p["id"] == second["id"]]
    assert (theirs["status"], theirs["file_name"]) == ("received", "zephyrine quarkbottom ID.pdf")
    back = _ok(site("ann").post(f"/pipelines/{deal}/documents/{second['id']}/reject", json={"note": "Page 2 is missing."}))
    assert back["review_note"] == "Page 2 is missing."
    told = bank.q("SELECT integration.build_deal_documents_payload(%s)::text", deal)
    assert "Page 2 is missing." in told and "[[" not in told, "what is written to the client reaches them"

    files = {f["file_name"]: f for f in machine.rows("document")}
    assert set(files) == {name, "zephyrine quarkbottom ID.pdf"}
    assert bytes(files[name]["content"]) == PDF and files[name]["deal_id"] == deal


def _staff_words(bank: Any, site: Any, deal: str, ann: str) -> None:
    [task] = _ok(site("ann").post(f"/pipelines/{deal}/tasks", json={"what": "Call Ms Quarkbottom about the title deed", "people": [ann]}))
    assert task["what"] == "Call Ms Quarkbottom about the title deed" and task["borrower_name"] == CLIENT["full_name"]
    assert _ok(site("ann").post(f"/tasks/{task['id']}/done", json={"answer": "Quarkbottom brings it on Monday"}))["answer"] == "Quarkbottom brings it on Monday"
    _advance(bank, site, deal, "Quarkbottom is known to the branch")
    stage = _ok(site("ann").get(f"/pipelines/{deal}"))["stages"][0]
    assert (stage["status"], stage["notes"]) == ("completed", "Quarkbottom is known to the branch")


def _advance(bank: Any, site: Any, deal: str, note: str) -> None:
    """Complete the stage the deal is at: papers in order, a second person where the workflow asks for one."""
    bank.q("UPDATE marketplace.deal_document SET status = 'verified', review_note = NULL WHERE pipeline_id = %s AND status <> 'verified'", deal)
    at = f"/pipelines/{deal}/stages/{_stage(site, deal)['id']}"
    if _ok(site("ann").post(f"{at}/advance", json={"notes": note}))["status"] == "awaiting_approval":
        _ok(site("bob").post(f"{at}/approve", json={}))


def _stage(site: Any, deal: str) -> dict[str, Any]:
    return next(s for s in _ok(site("ann").get(f"/pipelines/{deal}"))["stages"] if s["status"] == "active")


def _credit(bank: Any, site: Any, key: Any, deal: str) -> None:
    while not _stage(site, deal)["approval_route"]:
        _advance(bank, site, deal, "Nothing on Quarkbottom's title")
    said = _ok(site("ann").post(f"/pipelines/{deal}/credit-decision", json={
        "outcome": "approved_with_conditions", "external_reference": "CR-QB-1",
        "conditions": ["Ms Quarkbottom sells the flat in Rose Hill first"]}))
    assert said["external_reference"] == "CR-QB-1" and said["conditions"] == ["Ms Quarkbottom sells the flat in Rose Hill first"]
    papers = _ok(site("ann").get(f"/pipelines/{deal}/documents"))
    [condition] = [p for p in papers if p["is_condition"]]
    assert condition["name"] == "Ms Quarkbottom sells the flat in Rose Hill first"
    assert condition["description"] == "Condition of the credit approval, reference CR-QB-1."
    by_system = _ok(key.get(f"/v1/pipeline/{deal}"))
    assert by_system["credit_decisions"][0]["external_reference"] == "CR-QB-1"
    told = [n["body"] for n in _ok(site("ann").get("/notifications"))]
    assert any("CR-QB-1" in (b or "") for b in told), told


def _pdf(data: bytes) -> str:
    return "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(data)).pages)


def _send_for_signature(site: Any, deal: str) -> tuple[str, list[str]]:
    """The envelope, and where each of the two signs."""
    [template] = _ok(site("ann").get(f"/institution/deals/{deal}/offer-readiness"))["templates"]
    [ann] = [p["id"] for p in _ok(site("ann").get("/tasks/people")) if p["name"] == "Ann"]
    sent = _ok(site("ann").post(f"/institution/deals/{deal}/send-offer", json={"template_id": template["id"], "countersigner_member_id": ann}))
    return sent["envelope_id"], ["/esign/public/" + re.search(r"/sign/(fic_sign_[0-9a-f]+)", mail[2])[1] for mail in MAILS[-2:]]


def _enter_code(site: Any, at: str) -> str:
    """Returns the address the code went to."""
    _ok(site.client.post(f"{at}/otp"))
    to, _, words = MAILS[-1]
    _ok(site.client.post(f"{at}/otp/verify", json={"otp": re.search(r"<strong>(\d{6})</strong>", words)[1]}))
    return to


def _sign(site: Any, at: str) -> tuple[str, str]:
    to = _enter_code(site, at)
    return to, _ok(site.client.post(f"{at}/sign"))["envelope_status"]


def _letter_and_signatures(bank: Any, machine: Machine, site: Any, deal: str) -> None:
    template = bank.q("INSERT INTO institution.doc_template (institution_id, code, name, doc_category, status, current_version) "
                      "VALUES (%s, 'letter', 'Facility letter', 'facility_letter', 'active', 1) RETURNING id::text", bank.a)
    bank.q("INSERT INTO institution.doc_template_version (template_id, institution_id, version_no, storage_path, file_name, mime_type, status) "
           "VALUES (%s, %s, 1, 'the-template', 'letter.docx', %s, 'published')", template, bank.a, letters.ALLOWED_DOCX_MIME)
    ready = _ok(site("ann").get(f"/institution/deals/{deal}/offer-readiness"))
    assert ready["ready"] is True and ready["borrower"] == {"name": CLIENT["full_name"], "email": CLIENT["email"]}
    envelope, links = _send_for_signature(site, deal)
    assert [m[0] for m in MAILS[-2:]] == [CLIENT["email"], "ann@bank.test"] and CLIENT["full_name"] in MAILS[-2][2]

    ended = []
    for at, name, address in ((links[0], CLIENT["full_name"], CLIENT["email"]), (links[1], "Ann", "ann@bank.test")):
        page = _ok(site.client.get(at))
        assert page["display_name"] == name
        letter = site.client.get(_path(page["document_url"]))
        assert letter.status_code == 200 and CLIENT["address"] in _pdf(letter.content)
        to, status = _sign(site, at)
        assert to == address
        ended.append(status)
    assert ended == ["partially_signed", "completed"]
    copy = _ok(site("ann").get(f"/esign/envelopes/{envelope}/sealed-url"))
    opened = site.client.get(_path(copy["url"])).content
    assert hashlib.sha256(opened).hexdigest() == copy["sha256"]
    assert f"{CLIENT['full_name']} <{CLIENT['email']}>" in _pdf(opened), "the certificate names who signed"
    [shown] = _ok(site("ann").get("/esign/envelopes"))
    assert shown["signers"][0]["display_name"] == CLIENT["full_name"]
    trail = _ok(site("ann").get(f"/esign/envelopes/{envelope}/events"))
    assert trail["chain_intact"] is True and trail["events"][1]["detail"] == {"to": CLIENT["email"]}
    assert sorted(d["kind"] for d in machine.rows("document")) == ["client_document", "client_document", "letter", "letter", "signed"]


def _to_the_end(bank: Any, machine: Machine, site: Any, key: Any, deal: str) -> None:
    waive = next(p for p in _ok(site("ann").get(f"/pipelines/{deal}/documents")) if p["is_condition"])
    _ok(site("ann").post(f"/pipelines/{deal}/documents/{waive['id']}/waive", json={"note": "Sold on 3 December"}))
    while _ok(site("ann").get(f"/pipelines/{deal}"))["status"] == "active":
        _advance(bank, site, deal, "Quarkbottom signed at the notary")
    today = datetime.now(UTC).date().isoformat()
    booking = {"core_reference": "LN-QB-77", "booked_on": today, "disbursed_amount": 3000000, "notes": "Account in the name of Quarkbottom"}
    assert _ok(key.post(f"/v1/pipeline/{deal}/booking", json=booking))["core_reference"] == "LN-QB-77"
    assert _ok(site("ann").get(f"/pipelines/{deal}/booking"))["notes"] == "Account in the name of Quarkbottom"
    [d] = [d for d in _ok(key.get("/v1/pipeline?status=completed"))["deals"] if d["loan_id"] == deal]
    assert d["core_reference"] == "LN-QB-77"

    report = site("ann").get(f"/pipelines/{deal}/report.pdf")
    assert report.status_code == 200, report.text
    text = _pdf(report.content)
    assert CLIENT["full_name"] in text and "LN-QB-77" in text and "[[" not in text

    # The bank's own tables: the deal as it is now, and who looked.
    [own] = _until(lambda: [r for r in machine.rows("deal") if r["id"] == deal and r["booked_on"]])
    assert (own["status"], own["currency"], float(own["amount"]), own["credit_outcome"]) == ("completed", "MUR", 3000000, "approved_with_conditions")
    looked = {(r["person"], r["through"]) for r in machine.rows("access")}
    assert {("Ann", "portal"), ("Bob", "portal"), (None, "API key Loan system"), (None, "signing link")} <= looked, looked
    _ok(key.post(f"/v1/pipeline/{deal}/booking/closure", json={"closed_on": today, "reason": "Quarkbottom repaid early"}))
    assert _ok(key.get(f"/v1/pipeline/{deal}"))["booking"]["closure_reason"] == "Quarkbottom repaid early"


# ── When the bank's database cannot be reached ───────────────────────────────

def _deal(site: Any, key: Any, **client: str) -> tuple[dict[str, Any], str, str]:
    """(request, bid, deal) of a client who just accepted."""
    asked = _asks(site)
    bid = _bid(site, key, asked)
    return asked, bid, _accepts(site, asked, bid, client={**CLIENT, **client})["pipeline_id"]


def _away(bank: Any, machine: Machine) -> None:
    machine.stop()
    bank.q("UPDATE institution.connector SET last_seen_at = now() - interval '2 minutes' WHERE status = 'active'")


def test_the_bank_is_offline_and_nothing_is_lost(bank: Any, machine: Machine, site: Any, key: Any) -> None:
    asked, open_bid = (a := _asks(site)), _bid(site, key, a)
    _, bid, deal = _deal(site, key, full_name="Ann Before")
    _until(lambda: [c for c in machine.rows("client") if c["bid_id"] == bid])
    _away(bank, machine)

    # Screens open, and say what is missing. A system gets an error it can act on.
    shown = site("ann").get(f"/pipelines/{deal}", headers={"Origin": "https://portal.ficium.net"})
    assert shown.status_code == 200 and shown.headers[filling.HEADER] == "not_reachable"
    assert filling.HEADER in shown.headers["access-control-expose-headers"], "the portal's own script can read it"
    assert shown.json()["borrower_name"] == filling.UNREACHABLE and float(shown.json()["deal_amount"]) == 3000000
    for refused in (key.get(f"/v1/bids/{bid}/client"), site("ann").get(f"/pipelines/{deal}/report.pdf")):
        assert (refused.status_code, refused.json()["error"], refused.headers["retry-after"]) == (503, "bank_data_unreachable", "30")
        assert refused.headers[filling.HEADER] == "not_reachable"

    # A client can accept, staff can write. It waits here, sealed.
    late = _accepts(site, asked, open_bid, client={**CLIENT, "full_name": "Offline Quarkbottom"})["pipeline_id"]
    bank.q("UPDATE marketplace.deal_document SET status = 'verified' WHERE pipeline_id = %s", late)
    at = f"/pipelines/{late}/stages/{next(s for s in site('ann').get(f'/pipelines/{late}').json()['stages'] if s['status'] == 'active')['id']}"
    _ok(site("ann").post(f"{at}/advance", json={"notes": "Written while Quarkbottom's bank was offline"}))
    assert site("ann").get("/on-premise").json()["connectors"][0]["waiting"] >= 3
    assert _found_at_ficium(bank, ["offline quarkbottom", "was offline"]) == []

    machine.start(site.client)
    _until(lambda: site("ann").get("/on-premise").json()["connectors"][0]["waiting"] == 0)
    again = site("ann").get(f"/pipelines/{late}")
    now = _ok(again)
    assert (now["borrower_name"], again.headers[filling.HEADER]) == ("Offline Quarkbottom", "ok"), "the portal takes its notice away"
    assert now["stages"][0]["notes"] == "Written while Quarkbottom's bank was offline"
    assert bank.q("SELECT count(*) FROM integration.connector_part") == 0, "nothing sealed stays once it is delivered"


def test_a_letter_is_signed_while_the_bank_goes_offline(bank: Any, machine: Machine, site: Any, key: Any) -> None:
    """A client is never told about the bank's database, and signed stays signed."""
    _, _, deal = _deal(site, key)
    while not _stage(site, deal)["approval_route"]:
        _advance(bank, site, deal, "fine")
    _ok(site("ann").post(f"/pipelines/{deal}/credit-decision", json={"outcome": "approved", "external_reference": "CR-2"}))
    envelope, (client, colleague) = _send_for_signature(site, deal)
    _away(bank, machine)
    for call in (site.client.get(client), site.client.post(f"{client}/otp")):
        assert call.status_code == 503 and call.json()["detail"] == "The bank's system does not answer right now. Try again in a few minutes."
    machine.start(site.client)
    _until(lambda: site.client.get(client).status_code == 200)
    _sign(site, client)
    _enter_code(site, colleague)
    _away(bank, machine)
    assert _ok(site.client.post(f"{colleague}/sign"))["envelope_status"] == "completed"
    assert site("ann").get(f"/esign/envelopes/{envelope}/sealed-url").status_code == 404
    assert _later(esign.seal_late) == 0

    machine.start(site.client)
    _until(lambda: site("ann").get("/on-premise").json()["connectors"][0]["online"])
    assert _later(esign.seal_late) == 1
    assert _later(esign.seal_late) == 0
    url = _ok(site("ann").get(f"/esign/envelopes/{envelope}/sealed-url"))["url"]
    assert CLIENT["full_name"] in _pdf(site.client.get(_path(url)).content)


def _later(work: Any) -> Any:
    """As the minute loop runs it (core/onprem/upkeep.py)."""
    return anyio.run(run_in_threadpool, work)


# ── Named bids, test requests, credit decided in Ficium ──────────────────────

def test_a_client_who_shows_who_they_are_to_this_bank_before_accepting(bank: Any, machine: Machine, site: Any, key: Any) -> None:
    asked = _asks(site, named_bidder_consent=True)
    bid = _bid(site, key, asked)
    bank.q("UPDATE marketplace.bid SET disclosure = 'named' WHERE id = %s", bid)
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    event = {"id": f"evt_{uuid.uuid4().hex[:16]}", "type": "request.identity_disclosed", "version": 1, "source": "borrower", "occurred_at": now,
             "aggregate_id": asked["request_id"], "sequence": 2, "data": {
                 "request_id": asked["request_id"], "anon_borrower_id": asked["anon_borrower_id"], "institution_id": bank.a, "bid_id": bid,
                 "consent_ref": "c-1", "disclosed_at": now, "disclosed_identity": {"full_name": "Early Quarkbottom", "date_of_birth": "1990-05-06"}}}
    assert _ok(_signed(site, "POST", "/integration/v1/events", event, B2I))["status"] == "apply"
    known = _ok(site("ann").get(f"/marketplace/requests/{asked['request_id']}/identity"))
    assert (known["full_name"], known["date_of_birth"], known["email"]) == ("Early Quarkbottom", "1990-05-06", None)
    assert _found_at_ficium(bank, ["early quarkbottom", "1990-05-06"]) == []

    # They accept with fewer details: the same row at the bank, and what it knew stays.
    r = _signed(site, "POST", "/integration/v1/acceptances", {
        "bid_id": bid, "request_id": asked["request_id"], "anon_borrower_id": asked["anon_borrower_id"], "consent_ref": "c-2",
        "released_identity": {"full_name": "Early Quarkbottom", "email": "early@quarkbottom.example"}}, **{"Idempotency-Key": f"idem-{bid}"})
    deal = _ok(r)["pipeline_id"]
    [row] = _until(lambda: [c for c in machine.rows("client") if c["deal_id"] == deal])
    assert (row["full_name"], row["email"], str(row["date_of_birth"])[:10]) == ("Early Quarkbottom", "early@quarkbottom.example", "1990-05-06")
    assert len([c for c in machine.rows("client") if c["request_id"] == asked["request_id"]]) == 1


def test_what_a_client_showed_every_bank_goes_when_this_one_wins(bank: Any, site: Any, key: Any) -> None:
    asked = _asks(site, client_details={"full_name": "Shown Quarkbottom", "phone": "+230 5111 2222"})
    assert bank.q("SELECT full_name FROM marketplace.request_client WHERE request_id = %s", asked["request_id"]) == "Shown Quarkbottom"
    _accepts(site, asked, _bid(site, key, asked), client={**CLIENT, "full_name": "Shown Quarkbottom"})
    assert _found_at_ficium(bank, ["shown quarkbottom"]) == []


def test_credit_decided_in_ficium_with_words_about_the_client(bank: Any, machine: Machine, site: Any, key: Any) -> None:
    bank.q("UPDATE institution.pipeline_stage_def SET decision_source = 'internal' WHERE institution_id = %s", bank.a)
    chain = bank.q("INSERT INTO institution.approval_template (institution_id, name, entity_type, status, created_by) VALUES (%s, 'Credit', 'facility', 'active', %s) RETURNING id", bank.a, bank.uid["ann"])
    bank.q("INSERT INTO institution.approval_stage_def (template_id, seq, name, stage_type, approver_role, on_sla_breach) VALUES (%s, 1, 'Credit approval', 'single', 'checker', 'notify')", chain)
    bank.q("INSERT INTO institution.doa_rule (institution_id, entity_type, priority, conditions, template_id, created_by) VALUES (%s, 'facility', 9999, '{}', %s, %s)", bank.a, chain, bank.uid["ann"])
    bank.q("UPDATE institution.member SET member_role = 'checker' WHERE full_name = 'Bob'")
    try:
        _, _, deal = _deal(site, key, full_name="Refused Quarkbottom")
        while not _stage(site, deal)["approval_route"]:
            _advance(bank, site, deal, "fine")
        bank.q("UPDATE marketplace.deal_document SET status = 'verified' WHERE pipeline_id = %s", deal)
        _ok(site("ann").post(f"/pipelines/{deal}/stages/{_stage(site, deal)['id']}/advance", json={"notes": "Quarkbottom earns enough"}))
        [vote] = _ok(site("bob").get("/approval-engine/inbox"))
        assert (vote["entity_snapshot"]["borrower_name"], vote["entity_snapshot"]["maker_notes"]) == ("Refused Quarkbottom", "Quarkbottom earns enough")
        _ok(site("bob").post(f"/approval-engine/instances/{vote['instance_id']}/actions", json={
            "stage_instance_id": vote["stage_instance_id"], "action": "reject", "comment": "Quarkbottom has two other loans"}))
        ended = _ok(site("ann").get(f"/pipelines/{deal}"))
        assert (ended["status"], ended["closed_reason"]) == ("declined", "Quarkbottom has two other loans")

        _, _, other = _deal(site, key)
        _ok(site("ann").post(f"/pipelines/{other}/close", json={"outcome": "withdrawn", "reason": "Quarkbottom moved abroad"}))
        assert _ok(site("ann").get(f"/pipelines/{other}"))["closed_reason"] == "Quarkbottom moved abroad"
        short = site("ann").post(f"/pipelines/{other}/close", json={"outcome": "withdrawn", "reason": "no"})
        assert short.status_code == 422 and short.json()["detail"] == "Give a reason (at least 5 characters)."
        assert _found_at_ficium(bank, ["quarkbottom"]) == []
    finally:
        bank.q("UPDATE institution.pipeline_stage_def SET decision_source = 'external' WHERE institution_id = %s", bank.a)
        bank.q("UPDATE institution.member SET member_role = 'maker' WHERE full_name = 'Bob'")


# ── When something at the bank is wrong ──────────────────────────────────────

def test_the_banks_database_refuses_then_is_repaired(bank: Any, machine: Machine, site: Any, key: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    mails: list[tuple[str, str]] = []

    async def mail(to: str, subject: str, html: str) -> None:
        mails.append((to, subject))

    monkeypatch.setattr(bank_alerts, "send_email", mail)
    connector = lambda: _ok(site("ann").get("/on-premise"))["connectors"][0]  # noqa: E731
    with machine.store.engine.begin() as c:
        c.exec_driver_sql("ALTER TABLE ficium_client RENAME TO ficium_client_away")
    try:
        said = _ok(site("ann").post("/on-premise/test"))
        assert said["ok"] is False and "Are the tables there" in said["problem"]
        _, bid, _ = _deal(site, key, full_name="Repaired Quarkbottom")
        _until(lambda: connector()["problem"])
        assert connector()["problem"] == "Your database refused it. The connector's log says why." and connector()["refused"] == 0
        r = site("ann").get(f"/marketplace/bids/{bid}/reveal")
        assert (r.status_code, r.headers[filling.HEADER], r.json()["full_name"]) == (200, "database", filling.UNREACHABLE)
        # Told once, after a quarter of an hour, and not again while it lasts.
        anyio.run(upkeep.run_once, lambda: 0)
        assert mails == []
        bank.q("UPDATE integration.connector_message SET created_at = now() - interval '20 minutes' WHERE status = 'waiting'")
        for _ in range(2):
            anyio.run(upkeep.run_once, lambda: 0)
        assert sorted(mails) == [("ann@bank.test", "Something could not be stored in your database"), ("bob@bank.test", "Something could not be stored in your database")]
    finally:
        with machine.store.engine.begin() as c:
            c.exec_driver_sql("ALTER TABLE ficium_client_away RENAME TO ficium_client")
    bank.q("UPDATE integration.connector_message SET next_try_at = now()")
    _until(lambda: connector()["waiting"] == 0)
    assert _ok(site("ann").get(f"/marketplace/bids/{bid}/reveal"))["full_name"] == "Repaired Quarkbottom"
    anyio.run(upkeep.run_once, lambda: 0)
    assert bank.q("SELECT warned_at IS NULL FROM institution.connector WHERE status = 'active'"), "well again, so the next time is told again"


def test_a_bank_that_has_been_silent_is_told(bank: Any, machine: Machine, site: Any) -> None:
    machine.stop()
    bank.q("UPDATE institution.connector SET last_seen_at = now() - interval '16 minutes', warned_at = NULL WHERE status = 'active'")
    [alert] = _later(connectors.watch)
    assert alert.title == "Your database is not connected to Ficium" and "Nothing is lost" in alert.body
    assert _later(connectors.watch) == []
    [notice] = [n for n in _ok(site("ann").get("/notifications")) if n["title"] == alert.title]
    assert notice["link"] == "/setup?section=institution&tab=on-premise"


def test_the_banks_own_limit_on_how_many_clients_leave(bank: Any, machine: Machine, site: Any, key: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _, bid, _ = _deal(site, key)
    assert _ok(key.get(f"/v1/bids/{bid}/client"))
    monkeypatch.setattr(machine.store, "clients_per_hour", 0)
    r = key.get(f"/v1/bids/{bid}/client")
    assert r.status_code == 503 and "limit on how many clients" in r.json()["detail"]
    assert site("ann").get(f"/marketplace/bids/{bid}/reveal").headers[filling.HEADER] == "hourly_limit"


def test_a_message_only_a_newer_connector_understands(bank: Any, machine: Machine, site: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    with db.service_session() as conn:
        waits = queue.post(conn, queue.connector_of(conn, bank.a), "text", {"op": "something_new"})
    state = lambda: bank.q("SELECT status, problem FROM integration.connector_message WHERE id = %s", waits)  # noqa: E731
    _until(lambda: state()[0] == "refused")
    shown = _ok(site("ann").get("/on-premise"))["connectors"][0]
    assert (shown["refused"], shown["problem"]) == (1, "The connector is too old for this. Install the newest version.")
    machine.stop()
    monkeypatch.setattr(worker, "__version__", "1.1.0")
    monkeypatch.setattr(worker.Worker, "_keep", lambda self, head, blob: None)
    machine.start(site.client)
    _until(lambda: state()[0] == "done")
    assert _ok(site("ann").get("/on-premise"))["connectors"][0]["version"] == "1.1.0"


def test_a_large_file_there_and_back(bank: Any, machine: Machine, site: Any, key: Any) -> None:
    _, _, deal = _deal(site, key)
    paper = next(p for p in _ok(site("ann").get(f"/pipelines/{deal}/documents")) if p["provided_by"] == "borrower")
    at, content = f"/pipelines/{deal}/documents/{paper['id']}", b"%PDF-" + os.urandom(6_000_000)
    slot = _ok(site("ann").post(f"{at}/upload-url", json={"file_name": "scan.pdf", "mime_type": "application/pdf", "file_size": len(content)}))
    assert site.client.put(_path(slot["upload_url"]), content=b"x" * (20 * 1024 * 1024 + 1)).status_code == 413
    assert site.client.put(_path(slot["upload_url"]), content=content, headers={"Content-Type": "application/pdf"}).status_code == 200
    _ok(site("ann").post(f"{at}/receive", json={"storage_path": slot["storage_path"], "file_name": "scan.pdf", "mime_type": "application/pdf", "file_size": len(content)}))
    assert site.client.get(_path(_ok(site("ann").get(f"{at}/file"))["url"])).content == content
    elsewhere = site("ann").post(f"{at}/receive", json={"storage_path": f"{bank.a}/deals/{deal}/{paper['id']}/{uuid.uuid4()}.pdf", "file_name": "x.pdf"})
    assert elsewhere.status_code == 422, "a file of this bank is never in Ficium's file storage"


# ── Every way out ────────────────────────────────────────────────────────────

def test_no_answer_ever_holds_a_reference(bank: Any, machine: Machine, site: Any, key: Any) -> None:
    """Every read of the portal and of the bank API, with the ids of a real deal in its address."""
    asked, bid, deal = _deal(site, key)
    _ok(site("ann").post(f"/pipelines/{deal}/tasks", json={"what": "Call Quarkbottom", "people": [bank.q("SELECT id::text FROM institution.member WHERE full_name = 'Ann'")]}))
    ids = {"pipeline_id": deal, "loan_id": deal, "bid_id": bid, "request_id": asked["request_id"],
           "doc_id": bank.q("SELECT id::text FROM marketplace.deal_document WHERE pipeline_id = %s LIMIT 1", deal),
           "envelope_id": bank.q("SELECT id::text FROM institution.esign_envelope WHERE status = 'completed' LIMIT 1"),
           "generation_id": bank.q("SELECT id::text FROM institution.doc_generation LIMIT 1"),
           "instance_id": bank.q("SELECT id::text FROM institution.approval_instance LIMIT 1")}
    with_client, bad = set(), []
    for path, operations in main.app.openapi()["paths"].items():
        if "get" not in operations or path.startswith("/integration/"):
            continue
        url = re.sub(r"\{(\w+)\}", lambda m: ids.get(m[1]) or str(uuid.uuid4()), path)
        query = {p["name"]: {"entity_type": "bid", "state": "pending", "stage": "won", "product": "personal_loan"}[p["name"]]
                 for p in operations["get"].get("parameters", []) if p["in"] == "query" and p.get("required")}
        for caller in (site("ann"), key):
            r = caller.get(url, params=query)
            said = _pdf(r.content) if r.headers["content-type"] == "application/pdf" else r.text
            if "[[" in said or r.status_code >= 500:
                bad.append(f"{url}: {r.status_code} {said[:200]}")
            if "Quarkbottom" in said:
                with_client.add(path)
    assert bad == []
    assert with_client >= {"/pipelines/{pipeline_id}", "/tasks", "/pipelines/{pipeline_id}/tasks", "/marketplace/bids/{bid_id}/reveal",
                           "/v1/bids/{bid_id}/client", "/esign/envelopes", "/notifications", "/institution/deals/{pipeline_id}/offer-readiness"}, with_client


def test_webhooks_carry_the_words_and_wait_while_the_bank_is_offline(bank: Any, machine: Machine, site: Any, key: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    there = Receiver()
    monkeypatch.setattr(webhooks, "public_target", lambda url: Target(f"http://127.0.0.1:{there.port}/", "los.test", "los.test"))
    hook = bank.q("INSERT INTO institution.webhook (institution_id, label, endpoint_url, event_types, signing_secret, mc_status, active) "
                  "VALUES (%s, 'LOS', 'https://los.test/', '[\"deal.closed\"]', %s, 'approved', true) RETURNING id",
                  bank.a, sealed.seal(webhooks.new_secret(), sealed.webhook_owner(bank.a)))

    async def send() -> list[webhooks.Answer]:
        async with webhooks.new_client() as client:
            return [await webhooks.deliver(client, d) for d in await run_in_threadpool(webhooks.claim)]

    try:
        _, _, deal = _deal(site, key)
        _ok(site("ann").post(f"/pipelines/{deal}/close", json={"outcome": "declined", "reason": "Quarkbottom is a guarantor elsewhere"}))
        assert "Quarkbottom" not in bank.q("SELECT payload::text FROM institution.webhook_delivery WHERE webhook_id = %s", hook)
        _away(bank, machine)
        [waits] = anyio.run(send)
        assert waits.ok is False and there.got == []
        assert bank.rows("SELECT status, attempts, next_retry_at > now() FROM institution.webhook_delivery WHERE webhook_id = %s", hook) == [["pending", 0, True]]
        assert bank.q("SELECT failing_since IS NULL AND failure_count = 0 FROM institution.webhook WHERE id = %s", hook), "the endpoint did nothing wrong"

        machine.start(site.client)
        _until(lambda: site("ann").get("/on-premise").json()["connectors"][0]["online"])
        bank.q("UPDATE institution.webhook_delivery SET next_retry_at = now()")
        [sent] = anyio.run(send)
        assert sent.ok is True
        assert json.loads(there.got[0][2])["reason"] == "Quarkbottom is a guarantor elsewhere"
    finally:
        there.close()
        bank.q("DELETE FROM institution.webhook WHERE id = %s", hook)


# ── What Ficium's own database refuses ───────────────────────────────────────

def test_the_database_refuses_plain_client_data_whoever_sends_it(bank: Any, site: Any, key: Any) -> None:
    _, bid, deal = _deal(site, key)
    stage = _stage(site, deal)["id"]
    doc = bank.q("SELECT id FROM marketplace.deal_document WHERE pipeline_id = %s LIMIT 1", deal)
    plain = [
        ("UPDATE marketplace.bid_acceptance SET full_name = 'Ann Li' WHERE bid_id = %s", bid),
        ("UPDATE marketplace.bid_acceptance SET date_of_birth = '1990-01-01' WHERE bid_id = %s", bid),
        ("UPDATE marketplace.bid_acceptance SET email = 'to [[bank:client:' || repeat('0a', 16) || ':email]]' WHERE bid_id = %s", bid),
        ("UPDATE marketplace.pipeline_stage_instance SET notes = 'Ann Li called' WHERE id = %s", stage),
        ("UPDATE marketplace.loan_pipeline SET closed_reason = 'Ann Li moved' WHERE id = %s", deal),
        ("UPDATE marketplace.deal_document SET file_name = 'Ann Li.pdf' WHERE id = %s", doc),
        ("UPDATE marketplace.deal_document SET storage_path = '" + bank.a + "/deals/x.pdf' WHERE id = %s", doc),
        ("UPDATE marketplace.deal_document SET status = 'verified', review_note = 'as on her ID' WHERE id = %s", doc),
        ("INSERT INTO marketplace.credit_decision (pipeline_id, institution_id, source, outcome, conditions, external_reference) SELECT id, institution_id, 'portal', 'approved_with_conditions', '[\"Ann sells the flat\"]', NULL FROM marketplace.loan_pipeline WHERE id = %s", deal),
        ("INSERT INTO marketplace.deal_task (institution_id, pipeline_id, what, assignee_id, asked_by) SELECT p.institution_id, p.id, 'Call Ann Li', m.id, m.id FROM marketplace.loan_pipeline p JOIN institution.member m ON m.full_name = 'Ann' WHERE p.id = %s", deal),
    ]
    for sql, value in plain:
        with pytest.raises(psycopg2.Error, match="ONPREM_PLAIN_DATA"):
            bank.q(sql, value)
    # The same words at a bank whose data Ficium keeps are nobody's business here.
    bank.q("INSERT INTO marketplace.identity_disclosure (request_id, institution_id, bid_id, consent_ref, full_name, disclosed_at, event_id) "
           "SELECT request_id, %s, id, 'c', 'Ann Li', now(), 'evt_plain' FROM marketplace.bid WHERE id = %s", bank.b, bid)


def test_where_a_banks_data_is_kept_does_not_change_under_its_clients(bank: Any, site: Any, key: Any) -> None:
    _, _, deal = _deal(site, key)
    with pytest.raises(psycopg2.Error, match="ONPREM_HAS_RECORDS"):
        bank.q("UPDATE institution.institution SET deployment_model = 'saas' WHERE id = %s", bank.a)

    # Ficium's own admins: two of them decide it, for a bank without clients.
    def move(iid: str, model: str) -> Any:
        with db.service_session() as conn:
            return internal_admin._c_institution_set_deployment(conn, {
                "institution_id": iid, "deployment_model": model, "reason": "Asked for in the contract"},
                {"command_id": str(uuid.uuid4()), "maker": str(uuid.uuid4()), "checker": str(uuid.uuid4())})

    with pytest.raises(internal_admin.ChannelError, match="client records"):
        move(bank.a, "saas")
    empty = bank.q("INSERT INTO institution.institution (name, legal_name, institution_type, country, approved) VALUES ('Bank C', 'Bank C', 'commercial_bank', 'MU', true) RETURNING id::text")
    assert move(empty, "on_prem")["deployment_model"] == "on_prem"
    with pytest.raises(internal_admin.ChannelError, match="already runs that way"):
        move(empty, "on_prem")
    with db.service_session() as conn:
        banks = {str(b["institution_id"]): b for b in internal_admin._q_institutions_list(conn, {}, "")}
    assert banks[bank.a]["connector"]["online"] is True and banks[bank.a]["connector"]["refused"] == 0
    assert banks[empty]["connector"]["name"] is None and banks[bank.b]["connector"] is None
    assert banks[bank.b]["deployment_model"] == "saas"
    assert banks[bank.a]["client_records"] > 0 and banks[empty]["client_records"] == 0
    assert move(empty, "saas")["deployment_model"] == "saas"

    # What they see of a bank's own words: that they are there.
    _ok(site("ann").post(f"/pipelines/{deal}/close", json={"outcome": "declined", "reason": "Quarkbottom has no income"}))
    with db.service_session() as conn:
        seen = json.dumps(internal_admin._jsonable(internal_admin._q_audit_search(conn, {"institution_id": bank.a, "action_prefix": "deal."}, "")))
    assert "(kept at the bank)" in seen and "[[" not in seen and "Quarkbottom" not in seen


def test_one_bank_never_reads_anothers(bank: Any, site: Any, key: Any) -> None:
    _, bid, _ = _deal(site, key)
    ref = bank.q("SELECT full_name FROM marketplace.bid_acceptance WHERE bid_id = %s", bid)
    a, b = (refs.Caller(x, None, None, "test") for x in (bank.a, bank.b))

    async def read(as_: refs.Caller, of: str) -> Any:
        refs.caller.set(as_)
        return await filling.fill(ref, of)

    assert anyio.run(read, a, bank.a) == CLIENT["full_name"]
    with pytest.raises(PermissionError):
        anyio.run(read, b, bank.a)
    with pytest.raises(queue.BankStoreError):       # B's own store: it has none
        anyio.run(read, b, bank.b)

    async def open_file(as_: refs.Caller) -> Any:
        refs.caller.set(as_)
        return await files.signed_url(f"onprem/{bank.a}/deals/{uuid.uuid4()}/{uuid.uuid4()}/x.pdf", 60)

    assert anyio.run(open_file, a).startswith("https://api.ficium.test/bank-files/")
    with pytest.raises(HTTPException):
        anyio.run(open_file, b)


# ── Connecting, replacing, stopping ──────────────────────────────────────────

def test_how_a_connector_gets_in(bank: Any, machine: Machine, site: Any, tmp_path: Path) -> None:
    assert site("sam").post("/on-premise/code").status_code == 403
    refused = site("zoe").post("/on-premise/code")
    assert refused.status_code == 409 and "kept by Ficium" in refused.json()["detail"]

    old, new = _ok(site("ann").post("/on-premise/code"))["code"], _ok(site("ann").post("/on-premise/code"))["code"]
    other = Machine.__new__(Machine)
    other.store, other.keys = machine.store, Keys.new()
    for wrong in ("FIC-AAAAA-AAAAA-AAAAA-AAAAA-" + new[-24:], old):
        with pytest.raises(LinkError, match="wrong, used, or more than an hour old"):
            other.enrol(site.client, wrong)
    with pytest.raises(LinkError, match="did not come from Ficium"):      # somebody between the bank and Ficium
        code_of_another = _ok(site("ann").post("/on-premise/code"))["code"]
        monkey = code_of_another[:-24] + "0000-0000-0000-0000-0000"
        bank.q("UPDATE institution.connector_code SET code_hash = %s WHERE used_at IS NULL", hashlib.sha256(monkey.encode()).hexdigest())
        other.enrol(site.client, monkey)
    [asked] = [a for a in _ok(site("bob").get("/approvals/pending")) if a["action_category"] == "connector.approve"]
    _ok(site("bob").post(f"/approvals/{asked['id']}/reject", json={"note": "Not ours"}))
    shown = next(c for c in _ok(site("ann").get("/on-premise"))["connectors"] if c["status"] == "rejected")
    assert shown["rejection_note"] == "Not ours"

    other.keys = Keys.new()
    said = other.enrol(site.client, _ok(site("ann").post("/on-premise/code"))["code"])
    assert "A second administrator of Bank A opens Approvals" in said
    with pytest.raises(LinkError, match="Waiting for a second administrator") as e:
        other.link(site.client).poll(1, {}, wait=0)
    assert e.value.final is True
    [asked] = [a for a in _ok(site("bob").get("/approvals/pending")) if a["action_category"] == "connector.approve"]
    for who in ("ann", "sam"):      # not the one who asked, and no staff
        assert site(who).post(f"/approvals/{asked['id']}/approve", json={}).status_code in (400, 403)
    rows = {r["field"]: r["after"] for r in asked["change"]["rows"]}
    assert rows["Fingerprint"] == other.keys.fingerprint and "Replaces" in rows
    _ok(site("ann").post(f"/on-premise/connectors/{other.keys.connector_id}/stop"))
    with pytest.raises(LinkError, match="stopped or refused"):
        other.link(site.client).poll(1, {}, wait=0)
    assert not [a for a in _ok(site("bob").get("/approvals/pending")) if a["action_category"] == "connector.approve"]


def test_only_the_connector_itself_is_listened_to(bank: Any, machine: Machine, site: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    mine = machine.link(site.client)
    assert mine.poll(0, {}, wait=0) == []
    stranger = link.Link(site.client, Keys.new())
    stranger.keys.connector_id = machine.keys.connector_id
    with pytest.raises(LinkError, match="does not know this connector"):
        stranger.poll(0, {}, wait=0)
    assert site.client.post("/connector/v1/poll", json={}).status_code == 401
    assert site("ann").post("/connector/v1/poll", json={}).status_code == 401
    monkeypatch.setattr(link, "time", SimpleNamespace(time=lambda: time.time() - 500))
    with pytest.raises(LinkError, match="The clock of this machine is 50. seconds behind"):
        mine.poll(0, {}, wait=0)


def test_ficium_changes_its_signing_key_and_no_bank_has_to_do_anything(bank: Any, machine: Machine, site: Any, key: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    old, new = machine.keys.ficium, base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setattr(settings, "connector_signing_key", f"{new},{SIGN_KEY}")
    _until(lambda: machine.keys.ficium != old)
    assert machine.keys.ficium[1:] == old
    monkeypatch.setattr(settings, "connector_signing_key", new)     # the old one is gone
    _until(lambda: len(machine.keys.ficium) == 1)
    _, bid, _ = _deal(site, key)
    assert _ok(site("ann").get(f"/marketplace/bids/{bid}/reveal"))["full_name"] == CLIENT["full_name"]
    monkeypatch.setattr(settings, "connector_signing_key", f"{SIGN_KEY},{new}")
    _until(lambda: old[0] in machine.keys.ficium)


def test_a_replaced_connector_brings_in_what_was_meant_for_it(bank: Any, machine: Machine, site: Any, key: Any) -> None:
    _away(bank, machine)
    _, bid, _ = _deal(site, key, full_name="Between Quarkbottom")
    first = machine.keys
    machine.keys = Keys.new()
    machine.enrol(site.client, _ok(site("ann").post("/on-premise/code"))["code"])
    [asked] = [a for a in _ok(site("bob").get("/approvals/pending")) if a["action_category"] == "connector.approve"]
    _ok(site("bob").post(f"/approvals/{asked['id']}/approve", json={}))
    machine.start(site.client)
    _until(lambda: site("ann").get("/on-premise").json()["connectors"][0]["online"])
    states = {c["fingerprint"]: (c["status"], c["waiting"] > 0) for c in _ok(site("ann").get("/on-premise"))["connectors"]}
    assert states[first.fingerprint] == ("replaced", True) and states[machine.keys.fingerprint] == ("active", False)

    before = worker.Worker(link.Link(site.client, first), machine.store, wait=1)
    for n in range(3):
        for m in before.link.poll(8, before.about(), wait=1, fresh=n == 0):
            before.handle(m)
        if not bank.q("SELECT count(*) FROM integration.connector_message WHERE connector_id = %s AND status = 'waiting'", first.connector_id):
            break
    assert _ok(site("ann").get(f"/marketplace/bids/{bid}/reveal"))["full_name"] == "Between Quarkbottom"
    with pytest.raises(LinkError, match="You can switch it off"):
        before.link.poll(1, {}, wait=0)


def test_without_a_connector_there_is_no_bid_and_no_half_acceptance(bank: Any, machine: Machine, site: Any, key: Any) -> None:
    asked = _asks(site)
    bid = _bid(site, key, asked)
    machine.stop()
    _ok(site("ann").post(f"/on-premise/connectors/{machine.keys.connector_id}/stop"))
    said = _accepts(site, asked, bid, status=503)
    assert said == {"error": "bank_not_ready", "detail": "This bank cannot take an acceptance right now."}
    assert bank.q("SELECT status FROM marketplace.request WHERE id = %s", asked["request_id"]) == "bidding"
    more = _asks(site)
    r = key.post("/v1/bids", json={"request_id": more["request_id"], "rate": 0.0825, "rate_type": "fixed", "amount_offered": 3000000, "term_months": 240})
    if r.status_code == 202:
        r = site("bob").post(f"/approvals/{r.json()['action_id']}/approve", json={})
    assert r.status_code == 409 and "Your bank's database is not connected yet" in r.text, r.text

    # Connected again, the client's app repeats the same call and it goes through.
    machine.keys = Keys.new()
    _connect(site, machine)
    machine.start(site.client)
    assert _accepts(site, asked, bid)["pipeline_id"]
