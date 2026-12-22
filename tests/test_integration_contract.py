"""Contract v1 plumbing: inbound endpoint, dispatcher, outbox. No database:
the SQL side is exercised by the DB smoke test recorded in db/011_integration.sql."""

from __future__ import annotations

import json
from typing import Any

import ficium_contract as fc
import httpx
import pytest
from fastapi.testclient import TestClient

B2I = "b2i-test-key"
I2B = "i2b-test-key"


def ping(
    source: str = "borrower", seq: int = 1, event_id: str = "evt_0123456789abcdef"
) -> dict[str, Any]:
    return {
        "id": event_id,
        "type": "ping",
        "version": 1,
        "source": source,
        "occurred_at": "2026-10-01T09:00:00Z",
        "aggregate_id": "ping",
        "sequence": seq,
        "data": {},
    }


@pytest.fixture()
def client(monkeypatch):
    import app.main as m
    from app.api import integration as api

    async def _noop() -> None:
        return None

    monkeypatch.setattr(m, "init_pool", _noop)
    monkeypatch.setattr(m, "close_pool", _noop)
    monkeypatch.setattr(m.settings, "integration_b2i_verify_keys", f"old-key,{B2I}")
    monkeypatch.setattr(m.settings, "integration_i2b_signing_key", "")  # no dispatcher in tests
    recorded: list[dict[str, Any]] = []

    notified: list[str] = []

    def fake_record(env: dict[str, Any]) -> tuple[str, bool]:
        recorded.append(env)
        return "apply", env.get("type") == "request.published"

    monkeypatch.setattr(api, "_notify_new_request", lambda rid: notified.append(rid))

    monkeypatch.setattr(api, "_record_and_apply", fake_record)
    with TestClient(m.app) as c:
        c.recorded = recorded  # type: ignore[attr-defined]
        c.notified = notified  # type: ignore[attr-defined]
        yield c


def post(
    client: TestClient,
    env: Any,
    key: str = B2I,
    raw: bytes | None = None,
    header: str | None = None,
):
    body = raw if raw is not None else json.dumps(env).encode()
    h = header if header is not None else fc.sign(body, key.encode())
    return client.post(
        "/integration/v1/events",
        content=body,
        headers={"Content-Type": "application/json", fc.SIGNATURE_HEADER: h},
    )


def test_valid_ping_is_recorded(client):
    r = post(client, ping())
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "apply"
    assert len(client.recorded) == 1


def test_rotated_old_key_still_accepted(client):
    assert post(client, ping(), key="old-key").status_code == 200


def test_bad_signature_rejected_and_not_recorded(client):
    assert post(client, ping(), key="wrong").status_code == 401
    assert post(client, ping(), header="garbage").status_code == 401
    body = json.dumps(ping()).encode()
    tampered = body.replace(b'"sequence": 1', b'"sequence": 9')
    assert post(client, None, raw=tampered, header=fc.sign(body, B2I.encode())).status_code == 401
    assert client.recorded == []


def test_contract_violation_rejected(client):
    bad = ping()
    bad["version"] = 2
    r = post(client, bad)
    assert r.status_code == 422
    assert client.recorded == []


def test_events_from_institution_side_rejected(client):
    assert post(client, ping(source="institution")).status_code == 403
    assert client.recorded == []


def test_unhandled_type_not_recorded_so_sender_retries(client, monkeypatch):
    from app.api import integration as api

    # a type with no handler: 501 and NOT recorded, so the sender retries (every borrower-side
    # type is handled since chat moved to the contract, so remove one for this test)
    monkeypatch.delitem(api.HANDLERS, "chat.message")
    r = post(client, json.load(open("tests/fixtures/chat-from-borrower.json")))
    assert r.status_code == 501
    assert client.recorded == []


def test_institution_side_events_are_refused(client):
    r = post(client, json.load(open("tests/fixtures/bid-placed.json")))
    assert r.status_code == 403
    assert client.recorded == []


def test_request_published_is_accepted_and_recorded(client):
    r = post(client, json.load(open("tests/fixtures/request-published.json")))
    assert r.status_code == 200, r.text
    assert len(client.recorded) == 1 and client.recorded[0]["type"] == "request.published"


def test_request_with_an_employer_name_is_rejected_by_the_contract(client):
    env = json.load(open("tests/fixtures/request-published.json"))
    env["data"]["phase1"]["employer"] = "Example Ltd"
    r = post(client, env)
    assert r.status_code == 422
    assert client.recorded == []


class _Rec:
    def __init__(self, is_new: bool = False) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.is_new = is_new

    def execute(self, stmt, params=None):
        self.calls.append((" ".join(str(stmt).split()), params or {}))
        rec = self

        class _R:
            def scalar_one(self):  # noqa: ANN201
                return rec.is_new

        return _R()


@pytest.mark.parametrize(
    ("etype", "fn"),
    [
        ("request.published", "apply_request_published"),
        ("request.status_changed", "apply_request_status_changed"),
    ],
)
def test_request_handlers_call_the_matching_sql_function(etype, fn):
    from app.api import integration as api

    rec = _Rec(is_new=True)
    env = {
        "id": "evt_0123456789abcdef",
        "type": etype,
        "sequence": 3,
        "aggregate_id": "r",
        "data": {"request_id": "r"},
    }
    is_new = api.HANDLERS[etype](rec, env)
    # shadow first, then the live marketplace (db/034): no App DB read anywhere
    assert len(rec.calls) == (4 if etype == "request.published" else 2)
    assert f"integration.{fn}(" in rec.calls[0][0]
    assert json.loads(rec.calls[0][1]["e"]) == env
    assert "integration.apply_request_live(" in rec.calls[1][0] and rec.calls[1][1] == {"r": "r"}
    # only a newly published request alerts institutions
    assert is_new is (etype == "request.published")


@pytest.mark.parametrize(("sent", "stored"), [(True, True), (False, False), (None, False)])
def test_published_records_named_bidder_consent(sent, stored):
    """Contract 1.11.0: only an explicit true is consent; absent or false is no."""
    from app.api import integration as api

    rec = _Rec(is_new=True)
    data: dict[str, Any] = {"request_id": "r"}
    if sent is not None:
        data["named_bidder_consent"] = sent
    env = {"id": "evt_0123456789abcdef", "type": "request.published", "sequence": 1,
           "aggregate_id": "r", "data": data}
    api.HANDLERS["request.published"](rec, env)
    sql, params = rec.calls[2]
    assert "SET named_bidder_consent" in sql and params == {"c": stored, "r": "r"}


def test_published_replaces_the_client_details_every_time():
    """Contract 1.13.0: absent means anonymous, and a later publish without them clears them."""
    from app.api import integration as api

    for data, stored in (({"client_details": {"phone": "+230 5"}}, {"phone": "+230 5"}), ({}, {})):
        rec = _Rec(is_new=True)
        api.HANDLERS["request.published"](rec, {
            "id": "evt_0123456789abcdef", "type": "request.published", "sequence": 1,
            "aggregate_id": "r", "data": {"request_id": "r", **data}})
        sql, params = rec.calls[3]
        assert "set_request_client" in sql and json.loads(params["d"]) == stored


def _disclosed_env() -> dict[str, Any]:
    return {
        "id": "evt_0123456789abcdef",
        "type": "request.identity_disclosed",
        "source": "borrower",
        "data": {"request_id": "r", "institution_id": "i", "bid_id": "b"},
    }


@pytest.mark.parametrize("outcome", ["stored", "refused:no_consent", "refused:not_a_named_bidder"])
def test_identity_disclosed_goes_through_the_guarded_sql_function(outcome):
    """The handler never writes the identity itself: db/107's function checks consent and a
    named bid, and refuses otherwise."""
    from app.api import integration as api

    rec = _Rec(is_new=outcome)  # type: ignore[arg-type]
    api.HANDLERS["request.identity_disclosed"](rec, _disclosed_env())
    assert len(rec.calls) == 1 and "integration.apply_identity_disclosed(" in rec.calls[0][0]
    assert all("INSERT" not in c[0] for c in rec.calls)


def test_new_request_alerts_institutions_after_commit(client):
    env = json.load(open("tests/fixtures/request-published.json"))
    assert post(client, env).status_code == 200
    assert client.notified == [env["aggregate_id"]]


def test_disabled_without_keys(client, monkeypatch):
    import app.main as m

    monkeypatch.setattr(m.settings, "integration_b2i_verify_keys", "")
    assert post(client, ping()).status_code == 503


# ── dispatcher ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("status", "expected"), [(200, "delivered"), (503, "failed"), (401, "failed")]
)
async def test_dispatcher_signs_sends_and_marks(monkeypatch, status, expected):
    from app.integration import dispatcher as d

    env = ping(source="institution")
    marks: list[tuple[str, bool, str]] = []
    monkeypatch.setattr(d.settings, "integration_i2b_signing_key", I2B)
    monkeypatch.setattr(d.settings, "integration_peer_url", "https://borrower.test/api/integration")
    monkeypatch.setattr(d, "_claim", lambda n: [(env["id"], env)])

    def fake_mark(event_id: str, ok: bool, err: str) -> str:
        marks.append((event_id, ok, err))
        return "delivered" if ok else "pending"

    monkeypatch.setattr(d, "_mark", fake_mark)
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(status, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        await d.dispatch_once(c)

    assert len(seen) == 1
    fc.verify(seen[0].headers[fc.SIGNATURE_HEADER], seen[0].content, [I2B.encode()])
    assert json.loads(seen[0].content) == env
    assert marks[0][1] is (expected == "delivered")


async def test_dispatcher_network_error_marks_failed(monkeypatch):
    from app.integration import dispatcher as d

    env = ping(source="institution")
    marks: list[bool] = []
    monkeypatch.setattr(d.settings, "integration_i2b_signing_key", I2B)
    monkeypatch.setattr(d.settings, "integration_peer_url", "https://borrower.test/api/integration")
    monkeypatch.setattr(d, "_claim", lambda n: [(env["id"], env)])
    monkeypatch.setattr(d, "_mark", lambda i, ok, e: marks.append(ok) or "pending")

    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(boom)) as c:
        await d.dispatch_once(c)
    assert marks == [False]


# ── outbox ─────────────────────────────────────────────────────────────────
class FakeResult:
    def __init__(self, v: Any) -> None:
        self.v = v

    def scalar_one(self) -> Any:
        return self.v


class FakeSession:
    def __init__(self, env: dict[str, Any]) -> None:
        self.env = env

    def execute(self, *_a: Any, **_k: Any) -> FakeResult:
        return FakeResult(self.env)


def test_enqueue_validates_what_the_db_built():
    from app.integration.outbox import enqueue

    ok = ping(source="institution")
    assert enqueue(FakeSession(ok), "ping", "ping", {}) == ok  # type: ignore[arg-type]
    with pytest.raises(fc.ContractError):
        enqueue(FakeSession(ping(source="martian")), "ping", "ping", {})  # type: ignore[arg-type]


async def test_dispatcher_never_sends_an_event_that_breaks_the_contract(monkeypatch):
    from app.integration import dispatcher as d

    bad = ping(source="institution")
    bad["type"] = "bid.placed"  # a bid.placed with ping's empty data: invalid
    marks: list[tuple[str, bool, str]] = []
    monkeypatch.setattr(d.settings, "integration_i2b_signing_key", I2B)
    monkeypatch.setattr(d.settings, "integration_peer_url", "https://borrower.test/api/integration")
    monkeypatch.setattr(d, "_claim", lambda n: [(bad["id"], bad)])
    monkeypatch.setattr(d, "_mark", lambda i, ok, e: marks.append((i, ok, e)) or "pending")
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        counts = await d.dispatch_once(c)
    assert sent == []  # nothing left the building
    assert marks and marks[0][1] is False and marks[0][2].startswith("contract violation")
    assert counts["pending"] == 1


async def test_dispatcher_sends_a_real_bid_payload(monkeypatch):
    from app.integration import dispatcher as d

    env = json.load(open("tests/fixtures/bid-placed.json"))
    monkeypatch.setattr(d.settings, "integration_i2b_signing_key", I2B)
    monkeypatch.setattr(d.settings, "integration_peer_url", "https://borrower.test/api/integration")
    monkeypatch.setattr(d, "_claim", lambda n: [(env["id"], env)])
    monkeypatch.setattr(d, "_mark", lambda i, ok, e: "delivered" if ok else "pending")
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        counts = await d.dispatch_once(c)
    assert len(sent) == 1 and counts["delivered"] == 1


def test_borrower_chat_message_is_accepted(client):
    r = post(client, json.load(open("tests/fixtures/chat-from-borrower.json")))
    assert r.status_code == 200 and client.recorded


def _chat_env(**data):
    base = {
        "message_id": "m1",
        "request_id": "r1",
        "institution_id": "i1",
        "sender_side": "borrower",
        "template_code": "q.insurance",
        "params": {},
        "body": "Is insurance required for this facility?",
        "sent_at": "2026-10-18T09:00:00Z",
    }
    return {"id": "evt_0123456789abcdef", "type": "chat.message", "data": {**base, **data}}


def test_chat_handler_stores_a_matching_borrower_message():
    from app.api import integration as api

    rec = _Rec()
    api.HANDLERS["chat.message"](rec, _chat_env())
    assert len(rec.calls) == 1 and "integration.apply_chat_message(" in rec.calls[0][0]


@pytest.mark.parametrize(
    "data",
    [
        {"body": "Call me on 5555 1234"},  # body differs from its template
        {
            "template_code": "a.rate_final",
            "body": "The offered rate is final.",
        },  # bank template from a borrower
        {"sender_side": "institution"},  # only borrower messages come this way
    ],
)
def test_chat_handler_drops_what_does_not_render(data):
    from app.api import integration as api

    rec = _Rec()
    api.HANDLERS["chat.message"](rec, _chat_env(**data))
    assert rec.calls == []
