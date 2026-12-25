"""One bank per copy of the API, on real databases (app/core/cell.py, db/132): whatever a request
says, a bank's own copy reaches nothing of another bank."""
# ruff: noqa: E501  (SQL reads better on one line)
from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import psycopg2
import pytest
from fastapi.testclient import TestClient

from app import deps, main
from app.core import cell, db
from app.core.api_keys import generate_api_key
from tests import bank_cell

NAMES = ("harbour", "reef")


class Copy:
    """The API as it runs for one bank, on that bank's database."""

    def __init__(self, bank: str, data: bank_cell.Cell) -> None:
        self.bank, self.data = bank, data
        self.key = generate_api_key()[0]


@pytest.fixture(scope="module")
def copies() -> Iterator[dict[str, Copy]]:
    """Harbour and Reef, each alone in its own database with one administrator and one API key."""
    if not bank_cell.DSN:
        pytest.skip("BID_RULES_DSN not set")
    with bank_cell.cell() as one, bank_cell.cell() as two:
        out = {}
        for name, d, me, admin, other in ((NAMES[0], one, one.a, "ann", one.b), (NAMES[1], two, two.b, "zoe", two.a)):
            c = out[name] = Copy(name, d)
            c.admin = d.uid[admin]          # type: ignore[attr-defined]
            c.id = me                       # type: ignore[attr-defined]
            d.q("SET session_replication_role = replica")     # leave alone what hangs off the other bank
            d.q("DELETE FROM institution.member WHERE institution_id = %s", other)
            d.q("DELETE FROM institution.institution WHERE id = %s", other)
            d.q("SET session_replication_role = origin")
            d.q("UPDATE institution.institution SET portal_slug = %s, keycloak_realm = %s WHERE id = %s", name, f"bank-{name}", me)
            d.q("INSERT INTO institution.api_key (institution_id, label, key_prefix, key_hash, scopes, active, mc_status, expires_at) "
                "VALUES (%s, 'system', %s, encode(sha256(%s::bytea), 'hex'), '{bids:read}', true, 'approved', now() + interval '90 days')",
                me, c.key[:17], c.key)
        yield out


@pytest.fixture()
def run(monkeypatch: pytest.MonkeyPatch) -> Any:
    """run(database of, serving) -> the running API. Only the token check is replaced: it says whose
    realm was asked for, and lets in whoever that realm knows."""
    asked: list[str | None] = []
    people: dict[str, tuple[str, str]] = {}   # token -> (sub, realm)

    async def verified(token: str, *, bank_realm: str | None = None, **_: Any) -> dict[str, Any]:
        asked.append(bank_realm)
        sub, realm = people[token]
        if realm != bank_realm:
            raise deps.TokenError("Token signed with an unknown key.")
        return {"sub": sub, "amr": ["otp"], "idp": "keycloak", "realm": realm}

    monkeypatch.setattr(deps, "verify_token", verified)
    monkeypatch.setattr(main.settings, "webhook_queue_enabled", False)
    monkeypatch.setattr(main.settings, "keycloak_issuer", "https://identity.test/realms/ficium")
    monkeypatch.setattr(main.settings, "bank_portal_url_template", "https://{slug}.portal.test")
    monkeypatch.setattr(db, "ssl_connect_args", lambda *_: {"sslmode": "prefer"})

    def start(data: bank_cell.Cell, serving: str) -> TestClient:
        monkeypatch.setattr(main.settings, "database_url", data.app_dsn)
        monkeypatch.setattr(main.settings, "cell_bank", serving)
        return TestClient(main.app, raise_server_exceptions=False)

    start.asked, start.people = asked, people   # type: ignore[attr-defined]
    yield start
    db.close_pool()


def _as(token: str, portal: str | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", **({"Origin": f"https://{portal}.portal.test"} if portal else {})}


@pytest.mark.parametrize("name", NAMES)
def test_each_copy_works_for_its_own_bank_and_nobody_else(copies: dict[str, Copy], run: Any, name: str) -> None:
    for n, c in copies.items():
        run.people[f"admin of {n}"] = (c.admin, f"bank-{n}")   # type: ignore[attr-defined]
    mine, other = copies[name], copies[NAMES[1 - NAMES.index(name)]]
    with run(mine.data, name) as api:
        me = api.get("/session", headers=_as(f"admin of {name}", name))
        assert me.status_code == 200 and mine.id in me.text, me.text   # type: ignore[attr-defined]
        assert api.get("/v1/bids", headers=_as(mine.key)).status_code == 200

        # The other bank's administrator, from its own portal, from this one's, and from nowhere.
        for portal in (other.bank, name, None):
            assert api.get("/session", headers=_as(f"admin of {other.bank}", portal)).status_code == 401
        assert set(run.asked) == {f"bank-{name}"}, "only this bank's realm is ever asked"
        # The other bank's system.
        assert api.get("/v1/bids", headers=_as(other.key)).status_code == 401
        # An application from a bank that wants to join is not this bank's to hold.
        assert api.post("/access-requests", json={}).status_code == 404


def test_a_copy_does_not_start_on_another_banks_database(copies: dict[str, Copy], run: Any) -> None:
    with run(copies["reef"].data, "reef"):
        pass
    with pytest.raises(RuntimeError, match="serves harbour .* belongs to reef"), run(copies["reef"].data, "harbour"):
        pass


def test_nor_on_one_the_banks_share(run: Any) -> None:
    if not bank_cell.DSN:
        pytest.skip("BID_RULES_DSN not set")
    with bank_cell.cell() as shared:
        with pytest.raises(RuntimeError, match="holds other banks"), run(shared, "harbour"):
            pass
        assert shared.q("SELECT count(*) FROM ops.cell") == 0
        # Without CELL_BANK everything stays as it was: both banks, and room for more.
        with run(shared, "") as api:
            assert api.post("/access-requests", json={}).status_code == 422
        shared.q("INSERT INTO institution.institution (name, legal_name, institution_type, country, portal_slug) VALUES ('C','C','commercial_bank','MU','third')")


def test_the_database_itself_refuses_a_second_bank(copies: dict[str, Copy], run: Any) -> None:
    c = copies["harbour"]
    with run(c.data, "harbour"):
        pass
    assert c.data.q("SELECT bank FROM ops.cell") == "harbour"
    for sql in ("INSERT INTO institution.institution (name, legal_name, institution_type, country, portal_slug) VALUES ('X','X','commercial_bank','MU','reef')",
                "INSERT INTO institution.institution (name, legal_name, institution_type, country) VALUES ('X','X','commercial_bank','MU')",
                "UPDATE institution.institution SET portal_slug = 'reef'"):
        with pytest.raises(psycopg2.errors.CheckViolation, match="belongs to harbour alone"):
            c.data.q(sql)
    # And the API's own login can't give the database away.
    app = psycopg2.connect(c.data.app_dsn)
    app.autocommit = True
    cur = app.cursor()
    for sql in ("UPDATE ops.cell SET bank = 'reef'", "DELETE FROM ops.cell"):
        cur.execute("SET ROLE portal_service")
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            cur.execute(sql)
    app.close()


def test_ficium_cannot_set_up_another_bank_there(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api import internal_admin
    monkeypatch.setattr(main.settings, "cell_bank", "harbour")
    with pytest.raises(internal_admin.ChannelError, match="harbour alone"):
        internal_admin._portal_slug(None, "reef")   # type: ignore[arg-type]


@pytest.mark.parametrize("wrong", ["MCB", "m", "bank_one", "-mcb", "mcb;drop"])
def test_a_mistyped_bank_stops_the_start(wrong: str) -> None:
    from pydantic import ValidationError

    from app.core.config import Settings
    with pytest.raises(ValidationError):
        Settings(database_url="postgresql://x", cell_bank=wrong)   # type: ignore[call-arg]


def test_the_realm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main.settings, "cell_bank", "")
    assert cell.realm() is None and cell.serves("anybody")
    monkeypatch.setattr(main.settings, "cell_bank", "mcb")
    assert cell.realm() == "bank-mcb" and cell.serves("mcb") and not cell.serves("absa")
