"""The connector against a stand-in for Ficium that speaks the same protocol: who it listens to, what it does when
something is wrong, and its commands. The real API and this connector meet in ../tests/test_on_premise_db.py."""
from __future__ import annotations

import json
import logging
import stat
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from sqlalchemy import create_engine

from ficium_connector import __main__ as program
from ficium_connector import link, worker
from ficium_connector.keys import Keys, KeysError
from ficium_connector.settings import Settings, SettingsError
from ficium_connector.store import Store
from ficium_connector.wire import (
    b64,
    enrol_parts,
    fingerprint,
    message_parts,
    request_parts,
    seal,
    sign,
    signed_by,
    trust_parts,
    unb64,
    unseal,
)


class Ficium:
    """What the API does, in a few lines: checks every signature, hands out messages, keeps the answers."""

    def __init__(self) -> None:
        self.key = Ed25519PrivateKey.generate()
        self.public = b64(self.key.public_key().public_bytes_raw())
        self.seal_key = self.sign_key = b""
        self.id = str(uuid.uuid4())
        self.waiting: list[dict[str, Any]] = []
        self.large: dict[str, bytes] = {}
        self.said: list[tuple[str, Any]] = []
        self.away = False
        self.refuse_all = ""

    @property
    def code(self) -> str:
        return "FIC-AAAAA-BBBBB-CCCCC-DDDDD-" + fingerprint(unb64(self.public)).replace(" ", "-")

    def give(self, head: dict[str, Any], blob: bytes = b"", *, reply: X25519PrivateKey | None = None,
             by: Ed25519PrivateKey | None = None, large: bool = False) -> str:
        m, reply_key = str(uuid.uuid4()), b64(reply.public_key().public_bytes_raw()) if reply else None
        box = seal("ask", self.id, m, self.seal_key, head, blob)
        if large:
            self.large[m] = box
        self.waiting.append({"id": m, "box": None if large else b64(box), "reply_key": reply_key,
                             "signatures": [sign(by or self.key, *message_parts(self.id, m, reply_key, box))]})
        return m

    def __call__(self, r: httpx.Request) -> httpx.Response:
        if self.away:
            raise httpx.ConnectError("no route")
        body = r.read()
        if r.url.path == "/connector/v1/enrol":
            sent = json.loads(body)
            assert signed_by(unb64(sent["sign_key"]), sent["signature"], *enrol_parts(sent["code"], sent["sign_key"], sent["seal_key"]))
            self.sign_key, self.seal_key = unb64(sent["sign_key"]), unb64(sent["seal_key"])
            return httpx.Response(200, json={"connector_id": self.id, "bank": "Bank A", "ficium_keys": [self.public], "next": "Now approve it."})
        t, _, v = r.headers["ficium-connector-signature"].partition(",v1=")
        if self.refuse_all or not signed_by(self.sign_key, v, *request_parts(self.id, int(t[2:]), r.method, r.url.path, body)):
            return httpx.Response(403, json={"error": "x", "detail": self.refuse_all or "bad signature"})
        where = r.url.path.removeprefix("/connector/v1/").split("/")
        if where == ["poll"]:
            out, self.waiting = self.waiting, []
            if not out:
                time.sleep(0.02)
            return httpx.Response(200, json={"messages": out})
        if r.method == "GET":
            return httpx.Response(200, content=self.large[where[1]])
        self.said.append((where[2], body if where[2] == "answer" else json.loads(body)))
        return httpx.Response(200, json={"ok": True})


@pytest.fixture
def ficium() -> Ficium:
    return Ficium()


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(create_engine(f"sqlite:///{tmp_path / 'bank.db'}", connect_args={"check_same_thread": False, "timeout": 30}))
    s.create()
    return s


@pytest.fixture
def running(ficium: Ficium, store: Store) -> Iterator[worker.Worker]:
    http = httpx.Client(base_url="https://ficium.test", transport=httpx.MockTransport(ficium))
    keys = Keys.new()
    assert link.enrol(http, ficium.code, keys, "server-1", "SQLite 3") == "Now approve it."
    w, stop = worker.Worker(link.Link(http, keys), store), threading.Event()
    t = threading.Thread(target=w.run, args=(stop,))
    t.start()
    yield w
    stop.set()
    t.join(10)
    assert not t.is_alive()


def until(true: Any) -> Any:
    end = time.monotonic() + 8
    while not (found := true()):
        assert time.monotonic() < end, "this never became true"
        time.sleep(0.01)
    return found


ANN = {"op": "write", "rows": [{"table": "client", "id": "c1", "as_of": 1, "values": {"full_name": "Ann Li"}}]}


def test_it_keeps_what_it_is_given_and_answers_what_it_is_asked(ficium: Ficium, store: Store, running: worker.Worker) -> None:
    ficium.give(ANN, large=True)
    assert until(lambda: ficium.said) == [("done", {})]
    reply = X25519PrivateKey.generate()
    m = ficium.give({"op": "read", "want": [["client", "c1", "full_name"], ["client", "c2", "email"]], "who": {"through": "portal"}}, reply=reply)
    kind, box = until(lambda: ficium.said[1:])[0]
    assert kind == "answer" and b"Ann" not in box
    assert unseal("answer", ficium.id, m, reply, box)[0] == {"values": ["Ann Li", None], "missing": ["c2"]}
    m = ficium.give({"op": "hello"}, reply=reply)
    said = unseal("answer", ficium.id, m, reply, until(lambda: ficium.said[2:])[0][1])[0]
    assert said["problem"] is None and said["database"]


def test_it_does_nothing_that_ficium_did_not_sign(ficium: Ficium, store: Store, running: worker.Worker, caplog: pytest.LogCaptureFixture) -> None:
    ficium.give(ANN, by=Ed25519PrivateKey.generate())
    until(lambda: "was not signed by the Ficium" in caplog.text)
    assert store.counts()["client"] == 0 and ficium.said == []


def test_a_failure_is_said_without_the_data(ficium: Ficium, store: Store, running: worker.Worker, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    with store.engine.begin() as c:
        c.exec_driver_sql("ALTER TABLE ficium_client RENAME TO gone")
    ficium.give(ANN)
    ficium.give({"op": "write", "rows": [{"table": "client", "id": "c1", "as_of": 1, "values": {"nickname": "Annie Li"}}]})
    ficium.give({"op": "drop_everything"})
    until(lambda: len(ficium.said) == 3)
    assert sorted(ficium.said, key=str) == sorted([
        ("refused", {"code": "database", "final": False}), ("refused", {"code": "not_known_here", "final": True}),
        ("refused", {"code": "not_known_here", "final": True})], key=str)
    assert "Ann" not in caplog.text and "Li" not in caplog.text


def test_it_goes_on_by_itself_when_ficium_is_back(ficium: Ficium, running: worker.Worker, caplog: pytest.LogCaptureFixture,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    caplog.set_level(logging.INFO)
    ficium.away = True
    until(lambda: "Ficium cannot be reached: ConnectError" in caplog.text)
    ficium.away = False
    ficium.give(ANN)
    until(lambda: ficium.said == [("done", {})])
    assert "connected to Ficium again" in caplog.text


def test_ficium_changes_its_key(ficium: Ficium, tmp_path: Path) -> None:
    http, keys = httpx.Client(base_url="https://ficium.test", transport=httpx.MockTransport(ficium)), Keys.new()
    link.enrol(http, ficium.code, keys, "server-1", "x")
    keys.save(tmp_path / "keys.json")
    line, new = link.Link(http, keys), Ed25519PrivateKey.generate()
    both = [b64(new.public_key().public_bytes_raw()), ficium.public]
    with pytest.raises(link.LinkError, match="none that this connector trusts says so"):
        line._trust(both, [sign(new, *trust_parts(ficium.id, both))])
    assert keys.ficium == (ficium.public,)
    line._trust(both, [sign(k, *trust_parts(ficium.id, both)) for k in (new, ficium.key)])
    assert Keys.load(tmp_path / "keys.json").ficium == tuple(both)
    ficium.give(ANN, by=new)
    assert len(line.poll(1, {})) == 1


def test_whoever_answers_in_ficiums_place_is_found_out(ficium: Ficium) -> None:
    http = httpx.Client(base_url="https://ficium.test", transport=httpx.MockTransport(ficium))
    real = Ficium()
    with pytest.raises(link.LinkError, match="did not come from Ficium"):
        link.enrol(http, real.code, Keys.new(), "server-1", "x")


# ── Files and settings ───────────────────────────────────────────────────────

def test_the_key_file(tmp_path: Path) -> None:
    keys, path = Keys.new(), tmp_path / "ficium" / "keys.json"
    keys.connector_id, keys.bank, keys.ficium = "c-1", "Bank A", ("k",)
    keys.save(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    again = Keys.load(path)
    assert (again.public, again.fingerprint, again.connector_id, again.bank, again.ficium) == (keys.public, keys.fingerprint, "c-1", "Bank A", ("k",))
    path.write_text("{}")
    with pytest.raises(KeysError, match="Restore it from your backup"):
        Keys.load(path)
    with pytest.raises(KeysError, match="Not enrolled yet"):
        Keys.load(tmp_path / "none.json")


def test_settings(tmp_path: Path) -> None:
    (tmp_path / "url").write_text("oracle://ficium:s3cret@db/?service_name=CORE\n")
    env = {"FICIUM_DATABASE_URL_FILE": str(tmp_path / "url"), "FICIUM_URL": "https://api.ficium.net/", "FICIUM_CLIENTS_PER_HOUR": "300"}
    s = Settings.read(env)
    assert s.database_url.endswith("service_name=CORE") and s.ficium_url == "https://api.ficium.net" and s.clients_per_hour == 300
    assert "s3cret" not in repr(s)
    for wrong, said in (({"FICIUM_URL": "http://api.ficium.net"}, "must start with https"), ({"FICIUM_WORKERS": "many"}, "must be a number"),
                        ({"FICIUM_DATABASE_ARGS": "{"}, "must be JSON"), ({"FICIUM_DATABASE_URL_FILE": "/none"}, "No such file")):
        with pytest.raises(SettingsError, match=said):
            Settings.read(env | wrong)
    with pytest.raises(SettingsError, match="Set FICIUM_URL"):
        Settings.read({"FICIUM_DATABASE_URL": "x"})


# ── Commands ─────────────────────────────────────────────────────────────────

def test_the_script_for_the_dba(capsys: pytest.CaptureFixture[str]) -> None:
    assert program.main(["script", "--for", "oracle", "--schema", "FICIUM", "--user", "ficium_app"]) == 0
    sql = capsys.readouterr().out
    assert "CREATE TABLE ficium.ficium_client" in sql and "GRANT SELECT, INSERT ON ficium.ficium_access TO ficium_app;" in sql
    assert "DELETE" not in sql


def test_from_enrolling_to_checking(ficium: Ficium, store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                    capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("FICIUM_DATABASE_URL", "postgresql://app@db/bank")
    monkeypatch.setenv("FICIUM_URL", "https://ficium.test")
    monkeypatch.setenv("FICIUM_KEYS", str(tmp_path / "keys.json"))
    monkeypatch.setattr(program, "_store", lambda s: store)
    monkeypatch.setattr(program, "client", lambda url, ca: httpx.Client(base_url=url, transport=httpx.MockTransport(ficium)))
    assert program.main(["check"]) == 1
    assert "FIX  Keys: Not enrolled yet" in capsys.readouterr().out
    assert program.main(["enrol", ficium.code, "--name", "server-1"]) == 0
    out = capsys.readouterr().out
    print_of = Keys.load(tmp_path / "keys.json").fingerprint
    assert "Connected to Ficium for Bank A." in out and f"Fingerprint:  {print_of}" in out and "Now approve it." in out
    assert program.main(["enrol", ficium.code]) == 1, "never over an existing key file"
    assert "already enrolled for Bank A" in capsys.readouterr().out
    assert program.main(["check"]) == 0
    assert capsys.readouterr().out.count("ok  ") == 3
    ficium.refuse_all = "Waiting for a second administrator."
    assert program.main(["check"]) == 1
    assert "FIX  Ficium: Ficium answered 403: Waiting for a second administrator." in capsys.readouterr().out
    ficium.away = True
    (tmp_path / "keys.json").unlink()
    assert program.main(["enrol", ficium.code]) == 2
    assert "Ficium cannot be reached" in capsys.readouterr().err
    assert not (tmp_path / "keys.json").exists(), "nothing is saved unless Ficium took it"


def test_a_log_line_says_where_and_never_what(capsys: pytest.CaptureFixture[str]) -> None:
    try:
        raise ValueError("Ann Li")
    except ValueError:
        import sys
        r = logging.LogRecord("ficium", logging.ERROR, "", 0, "unexpected error", None, sys.exc_info())
    line = json.loads(program._Json().format(r))
    assert (line["level"], line["message"], line["error"]) == ("error", "unexpected error", "ValueError")
    assert "Ann" not in json.dumps(line)
