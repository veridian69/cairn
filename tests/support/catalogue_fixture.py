"""A scoped PostgreSQL catalogue fixture.

Each named catalogue is a database cloned from the test server's template.
Its data path identifies the database for row helpers and stays registered
across store reopen and copy. Fixture stores use an application login,
the database's lease, and the packaged statement registry.

Every result column read through a fixture store is checked. Bytes require
provenance from a BLOB column (a bytea column outside the manifest's
UTF-8 text columns) or a matching cairn.octets select item.

The authority, administration, conformance and selected evidence tests
also check fixture admissions or, when serving, admissions by the served
application on the test's behalf. The inventory marks tests that expect
no admissions or use no real store. A case handed a catalogue may not skip.

CAIRN_TEST_PG_STATEMENT_LOG enables a session-private statement capture.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache, wraps
from inspect import unwrap
from pathlib import Path, PosixPath, WindowsPath
from typing import Any, NoReturn
from uuid import UUID

import psycopg
import pytest
from _pytest.nodes import Node

from cairn.catalogue import postgres_store
from cairn.catalogue.pg_migration import initialise_instance
from cairn.catalogue.postgres_store import PostgresStore
from cairn.catalogue.store import (
    CatalogueStore,
    StoreConnection,
    StoreIdentity,
    StoreResolveConnection,
    StoreResult,
    StoreWriteConnection,
)
from cairn.catalogue.verification import (
    VerificationReport,
    rebuild_scope_index_store,
    verify_store,
)
from cairn.runtime.config import CairnConfig
from support import catalogue_rows, pg_catalogue, tamper
from support import store as store_factory
from support.postgres import Conninfo

STATEMENT_LOG_ENV = "CAIRN_TEST_PG_STATEMENT_LOG"
CAPTURE_MISSES_ENV = "CAIRN_TEST_PG_CAPTURE_MISSES"
COLLECTED_ENV = "CAIRN_TEST_COLLECTED"
ROOT = Path(__file__).resolve().parents[2]
# Modules whose store use is checked against the fixture inventory.
CHECKED_PACKAGES = (
    "tests/authority",
    "tests/administration",
    "tests/conformance",
    "tests/evidence/test_delivery.py",
    "tests/evidence/test_reconciliation.py",
)
INVENTORY = Path(__file__).with_name("backend_inventory.txt")
SENDS_NOTHING = "sends-nothing"
STORE_FREE = "store-free"
# The marks that keep a case from running, recorded per case: a ``postgres``
# or ``sends-nothing`` case that never runs is never checked at run time.
SKIPPING = ("skip", "skipif", "xfail")
# What the fixture's scope-index rebuild, an offline command, may leave its
# write transaction idle between two statements: ten minutes.
REBUILD_WRITE_IDLE_MS = 600_000

# Extended registries, per process, by the texts and the site that asked.
_EXTENDED: dict[tuple[tuple[str, ...], str], Any] = {}

_BLOB_COLUMNS = """
SELECT c.oid, a.attnum, c.relname::text, a.attname::text
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'cairn' AND c.relkind = 'r' AND a.attnum > 0
  AND NOT a.attisdropped AND a.atttypid = 'pg_catalog.bytea'::pg_catalog.regtype
"""
_OCTETS_CALL = "cairn.octets("
_ALIAS = re.compile(r"\s+AS\s+[A-Za-z_][A-Za-z0-9_]*\Z", re.IGNORECASE)


# --- The read rule ----------------------------------------------------------------


def _word(character: str) -> bool:
    """Part of an identifier: ``valid_from`` does not end the select list."""
    return character.isalnum() or character == "_"


def select_items(text: str) -> list[str] | None:
    """The top-level select-list items of ``text``, or None if it is not a
    plain ``SELECT ... FROM`` the splitter can read. Quotes and parentheses
    are respected; nothing else of SQL is."""
    stripped = text.lstrip()
    if stripped[:7].upper() != "SELECT ":
        return None
    body = stripped[7:]
    if body[:9].upper() == "DISTINCT ":
        body = body[9:]
    items: list[str] = []
    depth, start, index, quote = 0, 0, 0, ""
    while index < len(body):
        character = body[index]
        if quote:
            if character == quote:
                quote = ""
        elif character in "'\"":
            quote = character
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif depth == 0 and character == ",":
            items.append(body[start:index].strip())
            start = index + 1
        elif (
            depth == 0
            and body[index : index + 4].upper() == "FROM"
            and (index == 0 or not _word(body[index - 1]))
            and (index + 4 == len(body) or not _word(body[index + 4]))
        ):
            items.append(body[start:index].strip())
            return items
        index += 1
    items.append(body[start:].strip())
    return items


def is_octets_call(item: str) -> bool:
    """``cairn.octets(<column>)``, optionally aliased, and nothing more."""
    expression = _ALIAS.sub("", item.strip())
    if not expression.startswith(_OCTETS_CALL) or not expression.endswith(")"):
        return False
    depth = 0
    for position, character in enumerate(expression):
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return position == len(expression) - 1
    return False


def octets_columns(items: list[str] | None, fields: int | None) -> frozenset[int]:
    """The result columns that are a ``cairn.octets()`` item of the select
    list. An item's place in the written list is its result column only
    while nothing before it expands: with one ``*`` or ``alias.*`` the
    items after it are counted back from the result's width, and where the
    width is unknown, or does not fit the list, or two items expand, no
    column is admitted."""
    if items is None:
        return frozenset()
    stars = [i for i, item in enumerate(items) if item == "*" or item.endswith(".*")]
    calls = [i for i, item in enumerate(items) if is_octets_call(item)]
    if not stars:
        if fields is not None and fields != len(items):
            return frozenset()
        return frozenset(calls)
    if len(stars) > 1 or fields is None or fields < len(items) - 1:
        return frozenset()
    shift = fields - len(items)
    return frozenset(i if i < stars[0] else i + shift for i in calls)


class _CheckedResult:
    def __init__(
        self, result: StoreResult, sql: str, blobs: frozenset[tuple[int, int]]
    ) -> None:
        self._inner = result
        self._sql = sql
        pgresult = getattr(result, "_result", None)
        self._provenance: list[tuple[int, int]] = (
            [
                (pgresult.ftable(i), pgresult.ftablecol(i))
                for i in range(pgresult.nfields)
            ]
            if pgresult is not None
            else []
        )
        self._octets = octets_columns(
            select_items(sql), None if pgresult is None else pgresult.nfields
        )
        self._blobs = blobs

    @property
    def rowcount(self) -> int:
        return self._inner.rowcount

    @property
    def description(self) -> Sequence[Sequence[Any]] | None:
        return self._inner.description

    def _checked(self, row: Any) -> Any:
        if row is None:
            return row
        for index, value in enumerate(row):
            if not isinstance(value, (bytes, bytearray, memoryview)):
                continue
            if index in self._octets:
                continue
            if index < len(self._provenance) and self._provenance[index] in self._blobs:
                continue
            pytest.fail(
                f"bytes read from column {index} of {self._sql[:160]!r}, which is "
                "neither a BLOB column by provenance nor a cairn.octets() call",
                pytrace=False,
            )
        return row

    def fetchone(self) -> Any:
        return self._checked(self._inner.fetchone())

    def fetchall(self) -> list[Any]:
        return [self._checked(row) for row in self._inner.fetchall()]

    def __iter__(self) -> Iterator[Any]:
        for row in self._inner:
            yield self._checked(row)


class _CheckedConnection:
    def __init__(self, inner: Any, blobs: frozenset[tuple[int, int]]) -> None:
        self._inner = inner
        self._blobs = blobs

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


# The wrapper's execute is compiled under the store module's own file name,
# so the store's statement log, which records the frames above the store
# under src/cairn up to the first frame outside it, skips this frame as the
# store's and still names the producer in src. Written in source, it would
# end that walk here, and
# every statement read through the fixture would be logged with no site.
_FORWARD = """
def execute(self, sql, parameters=(), /):
    return checked(self._inner.execute(sql, parameters), sql, self._blobs)
"""
_namespace: dict[str, Any] = {"checked": _CheckedResult}
exec(compile(_FORWARD, postgres_store._SELF, "exec"), _namespace)  # noqa: S102
_CheckedConnection.execute = _namespace["execute"]  # type: ignore[attr-defined]


class _CheckedBlock:
    """A store's read or write block whose connection enforces the rule."""

    def __init__(self, block: Any, blobs: frozenset[tuple[int, int]]) -> None:
        self._block = block
        self._blobs = blobs

    def __enter__(self) -> Any:
        return _CheckedConnection(self._block.__enter__(), self._blobs)

    def __exit__(self, *exc: object) -> Any:
        return self._block.__exit__(*exc)


class CheckedStore(PostgresStore):
    """A ``PostgresStore`` whose every transaction enforces the read rule
    per column. It is a ``PostgresStore``, so what takes one, the verifier
    and the scope-index rebuild among them, reads under the rule too."""

    def __init__(
        self, login: Any, blobs: frozenset[tuple[int, int]], **options: Any
    ) -> None:
        super().__init__(login, **options)
        self._read_rule_blobs = blobs
        self._own = threading.local()
        # Every admission but the opening lookup, which construction makes.
        self.admissions = 0

    def _admit(
        self,
        connection: Any,
        *,
        write: bool,
        snapshot: str | None = None,
        lookup: bool = False,
    ) -> None:
        super()._admit(connection, write=write, snapshot=snapshot, lookup=lookup)
        if not lookup:
            self.admissions += 1

    def describe(self) -> StoreIdentity:
        # The store's own statement, on the store's own connection.
        self._own.reading = True
        try:
            return super().describe()
        finally:
            self._own.reading = False

    def read(
        self, *, snapshot: str | None = None
    ) -> AbstractContextManager[StoreConnection]:
        if getattr(self._own, "reading", False):
            return super().read(snapshot=snapshot)
        return _CheckedBlock(super().read(snapshot=snapshot), self._read_rule_blobs)

    def write(self) -> AbstractContextManager[StoreWriteConnection]:
        return _CheckedBlock(super().write(), self._read_rule_blobs)

    def resolve(self) -> AbstractContextManager[StoreResolveConnection]:
        return _CheckedBlock(super().resolve(), self._read_rule_blobs)


def blob_columns(superuser_conninfo: Conninfo) -> frozenset[tuple[int, int]]:
    """The BLOB columns of one database, as (table OID, column number)."""
    from support.pg_catalogue import UTF8_BYTES_COLUMNS

    with tamper.connect(superuser_conninfo) as connection:
        rows = connection.execute(_BLOB_COLUMNS).fetchall()
    return frozenset(
        (oid, number)
        for oid, number, table, column in rows
        if (table, column) not in UTF8_BYTES_COLUMNS
    )


# --- The catalogue object -----------------------------------------------------------


@dataclass
class Catalogue:
    root: Path
    server: Any
    statement_log: Path | None = None
    _databases: dict[str, Any] = field(default_factory=dict)
    _stores: dict[str, CheckedStore] = field(default_factory=dict)
    _blobs: dict[str, frozenset[tuple[int, int]]] = field(default_factory=dict)
    _broken: list[CheckedStore] = field(default_factory=list)
    # The stores ``timed`` built, closed with the catalogue.
    _timed: list[CheckedStore] = field(default_factory=list)
    _leases: pg_catalogue.Leases = field(default_factory=pg_catalogue.Leases)
    _registry: Any = None
    # Catalogues at a data path the test chose (``create_at``), by name.
    _adopted: dict[str, Path] = field(default_factory=dict)
    # Every PostgreSQL store handed out, closed ones included.
    _built: list[CheckedStore] = field(default_factory=list)
    # The handle of every application composed on one of these databases
    # (``support.served``), with the catalogue's name.
    _served: list[tuple[str, Any]] = field(default_factory=list)
    # Held while ``store`` looks for a store and builds a missing one, and
    # while one is closed and its lease released; ``release`` closes under it.
    _building: threading.RLock = field(default_factory=threading.RLock)

    @property
    def admissions(self) -> int:
        """The admissions of every store this catalogue handed out, the
        opening lookups excepted."""
        return sum(store.admissions for store in self._built)

    def extend(self, texts: Sequence[str], site: str) -> None:
        key = (tuple(texts), site)
        found = _EXTENDED.get(key)
        if found is None:
            from support.pg_statements import extended_registry

            name = self.server.create_database()
            try:
                with tamper.connect(self.server.database(name).conninfo()) as admin:
                    found = _EXTENDED[key] = extended_registry(admin, texts, site)
            finally:
                self.server.drop_database(name)
        self._registry = found

    def path(self, name: str) -> Path:
        adopted = self._adopted.get(name)
        return self.root / name if adopted is None else adopted

    def name_of(self, path: Path) -> str | None:
        """The name of the catalogue at ``path``, if it is one of these."""
        resolved = Path(path).resolve()
        for name, adopted in self._adopted.items():
            if adopted == resolved and name in self._databases:
                return name
        if resolved.parent == self.root.resolve() and resolved.name in self._databases:
            return resolved.name
        return None

    def config(self, name: str, instance_id: UUID) -> CairnConfig:
        from support.served import configured

        return configured(self, name, instance_id)

    def _require_new(self, name: str) -> Path:
        path = self.path(name)
        if path.exists():
            raise ValueError(f"catalogue {name!r} exists")
        path.mkdir(parents=True)
        return path

    def create(self, name: str, instance_id: UUID, now: datetime) -> None:
        self._require_new(name)
        self._initialise(name, instance_id, now)

    def create_at(self, path: Path, instance_id: UUID, now: datetime) -> str:
        """A catalogue at a data path the test chose inside its own
        directory, outside ``root``, for tests that name their catalogue by
        its path (``support.catalogue_rows``); named by the path. On
        PostgreSQL the path is an empty directory standing for the
        database, as ``path(name)`` is."""
        resolved = Path(path).resolve()
        if not resolved.is_relative_to(
            self.root.parent.resolve()
        ) or resolved.is_relative_to(self.root.resolve()):
            raise ValueError(f"{path} is not in the test's own directory")
        name = str(resolved)
        if name in self._adopted:
            raise ValueError(f"catalogue {name!r} exists")
        resolved.mkdir(parents=True, exist_ok=True)
        self._adopted[name] = resolved
        self._initialise(name, instance_id, now)
        return name

    def _initialise(self, name: str, instance_id: UUID, now: datetime) -> None:
        database = self.server.database(self.server.create_database())
        self._databases[name] = database
        initialise_instance(database.owner.login(), instance_id, now)
        self._register(name)

    def database(self, name: str) -> Any:
        return self._databases[name]

    def store(self, name: str) -> CheckedStore:
        """The catalogue's one store, built when first asked for: threads
        that ask together get the same one."""
        with self._building:
            return self._store(name)

    def _store(self, name: str) -> CheckedStore:
        found = self._stores.get(name)
        if found is not None:
            return found
        if not self.path(name).exists():
            raise KeyError(name)
        database = self._databases[name]
        built = CheckedStore(
            database.app.login(),
            self._blob_columns(name),
            lease=self._leases.lease(database.app.login()),
            registry=self._registry,
            statement_log=self.statement_log,
        )
        self._built.append(built)
        self._stores[name] = built
        return built

    def timed(
        self, name: str, *, statement_timeout_ms: int, lock_timeout_ms: int
    ) -> CheckedStore:
        """PostgreSQL only: another store for ``name``, built as ``store``
        builds one but with the statement and lock timeouts given, for a
        test that needs one of them to end a statement first (the custody
        verifier's timeout mapping, slice 5); closed at teardown. The
        product's timeouts are the store's defaults."""
        database = self._databases[name]
        built = CheckedStore(
            database.app.login(),
            self._blob_columns(name),
            lease=self._leases.lease(database.app.login()),
            registry=self._registry,
            statement_log=self.statement_log,
            statement_timeout_ms=statement_timeout_ms,
            lock_timeout_ms=lock_timeout_ms,
        )
        self._built.append(built)
        self._timed.append(built)
        return built

    def _blob_columns(self, name: str) -> frozenset[tuple[int, int]]:
        blobs = self._blobs.get(name)
        if blobs is None:
            blobs = self._blobs[name] = blob_columns(self._databases[name].conninfo())
        return blobs

    def _register(self, name: str) -> None:
        """From now on ``catalogue_store(path)`` is this catalogue's store,
        built when first asked for and again after a copy closed it."""
        store_factory.register(self.path(name), lambda: self.store(name))

    def broken(self, name: str) -> CatalogueStore:
        self._require_new(name)
        database = self.server.database(self.server.create_database())
        built = CheckedStore(
            database.app.login(),
            blob_columns(database.conninfo()),
            lease=self._leases.lease(database.app.login()),
            registry=self._registry,
            statement_log=self.statement_log,
            pool_timeout=1.0,
        )
        self._broken.append(built)
        self._built.append(built)
        self._leases.release(database.app.login())
        self.server.drop_database(database.dbname)
        return built

    def _close(self, name: str) -> None:
        """Close the catalogue's store. Its path stays registered: the next
        ``catalogue_store(path)`` or ``store(name)`` builds a new one."""
        with self._building:
            found = self._stores.pop(name, None)
            if found is not None:
                found.close()
            database = self._databases.get(name)
            if database is not None:
                # With the store goes its ownership: a copy needs the database
                # to itself, and the next store publishes anew.
                self._leases.release(database.app.login())

    def reopen(self, name: str) -> None:
        """Close the catalogue's store, as a restart of the process would:
        the next ``store(name)`` or ``catalogue_store(path)`` builds a new
        one, with connections of its own."""
        self._close(name)

    def hand_over(self, name: str) -> None:
        """Before another owner takes the catalogue, a composed server or
        a verification by configuration, and after one has finished: close
        the fixture's own store, if one is open, and on PostgreSQL wait
        until nobody holds the database's lease (``served.lease_free``).
        """
        self._close(name)
        database = self._databases.get(name)
        if database is not None:
            from support.served import lease_free

            lease_free(database)

    def served(self, name: str, handle: Any) -> None:
        """Record the handle of an application composed on ``name``
        (``support.served.composed``), for the run-time check."""
        if name not in self._databases:
            raise KeyError(name)
        self._served.append((name, handle))

    @property
    def applications(self) -> list[tuple[str, bool]] | None:
        """None when no application was composed on these catalogues;
        otherwise, for each application in the order composed, its
        catalogue's name and whether it entered a store block on the
        test's behalf."""
        if not self._served:
            return None
        return [(name, handle.driven > 0) for name, handle in self._served]

    def release(self, name: str) -> None:
        """Close the catalogue's store and drop its
        database, for a test that makes many catalogues."""
        with self._building:
            self._close(name)
            store_factory.unregister(self.path(name))
            database = self._databases.pop(name, None)
            if database is not None:
                self.server.drop_database(database.dbname)

    def copy(self, source: str, name: str) -> None:
        if not self.path(source).exists():
            raise KeyError(source)
        self._require_new(name)
        self._close(source)
        copied = self.server.copy_database(self._databases[source].dbname)
        self._databases[name] = self.server.database(copied)
        self._register(name)

    @property
    def schema_version(self) -> int:
        """The packaged PostgreSQL head version."""
        return 4

    def verify(self, name: str, instance_id: UUID) -> VerificationReport:
        return verify_store(self.store(name), instance_id)

    def rebuild_scope_index(self, name: str, instance_id: UUID) -> VerificationReport:
        # The rebuild re-verifies the whole catalogue inside its write
        # transaction, so it runs as an offline command does: on a store of
        # its own, with a write idle allowance.
        offline = CheckedStore(
            self._databases[name].app.login(),
            self._blob_columns(name),
            lease=self._leases.lease(self._databases[name].app.login()),
            registry=self._registry,
            statement_log=self.statement_log,
            write_idle_timeout_ms=REBUILD_WRITE_IDLE_MS,
            max_connections=1,
        )
        self._built.append(offline)
        try:
            return rebuild_scope_index_store(offline, instance_id)
        finally:
            offline.close()

    def tamper(
        self,
        name: str,
        mode: tamper.Mode = "ordinary",
        *,
        table: str | None = None,
        constraint: str | None = None,
    ) -> AbstractContextManager[tamper.TamperConnection]:
        """A connection for writes the store would never make; the modes
        and what each proves are ``support.tamper``'s."""
        if mode not in tamper.MODES:
            raise ValueError(mode)
        if (mode == "unchecked") != (table is not None and constraint is not None):
            raise ValueError("table and constraint are unchecked's, and both")
        if not self.path(name).exists():
            raise KeyError(name)
        return tamper.tamper_postgres(
            self._databases[name], mode, table=table, constraint=constraint
        )

    def close(self) -> None:
        """Every step, each drop among them, whether or not an earlier one
        failed; then the first failure is raised, the later ones noted on it.
        A database that could not be dropped is kept for another close."""
        failures: list[Exception] = []

        def attempt(step: Callable[..., object], *args: object) -> bool:
            try:
                step(*args)
            except Exception as error:  # noqa: BLE001 - raised below
                failures.append(error)
                return False
            return True

        for name in list(self._stores):
            attempt(self._close, name)
        paths = [*self._adopted.values()]
        attempt(lambda: paths.extend(self.root.iterdir()))
        for path in paths:
            attempt(store_factory.unregister, path)
        for broken in self._broken:
            attempt(broken.close)
        self._broken.clear()
        for timed in self._timed:
            attempt(timed.close)
        self._timed.clear()
        attempt(self._leases.close)
        for name, database in list(self._databases.items()):
            if attempt(self.server.drop_database, database.dbname):
                del self._databases[name]
        if failures:
            first, *others = failures
            for other in others:
                first.add_note(
                    f"also failed in clean-up: {type(other).__name__}: {other}"
                )
            raise first


def _collection_record(item: pytest.Item) -> dict[str, Any]:
    return {
        "node": item.nodeid,
        "module": item.path.name,
        "function": getattr(item, "originalname", None) or item.name,
        "postgres_mark": item.get_closest_marker("postgres") is not None,
        "catalogue": "catalogue" in getattr(item, "fixturenames", ()),
        "skips": sorted(name for name in SKIPPING if item.get_closest_marker(name)),
    }


_DESELECTED: list[dict[str, Any]] = []


def pytest_deselected(items: Sequence[pytest.Item]) -> None:
    if os.environ.get(COLLECTED_ENV):
        _DESELECTED.extend(_collection_record(item) for item in items)


def pytest_collection_finish(session: pytest.Session) -> None:
    """Record selected and deselected cases for the inventory gate."""
    target = os.environ.get(COLLECTED_ENV)
    if not target:
        return
    Path(target).write_text(
        json.dumps(
            {
                "collected": [_collection_record(item) for item in session.items],
                "deselected": _DESELECTED,
            }
        ),
        encoding="utf-8",
    )


def statement_log_directory() -> Path | None:
    """A fresh directory, mode 0700, inside the one ``STATEMENT_LOG_ENV``
    names, or None when it is unset or empty."""
    parent = os.environ.get(STATEMENT_LOG_ENV) or None
    if parent is None:
        return None
    Path(parent).mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="session-", dir=parent))


def record_miss(directory: Path, sql: str, frame: Any) -> None:
    """Appends one refused statement to ``pg-misses-<pid>.jsonl`` in
    ``directory`` (made, mode 0700, if absent), opened as the store opens
    its own statement log: append-only, never through a symbolic link, mode
    0600. The record is the statement's shape, its method and the frames
    above the store (``postgres_store._frames``); the shape holds the SQL
    text verbatim between its placeholders, string literals and comments
    included. A statement the scanner cannot read is not recorded."""
    from cairn.catalogue.sql_scan import SqlScanError, normalise

    try:
        shape = list(normalise(sql)[0].segments)
    except SqlScanError:
        return
    record = {"method": "miss", "shape": shape, "frames": postgres_store._frames(frame)}
    line = (json.dumps(record, sort_keys=True) + "\n").encode()
    Path(directory).mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(
        Path(directory) / f"pg-misses-{os.getpid()}.jsonl",
        postgres_store._LOG_FLAGS,
        0o600,
    )
    try:
        if os.write(descriptor, line) != len(line):
            raise OSError("a short write to the miss log")
    finally:
        os.close(descriptor)


def install_miss_capture(directory: Path) -> pytest.MonkeyPatch:
    """Wraps the registry's ``bind_many`` so that a statement refused as
    unregistered is recorded (``record_miss``) before the refusal goes on.
    The refusal is always the one raised: a capture that fails is noted on
    it, never raised instead of it. Undo with the returned patch."""
    from cairn.catalogue import pg_statements

    bind_many = unwrap(pg_statements.StatementRegistry.bind_many)

    @wraps(bind_many)
    def recorded(self: Any, sql: str, rows: Any) -> Any:
        try:
            return bind_many(self, sql, rows)
        except pg_statements.StatementRefused as refused:
            if refused.code == "statement_not_registered":
                # Above the registry's own frames (``bind`` calls this).
                frame = sys._getframe(1)
                while frame is not None and frame.f_code.co_filename == (
                    pg_statements.__file__
                ):
                    frame = frame.f_back  # type: ignore[assignment]
                try:
                    record_miss(directory, sql, frame)
                except Exception as error:  # noqa: BLE001 - the refusal goes on
                    refused.add_note(f"the miss capture failed: {error!r}")
            raise

    patch = pytest.MonkeyPatch()
    patch.setattr(pg_statements.StatementRegistry, "bind_many", recorded)
    return patch


@pytest.fixture(scope="session", autouse=True)
def _capture_misses(_statement_log_parent: Path | None) -> Iterator[None]:
    """Capture refused statements in the requested directory, or the session
    log directory when CAIRN_TEST_PG_CAPTURE_MISSES=1. The refusal still raises.
    """
    directory = os.environ.get(CAPTURE_MISSES_ENV) or None
    if directory is None:
        yield
        return
    path = _statement_log_parent if directory == "1" else Path(directory)
    if path is None:
        raise pytest.UsageError(f"{CAPTURE_MISSES_ENV}=1 requires {STATEMENT_LOG_ENV}")
    patch = install_miss_capture(path)
    try:
        yield
    finally:
        patch.undo()


@pytest.fixture(scope="session")
def _statement_log_parent() -> Path | None:
    return statement_log_directory()


@pytest.fixture(autouse=True)
def _owner_statement_log(
    _statement_log_parent: Path | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With ``STATEMENT_LOG_ENV`` set, which the execution inventory's runs
    do, a ``PostgresStore`` that ``cairn.runtime.ownership`` builds writes
    to the run's statement log too: the store of a composed server and of
    an offline command, which no fixture hands out. Only that caller's
    stores, and only the constructor's ``statement_log``: the store, its
    lease and the way its owner came by it are the product's own, and a
    store a test builds itself is left as the test built it. Without the
    variable nothing is changed."""
    if _statement_log_parent is None:
        return
    construct = PostgresStore.__init__

    def logged(
        self: PostgresStore,
        *arguments: Any,
        statement_log: Path | None = None,
        **options: Any,
    ) -> None:
        caller = sys._getframe(1).f_globals.get("__name__")
        if statement_log is None and caller == "cairn.runtime.ownership":
            statement_log = _statement_log_parent
        construct(self, *arguments, statement_log=statement_log, **options)

    monkeypatch.setattr(PostgresStore, "__init__", logged)


# --- The run-time check ---------------------------------------------------------


def identity(node_id: str) -> str:
    """A test's repository-relative identity: its node id without the
    parameters of the case."""
    return node_id.split("[", 1)[0]


def load_inventory(path: Path = INVENTORY) -> dict[str, tuple[str, str]]:
    """``INVENTORY`` as identity -> (state, reason). A line is the
    identity, then the state, then for some states ``: reason``; ``#``
    starts a comment line."""
    found: dict[str, tuple[str, str]] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        name, _, rest = line.partition(" ")
        state, _, reason = rest.strip().partition(":")
        if not name or not state or name in found:
            raise ValueError(f"{path.name}:{number}: {line!r}")
        found[name] = (state.strip(), reason.strip())
    return found


@cache
def _states() -> dict[str, str]:
    """The inventory's state per identity, read from ``INVENTORY`` as it
    stands when first asked for."""
    return {name: state for name, (state, _) in load_inventory(INVENTORY).items()}


@cache
def _sends_nothing() -> frozenset[str]:
    return frozenset(
        name for name, state in _states().items() if state == SENDS_NOTHING
    )


@cache
def _store_free() -> frozenset[str]:
    return frozenset(name for name, state in _states().items() if state == STORE_FREE)


def checked(path: Path) -> bool:
    """Whether a test module is one whose PostgreSQL cases are checked."""
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(ROOT):
        return False
    return in_checked(resolved.relative_to(ROOT).as_posix())


def in_checked(relative: str) -> bool:
    """Whether a repository-relative path is of ``CHECKED_PACKAGES``: a
    module entry (``.py``) by equality, a package by a prefix that ends at
    a slash."""
    return any(
        relative == entry if entry.endswith(".py") else relative.startswith(f"{entry}/")
        for entry in CHECKED_PACKAGES
    )


def _as_text(name: object) -> str | None:
    """``name`` as text when its type is exactly ``str``, ``bytes``
    (through ``os.fsdecode``), ``pathlib.PosixPath`` or
    ``pathlib.WindowsPath`` (through ``str``), else None. Only those
    types' own conversions run: no method of any other object, a subclass
    of one of them included, is called."""
    if type(name) is str:
        return name
    if type(name) is bytes:
        return os.fsdecode(name)
    if type(name) is PosixPath or type(name) is WindowsPath:
        return str(name)
    return None


# The guards entered and not yet left, in any thread of this process. Each
# xdist worker is a process of its own, with its own hook and guards.
_GUARDS: list[FileOpenRefused] = []
_GUARDS_LOCK = threading.Lock()
_HOOKED = False
_IN_HOOK = threading.local()
# Save the original used outside an entered file guard.
_OS_OPEN = os.open
# The real target of the descriptor-relative ``os.open`` in flight in this
# thread, as ``(name as given, resolved path)``, for its ``open`` event.
_RESOLVED = threading.local()


def _resolving_open(
    path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
) -> int:
    """``os.open``, which while a scoped guard is entered publishes the real
    target of a relative name opened against ``dir_fd``: the descriptor's
    directory, read from ``/proc/self/fd``, joined with the name. The guard
    resolves that against the file system, links included. The ``open``
    audit event carries the name alone, so without
    this the handler could only guess the base as the working directory.
    Published for the one call and cleared after it, whatever it raised."""
    text = _as_text(path)
    if dir_fd is not None and text is not None and not os.path.isabs(text):
        try:
            base = os.readlink(f"/proc/self/fd/{dir_fd}")
        except OSError:
            base = None
        if base is not None:
            # Joined and left as it is: the guard resolves it against the
            # file system. Normalising here would fold ``link/..`` away
            # before the link is followed, and name another directory.
            _RESOLVED.found = (text, os.path.join(base, text))
    try:
        return _OS_OPEN(path, flags, mode, dir_fd=dir_fd)
    finally:
        _RESOLVED.found = None


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if not _GUARDS or event != "open" or getattr(_IN_HOOK, "active", False):
        return
    text = _as_text(args[0])
    if text is None:
        return
    _IN_HOOK.active = True
    try:
        found = getattr(_RESOLVED, "found", None)
        target = found[1] if found is not None and found[0] == text else text
        refusing = [guard for guard in _GUARDS if guard.opens_under(Path(target))]
        for guard in refusing:
            guard.refused.append(target)
    finally:
        _IN_HOOK.active = False
    if refusing:
        pytest.fail(
            f"refused: open({target!r}) under a guarded directory", pytrace=False
        )


class FileOpenRefused:
    """Refuse Python file opens under a directory, including descriptor-relative
    paths passed through os.open. Record attempts even if the caller swallows
    the refusal. System calls outside Python's open audit event are uncovered.
    """

    def __init__(self, directory: Path) -> None:
        self._directory = directory.resolve()
        self.refused: list[str] = []

    def opens_under(self, file: Path) -> bool:
        return file.resolve().is_relative_to(self._directory)

    def __enter__(self) -> FileOpenRefused:
        global _HOOKED
        with _GUARDS_LOCK:
            if not _HOOKED:
                sys.addaudithook(_audit)
                _HOOKED = True
            _GUARDS.append(self)
            if len(_GUARDS) == 1:
                os.open = _resolving_open
        return self

    def __exit__(self, *exc: object) -> None:
        with _GUARDS_LOCK:
            _GUARDS.remove(self)
            if not _GUARDS and os.open is _resolving_open:
                os.open = _OS_OPEN


def admission_problem(
    name: str, admissions: int, applications: list[tuple[str, bool]] | None = None
) -> str | None:
    """(a): what is wrong with a checked PostgreSQL case that saw
    ``admissions``, or None. For a case that composed applications,
    ``applications`` is ``Catalogue.applications`` and decides alone: each
    application must have entered a store block for the test, and what the
    fixture's own stores were admitted for does not stand in for one; in a
    case the inventory marks ``sends-nothing``, none may have."""
    quiet = name in _sends_nothing()
    if applications is not None:
        idle = [catalogue for catalogue, driven in applications if not driven]
        driven = [catalogue for catalogue, driven in applications if driven]
        if idle and not quiet:
            return (
                f"{name}: the application composed on {idle} entered no "
                "block of its PostgreSQL store on the test's behalf; it was "
                "not called, or was called outside served.driving(), or the "
                f"inventory must mark the test {SENDS_NOTHING} with a reason"
            )
        if driven and quiet:
            return (
                f"{name}: marked {SENDS_NOTHING} in the inventory, and the "
                f"application composed on {driven} entered a store block for it"
            )
        return None
    if admissions == 0 and not quiet:
        return (
            f"{name}: its PostgreSQL case sent nothing through the store it was "
            "handed; a helper reached another catalogue, or the inventory must "
            f"mark it {SENDS_NOTHING} with a reason"
        )
    if admissions and quiet:
        return (
            f"{name}: marked {SENDS_NOTHING} in the inventory, and its "
            f"PostgreSQL case was admitted {admissions} times"
        )
    return None


_SKIPPED = pytest.StashKey[bool]()
_PROBLEM = pytest.StashKey[bool]()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Record for the catalogue fixture's teardown that the case skipped or
    xfailed, in a later fixture's set-up or in its body; and keep a problem
    the teardown found a failure where an xfail mark made it expected."""
    report = yield
    if report.when == "teardown" and _PROBLEM in item.stash:
        report.outcome = "failed"
        if hasattr(report, "wasxfail"):
            del report.wasxfail
    elif report.skipped:
        item.stash[_SKIPPED] = True
    return report


def fail_case(item: Node, problem: str) -> NoReturn:
    """Fail a case from a fixture's teardown, whatever marks it carries."""
    item.stash[_PROBLEM] = True
    pytest.fail(problem, pytrace=False)


def skip_problem(name: str) -> str:
    """What is wrong with a checked case that skipped after the fixture gave
    it a catalogue. PostgreSQL is there, so the skip is the case's own, and
    neither its admissions nor a ``sends-nothing`` mark shows that it ran.
    Without a server the fixture skips before it hands anything over, and
    its teardown, which asks this, never runs."""
    return (
        f"{name}: it was handed a PostgreSQL catalogue and skipped or xfailed; "
        "a checked case must run to its end"
    )


def require_postgres_mark(item: Node) -> None:
    if item.get_closest_marker("postgres") is None:
        pytest.fail(
            "the catalogue fixture requires a postgres-marked case", pytrace=False
        )


@pytest.fixture
def catalogue(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    request: pytest.FixtureRequest,
    _statement_log_parent: Path | None,
) -> Iterator[Catalogue]:
    from support.postgres import server_for

    require_postgres_mark(request.node)
    root = tmp_path / "catalogues"
    root.mkdir()
    built = Catalogue(
        root,
        server=server_for(pytestconfig, "catalogue"),
        statement_log=_statement_log_parent,
    )
    catalogue_rows.enter(built)
    try:
        yield built
    finally:
        catalogue_rows.leave(built)
        built.close()
    if checked(request.node.path):
        name = identity(request.node.nodeid)
        if request.node.stash.get(_SKIPPED, False):
            fail_case(request.node, skip_problem(name))
        problem = admission_problem(name, built.admissions, built.applications)
        if problem is not None:
            fail_case(request.node, problem)


@pytest.fixture(autouse=True)
def _store_free_refused(request: pytest.FixtureRequest) -> Iterator[None]:
    """Do not acquire a real PostgreSQL store in a checked store-free case."""
    name = identity(request.node.nodeid)
    if not checked(request.node.path) or name not in _store_free():
        yield
        return

    from support import postgres

    refused: list[str] = []

    def refuse(*args: Any, **kwargs: Any) -> None:
        message = f"{name}: store use is refused by the {STORE_FREE} inventory entry"
        refused.append(message)
        pytest.fail(message, pytrace=False)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(PostgresStore, "__init__", refuse)
        patch.setattr(postgres, "server_for", refuse)
        patch.setattr(psycopg, "connect", refuse)
        patch.setattr(psycopg.Connection, "connect", refuse)
        yield
    if refused:
        fail_case(request.node, refused[0])
