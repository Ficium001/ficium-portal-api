"""ficium-connector: keeps a bank's client data in the bank's own database.

  script    print the SQL that makes the tables, for your DBA (--for oracle|postgresql|sqlserver|mysql)
  tables    make the tables now, with the login in FICIUM_DATABASE_URL
  enrol     connect this machine to your bank at Ficium, with the code from the portal
  check     is everything in place? Changes nothing
  run       the service itself
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
import traceback
from typing import Any

from sqlalchemy.exc import DBAPIError

from . import __version__
from .keys import Keys, KeysError
from .link import Link, LinkError, client, enrol
from .settings import Settings, SettingsError
from .store import KINDS, Store, StoreError, Tables


class _Json(logging.Formatter):
    """One JSON object a line, for the bank's log collector. No client data is ever logged."""

    def format(self, r: logging.LogRecord) -> str:
        more = {k: v for k, v in r.__dict__.items() if k in ("did", "ms")}
        if r.exc_info and r.exc_info[0]:        # where, not what: the message could quote a value
            more["error"] = r.exc_info[0].__name__
            more["where"] = [f"{f.name}:{f.lineno}" for f in traceback.extract_tb(r.exc_info[2])[-6:]]
        return json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r.created)), "level": r.levelname.lower(),
                           "message": r.getMessage(), **more})


def _logging() -> None:
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(_Json())
    logging.basicConfig(level=os.environ.get("FICIUM_LOG_LEVEL", "INFO").upper(), handlers=[h])
    for noisy in ("httpx", "httpcore", "sqlalchemy"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _store(s: Settings) -> Store:
    return Store.connect(s.database_url, s.schema, workers=s.workers, connect_args=s.database_args,
                         clients_per_hour=s.clients_per_hour)


def _why(e: Exception) -> str:
    """What the driver said, on one line. For the screen of whoever sets this up; the log gets only its class."""
    said = getattr(e, "orig", None) or e
    return f"{type(said).__name__}: {str(said).splitlines()[0][:300]}"


def _tables(s: Settings) -> int:
    store = _store(s)
    store.create()
    print(f"The tables are there, in {store.describe()}.")
    return 0


def _enrol(s: Settings, code: str, name: str) -> int:
    store = _store(s)
    if problem := store.problem():
        print(f"First the database. {problem}")
        return 1
    try:
        old = Keys.load(s.keys)
        print(f"This connector is already enrolled for {old.bank} ({old.fingerprint}).\n"
              f"To replace it, move {s.keys} away first. Keep it until Ficium shows nothing waiting for it.")
        return 1
    except KeysError:
        pass
    keys = Keys.new()
    with client(s.ficium_url, s.ca_file) as http:
        after = enrol(http, code, keys, name, store.describe())
    keys.save(s.keys)
    print(f"Connected to Ficium for {keys.bank}.\n\n    Fingerprint:  {keys.fingerprint}\n\n{after}\n\n"
          f"The keys are in {s.keys}. Back that file up like any private key.")
    return 0


def _check(s: Settings) -> int:
    good = True

    def say(what: str, problem: str | None, ok: str) -> None:
        nonlocal good
        good = good and problem is None
        print(f"{'ok  ' if problem is None else 'FIX '} {what}: {problem or ok}")

    try:
        store = _store(s)
        kind = store.describe()
        say("Database", store.problem(), f"{kind}, tables in place")
    except (DBAPIError, StoreError) as e:
        say("Database", f"cannot connect ({_why(e)})", "")
    try:
        keys = Keys.load(s.keys)
        say("Keys", None, f"enrolled for {keys.bank}, fingerprint {keys.fingerprint}")
        with client(s.ficium_url, s.ca_file) as http:
            Link(http, keys).poll(0, {"version": __version__}, wait=0)
        say("Ficium", None, f"{s.ficium_url} answers and accepts this connector")
    except KeysError as e:
        say("Keys", str(e), "")
    except LinkError as e:
        say("Ficium", str(e), "")
    return 0 if good else 1


def _run(s: Settings) -> int:
    from .worker import Worker
    keys, store = Keys.load(s.keys), _store(s)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    log = logging.getLogger("ficium")
    log.info("connector %s for %s, fingerprint %s", __version__, keys.bank, keys.fingerprint)
    if problem := store.problem():
        log.error("%s", problem)
        return 1
    with client(s.ficium_url, s.ca_file) as http:
        Worker(Link(http, keys), store, workers=s.workers).run(stop)
    log.info("stopped")
    return 0 if stop.is_set() else 1        # 1: it stopped by itself, so whoever watches it starts it again


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ficium-connector", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="do", required=True, metavar="command")
    a = sub.add_parser("script")
    a.add_argument("--for", dest="kind", choices=KINDS, required=True)
    a.add_argument("--schema")
    a.add_argument("--user", help="the login the connector will use: adds the rights it needs")
    sub.add_parser("tables")
    a = sub.add_parser("enrol")
    a.add_argument("code")
    a.add_argument("--name", default=socket.gethostname(), help="how it is called in the portal (this machine's name)")
    sub.add_parser("check")
    sub.add_parser("run")
    args: Any = p.parse_args(argv)
    if args.do == "script":
        print(Tables(args.schema).script(args.kind, args.user), end="")
        return 0
    try:
        s = Settings.read()
        if args.do == "run":
            _logging()
            return _run(s)
        if args.do == "enrol":
            return _enrol(s, args.code, args.name)
        return _tables(s) if args.do == "tables" else _check(s)
    except (SettingsError, KeysError, LinkError, StoreError) as e:
        print(e, file=sys.stderr)
        return 2
    except DBAPIError as e:
        print(f"The database refused: {_why(e)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
