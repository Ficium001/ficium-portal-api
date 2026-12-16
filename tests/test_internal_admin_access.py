"""Admin channel: institution applications and four-eyes provisioning (db/060).

Review is one person (the review is the check). Provisioning is four-eyes and is
the only thing that creates an institution and its first admin login, and that
login (a Keycloak user) cannot sign in until the invitee sets a password from the emailed link.
"""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.api import internal_admin
from app.core.config import settings
from app.main import app
from tests.test_internal_admin import CHECKER, KEY, MAKER, FakeConn, _Res, call, cmd, staff

REQ = "55555555-5555-5555-5555-555555555555"


class FakeDirectory:
    """Keycloak's realm, in memory: who was created, who was emailed."""

    def __init__(self) -> None:
        self.created: list[dict] = []
        self.emailed: list[str] = []

    def create_user(self, email: str, full_name: str) -> tuple[str, bool]:
        uid = str(uuid.uuid4())
        self.created.append({"id": uid, "email": email, "name": full_name})
        return uid, True

    def send_setup_email(self, user_id: str, **_: Any) -> None:
        self.emailed.append(user_id)


class FakeRealmAdmin:
    """Bank realms (ADR 0009), in memory."""

    def __init__(self) -> None:
        self.realms: dict[str, str] = {}
        self.deleted: list[str] = []

    def create_bank_realm(self, slug: str, display: str, iid: str, policy: Any = None) -> str:
        self.realms["bank-" + slug] = iid
        return "bank-" + slug

    def delete(self, realm: str) -> None:
        self.deleted.append(realm)
        self.realms.pop(realm, None)


@pytest.fixture(autouse=True)
def kc() -> Any:
    d = FakeDirectory()
    ra = FakeRealmAdmin()
    with patch.object(internal_admin, "directory", lambda *_a: d), \
         patch.object(internal_admin, "directory_for", lambda *_a: d), \
         patch.object(internal_admin, "realm_of_institution", lambda *_a: "bank-x"), \
         patch.object(internal_admin, "realm_admin", lambda: ra):
        d.realm_admin = ra    # type: ignore[attr-defined]
        yield d
NEW_INST = "66666666-6666-6666-6666-666666666666"


class AccessConn(FakeConn):
    def __init__(
        self, status: str = "submitted", email_taken: bool = False, dup: bool = False,
        taken: str | None = None,
    ) -> None:
        super().__init__()
        self.email_taken, self.dup, self.taken = email_taken, dup, taken
        self.req = {
            "id": REQ, "reference": "AB12CD34EF", "institution_name": "ZZ Bank",
            "institution_type": "commercial_bank", "country": "MU", "reg_number": "C1234",
            "regulator": "Bank of Mauritius", "website": "https://zzbank.mu",
            "contact_name": "Ada Lovelace", "contact_email": "Ada@ZZBank.mu", "contact_phone": None,
            "second_admin_name": "Grace Hopper", "second_admin_email": "grace@zzbank.mu",
            "status": status, "verified_at": datetime.now(UTC),
        }

    def execute(self, stmt: Any, params: dict | None = None) -> _Res:
        q, p = " ".join(str(stmt).split()), params or {}
        if "FROM institution.access_request WHERE id" in q:
            self.sql.append((q, p))
            return _Res([SimpleNamespace(_mapping=dict(self.req))])
        if "FROM institution.access_request WHERE status = ANY" in q:
            self.sql.append((q, p))
            row = {"request_id": REQ, "status": "submitted"}
            return _Res([SimpleNamespace(_mapping=row)])
        if q.startswith("SELECT 1 FROM institution.member WHERE lower(email)"):
            self.sql.append((q, p))
            return _Res([(1,)] if self.email_taken or p.get("e") == self.taken else [])
        if "FROM institution.institution WHERE lower(name)" in q:
            self.sql.append((q, p))
            return _Res([(1,)] if self.dup else [])
        if q.startswith("INSERT INTO institution.institution"):
            self.sql.append((q, p))
            return _Res([SimpleNamespace(id=uuid.UUID(NEW_INST))])
        if q.startswith("UPDATE institution.access_request"):
            self.sql.append((q, p))
            self.req["status"] = p.get("to", "provisioned")
            return _Res([])
        return super().execute(stmt, params)

    def nsql(self) -> list[tuple[str, dict]]:
        return [(" ".join(q.split()), p) for q, p in self.sql]

    def created(self) -> list[str]:
        skip = ("audit.event", "admin_command_log")
        return [q.split(" (")[0] for q, _ in self.nsql()
                if q.startswith("INSERT INTO") and not any(s in q for s in skip)]


@contextmanager
def chan(conn: AccessConn):
    @contextmanager
    def svc():
        yield conn

    with (
        patch.object(settings, "admin_command_verify_keys", KEY.decode()),
        patch.object(internal_admin, "service_session", svc),
        patch.object(internal_admin, "verify_token", AsyncMock(return_value=staff())),
    ):
        yield TestClient(app, raise_server_exceptions=False)


def review(status: str, note: str | None = None, maker: str = CHECKER) -> dict:
    return cmd("access_request.review", {"request_id": REQ, "status": status,
                                          **({"note": note} if note else {})}, maker=maker)


def provision(maker: str = MAKER, **over: Any) -> dict:
    return cmd("institution.provision", {"request_id": REQ, "contract_reference": "MSA-2026-014",
                                         "deployment_model": "saas", **over}, maker=maker)


# ── review: one person ──────────────────────────────────────────────────────────

def test_review_is_single_control_and_audited() -> None:
    conn = AccessConn()
    with chan(conn) as c:
        r = call(c, "commands", review("in_review"))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "in_review" and conn.req["status"] == "in_review"
    upd = next(p for q, p in conn.nsql() if q.startswith("UPDATE institution.access_request"))
    assert upd["by"] == CHECKER
    assert conn.actions() == ["access_request.in_review"]


def test_review_maker_must_be_the_actor() -> None:
    conn = AccessConn()
    with chan(conn) as c:
        r = call(c, "commands", review("in_review", maker=MAKER))
    assert r.status_code == 422 and conn.req["status"] == "submitted"


@pytest.mark.parametrize("start,to", [("rejected", "approved"), ("provisioned", "rejected"),
                                       ("submitted", "provisioned"), ("approved", "approved")])
def test_review_refuses_impossible_moves(start: str, to: str) -> None:
    conn = AccessConn(status=start)
    with chan(conn) as c:
        r = call(c, "commands", review(to, note="A long enough note"))
    assert r.status_code == 409 and r.json()["error"] == "invalid_transition"
    assert conn.req["status"] == start


@pytest.mark.parametrize("to", ["rejected", "info_requested"])
def test_reject_and_ask_for_info_need_a_note(to: str) -> None:
    conn = AccessConn()
    with chan(conn) as c:
        r = call(c, "commands", review(to, note="short"))
    assert r.status_code == 422 and conn.req["status"] == "submitted"


def test_unconfirmed_applications_do_not_exist_for_staff() -> None:
    conn = AccessConn(status="unverified")
    with chan(conn) as c:
        r = call(c, "commands", review("in_review"))
    assert r.status_code == 404


def test_list_never_asks_for_unconfirmed_ones_and_validates_the_filter() -> None:
    conn = AccessConn()
    with chan(conn) as c:
        ok = call(c, "query", {"op": "access_requests.list", "args": {}})
        bad = call(c, "query", {"op": "access_requests.list", "args": {"status": "unverified"}})
    assert ok.status_code == 200 and bad.status_code == 422
    asked = next(p for q, p in conn.nsql() if "WHERE status = ANY" in q)["st"]
    assert "unverified" not in asked and "expired" not in asked


# ── provision: four-eyes, the only path that creates anything ─────────────────────

def test_provision_is_four_eyes() -> None:
    conn = AccessConn(status="approved")
    with chan(conn) as c:
        r = call(c, "commands", provision(maker=CHECKER))
    assert r.status_code == 403 and r.json()["error"] == "four_eyes" and conn.created() == []


def test_provision_needs_an_approved_application() -> None:
    conn = AccessConn(status="in_review")
    with chan(conn) as c:
        r = call(c, "commands", provision())
    assert r.status_code == 409 and r.json()["error"] == "not_approved" and conn.created() == []


@pytest.mark.parametrize("over", [{"contract_reference": ""}, {"contract_reference": "x" * 101},
                                  {"deployment_model": "cloud"}])
def test_provision_validates_contract_and_model(over: dict) -> None:
    conn = AccessConn(status="approved")
    with chan(conn) as c:
        r = call(c, "commands", provision(**over))
    assert r.status_code == 422 and conn.created() == []


def test_provision_creates_unapproved_bank_unusable_login_and_primary_admin(
        kc: FakeDirectory) -> None:
    conn = AccessConn(status="approved")
    with chan(conn) as c:
        r = call(c, "commands", provision())
    assert r.status_code == 200, r.text
    assert conn.created() == [
        "INSERT INTO institution.institution",
        "INSERT INTO institution.member",   # first admin
        "INSERT INTO institution.member",   # second admin
    ]
    q_inst = next(q for q, _ in conn.nsql() if q.startswith("INSERT INTO institution.institution"))
    assert "'registered', 'not_submitted', false" in q_inst          # unapproved, onboarding starts
    assert [u["email"] for u in kc.created] == ["ada@zzbank.mu", "grace@zzbank.mu"]
    members = [p for q, p in conn.nsql() if q.startswith("INSERT INTO institution.member")]
    assert [(m["email"], m["primary"]) for m in members] == [
        ("ada@zzbank.mu", True), ("grace@zzbank.mu", False)]             # two active admins
    assert [m["uid"] for m in members] == [u["id"] for u in kc.created]  # linked to Keycloak
    assert all(m["iid"] == NEW_INST for m in members)
    assert kc.emailed == [u["id"] for u in kc.created]                 # set-password emails
    upd = next(p for q, p in conn.nsql() if q.startswith("UPDATE institution.access_request"))
    assert upd["by"] == CHECKER and upd["iid"] == NEW_INST and upd["contract"] == "MSA-2026-014"
    assert conn.actions() == ["institution.provisioned", "access_request.provisioned"]
    data = r.json()["data"]
    assert data["institution_id"] == NEW_INST and data["admin_email"] == "ada@zzbank.mu"
    assert [a["email"] for a in data["admins"]] == ["ada@zzbank.mu", "grace@zzbank.mu"]
    assert upd["a2email"] == "grace@zzbank.mu"                       # saved on the application
    assert "!invited" not in r.text  # the marker never leaves the API


@pytest.mark.parametrize("kw,code", [
    ({"email_taken": True}, "email_in_use"),
    ({"dup": True}, "institution_exists"),
])
def test_provision_never_reuses_an_email_or_duplicates_a_bank(kw: dict, code: str) -> None:
    conn = AccessConn(status="approved", **kw)
    with chan(conn) as c:
        r = call(c, "commands", provision())
    assert r.status_code == 409 and r.json()["error"] == code and conn.created() == []


def test_provision_replay_returns_the_same_result_and_creates_nothing_more() -> None:
    conn = AccessConn(status="approved")
    body = provision()
    with chan(conn) as c:
        first = call(c, "commands", body)
        again = call(c, "commands", body)
    assert first.status_code == again.status_code == 200
    # The replay answers from the command log; only the first, live run sends the emails.
    strip = ("identity", "invites")
    assert {k: v for k, v in first.json()["data"].items() if k not in strip} == again.json()["data"]
    assert conn.created().count("INSERT INTO institution.institution") == 1


# ── invite_admin: a first admin for an existing institution that has none ─────────

class OrphanConn(FakeConn):
    def __init__(
        self, admins: int = 0, has_primary: bool = False, email_taken: bool = False,
    ) -> None:
        super().__init__()
        self.admins, self.has_primary, self.email_taken = admins, has_primary, email_taken

    def nsql(self) -> list[tuple[str, dict]]:
        return [(" ".join(q.split()), p) for q, p in self.sql]

    def execute(self, stmt: Any, params: dict | None = None) -> _Res:
        q, p = " ".join(str(stmt).split()), params or {}
        if "FROM institution.institution WHERE id" in q:
            self.sql.append((q, p))
            return _Res([SimpleNamespace(id=uuid.UUID(NEW_INST), name="MCB")])
        if "FROM institution.member m LEFT JOIN institution.system_group" in q:
            self.sql.append((q, p))
            return _Res([SimpleNamespace(n=self.admins, has_primary=self.has_primary)])
        if q.startswith("SELECT 1 FROM institution.member WHERE lower(email)"):
            self.sql.append((q, p))
            return _Res([(1,)] if self.email_taken else [])
        return super().execute(stmt, params)


def invite(maker: str = MAKER, **over: Any) -> dict:
    args = {"institution_id": NEW_INST, "email": "Ops@MCB.mu", "full_name": "MCB Ops",
            "reason": "Restore access after the reset", **over}
    return cmd("institution.invite_admin", args, maker=maker)


def _inserts(conn: OrphanConn) -> list[str]:
    return [q.split(" (")[0] for q, _ in conn.nsql()
            if q.startswith("INSERT INTO")
            and not any(s in q for s in ("audit.event", "admin_command_log"))]


def test_invite_admin_is_four_eyes() -> None:
    conn = OrphanConn()
    with chan(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", invite(maker=CHECKER))
    assert r.status_code == 403 and _inserts(conn) == []


def test_invite_admin_creates_an_unusable_primary_admin_only_for_an_orphan(
        kc: FakeDirectory) -> None:
    conn = OrphanConn()
    with chan(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", invite())
    assert r.status_code == 200, r.text
    assert _inserts(conn) == [
        "INSERT INTO institution.member",
    ]
    assert [u["email"] for u in kc.created] == ["ops@mcb.mu"]
    assert conn.actions() == ["institution.admin_invited"]
    assert r.json()["data"]["admin_email"] == "ops@mcb.mu"


@pytest.mark.parametrize("kw,code", [
    ({"admins": 2, "has_primary": True}, "has_admins"), ({"email_taken": True}, "email_in_use"),
])
def test_invite_admin_refuses_a_bank_with_two_admins_or_a_used_email(kw: dict, code: str) -> None:
    conn = OrphanConn(**kw)
    with chan(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", invite())
    assert r.status_code == 409 and r.json()["error"] == code and _inserts(conn) == []


@pytest.mark.parametrize("over", [{"institution_id": "00000000-0000-0000-0000-000000000001"},
                                  {"email": "nope"}, {"full_name": "x"}, {"reason": "short"}])
def test_invite_admin_validates(over: dict) -> None:
    conn = OrphanConn()
    with chan(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", invite(**over))
    assert r.status_code == 422 and _inserts(conn) == []


# --- Two administrators per bank (db/082) ------------------------------------------------------

def test_provision_lets_staff_correct_the_second_admin() -> None:
    conn = AccessConn(status="approved")
    with chan(conn) as c:
        r = call(c, "commands", provision(second_admin_name="Alan Turing",
                                          second_admin_email=" Alan@ZZBank.mu "))
    assert r.status_code == 200, r.text
    members = [p for q, p in conn.nsql() if q.startswith("INSERT INTO institution.member")]
    assert members[1]["email"] == "alan@zzbank.mu" and members[1]["name"] == "Alan Turing"


@pytest.mark.parametrize("over,code,status", [
    ({"second_admin_email": "ADA@zzbank.mu"}, "same_admin", 422),
    ({"second_admin_email": "nope"}, "invalid_field", 422),
])
def test_provision_needs_two_different_valid_admins(over: dict, code: str, status: int) -> None:
    conn = AccessConn(status="approved")
    with chan(conn) as c:
        r = call(c, "commands", provision(**over))
    assert r.status_code == status and r.json()["error"] == code and conn.created() == []


def test_provision_refuses_when_the_second_admin_email_is_taken() -> None:
    conn = AccessConn(status="approved", taken="grace@zzbank.mu")
    with chan(conn) as c:
        r = call(c, "commands", provision())
    assert r.status_code == 409 and r.json()["error"] == "email_in_use"
    assert "grace@zzbank.mu" in r.json()["detail"] and conn.created() == []


def test_provision_refuses_an_application_without_a_second_admin() -> None:
    conn = AccessConn(status="approved")
    conn.req["second_admin_name"] = conn.req["second_admin_email"] = None
    with chan(conn) as c:
        r = call(c, "commands", provision())
    assert r.status_code == 422 and conn.created() == []


@pytest.mark.parametrize("admins,has_primary,primary", [(0, False, True), (1, True, False)])
def test_invite_admin_fills_a_bank_up_to_two(admins: int, has_primary: bool, primary: bool) -> None:
    conn = OrphanConn(admins=admins, has_primary=has_primary)
    with chan(conn) as c:  # type: ignore[arg-type]
        r = call(c, "commands", invite())
    assert r.status_code == 200, r.text
    member = next(p for q, p in conn.nsql() if q.startswith("INSERT INTO institution.member"))
    assert member["primary"] is primary and r.json()["data"]["primary"] is primary


def test_staff_see_both_admins_and_a_domain_warning() -> None:
    from app.api.internal_admin import _admin_domain_warning
    ok = {"website": "https://www.zzbank.mu/", "contact_email": "a@zzbank.mu",
          "second_admin_email": "b@mail.zzbank.mu"}
    assert _admin_domain_warning(ok) is None
    assert _admin_domain_warning({**ok, "second_admin_email": "b@gmail.com"}) == \
        "Not on zzbank.mu: b@gmail.com"
    assert _admin_domain_warning({**ok, "website": None}) is None


# --- Staff choose the administrators when provisioning (db/085) -------------------------------

THREE = [{"name": "Ada Lovelace", "email": "ada@zzbank.mu"},
         {"name": "Alan Turing", "email": " Alan@ZZBank.mu "},
         {"name": "Grace Hopper", "email": "grace@zzbank.mu"}]


def test_provision_creates_every_listed_admin_first_is_primary(kc: FakeDirectory) -> None:
    conn = AccessConn(status="approved")
    with chan(conn) as c:
        r = call(c, "commands", provision(admins=THREE))
    assert r.status_code == 200, r.text
    members = [p for q, p in conn.nsql() if q.startswith("INSERT INTO institution.member")]
    assert [(m["email"], m["primary"]) for m in members] == [
        ("ada@zzbank.mu", True), ("alan@zzbank.mu", False), ("grace@zzbank.mu", False)]
    assert len(kc.created) == 3
    out = r.json()["data"]
    assert [a["email"] for a in out["admins"]] == [
        "ada@zzbank.mu", "alan@zzbank.mu", "grace@zzbank.mu"]
    upd = next(p for q, p in conn.nsql() if q.startswith("UPDATE institution.access_request"))
    assert [a["email"] for a in json.loads(upd["admins"])] == [m["email"] for m in members]
    assert upd["a2email"] == "alan@zzbank.mu"     # first admin other than the contact


def test_staff_may_replace_the_applicants_admins() -> None:
    conn = AccessConn(status="approved")
    people = [{"name": "Linus Torvalds", "email": "linus@zzbank.mu"},
              {"name": "Ken Thompson", "email": "ken@zzbank.mu"}]
    with chan(conn) as c:
        r = call(c, "commands", provision(admins=people))
    assert r.status_code == 200, r.text
    members = [p["email"] for q, p in conn.nsql() if q.startswith("INSERT INTO institution.member")]
    assert members == ["linus@zzbank.mu", "ken@zzbank.mu"]


@pytest.mark.parametrize("admins,code", [
    ([THREE[0]], "invalid_field"),                                   # one admin is never enough
    ([THREE[0], {**THREE[1], "email": "ADA@zzbank.mu"}], "same_admin"),
    ([THREE[0], {"name": "x", "email": "x@zzbank.mu"}], "invalid_field"),
    ([THREE[0], {"name": "Bob Smith", "email": "nope"}], "invalid_field"),
    ([{"name": f"Person {i}", "email": f"p{i}@zzbank.mu"} for i in range(11)], "invalid_field"),
    ("ada@zzbank.mu", "invalid_field"),
])
def test_provision_admins_list_is_validated(admins: Any, code: str) -> None:
    conn = AccessConn(status="approved")
    with chan(conn) as c:
        r = call(c, "commands", provision(admins=admins))
    assert r.status_code == 422 and r.json()["error"] == code and conn.created() == []


def test_provision_refuses_when_any_listed_admin_email_is_taken() -> None:
    conn = AccessConn(status="approved", taken="grace@zzbank.mu")
    with chan(conn) as c:
        r = call(c, "commands", provision(admins=THREE))
    assert r.status_code == 409 and r.json()["error"] == "email_in_use" and conn.created() == []


# ── One realm per bank (ADR 0009) ─────────────────────────────────────────────

def test_provision_creates_the_banks_own_realm_before_its_admins(kc: FakeDirectory) -> None:
    conn = AccessConn(status="approved")
    with chan(conn) as c:
        r = call(c, "commands", provision(portal_slug="zzbank"))
    assert r.status_code == 200, r.text
    assert kc.realm_admin.realms == {"bank-zzbank": NEW_INST}          # type: ignore[attr-defined]
    ins = next(p for q, p in conn.nsql() if q.startswith("INSERT INTO institution.institution"))
    assert (ins["slug"], ins["realm"]) == ("zzbank", "bank-zzbank")
    data = r.json()["data"]
    assert (data["portal_slug"], data["keycloak_realm"]) == ("zzbank", "bank-zzbank")


def test_provision_suggests_the_address_from_the_name(kc: FakeDirectory) -> None:
    conn = AccessConn(status="approved")
    with chan(conn) as c:
        r = call(c, "commands", provision())
    assert r.status_code == 200, r.text
    assert r.json()["data"]["portal_slug"] == "zz-bank"                 # "ZZ Bank"


def test_provision_refuses_a_bad_address(kc: FakeDirectory) -> None:
    conn = AccessConn(status="approved")
    with chan(conn) as c:
        r = call(c, "commands", provision(portal_slug="admin"))         # reserved
    assert r.status_code == 422 and "reserved" in r.text
    assert kc.realm_admin.realms == {}                                  # type: ignore[attr-defined]


def test_provision_deletes_the_realm_if_an_admin_cannot_be_created(kc: FakeDirectory) -> None:
    from app.core.identity import IdentityError

    def boom(email: str, full_name: str) -> tuple[str, bool]:
        raise IdentityError(503, "identity_unavailable", "down")
    kc.create_user = boom                                               # type: ignore[method-assign]
    conn = AccessConn(status="approved")
    with chan(conn) as c:
        r = call(c, "commands", provision(portal_slug="zzbank"))
    assert r.status_code == 503
    assert kc.realm_admin.deleted == ["bank-zzbank"]                    # type: ignore[attr-defined]
    assert kc.realm_admin.realms == {}                                  # type: ignore[attr-defined]
