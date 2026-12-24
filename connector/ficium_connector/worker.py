"""The loop: ask Ficium for work, do it on the bank's database, say how it went.

Two kinds of message:
  to keep     (no reply key) a client, a document, a note. Done means it is in the bank's database: only then
              does Ficium drop its sealed copy. If anything fails it comes back later, so nothing is lost.
  a question  (with a reply key) somebody at the bank is looking at a screen. The answer is sealed for that one
              question. Late is as good as never, so it is tried once.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from typing import Any

from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from . import __version__
from .link import WAIT_S, Link, LinkError, Message
from .store import SCHEMA_VERSION, Store, StoreError
from .wire import WireError, seal, unb64, unseal

log = logging.getLogger("ficium")

# Trying again cannot make these work: somebody has to look.
_FINAL = {"not_known_here", "file_damaged", "file_exists", "does_not_open"}


class Worker:
    def __init__(self, link: Link, store: Store, *, workers: int = 4, wait: int = WAIT_S) -> None:
        self.link, self.store, self.workers, self.wait = link, store, workers, wait
        self.id = link.keys.connector_id
        self.database = "unknown"
        self.fresh = True
        # A file is up to 20 MB and is in memory a few times over while it is opened and stored.
        self.files = threading.Semaphore(max(2, workers // 4))

    # ── One message ──────────────────────────────────────────────────────────

    def handle(self, m: Message) -> None:
        started = time.monotonic()
        try:
            with self.files if m.box is None else nullcontext():
                try:
                    head, blob = unseal("ask", self.id, m.id, self.link.keys.seal, self.link.sealed(m))
                except WireError as e:
                    raise StoreError("does_not_open") from e
                if m.reply_key is None:
                    self._keep(head, blob)
                    self.link.done(m)
            if m.reply_key is not None:
                with self.files if head.get("op") == "read_file" else nullcontext():
                    answer, content = self._answer(head)
                    self.link.answer(m, seal("answer", self.id, m.id, unb64(m.reply_key), answer, content))
            log.debug("done", extra={"did": head.get("op"), "ms": round(1000 * (time.monotonic() - started))})
        except StoreError as e:
            self._refuse(m, e.code)
        except (DBAPIError, SQLAlchemyError) as e:
            # The driver's message can quote the values: only its class is written down or sent.
            log.error("the bank's database refused: %s", type(getattr(e, "orig", None) or e).__name__)
            self._refuse(m, "database")
        except LinkError as e:          # the message comes back when its time is up
            log.log(logging.ERROR if e.final else logging.WARNING, "%s", e)
        except Exception:       # a mistake of ours: this message fails, the others go on
            log.exception("unexpected error")
            self._refuse(m, "unexpected")

    def _refuse(self, m: Message, code: str) -> None:
        log.warning("message not handled: %s", code)
        try:
            self.link.refuse(m, code, final=code in _FINAL)
        except LinkError as e:
            log.warning("%s", e)

    def _keep(self, head: dict[str, Any], blob: bytes) -> None:
        if head.get("op") == "write":
            self.store.write(head["rows"])
        elif head.get("op") == "write_file":
            self.store.write_file(head, blob)
        else:
            raise StoreError("not_known_here", str(head.get("op")))

    def _answer(self, head: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
        who = head.get("who") or {}
        if head.get("op") == "read":
            values, missing = self.store.read(head["want"], who)
            return {"values": values, "missing": missing}, b""
        if head.get("op") == "read_file":
            found = self.store.read_file(head["path"], who)
            return ({"missing": True}, b"") if found is None else found
        if head.get("op") == "hello":
            return {"version": __version__, "database": self.store.describe(), "problem": self.store.problem()}, b""
        raise StoreError("not_known_here", str(head.get("op")))

    # ── The loop ─────────────────────────────────────────────────────────────

    def about(self) -> dict[str, Any]:
        return {"version": __version__, "tables": SCHEMA_VERSION, "database": self.database,
                "trusts": list(self.link.keys.ficium)}

    def run(self, stop: threading.Event) -> None:
        """Until `stop`. What has begun by then is finished; a call that only waits for work is not waited for."""
        with ThreadPoolExecutor(self.workers, thread_name_prefix="work") as pool:
            poller = threading.Thread(target=self._poll, args=(pool, stop), name="poll", daemon=True)
            poller.start()
            while poller.is_alive() and not stop.wait(0.2):
                pass

    def _poll(self, pool: ThreadPoolExecutor, stop: threading.Event) -> None:
        busy: set[Future[None]] = set()
        failures = 0
        while not stop.is_set():
            busy = {f for f in busy if not f.done()}
            room = self.workers * 2 - len(busy)
            if room <= 0:
                stop.wait(0.05)
                continue
            try:
                if self.database == "unknown":
                    self.database = self.store.describe()
                messages = self.link.poll(room, self.about(), self.wait, fresh=self.fresh)
                self.fresh = False
                if failures:
                    log.info("connected to Ficium again")
                failures = 0
            except (LinkError, DBAPIError) as e:
                failures += 1
                reason = str(e) if isinstance(e, LinkError) else f"the bank's database: {type(e.orig).__name__}"
                log.log(logging.ERROR if failures in (1, 10) or failures % 100 == 0 else logging.DEBUG, "%s", reason)
                # Quick at first, then every half minute, and never all banks at the same moment.
                stop.wait(min(30.0, 0.5 * 2 ** min(failures, 6)) * random.uniform(0.7, 1.3))
                continue
            try:
                busy |= {pool.submit(self.handle, m) for m in messages}
            except RuntimeError:        # stopping: Ficium hands these out again in a minute
                return
