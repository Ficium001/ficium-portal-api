"""What stands at an on-premise bank, for tests: the real connector (connector/) on a database of its own.

Only the wire is short: its calls go straight into the application under test. The bank's database is SQLite,
or whatever FICIUM_TEST_DATABASE_URL names (the connector's own tests run on every kind)."""
# ruff: noqa: E501
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "connector"))

from ficium_connector import link, worker  # noqa: E402
from ficium_connector.keys import Keys  # noqa: E402
from ficium_connector.link import LinkError  # noqa: E402
from ficium_connector.store import Store  # noqa: E402

URL = os.environ.get("FICIUM_TEST_DATABASE_URL", "")
__all__ = ["Keys", "LinkError", "Machine", "link", "worker"]


class Machine:
    def __init__(self, folder: Path) -> None:
        self.store = Store.connect(URL) if URL else Store(create_engine(
            f"sqlite:///{folder / 'bank.db'}", connect_args={"check_same_thread": False, "timeout": 30}))
        self.store.t.metadata.drop_all(self.store.engine)
        self.store.create()
        self.keys = Keys.new()
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def enrol(self, http: Any, code: str) -> str:
        return link.enrol(http, code, self.keys, "server-1", "SQLite 3")

    def link(self, http: Any) -> link.Link:
        return link.Link(http, self.keys)

    def start(self, http: Any) -> None:
        self._stop = threading.Event()
        w = worker.Worker(self.link(http), self.store, wait=1)
        self._thread = threading.Thread(target=w.run, args=(self._stop,), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._stop is not None and self._thread is not None:
            self._stop.set()
            self._thread.join(40)
            assert not self._thread.is_alive()
            self._stop = self._thread = None
            for t in threading.enumerate():     # its last call; the test server must not close under it
                if t.name == "poll":
                    t.join(10)

    def rows(self, table: str) -> list[dict[str, Any]]:
        with self.store.engine.connect() as c:
            return [dict(r) for r in c.execute(text(f"SELECT * FROM ficium_{table}")).mappings()]
