"""The bank's own database: the only place its clients' data is kept.

One set of tables, the same on Oracle, PostgreSQL, SQL Server, MySQL and MariaDB. They are ordinary
tables with ordinary columns, so the bank can report on them and join them to its own data:

    ficium_client    who the client is: name, contacts, birth date, ID number
    ficium_deal      each deal: product, amount, rate, stage, booking
    ficium_document  the files: what the client sent, letters and contracts, signed copies
    ficium_text      what the bank's staff wrote about a client: notes, reasons, comments
    ficium_access    who looked at what, when. Written before an answer leaves
    ficium_meta      which version these tables are

Rules that hold on every database: names of 30 characters at most (older Oracle), no reserved words,
times in UTC, an empty text is no text (Oracle knows no other), and never a statement that comes
from Ficium: this file is the whole list of what can be done here.
"""
from __future__ import annotations

import hashlib
import random
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import (
    BigInteger,
    Column,
    Connection,
    Date,
    DateTime,
    Engine,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    String,
    Table,
    Unicode,
    UnicodeText,
    create_engine,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.dialects import mssql, mysql, oracle, postgresql
from sqlalchemy.engine import URL, Dialect, RowMapping, make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.schema import CreateIndex, CreateTable

SCHEMA_VERSION = 1

# What a bank writes in FICIUM_DATABASE_URL -> the driver that comes with this program.
DRIVERS = {
    "oracle": "oracle+oracledb", "postgresql": "postgresql+psycopg", "postgres": "postgresql+psycopg",
    "sqlserver": "mssql+pymssql", "mssql": "mssql+pymssql", "mysql": "mysql+pymysql", "mariadb": "mariadb+pymysql",
}
KINDS = ("oracle", "postgresql", "sqlserver", "mysql")
_NAMES = {"oracle": "Oracle", "postgresql": "PostgreSQL", "mssql": "SQL Server", "mysql": "MySQL", "mariadb": "MariaDB"}

_MYSQL: dict[str, Any] = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4",
                          "mariadb_engine": "InnoDB", "mariadb_charset": "utf8mb4"}
# Names in the national character set, so that they survive in an Oracle database that is not in Unicode.
_OPTIONS: dict[str, dict[str, Any]] = {"oracle": {"use_nchar_for_unicode": True}}
_FILE = LargeBinary().with_variant(mysql.LONGBLOB(), "mysql", "mariadb")


class StoreError(Exception):
    """Why something could not be kept or read. `code` goes to Ficium; it never holds data."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code


class Tables:
    def __init__(self, schema: str | None = None) -> None:
        # Written in capitals, a schema is still an ordinary one, not one that needs quotes everywhere.
        m = self.metadata = MetaData(schema=schema.lower() if schema and schema.isupper() else schema,
                                     naming_convention={"pk": "%(table_name)s_pk"})

        def kept() -> list[Column[Any]]:
            return [Column("as_of", BigInteger, nullable=False), Column("received_at", DateTime, nullable=False)]

        self.client = Table(
            "ficium_client", m, Column("id", String(36), primary_key=True),
            Column("request_id", String(36)), Column("bid_id", String(36)), Column("deal_id", String(36)),
            Column("full_name", Unicode(200)), Column("email", Unicode(320)), Column("phone", Unicode(60)),
            Column("address", Unicode(1000)), Column("date_of_birth", Date), Column("document_number", Unicode(60)),
            *kept(), Index("ficium_client_deal_ix", "deal_id"), **_MYSQL)
        self.deal = Table(
            "ficium_deal", m, Column("id", String(36), primary_key=True),
            Column("client_id", String(36)), Column("request_id", String(36)), Column("bid_id", String(36)),
            Column("reference", String(20)), Column("product", Unicode(120)), Column("currency", String(3)),
            Column("amount", Numeric(18, 2)), Column("rate", Numeric(9, 6)), Column("term_months", Integer),
            Column("status", String(20)), Column("stage", Unicode(120)), Column("credit_outcome", String(30)),
            Column("started_at", DateTime), Column("completed_at", DateTime), Column("closed_at", DateTime),
            Column("booked_on", Date), Column("disbursed_amount", Numeric(18, 2)),
            *kept(), Index("ficium_deal_client_ix", "client_id"), **_MYSQL)
        self.document = Table(
            "ficium_document", m, Column("id", String(36), primary_key=True),
            Column("deal_id", String(36)), Column("kind", String(20)), Column("path", Unicode(400), nullable=False),
            Column("name", Unicode(300)), Column("file_name", Unicode(300)), Column("media_type", String(150)),
            Column("size_bytes", BigInteger), Column("sha256", String(64)), Column("content", _FILE),
            *kept(), Index("ficium_document_deal_ix", "deal_id"), **_MYSQL)
        self.text = Table(
            "ficium_text", m, Column("id", String(36), primary_key=True),
            Column("deal_id", String(36)), Column("kind", String(30)), Column("author", Unicode(200)),
            Column("body", UnicodeText), *kept(), Index("ficium_text_deal_ix", "deal_id"), **_MYSQL)
        self.access = Table(
            "ficium_access", m, Column("id", String(36), primary_key=True),
            Column("seen_at", DateTime, nullable=False), Column("person", Unicode(200)), Column("person_id", String(36)),
            Column("through", Unicode(100)), Column("record_type", String(20), nullable=False),
            Column("record_id", String(36), nullable=False), Column("what", String(20), nullable=False),
            Index("ficium_access_record_ix", "record_id", "seen_at"), Index("ficium_access_seen_ix", "seen_at"), **_MYSQL)
        self.meta = Table(
            "ficium_meta", m, Column("name", String(40), primary_key=True), Column("content", Unicode(200)), **_MYSQL)
        # What Ficium may write to, and nothing else.
        self.writable = {"client": self.client, "deal": self.deal, "text": self.text, "document": self.document}

    def script(self, kind: str, user: str | None = None) -> str:
        """The SQL that makes the tables, for the bank's DBA to read and run."""
        dialect = _dialect(kind)
        out = [f"-- Ficium connector: tables, version {SCHEMA_VERSION}, for {_NAMES.get(dialect.name, dialect.name)}.",
               "-- They hold this bank's own client data. Nothing else of Ficium's is stored here."]
        for t in self.metadata.sorted_tables:
            out.append(str(CreateTable(t).compile(dialect=dialect)).strip() + ";")
            out += [str(CreateIndex(i).compile(dialect=dialect)).strip() + ";"
                    for i in sorted(t.indexes, key=lambda i: str(i.name))]
        row = insert(self.meta).values(name="schema_version", content=str(SCHEMA_VERSION))
        out.append(str(row.compile(dialect=dialect, compile_kwargs={"literal_binds": True})) + ";")
        if user:
            may = {"ficium_access": "SELECT, INSERT", "ficium_meta": "SELECT"}
            out.append("-- The login the connector uses needs no more than this. It cannot delete anything, change a\n"
                       "-- table, or rewrite the access log.\n"
                       + "\n".join(f"GRANT {may.get(t.name, 'SELECT, INSERT, UPDATE')} ON "
                                   f"{dialect.identifier_preparer.format_table(t)} TO {user};"
                                   for t in self.metadata.sorted_tables))
        if dialect.name == "oracle":
            out.append("COMMIT;")
        return "\n\n".join(out) + "\n"


def _dialect(kind: str) -> Dialect:
    """Enough of a database to write SQL for it: no driver, no connection."""
    name = make_url(DRIVERS[kind] + "://").get_backend_name() if kind in DRIVERS else kind
    module: Any = {"oracle": oracle, "postgresql": postgresql, "mssql": mssql, "mysql": mysql, "mariadb": mysql}.get(name)
    if module is None:
        raise StoreError("database_url", f"Say which database: {', '.join(KINDS)}")
    if module is not mssql:
        return cast(Dialect, module.dialect(**_OPTIONS.get(name, {})))
    d = module.dialect(deprecate_large_types=True)
    d.server_version_info = (13,)               # SQL Server 2016: it has DATE and NVARCHAR(max)
    return cast(Dialect, d)


def database_url(raw: str) -> URL:
    url = make_url(raw)
    driver = DRIVERS.get(url.get_backend_name().lower())
    if driver is None:
        raise StoreError("database_url", f"This database is not supported: {url.get_backend_name()}. "
                                         f"Use {', '.join(k + '://' for k in KINDS)}")
    return url.set(drivername=driver)


# Two transactions waited for each other and the database ended ours: Oracle, PostgreSQL (two), SQL Server, MySQL.
_IN_THE_WAY = {"60", "40P01", "40001", "1205", "1213"}
TRIES = 6


def in_the_way(e: DBAPIError) -> bool:
    """Nothing is wrong: the same transaction works when it is run again."""
    first = next(iter(getattr(e.orig, "args", ())), None)
    return str(getattr(e.orig, "sqlstate", None) or getattr(first, "code", first)) in _IN_THE_WAY


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def document_id(path: str) -> str:
    return hashlib.sha256(path.encode()).hexdigest()[:32]


def _value(column: Column[Any], v: Any) -> Any:
    """From the text forms of a message to what the column takes."""
    if v is None or v == "":
        return None
    kind = column.type
    if isinstance(kind, Date):
        return date.fromisoformat(str(v)[:10])
    if isinstance(kind, DateTime):
        at = datetime.fromisoformat(str(v))
        return (at.astimezone(UTC) if at.tzinfo else at).replace(tzinfo=None, microsecond=0)
    if isinstance(kind, Numeric):
        return Decimal(str(v))
    if isinstance(kind, (Integer, BigInteger)):
        return int(v)
    return str(v)


class Store:
    def __init__(self, engine: Engine, schema: str | None = None, *, clients_per_hour: int = 2000) -> None:
        self.engine, self.t = engine, Tables(schema)
        self.clients_per_hour = clients_per_hour
        self._lock = threading.Lock()
        self._hour = datetime.min
        self._opened: set[str] = set()                  # clients given out this hour
        self._noted: set[tuple[str, str]] = set()       # (person, client) whose name was logged this hour

    @classmethod
    def connect(cls, url: str, schema: str | None = None, *, workers: int = 4,
                connect_args: dict[str, Any] | None = None, clients_per_hour: int = 2000) -> Store:
        # Read committed everywhere: MySQL would otherwise go on seeing what was there when it began.
        to = database_url(url)
        engine = create_engine(to, pool_size=workers, max_overflow=1, pool_pre_ping=True, pool_recycle=1800,
                               hide_parameters=True, isolation_level="READ COMMITTED", connect_args=connect_args or {},
                               **_OPTIONS.get(to.get_backend_name(), {}))
        return cls(engine, schema, clients_per_hour=clients_per_hour)

    # ── Set-up and health ────────────────────────────────────────────────────

    def create(self) -> None:
        """Make the tables with this login. Banks that keep that right to a DBA run script() instead."""
        self.t.metadata.create_all(self.engine)
        with self.engine.begin() as c:
            if c.execute(select(self.t.meta.c.name).where(self.t.meta.c.name == "schema_version")).first() is None:
                c.execute(insert(self.t.meta).values(name="schema_version", content=str(SCHEMA_VERSION)))

    def describe(self) -> str:
        """Oracle 19.0, for the bank's administrators and Ficium support."""
        with self.engine.connect() as c:
            found = c.dialect.server_version_info or ()
            name = "mariadb" if getattr(c.dialect, "is_mariadb", False) else c.dialect.name
            return f"{_NAMES.get(name, name)} {'.'.join(str(p) for p in found[:2])}".strip()

    def problem(self) -> str | None:
        """None when everything is in place; otherwise what to do."""
        try:
            with self.engine.connect() as c:
                has = c.execute(select(self.t.meta.c.content).where(self.t.meta.c.name == "schema_version")).scalar()
                for t in self.t.writable.values():
                    c.execute(select(t.c.id).where(t.c.id == "-")).first()
                c.execute(select(self.t.access.c.id).where(self.t.access.c.id == "-")).first()
        except DBAPIError as e:
            return f"The database refused: {type(e.orig).__name__}. Are the tables there (schema), and may this login use them?"
        if has != str(SCHEMA_VERSION):
            return f"The tables are version {has}, this program needs version {SCHEMA_VERSION}."
        return None

    # ── Writing ──────────────────────────────────────────────────────────────

    def write(self, rows: list[dict[str, Any]]) -> None:
        """Keep these rows, all of them or none. Safe to repeat and in any order: something older never replaces
        something newer, it only fills what is still empty."""
        def work(c: Connection) -> None:
            for r in sorted(rows, key=lambda r: (r["table"], r["id"])):     # always in one order: no deadlocks
                self._put(c, r["table"], r["id"], int(r["as_of"]), r["values"])

        self._atomic(work)

    def write_file(self, head: dict[str, Any], content: bytes) -> None:
        """Keep a file. Once it is here nothing sent by Ficium can change it: what was checked, approved or
        signed is what stays. The same file again is fine."""
        if hashlib.sha256(content).hexdigest() != head["sha256"]:
            raise StoreError("file_damaged")
        t, row_id = self.t.document, document_id(head["path"])
        file = {"content": content, "sha256": head["sha256"], "size_bytes": len(content),
                **{k: head.get(k) for k in ("path", "deal_id", "kind", "media_type")}}
        if head.get("file_name"):
            file["file_name"] = head["file_name"]

        def work(c: Connection) -> None:
            if c.execute(update(t).where(t.c.id == row_id, t.c.sha256.is_(None)).values(**file)).rowcount:
                return
            here = c.execute(select(t.c.sha256).where(t.c.id == row_id)).scalar()
            if here is None:
                c.execute(insert(t).values(id=row_id, as_of=int(head["as_of"]), received_at=_now(), **file))
            elif here != head["sha256"]:
                raise StoreError("file_exists")

        self._atomic(work)

    def _atomic[T](self, work: Callable[[Connection], T]) -> T:
        """All of it or nothing. Again, at once, when two of us were in each other's way."""
        for attempt in range(TRIES):
            try:
                with self.engine.begin() as c:
                    return work(c)
            except DBAPIError as e:
                # An IntegrityError: somebody wrote the same new row a moment before us.
                if attempt + 1 == TRIES or not (isinstance(e, IntegrityError) or in_the_way(e)):
                    raise
                time.sleep(random.uniform(0, 0.05) * (attempt + 1))
        raise AssertionError

    def _put(self, c: Connection, name: str, row_id: str, as_of: int, values: dict[str, Any]) -> None:
        table = self.t.writable.get(name)
        if table is None:
            raise StoreError("not_known_here", f"no table for {name}")
        if unknown := set(values) - (set(table.c.keys()) - {"id", "as_of", "received_at", "content", "sha256", "size_bytes"}):
            raise StoreError("not_known_here", f"{name}: {sorted(unknown)}")
        if name == "document" and row_id != document_id(values.get("path") or ""):
            raise StoreError("not_known_here", "a document without its path")
        row = {k: _value(table.c[k], v) for k, v in values.items()}
        while not c.execute(update(table).where(table.c.id == row_id, table.c.as_of <= as_of)
                            .values(**row, as_of=as_of)).rowcount:
            here = c.execute(select(table.c.as_of).where(table.c.id == row_id)).scalar()
            if here is None:
                c.execute(insert(table).values(id=row_id, as_of=as_of, received_at=_now(), **row))
                return
            if here > as_of:
                break
            # else: it was written between the two statements. Ours is the newer one: again.
        else:
            return
        # Something newer was here first: this only fills what is still empty. One statement for each column, so
        # that nothing written at this very moment is lost.
        for k, v in row.items():
            if v is not None:
                c.execute(update(table).where(table.c.id == row_id, table.c[k].is_(None)).values({k: v}))

    # ── Reading ──────────────────────────────────────────────────────────────

    def read(self, want: list[list[str]], who: dict[str, Any]) -> tuple[list[Any], list[str]]:
        """want: [table, id, column]. Returns the values in that order, and the ids that are not here."""
        asked: dict[str, dict[str, set[str]]] = {}
        for table, row_id, column in want:
            t = self.t.writable.get(table)
            if t is None or column not in t.c or column in ("content", "as_of"):
                raise StoreError("not_known_here", f"{table}.{column}")
            asked.setdefault(table, {}).setdefault(row_id, set()).add(column)

        def work(c: Connection) -> tuple[dict[tuple[str, str], RowMapping], set[tuple[str, str]]]:
            found: dict[tuple[str, str], RowMapping] = {}
            for table, rows in asked.items():
                t = self.t.writable[table]
                columns = [t.c.id, *(t.c[k] for k in sorted(set().union(*rows.values()) - {"id"}))]
                ids = sorted(rows)
                for n in range(0, len(ids), 500):       # Oracle takes 1000 in a list
                    for row in c.execute(select(*columns).where(t.c.id.in_(ids[n:n + 500]))).mappings():
                        found[(table, row["id"])] = row
            here = {table: {i: cols for i, cols in rows.items() if (table, i) in found} for table, rows in asked.items()}
            return found, self._note(c, here, who)

        found, noted = self._atomic(work)
        self._noted |= noted
        values = [_text(found[(table, i)][column]) if (table, i) in found else None for table, i, column in want]
        return values, sorted({i for table, rows in asked.items() for i in rows if (table, i) not in found})

    def read_file(self, path: str, who: dict[str, Any]) -> tuple[dict[str, Any], bytes] | None:
        d = self.t.document

        def work(c: Connection) -> tuple[dict[str, Any], bytes] | None:
            r = c.execute(select(d.c.id, d.c.file_name, d.c.media_type, d.c.sha256, d.c.content)
                          .where(d.c.id == document_id(path))).mappings().first()
            if r is None or r["content"] is None:
                return None
            self._note(c, {"document": {r["id"]: {"content"}}}, who)
            return {k: r[k] for k in ("file_name", "media_type", "sha256")}, bytes(r["content"])

        return self._atomic(work)

    def _note(self, c: Connection, seen: dict[str, dict[str, set[str]]], who: dict[str, Any]) -> set[tuple[str, str]]:
        """The access log, and the limit on how many different clients leave in an hour.

        A name in a list is logged once an hour per person and client, because screens refresh; anything
        more than a name is logged every time. Returns what need not be logged again this hour, once the
        log is saved."""
        person, at = str(who.get("id") or who.get("through") or ""), _now()
        clients = seen.get("client", {})
        with self._lock:
            hour = at.replace(minute=0, second=0)
            if hour != self._hour:
                self._hour, self._opened, self._noted = hour, set(), set()
            if len(self._opened | set(clients)) > self.clients_per_hour:
                raise StoreError("hourly_limit")
            self._opened |= set(clients)
            rows, noted = [], set()
            for table, ids in seen.items():
                for i, columns in ids.items():
                    what = {"client": "name" if columns <= {"full_name"} else "details", "text": "text"}.get(table, table)
                    if table == "document":
                        what = "file" if "content" in columns else "name"
                    if what in ("name", "text"):
                        if (person, i) in self._noted:
                            continue
                        noted.add((person, i))
                    rows.append({"id": str(uuid.uuid4()), "seen_at": at, "person": who.get("name"), "person_id": who.get("id"),
                                 "through": who.get("through"), "record_type": table, "record_id": i, "what": what})
        if rows:
            c.execute(insert(self.t.access), rows)
        return noted

    def counts(self) -> dict[str, int]:
        with self.engine.connect() as c:
            return {name: int(c.execute(select(func.count()).select_from(t)).scalar_one())
                    for name, t in self.t.writable.items()}


def _text(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (date, datetime)) else str(v) if isinstance(v, Decimal) else v
