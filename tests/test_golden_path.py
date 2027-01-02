"""
Golden path: one deal, end to end, through the real API.

    borrower publishes a request
      -> bank officer bids -> a second officer approves (four eyes)
      -> the borrower is sent a contract-valid offer
      -> borrower accepts (signed contract call) -> identity revealed to that bank only
      -> deal opens on the bank's own template
      -> every stage completed the way the bank's setup says
         (documents uploaded by the borrower and verified by a second person,
          credit approval through the bank's committee, maker-checker sign-offs)
      -> deal booked in the bank's core system

It runs on a throwaway database, as a new bank with Ficium's standard setup, twice: once
with credit decided in the bank's own system, once in its own committee. Whether a LIVE
bank is ready is a different question: tests/test_go_live.py. Nothing persists:

  * Every request the API makes uses ONE database connection held inside a
    transaction that is always rolled back. Each API session becomes a savepoint;
    the connection's role/JWT claims are re-applied per statement, so tenant
    sessions still run under RLS and service sessions still run privileged.
  * The people acting (officers, checker, credit officer) are created inside
    that transaction.
  * Every outbound HTTP call (webhooks, storage, email, the borrower app) is
    intercepted: nothing leaves the test. Outbox rows are uncommitted, so the
    live dispatcher never sees them.

Run: PORTAL_DB_DSN=... pytest tests/test_golden_path.py -v -s
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import ficium_contract as fc
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from tests.test_integration import PORTAL_DSN, requires_portal

B2I_KEY = b"golden-b2i"
ACCEPT_KEY = b"golden-accept"
PDF = b"%PDF-1.4\n% golden path test file\n" + b"0" * 2048

pytestmark = requires_portal


# --------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------
class Journey:
    """Shared state + a readable log of each step (printed with -s)."""

    def __init__(self, client: TestClient, conn: Any, outbound: list[dict[str, Any]]) -> None:
        self.c, self.conn, self.outbound = client, conn, outbound
        self.people: dict[str, dict[str, Any]] = {}
        self.webhooks: list[tuple[str, str]] = []
        self.bank, self.bank_name = "", ""

    def say(self, msg: str) -> None:
        print(f"  {msg}", file=sys.stderr)

    def sql(self, q: str, p: dict[str, Any] | None = None) -> Any:
        with Session(bind=self.conn, join_transaction_mode="create_savepoint") as s:
            s.connection().exec_driver_sql("SET LOCAL ROLE NONE")
            r = s.execute(text(q), p or {})
            rows = r.fetchall() if getattr(r, "returns_rows", False) else None
            s.commit()
            return rows

    def as_(self, who: str) -> dict[str, str]:
        return {"Authorization": f"Bearer golden:{who}"}

    def committed(self) -> None:
        """Fire deferred triggers, as the commit at the end of a real request would
        (e.g. the borrower-event publishers are DEFERRABLE INITIALLY DEFERRED)."""
        self.sql("SET CONSTRAINTS ALL IMMEDIATE")
        self.sql("SET CONSTRAINTS ALL DEFERRED")

    def call(self, who: str, method: str, url: str, **kw: Any) -> httpx.Response:
        r = self.c.request(method, url, headers=self.as_(who), **kw)
        self.committed()
        return r

    def signed(self, url: str, body: dict[str, Any], key: bytes, **headers: str) -> httpx.Response:
        raw = json.dumps(body, separators=(",", ":")).encode()
        h = {"Content-Type": "application/json", fc.SIGNATURE_HEADER: fc.sign(raw, key), **headers}
        r = self.c.post(url, content=raw, headers=h)
        self.committed()
        return r


OPENS = ["inst:analytics", "inst:bids", "inst:booking", "inst:dashboard", "inst:marketplace",
         "inst:notifications", "inst:pipeline"]


def _person(
    j: Journey, key: str, role: str, *, member_id: str | None = None, auth_uid: str | None = None
) -> None:
    """A portal user at the bank under test: an administrator ("admin"), or somebody in its sales
    department, as what (works, checks, head). Created in the transaction unless ids are given.
    What they open is read from the database, as at every request (core/member_context.py)."""
    if member_id is None:
        member_id, auth_uid = str(uuid.uuid4()), str(uuid.uuid4())
        who = {"m": member_id, "i": j.bank}
        j.sql(
            """INSERT INTO institution.member (id, institution_id, auth_user_id, email, full_name,
                 is_primary_admin, active, group_id)
                 VALUES (CAST(:m AS uuid), CAST(:i AS uuid), CAST(:a AS uuid), :e, :n, false, true,
                         (SELECT id FROM institution.system_group
                           WHERE slug = 'institution_admin' AND :admin))""",
            {**who, "a": auth_uid, "e": f"golden-{key}-{member_id[:6]}@zz.mu",
             "n": f"Golden {key}", "admin": role == "admin"},
        )
        if role != "admin":
            j.sql(
                """INSERT INTO institution.department (institution_id, key, name, opens)
                     VALUES (CAST(:i AS uuid), 'golden_sales', 'Golden sales', :o)
                     ON CONFLICT DO NOTHING""",
                {"i": j.bank, "o": OPENS},
            )
            j.sql(
                """INSERT INTO institution.department_member
                     (department_id, institution_id, member_id, role)
                   SELECT id, institution_id, CAST(:m AS uuid), :r FROM institution.department
                    WHERE institution_id = CAST(:i AS uuid) AND key = 'golden_sales'""",
                {**who, "r": role},
            )
    [(email, member_role, admin, modules)] = j.sql(
        """SELECT m.email, m.member_role, a.is_admin, a.modules
             FROM institution.member m CROSS JOIN LATERAL institution.access_of(m.id) a
            WHERE m.id = CAST(:m AS uuid)""",
        {"m": member_id},
    )
    j.people[key] = {
        "sub": auth_uid,
        "member_id": member_id,
        "institution_id": j.bank,
        "email": email,
        "user_role": "institution_admin" if admin else "member",
        "member_role": member_role,
        "role": "authenticated",
        "module_permissions": list(modules),
    }


@pytest.fixture()
def journey(monkeypatch: pytest.MonkeyPatch) -> Iterator[Journey]:
    import app.core.db as dbmod
    import app.core.webhooks as webhooks
    import app.main as m
    from app import deps

    engine = create_engine(_sqlalchemy_dsn(PORTAL_DSN or ""), pool_size=1, max_overflow=0)
    conn = engine.connect()
    outer = conn.begin()
    # The API nests sessions (a service session inside a tenant one). In production
    # each is its own pooled connection; here they share one, so each session sets
    # the role/claims it needs on entry and restores the outer one on exit.
    stack: list[str | None] = [None]

    def _apply(ctx: str | None) -> None:
        if ctx is None:  # service session: privileged, no claims
            conn.exec_driver_sql("SET LOCAL ROLE NONE")
            conn.exec_driver_sql("SELECT set_config('request.jwt.claims', '', true)")
        else:
            conn.exec_driver_sql(
                "SELECT set_config('request.jwt.claims', %s, true), "
                "set_config('role', 'authenticated', true)",
                (ctx,),
            )

    @contextmanager
    def _scoped(ctx: str | None) -> Iterator[Session]:
        s = Session(bind=conn, join_transaction_mode="create_savepoint", autoflush=False)
        stack.append(ctx)
        _apply(ctx)
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()
            stack.pop()
            _apply(stack[-1])

    @contextmanager
    def tenant_session(claims: dict[str, Any], *, held: bool = False) -> Iterator[Session]:
        with _scoped(json.dumps(claims, separators=(",", ":"))) as s:
            yield s

    @contextmanager
    def service_session(*, held: bool = False) -> Iterator[Session]:
        with _scoped(None) as s:
            yield s

    _replace_everywhere(
        monkeypatch,
        {dbmod.tenant_session: tenant_session, dbmod.service_session: service_session},
    )

    async def take_slot() -> asyncio.Semaphore:     # one connection here, one request at a time
        slot = asyncio.Semaphore()
        await slot.acquire()
        return slot

    monkeypatch.setattr(deps, "take_slot", take_slot)

    # Nothing leaves the test.
    outbound: list[dict[str, Any]] = []

    def _fake(request: httpx.Request) -> httpx.Response:
        outbound.append({"method": request.method, "url": str(request.url)})
        if "/storage/v1/object/upload/sign" in str(request.url):
            return httpx.Response(200, json={"url": "/object/upload/sign/x?token=t"})
        if "/storage/v1/object/sign" in str(request.url):
            return httpx.Response(200, json={"signedURL": "/object/sign/x?token=t"})
        return httpx.Response(200, json={"id": "test"})

    real_async = httpx.AsyncClient

    class _NoNetwork(real_async):  # type: ignore[misc,valid-type]
        def __init__(self, *a: Any, **kw: Any) -> None:
            kw["transport"] = httpx.MockTransport(_fake)
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", _NoNetwork)
    webhook_events: list[tuple[str, str]] = []

    queue_event = webhooks.queue_event

    def _queue(s: Session, institution_id: str, event_type: str, data: dict[str, Any]) -> int:
        webhook_events.append((institution_id, event_type))
        return queue_event(s, institution_id, event_type, data)

    _replace_everywhere(monkeypatch, {webhooks.queue_event: _queue})

    monkeypatch.setenv("PORTAL_SUPABASE_URL", "https://storage.golden.test")
    monkeypatch.setenv("PORTAL_SUPABASE_SERVICE_KEY", "golden")
    s = m.settings
    monkeypatch.setattr(s, "integration_b2i_verify_keys", B2I_KEY.decode())
    monkeypatch.setattr(s, "integration_acceptance_enabled", True)
    monkeypatch.setattr(s, "integration_acceptance_verify_keys", ACCEPT_KEY.decode())
    monkeypatch.setattr(s, "integration_documents_enabled", True)
    monkeypatch.setattr(s, "integration_public_base_url", "https://golden.test")
    monkeypatch.setattr(s, "integration_i2b_signing_key", "")

    j_holder: dict[str, Journey] = {}

    async def current_claims(authorization: str = deps.Header(default="")) -> dict[str, Any]:
        who = authorization.removeprefix("Bearer golden:")
        return j_holder["j"].people[who]

    m.app.dependency_overrides[deps.current_claims] = current_claims
    client = TestClient(m.app, raise_server_exceptions=True)
    j = Journey(client, conn, outbound)
    j.webhooks = webhook_events
    j_holder["j"] = j
    try:
        j.bank, j.bank_name = _new_bank(j)
        yield j
    finally:
        m.app.dependency_overrides.pop(deps.current_claims, None)
        outer.rollback()
        conn.close()
        engine.dispose()


def _replace_everywhere(mp: pytest.MonkeyPatch, swaps: dict[Any, Any]) -> None:
    """Swap functions in every app module that imported them by name. Originals are
    matched by identity, so this must see them all before anything is replaced."""
    targets = [
        (mod, attr, swaps[val])
        for name, mod in list(sys.modules.items())
        if name == "app" or name.startswith("app.")
        for attr, val in list(vars(mod).items())
        if any(val is k for k in swaps)
    ]
    assert targets, "nothing to patch"
    for mod, attr, new in targets:
        mp.setattr(mod, attr, new)


def _new_bank(j: Journey) -> tuple[str, str]:
    """A bank as it is on its first day: approved and licensed for personal loans, nothing set up
    by hand. The product brings its workflow (db/115) and every package has Deals (db/136)."""
    bank, name = str(uuid.uuid4()), "Golden Path Bank"
    j.sql(
        """INSERT INTO institution.institution
             (id, name, legal_name, institution_type, country, approved, onboarding_stage,
              primary_contact_email)
           VALUES (CAST(:i AS uuid), :n, :n, 'bank', 'MU', true, 'approved', 'golden@zz.mu')""",
        {"i": bank, "n": name},
    )
    j.sql(
        """INSERT INTO institution.product_config (institution_id, product_id, enabled)
           SELECT CAST(:i AS uuid), id, true FROM catalog.product WHERE code = 'personal_loan'""",
        {"i": bank},
    )
    # Ficium's commission for this bank: a deal can't be booked without a rate.
    j.sql(
        """INSERT INTO billing.commission_rule
             (institution_id, rate, effective_from, reason, command_id, set_by, approved_by)
           VALUES (CAST(:i AS uuid), 0.005, current_date - 1, 'Golden path test rate',
                   gen_random_uuid(), gen_random_uuid(), gen_random_uuid())""",
        {"i": bank},
    )
    return bank, name


def _approve_credit_in_house(j: Journey) -> None:
    """The bank decides credit in its own committee (two people, both must agree) instead of
    its own credit system."""
    _person(j, "chair", "checks")
    # A seat holds the person's login (auth_user_id), as the portal saves it.
    j.sql(
        """UPDATE institution.pipeline_stage_def SET decision_source = 'internal'
            WHERE institution_id = CAST(:i AS uuid) AND approval_route""",
        {"i": j.bank},
    )
    j.sql(
        """WITH c AS (
             INSERT INTO institution.approval_committee
               (institution_id, name, quorum_type, created_by)
             VALUES (CAST(:i AS uuid), 'Credit committee', 'unanimous', gen_random_uuid())
             RETURNING id),
           seats AS (
             INSERT INTO institution.committee_member (committee_id, member_id, role, created_by)
             SELECT c.id, v.m, v.r, gen_random_uuid()
               FROM c, (VALUES (CAST(:chair AS uuid), 'chair'),
                               (CAST(:approver AS uuid), 'member')) v(m, r)),
           t AS (
             INSERT INTO institution.approval_template
               (institution_id, name, entity_type, status, created_by, approved_by)
             VALUES (CAST(:i AS uuid), 'Credit', 'facility', 'active', gen_random_uuid(),
                     gen_random_uuid())
             RETURNING id),
           s AS (
             INSERT INTO institution.approval_stage_def
               (template_id, seq, name, stage_type, committee_id, sla_hours)
             SELECT t.id, 1, 'Credit committee', 'committee', c.id, 48 FROM t, c)
           INSERT INTO institution.doa_rule
             (institution_id, entity_type, priority, conditions, template_id, created_by)
           SELECT CAST(:i AS uuid), 'facility', 9999, '{}'::jsonb, id, gen_random_uuid() FROM t""",
        {"i": j.bank, **{k: j.people[k]["sub"] for k in ("chair", "approver")}},
    )


def _sqlalchemy_dsn(dsn: str) -> str:
    return dsn.replace("postgres://", "postgresql+psycopg2://", 1).replace(
        "postgresql://", "postgresql+psycopg2://", 1
    )


def ok(r: httpx.Response, step: str, *codes: int) -> Any:
    assert r.status_code in (codes or (200, 201)), f"{step}: HTTP {r.status_code} {r.text[:600]}"
    return r.json() if r.content else None


# --------------------------------------------------------------------------
# The journey
# --------------------------------------------------------------------------
@pytest.mark.parametrize("credit", ["own credit system", "own committee"])
def test_golden_path(journey: Journey, credit: str) -> None:
    j = journey
    _person(j, "officer", "works")
    _person(j, "approver", "checks")
    _person(j, "admin", "admin")
    request_id, anon_id = str(uuid.uuid4()), str(uuid.uuid4())
    if not j.sql(
        "SELECT can_bid FROM institution.compliance WHERE institution_id = CAST(:i AS uuid)",
        {"i": j.bank},
    )[0][0]:
        # Reported separately by test_go_live. Here the bank gets its documents
        # (inside the rolled-back transaction) so the rest of the journey is tested.
        j.say("0. The bank has no approved compliance documents: adding them for this run only")
        j.sql(
            """INSERT INTO institution.doc
                   (institution_id, doc_type_id, storage_path, file_name, mime_type,
                    status, uploaded_at)
                 SELECT CAST(:i AS uuid), dt.id, 'golden/' || dt.code || '.pdf', dt.code || '.pdf',
                        'application/pdf', 'approved', now()
                   FROM institution.doc_type dt
                  WHERE dt.code = ANY (SELECT unnest(missing_docs) FROM institution.compliance
                                        WHERE institution_id = CAST(:i AS uuid))""",
            {"i": j.bank},
        )

    if credit == "own committee":
        _approve_credit_in_house(j)

    # 1 ── Borrower publishes a request (signed contract event) ───────────────
    j.say("1. Borrower publishes a personal loan request")
    env = {
        "id": f"evt_{uuid.uuid4().hex[:24]}",
        "type": "request.published",
        "version": 1,
        "source": "borrower",
        "occurred_at": _now(minutes=-10),
        "aggregate_id": request_id,
        "sequence": 1,
        "data": {
            "request_id": request_id,
            "anon_borrower_id": anon_id,
            "product_type": "personal_loan",
            "amount": 400000,
            "currency": "MUR",
            "term_months": 48,
            "max_rate": None,
            "decision_deadline": _now(days=7),
            "allocation_mode": None,
            "allocations": [],
            "phase1": {
                "loan_purpose": "Home renovation",
                "kyc_verified": True,
                "employment_status": "employed",
                "gross_monthly_income": 85000,
                "dsr_current_pct": 12.5,
                "risk_tier": "B",
                "age": 34,
            },
            "created_at": _now(minutes=-10),
        },
    }
    fc.validate_event(env)
    ok(j.signed("/integration/v1/events", env, B2I_KEY), "publish request", 200, 202)
    status = j.sql(
        "SELECT status FROM marketplace.request WHERE id = CAST(:r AS uuid)", {"r": request_id}
    )
    assert status, "1: the request never reached the marketplace"
    assert status[0][0] == "bidding", f"1: request is '{status[0][0]}', not open for bids"

    # 2 ── The bank sees it, anonymised ──────────────────────────────────────
    j.say("2. Bank officer finds it in the marketplace (no identity)")
    listed = ok(j.call("officer", "GET", "/marketplace/requests"), "marketplace list")
    rows = (
        listed if isinstance(listed, list) else listed.get("items") or listed.get("requests") or []
    )
    mine = [r for r in rows if str(r.get("id")) == request_id]
    assert mine, "2: the officer can't see the new request in the marketplace"
    leaked = {"full_name", "email", "phone", "consumer_id", "employer"} & set(mine[0])
    assert not leaked, f"2: identity fields visible before acceptance: {leaked}"

    # 3 ── Bid, four eyes ────────────────────────────────────────────────────
    j.say("3. Officer bids; it waits for a second person")
    sub = ok(
        j.call(
            "officer",
            "POST",
            "/marketplace/bids",
            json={
                "request_id": request_id,
                "rate": 0.0675,
                "rate_type": "fixed",
                "amount_offered": 400000,
                "term_months": 48,
            },
        ),
        "submit bid",
    )
    assert sub["status"] == "pending_approval", sub
    action_id = sub["action_id"]
    r = j.call("officer", "POST", f"/approvals/{action_id}/approve", json={})
    assert r.status_code >= 400, "3: the officer approved their own bid (four eyes broken)"
    j.say("   approver signs it off")
    ok(
        j.call("approver", "POST", f"/approvals/{action_id}/approve", json={"note": "ok"}),
        "approve bid",
    )
    bid = j.sql(
        """SELECT id, status, rate FROM marketplace.bid
                   WHERE request_id = CAST(:r AS uuid) AND institution_id = CAST(:i AS uuid)""",
        {"r": request_id, "i": j.bank},
    )
    assert bid and bid[0][1] in ("submitted", "under_review"), (
        f"3: no live bid after approval: {bid}"
    )
    bid_id = str(bid[0][0])

    # 4 ── Borrower is told, in contract form ────────────────────────────────
    j.say("4. Borrower side receives a contract-valid offer")
    out = j.sql(
        """SELECT envelope FROM integration.outbox
                   WHERE aggregate_id = :a AND type = 'bid.placed' ORDER BY sequence""",
        {"a": bid_id},
    )
    if not out:
        out = j.sql(
            """SELECT envelope FROM integration.outbox
                       WHERE type = 'bid.placed' AND envelope->'data'->>'request_id' = :r""",
            {"r": request_id},
        )
    errs = j.sql(
        "SELECT stage, error FROM integration.emit_error WHERE aggregate_id = :a", {"a": bid_id}
    )
    assert out, f"4: no bid.placed event queued for the borrower app (publisher errors: {errs})"
    offer = out[-1][0]
    fc.validate_event(offer)
    assert j.bank_name not in json.dumps(offer["data"].get("phase1", {})), offer

    # 5 ── Acceptance: the one synchronous call ──────────────────────────────
    j.say("5. Borrower accepts; identity released to the bank only")
    accept = {
        "bid_id": bid_id,
        "request_id": request_id,
        "anon_borrower_id": anon_id,
        "consent_ref": "consent_golden",
        "released_identity": {
            "full_name": "Golden Path Borrower",
            "email": "golden.borrower@example.com",
            "phone": "+230 5555 0000",
        },
    }
    fc.validate_acceptance_request(accept)
    idem = f"golden-{uuid.uuid4()}"
    first = ok(
        j.signed("/integration/v1/acceptances", accept, ACCEPT_KEY, **{"Idempotency-Key": idem}),
        "accept",
    )
    fc.validate_acceptance_response(first)
    pipeline_id = first["pipeline_id"]
    assert first["institution"]["institution_id"] == j.bank
    again = ok(
        j.signed("/integration/v1/acceptances", accept, ACCEPT_KEY, **{"Idempotency-Key": idem}),
        "accept replay",
    )
    assert again == first, "5: a retried acceptance gave a different answer"

    # 6 ── Reveal to the winning bank ────────────────────────────────────────
    j.say("6. The bank sees who the borrower is")
    rev = ok(j.call("officer", "GET", f"/marketplace/bids/{bid_id}/reveal"), "reveal")
    assert "Golden Path Borrower" in json.dumps(rev), (
        f"6: identity not revealed to the winner: {rev}"
    )

    # 7 ── Work the deal through the bank's own stages ────────────────────────────
    j.say("7. Deal opens on the bank's template; working every stage")
    work_deal(j, pipeline_id, anon_id)

    # 8 ── Booked in the core system ─────────────────────────────────────────
    j.say("8. Officer records the booking from the core banking system")
    booked = ok(
        j.call(
            "officer",
            "POST",
            f"/pipelines/{pipeline_id}/booking",
            json={
                "core_reference": f"GOLDEN-{uuid.uuid4().hex[:8]}",
                "booked_on": date.today().isoformat(),
                "disbursed_amount": "400000.00",
                "disbursed_on": date.today().isoformat(),
            },
        ),
        "booking",
    )
    assert booked, "8: booking returned nothing"
    # Nothing was switched on for this bank by hand, and Ficium's fee is still on record.
    fee = j.sql(
        """SELECT commission_rate, commission_amt, status FROM billing.commission_event
            WHERE pipeline_id = CAST(:p AS uuid)""",
        {"p": pipeline_id},
    )
    j.say(f"   Ficium's fee: {[tuple(map(str, r)) for r in fee]}")
    assert [(float(r[0]), float(r[1])) for r in fee] == [(0.005, 2000.0)], "8: no fee recorded"

    # 9 ── Borrower kept informed ────────────────────────────────────────────
    j.say("9. Borrower side received the deal's progress")
    types = [
        r[0]
        for r in j.sql(
            """SELECT DISTINCT type FROM integration.outbox
                                    WHERE envelope::text LIKE :p""",
            {"p": f"%{request_id}%"},
        )
    ]
    j.say(f"   events for the borrower: {sorted(types)}")
    for (envelope,) in j.sql(
        "SELECT envelope FROM integration.outbox WHERE envelope::text LIKE :p",
        {"p": f"%{request_id}%"},
    ):
        fc.validate_event(envelope)
    j.say(
        f"   outbound HTTP calls intercepted: {len(j.outbound)}, webhooks recorded: "
        f"{len(j.webhooks)} (none left the test)"
    )


# --------------------------------------------------------------------------
# Stage helpers
# --------------------------------------------------------------------------
def work_deal(j: Journey, pipeline_id: str, anon_id: str) -> dict[str, Any]:
    """Every stage of the deal, the way the bank's setup says, until it completes."""
    for _ in range(30):
        deal = ok(j.call("officer", "GET", f"/pipelines/{pipeline_id}"), "open deal")
        if deal.get("status") != "active":
            break
        stage = _active_stage(deal)
        assert stage, f"7: deal is active but no stage is active: {deal.get('stages')}"
        sid, label = str(stage["id"]), stage.get("label") or stage.get("stage_label")
        j.say(f"   stage {stage.get('position')}: {label} [{stage.get('status')}]")
        _satisfy_documents(j, pipeline_id, sid, anon_id)
        if stage.get("status") == "awaiting_approval":
            _approve_stage(j, pipeline_id, sid, stage)
            continue
        r = j.call(
            "officer",
            "POST",
            f"/pipelines/{pipeline_id}/stages/{sid}/advance",
            json={"notes": "done"},
        )
        if r.status_code == 409 and "credit system" in r.text:
            ok(
                j.call(
                    "admin",
                    "POST",
                    f"/pipelines/{pipeline_id}/credit-decision",
                    json={"outcome": "approved", "external_reference": "GOLDEN-CR-1"},
                ),
                f"credit decision: {label}",
            )
            continue
        res = ok(r, f"advance '{label}'")
        if res.get("status") in ("awaiting_approval", "pending_approval") or res.get(
            "approval_instance_id"
        ):
            _approve_stage(j, pipeline_id, sid, stage)
    else:
        raise AssertionError("7: the deal never finished (30 steps)")
    assert deal["status"] == "completed", (
        f"7: deal ended '{deal['status']}': {deal.get('closed_reason')}"
    )
    return deal


def _active_stage(deal: dict[str, Any]) -> dict[str, Any] | None:
    for s in deal.get("stages") or []:
        if s.get("status") in ("active", "awaiting_approval"):
            return s
    return None


def _satisfy_documents(j: Journey, pipeline_id: str, stage_id: str, anon_id: str) -> None:
    """Every required document for this stage: provided (by the borrower through the
    contract, or by the bank), then verified by a second person."""
    docs = ok(j.call("officer", "GET", f"/pipelines/{pipeline_id}/documents"), "document checklist")
    stage_def = j.sql(
        "SELECT stage_def_id FROM marketplace.pipeline_stage_instance WHERE id = CAST(:s AS uuid)",
        {"s": stage_id},
    )[0][0]
    for d in docs:
        if str(d.get("stage_def_id")) != str(stage_def) or not d.get("mandatory"):
            continue
        if d["status"] in ("verified", "waived"):
            continue
        name = d.get("name")
        if d["status"] in ("required", "rejected"):
            if d.get("provided_by") == "borrower":
                j.say(f"     borrower uploads '{name}' through the contract")
                _borrower_upload(j, pipeline_id, anon_id, str(d["requirement_id"]))
            else:
                j.say(f"     bank uploads '{name}'")
                up = ok(
                    j.call(
                        "officer",
                        "POST",
                        f"/pipelines/{pipeline_id}/documents/{d['id']}/upload-url",
                        json={
                            "file_name": "golden.pdf",
                            "mime_type": "application/pdf",
                            "file_size": len(PDF),
                        },
                    ),
                    f"upload url: {name}",
                )
                ok(
                    j.call(
                        "officer",
                        "POST",
                        f"/pipelines/{pipeline_id}/documents/{d['id']}/receive",
                        json={
                            "storage_path": up.get("storage_path") or up.get("path"),
                            "file_name": "golden.pdf",
                            "mime_type": "application/pdf",
                            "file_size": len(PDF),
                        },
                    ),
                    f"receive: {name}",
                )
        j.say(f"     approver verifies '{name}'")
        ok(
            j.call(
                "approver", "POST", f"/pipelines/{pipeline_id}/documents/{d['id']}/verify", json={}
            ),
            f"verify: {name}",
        )


def _borrower_upload(j: Journey, pipeline_id: str, anon_id: str, requirement_id: str) -> None:
    slot = {
        "pipeline_id": pipeline_id,
        "anon_borrower_id": anon_id,
        "requirement_id": requirement_id,
        "file_name": "golden.pdf",
        "mime_type": "application/pdf",
        "size_bytes": len(PDF),
        "source": "new",
    }
    fc.validate_document_upload_request(slot)
    up = ok(
        j.signed("/integration/v1/deal-documents/uploads", slot, ACCEPT_KEY), "borrower upload slot"
    )
    path = "/" + up["upload_url"].split("://", 1)[1].split("/", 1)[1]
    r = j.c.put(
        path,
        content=PDF,
        headers={"Content-Type": "application/pdf", fc.SIGNATURE_HEADER: fc.sign(PDF, ACCEPT_KEY)},
    )
    j.committed()
    ok(r, "borrower upload content")
    done = {
        "upload_id": up["upload_id"],
        "pipeline_id": pipeline_id,
        "anon_borrower_id": anon_id,
        "sha256": hashlib.sha256(PDF).hexdigest(),
    }
    ok(
        j.signed(
            f"/integration/v1/deal-documents/uploads/{up['upload_id']}/complete", done, ACCEPT_KEY
        ),
        "borrower upload complete",
    )


def _approve_stage(j: Journey, pipeline_id: str, stage_id: str, stage: dict[str, Any]) -> None:
    inst = j.sql(
        """SELECT approval_instance_id FROM marketplace.pipeline_stage_instance
                    WHERE id = CAST(:s AS uuid)""",
        {"s": stage_id},
    )[0][0]
    if inst is None:
        j.say("     checker signs off the stage")
        ok(
            j.call(
                "approver", "POST", f"/pipelines/{pipeline_id}/stages/{stage_id}/approve", json={}
            ),
            "stage approve",
        )
        return
    for _ in range(10):
        pending = j.sql(
            """
            SELECT asi.id, m.id AS member_id, m.auth_user_id, sd.name
              FROM institution.approval_stage_instance asi
              JOIN institution.approval_instance ai ON ai.id = asi.instance_id
              JOIN institution.approval_stage_def sd ON sd.id = asi.stage_def_id
              JOIN institution.member m ON m.institution_id = ai.institution_id AND m.active
             WHERE asi.instance_id = CAST(:i AS uuid) AND asi.status = 'active'
               -- the engine's own rule, not a copy of it: whoever approvals_cast would accept
               AND m.auth_user_id IS DISTINCT FROM ai.entity_maker_id
               AND institution.approvals_is_eligible(asi.id, m.auth_user_id)
               AND NOT EXISTS (SELECT 1 FROM institution.approval_action a
                                WHERE a.stage_instance_id = asi.id
                                  AND a.actor_id = m.auth_user_id)
             ORDER BY asi.seq, m.created_at LIMIT 1""",
            {"i": str(inst)},
        )
        if not pending:
            st = j.sql(
                "SELECT status FROM institution.approval_instance WHERE id = CAST(:i AS uuid)",
                {"i": str(inst)},
            )[0][0]
            if st == "approved":
                return
            raise AssertionError(f"7: credit approval is '{st}' and nobody can act on it")
        asi, member_id, auth_uid, step = pending[0]
        key = f"approver-{str(member_id)[:6]}"
        if key not in j.people:
            _person(j, key, "", member_id=str(member_id), auth_uid=str(auth_uid))
        j.say(f"     credit approval '{step}': {key} approves")
        ok(
            j.call(
                key,
                "POST",
                f"/approval-engine/instances/{inst}/actions",
                json={"stage_instance_id": str(asi), "action": "approve", "comment": "golden path"},
            ),
            "credit approval vote",
        )
    raise AssertionError("7: credit approval never completed")


def _now(days: int = 0, minutes: int = 0) -> str:
    # Inside one transaction now() is frozen at its start, so "just now" in the
    # past keeps the request inside its bid window.
    at = datetime.now(UTC) + timedelta(days=days, minutes=minutes)
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")
