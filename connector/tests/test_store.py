"""The bank's database, on every kind of database a bank may have.

FICIUM_TEST_DATABASE_URL names a real one, empty and thrown away afterwards; CI runs this file once for each
kind (.github/workflows/connector.yml). Without it, SQLite stands in: enough to see that the code runs, not
that it is right on Oracle."""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import DBAPIError, OperationalError

from ficium_connector.store import KINDS, TRIES, Store, StoreError, Tables, _dialect, document_id

URL = os.environ.get("FICIUM_TEST_DATABASE_URL", "")
KJ = {"id": "m-1", "name": "Kavi J.", "through": "portal"}
# What names really look like, and what a database of the wrong character set would spoil.
NAME = "Zoé Li-Ah-Fünf 李 ممتاز"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    if URL:
        s = Store.connect(URL)
        s.t.metadata.drop_all(s.engine)
    else:
        s = Store(create_engine(f"sqlite:///{tmp_path / 'bank.db'}"))
    s.create()
    yield s
    s.t.metadata.drop_all(s.engine)
    s.engine.dispose()


def row(table: str, row_id: str, as_of: int = 1, **values: Any) -> dict[str, Any]:
    return {"table": table, "id": row_id, "as_of": as_of, "values": values}


def rows(s: Store, table: Any) -> list[dict[str, Any]]:
    with s.engine.connect() as c:
        return [dict(r) for r in c.execute(select(table)).mappings()]


def test_a_client_comes_back_exactly_as_it_was_kept(store: Store) -> None:
    store.write([row("client", "c1", deal_id="d1", full_name=NAME, email="zoe@example.mu", phone="+230 5 123 4567",
                     address="12, Rue de l’Église\nCurepipe", date_of_birth="1990-02-28", document_number="Z2802901234567")])
    want = [["client", "c1", k] for k in ("full_name", "email", "phone", "address", "date_of_birth", "document_number")]
    values, missing = store.read(want, KJ)
    assert values == [NAME, "zoe@example.mu", "+230 5 123 4567", "12, Rue de l’Église\nCurepipe", "1990-02-28", "Z2802901234567"]
    assert missing == []


def test_what_was_not_given_is_nothing_and_what_is_not_here_is_said(store: Store) -> None:
    store.write([row("client", "c1", full_name="Ann", email="", phone=None)])
    values, missing = store.read([["client", "c1", "email"], ["client", "c1", "phone"], ["client", "c2", "full_name"]], KJ)
    assert values == [None, None, None]     # an empty text is no text: Oracle knows no difference
    assert missing == ["c2"]


def test_the_newest_version_stays_whatever_the_order(store: Store) -> None:
    store.write([row("deal", "d1", 20, status="completed", amount="1500000.50", rate="0.087500", term_months=60,
                     started_at="2026-12-24T09:30:00+04:00", booked_on="2026-12-31")])
    store.write([row("deal", "d1", 10, status="active", amount="1")])         # delivered late
    store.write([row("deal", "d1", 20, stage="Booked")])                      # the same moment: adds, keeps the rest
    [d] = rows(store, store.t.deal)
    assert (d["status"], d["stage"], d["term_months"]) == ("completed", "Booked", 60)
    assert (Decimal(d["amount"]), float(d["rate"])) == (Decimal("1500000.50"), 0.0875)
    assert d["started_at"].isoformat() == "2026-12-24T05:30:00", "times are kept in UTC"
    assert str(d["booked_on"])[:10] == "2026-12-31"


def test_two_messages_about_one_client_give_the_same_in_either_order(store: Store) -> None:
    """The bank was offline and gets both at once: who the client is, and which deal it became."""
    first = [row("client", "c1", 10, full_name="Ann Li", email="ann@example.mu", phone=None)]
    then = [row("client", "c1", 20, deal_id="d1", phone="+230 5 1", email="new@example.mu")]
    seen = []
    for order in ((first, then), (then, first), (then, first, then, first)):
        for message in order:
            store.write(message)
        seen.append([{k: v for k, v in r.items() if k != "received_at"} for r in rows(store, store.t.client)])
        with store.engine.begin() as c:
            c.execute(store.t.client.delete())
    assert seen[0] == seen[1] == seen[2]
    [c1] = seen[0]
    assert (c1["full_name"], c1["email"], c1["phone"], c1["deal_id"]) == ("Ann Li", "new@example.mu", "+230 5 1", "d1")


def test_two_messages_about_one_client_at_the_same_moment(store: Store) -> None:
    if not URL:
        pytest.skip("SQLite writes one at a time")
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(store.write, [m for n in range(60) for m in (
            [row("client", f"c{n}", 10, full_name=f"Client {n}", email="old@example.mu")],
            [row("client", f"c{n}", 20, deal_id=f"d{n}", email="new@example.mu")],
            [row("client", f"c{n}", 15, phone="+230 5 1", email="older@example.mu")])]))
    assert {(r["id"], r["full_name"], r["deal_id"], r["email"], r["phone"]) for r in rows(store, store.t.client)} == {
        (f"c{n}", f"Client {n}", f"d{n}", "new@example.mu", "+230 5 1") for n in range(60)}


class _Postgres(Exception):
    sqlstate = "40P01"


@pytest.mark.parametrize("said", [Exception(1205, b"was deadlocked on lock resources"), Exception(1213, "Deadlock found"),
                                  Exception(SimpleNamespace(code=60, message="ORA-00060")), _Postgres("deadlock detected")])
def test_a_transaction_the_database_ended_for_a_deadlock_is_run_again(store: Store, said: Exception) -> None:
    ended = []

    def twice(_: Any) -> str:
        ended.append(1)
        if len(ended) < 3:
            raise OperationalError("UPDATE", {}, said)
        return "done"

    assert store._atomic(twice) == "done"


def test_any_other_error_is_not_tried_again_and_a_deadlock_not_for_ever(store: Store) -> None:
    for said, times in ((Exception(4060, "Cannot open database"), 1), (Exception(1205), TRIES)):
        tried = []

        def never(_: Any, said: Exception = said, tried: list[int] = tried) -> None:
            tried.append(1)
            raise OperationalError("UPDATE", {}, said)

        with pytest.raises(OperationalError):
            store._atomic(never)
        assert len(tried) == times


FILES = """
import hashlib, os, resource, sys
from concurrent.futures import ThreadPoolExecutor
from ficium_connector.store import Store
s = Store.connect(os.environ["FICIUM_TEST_DATABASE_URL"])
def one(n):
    content, path = os.urandom(19 * 1024 * 1024), f"onprem/b/deals/d/{n}.pdf"
    s.write_file({"path": path, "deal_id": "d", "kind": "client_document", "media_type": "application/pdf",
                  "sha256": hashlib.sha256(content).hexdigest(), "as_of": n}, content)
    assert s.read_file(path, {"through": "test"})[1] == content
with ThreadPoolExecutor(2) as pool:         # as many at once as the connector does (worker.py)
    list(pool.map(one, range(6)))
print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)
"""


def test_large_files_fit_in_the_memory_the_guide_asks_for(store: Store) -> None:
    if not URL:
        pytest.skip("each driver keeps its own copies")
    done = subprocess.run([sys.executable, "-c", FILES], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    print(f"{store.describe()}: {done.stdout.strip()} MB at most")
    assert int(done.stdout) < 800, "the guide says 1 GB for all of the connector"


def test_a_message_delivered_twice_changes_nothing(store: Store) -> None:
    for _ in range(2):
        store.write([row("client", "c1", full_name="Ann"), row("text", "t1", kind="note", body="Called.", author="Sam")])
    assert store.counts() == {"client": 1, "deal": 0, "text": 1, "document": 0}


def test_all_the_rows_of_a_message_or_none(store: Store) -> None:
    with pytest.raises(StoreError):
        store.write([row("client", "c1", full_name="Ann"), row("client", "c2", nickname="Annie")])
    assert store.counts()["client"] == 0


def test_the_same_new_row_from_many_sides_at_once(store: Store) -> None:
    if not URL:
        pytest.skip("SQLite writes one at a time")
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda n: store.write([row("deal", "d1", n, term_months=n)]), range(1, 13)))
    [d] = rows(store, store.t.deal)
    assert d["term_months"] == 12


@pytest.mark.parametrize("size", [1, 70_000, 9_000_000])
@pytest.mark.parametrize("name_first", [False, True])
def test_a_file_comes_back_byte_for_byte(store: Store, size: int, name_first: bool) -> None:
    content, path = os.urandom(size), "onprem/b/deals/d/x.pdf"
    head = {"path": path, "deal_id": "d1", "kind": "client_document", "media_type": "application/pdf",
            "sha256": hashlib.sha256(content).hexdigest(), "as_of": 5}
    name = [row("document", document_id(path), 6, path=path, file_name="Payslip Zoé.pdf")]
    if name_first:
        store.write(name)
        assert store.read_file(path, KJ) is None, "its name is here, the file is not"
    store.write_file(head, content)
    store.write(name)
    found = store.read_file(path, KJ)
    assert found is not None
    assert found[1] == content
    assert found[0] == {"file_name": "Payslip Zoé.pdf", "media_type": "application/pdf", "sha256": head["sha256"]}
    assert store.read_file("onprem/b/deals/d/other.pdf", KJ) is None


def test_a_file_that_is_here_stays_as_it_is(store: Store) -> None:
    def send(content: bytes, as_of: int) -> None:
        store.write_file({"path": "p", "sha256": hashlib.sha256(content).hexdigest(), "as_of": as_of}, content)

    send(b"what the client signed", 1)
    send(b"what the client signed", 2)
    with pytest.raises(StoreError, match="file_exists"):
        send(b"something else", 3)
    found = store.read_file("p", KJ)
    assert found is not None
    assert found[1] == b"what the client signed"


def test_a_damaged_file_is_refused(store: Store) -> None:
    with pytest.raises(StoreError, match="file_damaged"):
        store.write_file({"path": "p", "sha256": "0" * 64, "as_of": 1}, b"x")
    assert store.counts()["document"] == 0


def test_long_notes(store: Store) -> None:
    body = "é李" * 2000
    store.write([row("text", "t1", kind="note", body=body)])
    assert store.read([["text", "t1", "body"]], KJ)[0] == [body]


def test_a_thousand_names_in_one_screen(store: Store) -> None:
    store.write([row("client", f"c{i}", full_name=f"Client {i}") for i in range(1200)])
    values, missing = store.read([["client", f"c{i}", "full_name"] for i in range(1200)], KJ)
    assert values == [f"Client {i}" for i in range(1200)] and missing == []


def test_who_looked_at_what_is_written_down(store: Store) -> None:
    store.write([row("client", "c1", full_name="Ann", email="a@x"), row("text", "t1", body="Note")])
    seen = lambda: sorted((a["person"], a["record_id"], a["what"]) for a in rows(store, store.t.access))  # noqa: E731
    for _ in range(3):      # a list that refreshes: once an hour
        store.read([["client", "c1", "full_name"]], KJ)
    assert seen() == [("Kavi J.", "c1", "name")]
    for _ in range(2):      # details: every time
        store.read([["client", "c1", "full_name"], ["client", "c1", "email"]], KJ)
    assert seen() == [("Kavi J.", "c1", "details")] * 2 + [("Kavi J.", "c1", "name")]
    store.read([["client", "c1", "full_name"]], {"id": "m-2", "name": "Sam", "through": "portal"})
    assert ("Sam", "c1", "name") in seen()


def test_nothing_leaves_when_it_cannot_be_written_down(store: Store) -> None:
    store.write([row("client", "c1", full_name="Ann", email="a@x")])
    store.t.access.drop(store.engine)
    for _ in range(2):      # nor the second time
        with pytest.raises(DBAPIError):
            store.read([["client", "c1", "full_name"]], KJ)
    store.t.access.create(store.engine)
    assert store.read([["client", "c1", "full_name"]], KJ)[0] == ["Ann"]
    assert len(rows(store, store.t.access)) == 1


def test_a_limit_on_how_many_clients_leave_in_an_hour(store: Store) -> None:
    store.clients_per_hour = 3
    store.write([row("client", f"c{i}", full_name=f"C{i}") for i in range(5)])
    for _ in range(4):      # the same clients again and again are not more clients
        store.read([["client", f"c{i}", "full_name"] for i in range(3)], KJ)
    with pytest.raises(StoreError, match="hourly_limit"):
        store.read([["client", "c4", "full_name"]], KJ)
    assert store.read([["client", "c1", "full_name"]], KJ)[0] == ["C1"]


@pytest.mark.parametrize(("table", "column"), [
    ("access", "person"), ("meta", "content"), ("client", "as_of"), ("document", "content"),
    ("client", "full_name; DROP TABLE ficium_client")])
def test_only_what_is_on_the_list_can_be_asked_for(store: Store, table: str, column: str) -> None:
    with pytest.raises(StoreError) as e:
        store.read([[table, "x", column]], KJ)
    assert e.value.code == "not_known_here"


@pytest.mark.parametrize("bad", [
    {"table": "access", "values": {"person": "x"}}, {"table": "client", "values": {"as_of": 1}},
    {"table": "client", "values": {"id": "y"}}, {"table": "document", "values": {"content": "x", "path": "p"}},
    {"table": "document", "values": {"file_name": "x"}}, {"table": "document", "values": {"path": "another"}},
    {"table": "document", "values": {"sha256": "x", "path": "p"}}])
def test_only_what_is_on_the_list_can_be_written(store: Store, bad: dict[str, Any]) -> None:
    with pytest.raises(StoreError) as e:
        store.write([{"id": "x", "as_of": 1, **bad}])
    assert e.value.code == "not_known_here"


def test_health(store: Store) -> None:
    assert store.problem() is None
    assert store.describe()
    with store.engine.begin() as c:
        c.execute(text("UPDATE ficium_meta SET content = '0'"))
    assert "version 0" in str(store.problem())
    store.t.metadata.drop_all(store.engine)
    assert "Are the tables there" in str(store.problem())


def test_the_script_for_the_dba_makes_the_same_tables(store: Store) -> None:
    if not URL:
        pytest.skip("needs a real database")
    kind = store.engine.dialect.name
    store.t.metadata.drop_all(store.engine)
    with store.engine.begin() as c:
        for statement in Tables().script(kind).split(";\n"):
            sql = "\n".join(x for x in statement.splitlines() if not x.startswith("--")).strip()
            if sql and sql != "COMMIT":
                c.exec_driver_sql(sql)
    assert store.problem() is None

    def columns() -> dict[str, list[tuple[str, str]]]:
        look = inspect(store.engine)
        return {t: sorted((c["name"], str(c["type"])) for c in look.get_columns(t))
                for t in ("ficium_client", "ficium_deal", "ficium_document", "ficium_text", "ficium_access")}

    by_script = columns()
    store.t.metadata.drop_all(store.engine)
    store.create()
    assert by_script == columns()


@pytest.mark.parametrize("kind", KINDS)
def test_names_fit_every_database(kind: str) -> None:
    reserved = _dialect(kind).identifier_preparer.reserved_words
    for t in Tables().metadata.sorted_tables:
        for name in [t.name, *(c.name for c in t.c), *(str(i.name) for i in t.indexes), f"{t.name}_pk"]:
            assert len(name) <= 30, f"{name}: older Oracle takes 30 characters"
            assert name not in reserved, f"{name} is a reserved word in {kind}"
