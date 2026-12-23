"""The writing suites refuse any database that is not on this machine."""

from __future__ import annotations

import pytest

from tests.throwaway import is_local, throwaway_dsn


@pytest.mark.parametrize("dsn", [
    "postgresql://postgres:x@localhost:5432/portal",
    "postgresql://postgres@127.0.0.1:5517/it",
    "host=/var/run/postgresql dbname=it",
])
def test_this_machine_is_fine(dsn: str) -> None:
    assert is_local(dsn)


@pytest.mark.parametrize("dsn", [
    "postgresql://postgres.ref:x@aws-0-region.pooler.supabase.com:5432/postgres",
    "postgresql://postgres:x@localhost,db.example.com/postgres",
    "postgresql://postgres:x@localhost/postgres?hostaddr=203.0.113.5",
    "postgresql://postgres:x@localhost.example.com/postgres",
    "dbname=postgres",
    "service=live",
])
def test_anything_else_is_refused(dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert not is_local(dsn)
    monkeypatch.setenv("PORTAL_DB_DSN", dsn)
    with pytest.raises(RuntimeError, match="not a database on this machine") as e:
        throwaway_dsn("PORTAL_DB_DSN")
    assert dsn not in str(e.value)      # never print a connection string


def test_an_address_from_the_environment_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PGHOSTADDR", "203.0.113.5")
    assert not is_local("postgresql://postgres:x@localhost/postgres")
