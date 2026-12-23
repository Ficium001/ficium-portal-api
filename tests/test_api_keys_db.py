"""API keys from request to revocation, on a real database (db/116)."""
# ruff: noqa: E501
from __future__ import annotations

from typing import Any

import pytest

NEW = {"label": "Loan system", "scopes": ["bids:read", "marketplace:read"]}


def _pending(api: Any, who: str) -> list[dict[str, Any]]:
    return [a for a in api(who).get("/approvals/pending").json() if a["action_category"].startswith("api_key")]


def _live_key(api: Any, **over: Any) -> dict[str, Any]:
    made = api("ann").post("/api-keys", json={**NEW, **over}).json()
    assert api("bob").post(f"/approvals/{made['action_id']}/approve", json={}).status_code == 200
    return made


def test_a_key_needs_a_second_administrator_then_works(bank: Any, api: Any) -> None:
    made = api("ann").post("/api-keys", json=NEW)
    assert made.status_code == 201, made.text
    key = made.json()
    assert key["status"] == "pending" and key["requested_by"] == "Ann"
    assert key["raw_key"].startswith(key["key_prefix"]) and len(key["key_prefix"]) == 17

    early = api(key=key["raw_key"]).get("/v1/bids")
    assert early.status_code == 401 and "second administrator" in early.json()["detail"]
    # The one who asked cannot approve it; staff neither see nor decide it, with inst:settings or not.
    assert api("ann").post(f"/approvals/{key['action_id']}/approve", json={}).status_code == 400
    assert _pending(api, "sam") == []
    assert api("sam").post(f"/approvals/{key['action_id']}/approve", json={}).status_code == 403

    # What the approver reads comes from the database, in words, and holds no secret.
    [request] = _pending(api, "bob")
    shown = {r["field"]: r["after"] for r in request["change"]["rows"]}
    assert shown["Name"] == "Loan system" and shown["Can do"] == "bids:read, marketplace:read" and shown["Works until"]
    assert key["raw_key"] not in str(request)

    assert api("bob").post(f"/approvals/{key['action_id']}/approve", json={}).status_code == 200
    assert api(key=key["raw_key"]).get("/v1/bids").json()["bids"] == []
    [row] = [k for k in api("ann").get("/api-keys").json() if k["id"] == key["id"]]
    assert row["status"] == "active" and row["approved_by"] == "Bob" and row["last_used_at"]
    assert "raw_key" not in row and "key_hash" not in row
    assert bank.audit("api_key.create.approved") == 1


def test_revoking_is_instant_and_on_the_record(bank: Any, api: Any) -> None:
    # It used to answer 500 and the key went on working.
    key = _live_key(api)
    assert api(key=key["raw_key"]).get("/v1/bids").status_code == 200
    before = bank.audit("api_key.revoked")
    assert api("bob").post(f"/api-keys/{key['id']}/revoke").json() == {"id": key["id"], "status": "revoked"}
    gone = api(key=key["raw_key"]).get("/v1/bids")
    assert gone.status_code == 401 and gone.json()["detail"] == "This API key was revoked."
    [row] = [k for k in api("ann").get("/api-keys").json() if k["id"] == key["id"]]
    assert row["status"] == "revoked" and row["revoked_by"] == "Bob"
    assert bank.audit("api_key.revoked") == before + 1
    assert api("bob").post(f"/api-keys/{key['id']}/revoke").status_code == 409


def test_revoking_a_waiting_key_withdraws_the_request(bank: Any, api: Any) -> None:
    key = api("ann").post("/api-keys", json=NEW).json()
    assert api("ann").post(f"/api-keys/{key['id']}/revoke").status_code == 200
    assert _pending(api, "bob") == []
    assert bank.q("SELECT status FROM governance.action WHERE id = %s", key["action_id"]) == "cancelled"
    assert api("bob").post(f"/approvals/{key['action_id']}/approve", json={}).status_code == 400


def test_a_rejected_or_forgotten_request_says_so(bank: Any, api: Any) -> None:
    no = api("ann").post("/api-keys", json=NEW).json()
    assert api("bob").post(f"/approvals/{no['action_id']}/reject", json={"note": "Wrong scopes"}).status_code == 200
    late = api("ann").post("/api-keys", json=NEW).json()
    bank.q("UPDATE governance.action SET expires_at = now() - interval '1 minute' WHERE id = %s", late["action_id"])
    bank.q("SELECT governance.expire_stale_actions()")
    notes = {k["id"]: (k["status"], k["rejection_note"]) for k in api("ann").get("/api-keys").json()}
    assert notes[no["id"]] == ("rejected", "Wrong scopes")
    assert notes[late["id"]] == ("rejected", "Nobody approved it in time.")
    assert api(key=no["raw_key"]).get("/v1/bids").json()["detail"] == "This API key was not approved."


@pytest.mark.parametrize("path,method,body", [
    ("/api-keys", "get", None), ("/api-keys", "post", NEW), ("/webhooks", "get", None),
    ("/webhooks", "post", {"label": "x", "endpoint_url": "https://1.1.1.1/x", "event_types": ["bid.accepted"]}),
])
def test_only_administrators(api: Any, path: str, method: str, body: Any) -> None:
    r = getattr(api("sam"), method)(path, **({"json": body} if body else {}))
    assert r.status_code == 403 and "administrator" in r.json()["detail"]


def test_staff_cannot_reach_it_through_the_general_approval_route_or_the_database(bank: Any, api: Any) -> None:
    for who in ("sam", "ann"):
        r = api(who).post("/approvals/submit", json={"action_category": "api_key.create", "resource_type": "api_key"})
        assert r.status_code == 422
    # Behind the API: a bank session has no right to write these tables, or to ask as staff.
    from app.core.db import tenant_session
    claims = {"sub": bank.uid["sam"], "institution_id": bank.a, "role": "authenticated"}
    from sqlalchemy import text
    for sql, why in (
        ("UPDATE institution.api_key SET active = true", "permission denied"),
        ("INSERT INTO institution.webhook (institution_id, label, endpoint_url, signing_secret) VALUES (gen_random_uuid(),'x','https://x','x')", "permission denied"),
        ("SELECT signing_secret FROM institution.webhook", "permission denied"),
        ("SELECT institution.revoke_api_key(gen_random_uuid())", "Only an administrator"),
        ("SELECT governance.submit('webhook.create','webhook',NULL,'{}')", "Only an administrator"),
        ("SELECT institution.queue_webhook_event(gen_random_uuid(),'bid.accepted','{}')", "permission denied"),
    ):
        with pytest.raises(Exception, match=why), tenant_session(claims) as s:
            s.execute(text(sql))


def test_a_key_lasts_a_year_at_most_and_can_only_do_real_things(bank: Any, api: Any) -> None:
    key = _live_key(api)
    assert bank.q("SELECT expires_at BETWEEN now() + interval '364 days' AND now() + interval '366 days' FROM institution.api_key WHERE id = %s", key["id"])
    assert api("ann").post("/api-keys", json={**NEW, "expires_days": 367}).status_code == 422
    assert api("ann").post("/api-keys", json={**NEW, "scopes": ["webhooks:manage"]}).status_code == 422
    assert api("ann").post("/api-keys", json={**NEW, "scopes": []}).status_code == 422
    bank.q("UPDATE institution.api_key SET created_at = now() - interval '2 days', expires_at = now() - interval '1 day' WHERE id = %s", key["id"])
    r = api(key=key["raw_key"]).get("/v1/bids")
    assert r.status_code == 401 and "expired on" in r.json()["detail"]


def test_a_suspended_bank_is_shut_out_of_every_route(bank: Any, api: Any) -> None:
    key = _live_key(api, scopes=["bids:read", "pipeline:write", "analytics:read"])
    bank.q("UPDATE institution.institution SET suspended_at = now() WHERE id = %s", bank.a)
    try:
        for path in ("/v1/bids", "/v1/analytics/summary", f"/v1/pipeline/{key['id']}/booking/requirements"):
            r = api(key=key["raw_key"]).get(path)
            assert r.status_code == 403 and "suspended" in r.json()["detail"], path
    finally:
        bank.q("UPDATE institution.institution SET suspended_at = NULL WHERE id = %s", bank.a)
    assert api(key=key["raw_key"]).get("/v1/bids").status_code == 200


def test_the_scope_is_checked_and_named(api: Any) -> None:
    key = _live_key(api)
    r = api(key=key["raw_key"]).get("/v1/analytics/summary")
    assert r.status_code == 403 and "analytics:read" in r.json()["detail"]


def test_analytics_answers(api: Any) -> None:
    # 'in_progress' is not a deal status: this was a 500 for everyone.
    key = _live_key(api, scopes=["analytics:read"])
    r = api(key=key["raw_key"]).get("/v1/analytics/summary")
    assert r.status_code == 200, r.text
    assert r.json()["pipelines"]["active_pipelines"] == 0 and r.json()["bids"]["total_bids"] == 0


def test_a_portal_sign_in_does_not_open_the_bank_api(api: Any) -> None:
    for method, path in (("get", "/v1/requests"), ("get", "/v1/bids"), ("post", "/v1/bids"), ("get", "/v1/analytics/summary")):
        r = getattr(api("ann"), method)(path)
        assert r.status_code == 403 and "API key" in r.json()["detail"], path


def test_a_refused_key_is_in_the_log_with_its_bank_and_never_whole(bank: Any, api: Any, capsys: Any) -> None:
    key = _live_key(api)
    api("ann").post(f"/api-keys/{key['id']}/revoke")
    capsys.readouterr()
    api(key=key["raw_key"]).get("/v1/bids")
    out = capsys.readouterr().out
    [line] = [x for x in out.splitlines() if "api_key_refused" in x]
    assert "revoked" in line and key["id"] in line and bank.a in line and key["key_prefix"] in line
    assert key["raw_key"] not in out


def test_one_key_gets_600_calls_a_minute(api: Any) -> None:
    key, other = _live_key(api), _live_key(api)
    codes = [api(key=key["raw_key"]).get("/v1/analytics/summary").status_code for _ in range(601)]
    assert codes.count(403) == 600 and codes[-1] == 429       # 403: no such scope, still counted
    r = api(key=key["raw_key"]).get("/v1/bids")
    assert r.status_code == 429 and 0 < int(r.headers["retry-after"]) <= 60 and "600 per 1 minute" in r.json()["detail"]
    # Nobody else pays for it, and an answer says what is left.
    ok = api(key=other["raw_key"]).get("/v1/bids")
    assert ok.status_code == 200 and ok.headers["x-ratelimit-limit"] == "600" and int(ok.headers["x-ratelimit-remaining"]) == 599
