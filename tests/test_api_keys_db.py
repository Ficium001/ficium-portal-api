"""API keys from request to revocation, on a real database (db/116)."""
# ruff: noqa: E501
from __future__ import annotations

from typing import Any

import pytest

from app.core import api_keys, call_log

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


# ── db/121: replacing a key ──────────────────────────────────────────────────

def test_a_key_is_replaced_without_a_gap(bank: Any, api: Any) -> None:
    old = _live_key(api)
    r = api("ann").post(f"/api-keys/{old['id']}/replace", json={"overlap_days": 7})
    assert r.status_code == 201, r.text
    new = r.json()
    assert new["scopes"] == old["scopes"] and new["label"] == old["label"] and new["replaces"] == old["key_prefix"]
    # Asked, not yet approved: the old key is untouched.
    assert bank.q("SELECT expires_at > now() + interval '300 days' FROM institution.api_key WHERE id = %s", old["id"])
    assert api("ann").post(f"/api-keys/{old['id']}/replace", json={}).status_code == 409
    [request] = [a for a in _pending(api, "bob") if a["id"] == new["action_id"]]
    assert {x["field"]: x["after"] for x in request["change"]["rows"]}["Replaces"] == \
        f"{old['key_prefix']}..., which stops 7 days after approval"

    assert api("bob").post(f"/approvals/{new['action_id']}/approve", json={}).status_code == 200
    for k in (old, new):
        assert api(key=k["raw_key"]).get("/v1/bids").status_code == 200
    rows = {k["id"]: k for k in api("ann").get("/api-keys").json()}
    assert rows[old["id"]]["replaced_by"] == new["key_prefix"]
    assert bank.q("SELECT expires_at BETWEEN now() + interval '6 days' AND now() + interval '8 days' FROM institution.api_key WHERE id = %s", old["id"])


def test_a_refused_replacement_leaves_the_old_key_alone(bank: Any, api: Any) -> None:
    old = _live_key(api)
    new = api("ann").post(f"/api-keys/{old['id']}/replace", json={}).json()
    api("bob").post(f"/approvals/{new['action_id']}/reject", json={"note": "Not now"})
    assert bank.q("SELECT expires_at > now() + interval '300 days' FROM institution.api_key WHERE id = %s", old["id"])
    assert api("ann").post(f"/api-keys/{old['id']}/replace", json={}).status_code == 201       # it can be asked again
    assert api("zoe").post(f"/api-keys/{old['id']}/replace", json={}).status_code == 409
    assert api("sam").post(f"/api-keys/{old['id']}/replace", json={}).status_code == 403


def test_the_bank_is_told_before_a_key_ends(bank: Any, api: Any) -> None:
    bank.q("DELETE FROM public.portal_notifications")
    key = _live_key(api, label="Core banking")
    mine = lambda: [a for a in api_keys.warn_expiring() if "Core banking" in a.title]  # noqa: E731
    assert mine() == []
    bank.q("UPDATE institution.api_key SET created_at = now() - interval '340 days', expires_at = now() + interval '25 days' WHERE id = %s", key["id"])
    [alert] = mine()
    assert sorted(alert.emails) == ["ann@bank.test", "bob@bank.test"] and key["key_prefix"] in alert.body
    assert mine() == []
    bank.q("UPDATE institution.api_key SET expires_at = now() + interval '5 days' WHERE id = %s", key["id"])
    assert len(mine()) == 1 and mine() == []
    assert bank.q("SELECT count(*) FROM public.portal_notifications WHERE title LIKE '%%Core banking'") == 2


# ── db/121: the call log ─────────────────────────────────────────────────────

def _calls(api: Any, who: str = "ann", **params: Any) -> list[dict[str, Any]]:
    call_log.flush()
    r = api(who).get("/api-keys/calls", params=params)
    assert r.status_code == 200, r.text
    return r.json()["calls"]


def test_the_bank_sees_every_call_and_why_one_failed(bank: Any, api: Any) -> None:
    key = _live_key(api)
    ok = api(key=key["raw_key"]).get("/v1/bids?status=submitted")
    no = api(key=key["raw_key"]).get("/v1/analytics/summary")
    api("ann").post(f"/api-keys/{key['id']}/revoke")
    api(key=key["raw_key"]).get("/v1/bids")
    api(key="fic_live_" + "0" * 64).get("/v1/bids")             # nobody's key: nobody's log
    rows = _calls(api, key_id=key["id"])
    assert [(c["path"], c["status"], c["error"]) for c in rows] == [
        ("/v1/bids", 401, "api_key_revoked"), ("/v1/analytics/summary", 403, "missing_scope"), ("/v1/bids", 200, None)]
    assert "analytics:read" in rows[1]["message"] and rows[0]["key_prefix"] == key["key_prefix"]
    # The id in the answer finds the call.
    assert [c["id"] for c in _calls(api, q=no.headers["x-request-id"])] == [rows[1]["id"]]
    assert no.json()["request_id"] == no.headers["x-request-id"] and ok.headers["x-request-id"] == rows[2]["request_id"]
    assert len(_calls(api, key_id=key["id"], result="failed")) == 2
    assert len(_calls(api, key_id=key["id"], q="/v1/ana")) == 1


def test_a_wrong_address_or_method_is_in_the_log_too(bank: Any, api: Any) -> None:
    key = _live_key(api)
    system = api(key=key["raw_key"])
    typo, method = system.get("/v1/bidz"), system.delete("/v1/bids")
    assert (typo.status_code, typo.json()["error"]) == (404, "unknown_address") and "/v1/docs" in typo.json()["detail"]
    assert (method.status_code, method.json()["error"]) == (405, "method_not_allowed") and method.headers["allow"] == "GET, POST"
    assert [(c["method"], c["path"], c["status"]) for c in _calls(api, key_id=key["id"])] == [
        ("DELETE", "/v1/bids", 405), ("GET", "/v1/bidz", 404)]
    assert api().get("/v1/bidz").status_code == 403                # a portal sign-in, not a key: nothing told
    assert "/v1/{path}" not in api().get("/v1/openapi.json").json()["paths"]


def test_the_log_pages_without_repeats_and_is_the_banks_own(bank: Any, api: Any) -> None:
    key = _live_key(api)
    for _ in range(7):
        api(key=key["raw_key"]).get("/v1/bids")
    _calls(api)
    bank.q("UPDATE institution.api_call SET at = now() WHERE api_key_id = %s", key["id"])        # all at one instant
    seen: list[int] = []
    params: dict[str, Any] = {"key_id": key["id"], "limit": 3}
    while True:
        page = api("ann").get("/api-keys/calls", params=params).json()
        seen += [c["id"] for c in page["calls"]]
        if page["next"] is None:
            break
        params |= page["next"]
    assert len(seen) == len(set(seen)) == 7
    assert _calls(api, "zoe") == []
    assert api("sam").get("/api-keys/calls").status_code == 403


def test_the_log_survives_a_database_that_is_away_and_forgets_after_90_days(bank: Any, api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    key = _live_key(api)
    api(key=key["raw_key"]).get("/v1/bids")
    from sqlalchemy.exc import OperationalError
    with monkeypatch.context() as m:
        def away() -> Any:
            raise OperationalError("x", {}, Exception("away"))
        m.setattr(call_log, "service_session", away)
        assert call_log.flush() == 0
    assert len(_calls(api, key_id=key["id"])) == 1
    bank.q("UPDATE institution.api_call SET at = now() - interval '91 days' WHERE api_key_id = %s", key["id"])
    assert call_log.prune() >= 1 and _calls(api, key_id=key["id"]) == []


def test_the_audit_trail_starts_when_something_is_asked(bank: Any, api: Any) -> None:
    before = bank.audit("api_key.create.requested")
    key = api("ann").post("/api-keys", json=NEW).json()
    assert bank.audit("api_key.create.requested") == before + 1
    row = bank.q("SELECT actor_id::text, actor_type, resource_label, outcome FROM audit.event WHERE governance_action_id = %s", key["action_id"])
    assert list(row) == [bank.uid["ann"], "member", "Loan system", "logged"]
