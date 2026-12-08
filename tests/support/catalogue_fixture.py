"""One catalogue object for the both-backend test files (plan slice 3, PR D,
Task D2).

A test that asks for ``catalogue`` runs twice, once per value of
``store_backend``: ``sqlite`` and ``postgres``, the latter marked
``postgres``. A test that does not ask for it gets SQLite, as before, so no
other package changes. Catalogues are named by the test; every name maps to
a data path, ``path(name)``, which on SQLite holds the catalogue file and on
PostgreSQL is an empty directory standing for the database. From the moment
a catalogue is created or copied, ``support.store.catalogue_store(path)``
returns the fixture's store for it, whether or not ``store(name)`` was
called first, and still does after a copy closed the source's store.

* ``create(name, instance_id, now)``: on SQLite ``migrate_catalogue``; on
  PostgreSQL a clone of the template and ``initialise_instance`` as
  ``cairn_owner``.
* ``store(name)``: the ``CatalogueStore``; on PostgreSQL a ``CheckedStore``,
  a ``PostgresStore`` connected as ``cairn_app`` whose every transaction
  enforces the read rule below, closed at teardown.
* ``copy(source, name)``: a copy of a populated catalogue; on SQLite by the
  backup API, on PostgreSQL ``CREATE DATABASE ... TEMPLATE source`` with the
  source's store closed first and the database privileges applied to the
  copy through the provisioning function every clone gets.
* ``verify(name, instance_id)``: ``verify_catalogue(config)`` on SQLite, so
  that entry point stays under test, ``verify_store`` on PostgreSQL.
* ``rebuild_scope_index(name, instance_id)``: the config entry point on
  SQLite, ``rebuild_scope_index_store`` on PostgreSQL, there on a store of
  its own with the write idle allowance of an offline command
  (``REBUILD_WRITE_IDLE_MS``).
* ``config(name, instance_id)``: the ``CairnConfig`` whose data path is
  ``path(name)``; on PostgreSQL it reaches nothing but the path.
* ``database(name)``: PostgreSQL only, the clone's logins, for tampering
  (PR E).
* ``extend(texts, site)``: a test's own statements, which every PostgreSQL
  store built afterwards accepts besides the packaged registry, each
  resolved by the tool under the same policy (``extended_registry``); a
  no-op on SQLite, whose authoriser is the boundary there.
* ``broken(name)``: a store whose catalogue cannot be reached: on SQLite
  one for a data path that holds no catalogue; on PostgreSQL one built for
  a fresh clone that is then dropped, with a one-second pool wait, so that
  every transaction it opens fails.
* ``timed(name, statement_timeout_ms=, lock_timeout_ms=)``: PostgreSQL
  only, another store for the catalogue with those two timeouts, for a
  test that needs one of them to end a statement first.

**Tests that stay on SQLite.** Inside a both-backend file a test that asks
for ``catalogue`` but carries one of the markers of ``STAYS_ON_SQLITE``
(``tamper``, ``sqlite_only``) keeps its SQLite case only: its
PostgreSQL case is deselected at collection, so ``--collect-only`` shows it
once. ``tests/catalogue/test_backend_split.py`` checks which tests carry a
marker, by what they do, and the collected counts.

**The read rule, per column.** While the backend is ``postgres`` a ``bytes``
value read through ``store(name)``, the verifier's and the rebuild's reads
included, fails the test unless its column is one of the BLOB columns by
provenance (a ``bytea`` column of ``cairn`` that is not one of the
manifest's ``utf8_bytes_columns``, which the store decodes) or its
select-list item is a ``cairn.octets(...)`` call, which is what
``StoreConnection.octets`` writes. One such column does not excuse another
in the same row: an item's result column is worked out from the result's
width when a ``*`` precedes it (``octets_columns``), and where that cannot
be done no column is admitted.

**The run-time check** (slice 4, PR C, "The gate against a silent SQLite
fallback"). In a PostgreSQL case of ``CHECKED_PACKAGES`` the fixture
(a) counts the admissions of every store it handed out, the opening lookup
of a store excepted, and fails the test at teardown if there were none,
unless ``INVENTORY`` marks the test ``sends-nothing``, and also if it does
and there were some; and (b) refuses, for the length of the test, the
construction of any ``SqliteStore``, the opening of a SQLite database that
is a file named as the catalogue or any file under the session's
temporary directories, and any opening of a file named as the catalogue
(``SqliteRefused``). (b) is judged at the operation, by an audit hook, not
at a name a caller may have bound before, and by the exact type of the
name it is given, never by calling the caller's object: a database named
by anything but exactly ``str``, ``bytes`` or a pathlib path is refused,
and so is any ``file:`` URI, whatever its query says; only ``""`` and
``":memory:"`` name no file. It guards against a test falling back to
SQLite by accident, not against one built to evade it; what it does not
cover is listed at ``SqliteRefused``. Nothing the fixture does itself
is an admission: ``create`` and ``create_at`` initialise as
``cairn_owner``, the leases are sessions of their own, ``tamper`` and
``support.catalogue_rows`` are a session beside the store.

A test of ``CHECKED_PACKAGES`` that ``INVENTORY`` marks ``store-free``
runs under (b) too, from the set-up of its function-scoped fixtures to
their teardown (``_store_free_refused``): it asks for no catalogue, and
this holds that it touches none. Fixtures of a wider scope than function
are set up outside it and are not covered.

**The statement log.** With ``CAIRN_TEST_PG_STATEMENT_LOG`` set to a
directory, every PostgreSQL store the fixture builds passes
``statement_log=`` a fresh directory private to this test session (mode
0700) made inside it; unset or empty, no log. Only this test fixture reads
the variable; ``src`` never does.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from pathlib import Path, PosixPath, WindowsPath
from typing import Any, Literal
from uuid import UUID

import _pytest.python as _pytest_python
import psycopg
import pytest
from _pytest.fixtures import FixtureManager

from cairn.catalogue import postgres_store
from cairn.catalogue.migration import migrate_catalogue
from cairn.catalogue.pg_migration import initialise_instance
from cairn.catalogue.postgres_store import PostgresStore
from cairn.catalogue.sqlite import CATALOGUE_FILENAME
from cairn.catalogue.sqlite_store import SqliteStore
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
    _rebuild_scope_index,
    rebuild_scope_index_store,
    verify_catalogue,
    verify_store,
)
from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig
from support import catalogue_rows, pg_catalogue, tamper
from support import store as store_factory

STATEMENT_LOG_ENV = "CAIRN_TEST_PG_STATEMENT_LOG"
COLLECTED_ENV = "CAIRN_TEST_COLLECTED"
STAYS_ON_SQLITE = ("tamper", "sqlite_only")
ROOT = Path(__file__).resolve().parents[2]
# The packages whose PostgreSQL cases the run-time check governs, and the
# inventory of their every test, which ``tests/catalogue/test_backend_split``
# holds to what is collected. An entry ending in ``.py`` is one module: of
# tests/evidence, the two converted in slice 5 (PR 5.1c); its other modules
# run on one backend each.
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
# The marks that keep a case from running, recorded per case: a ``both``
# or ``sends-nothing`` case that never runs is never checked at run time.
SKIPPING = ("skip", "skipif", "xfail")
# What the fixture's scope-index rebuild, an offline command, may leave its
# write transaction idle between two statements: ten minutes.
REBUILD_WRITE_IDLE_MS = 600_000
Backend = Literal["sqlite", "postgres"]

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
# store's and still names the producer in src (sql_shapes does the same for
# the SQLite store). Written in source, it would end that walk here, and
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


def blob_columns(superuser_conninfo: str) -> frozenset[tuple[int, int]]:
    """The BLOB columns of one database, as (table OID, column number)."""
    from support.pg_catalogue import UTF8_BYTES_COLUMNS

    with psycopg.connect(superuser_conninfo) as connection:
        rows = connection.execute(_BLOB_COLUMNS).fetchall()
    return frozenset(
        (oid, number)
        for oid, number, table, column in rows
        if (table, column) not in UTF8_BYTES_COLUMNS
    )


# --- The catalogue object -----------------------------------------------------------


def _config(data_path: Path, instance_id: UUID) -> CairnConfig:
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=instance_id,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=data_path, credentials=data_path / "credentials"),
    )


@dataclass
class Catalogue:
    backend: Backend
    root: Path
    statement_log: Path | None = None
    server: Any = None
    _databases: dict[str, Any] = field(default_factory=dict)
    _stores: dict[str, CatalogueStore] = field(default_factory=dict)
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

    @property
    def admissions(self) -> int:
        """The admissions of every store this catalogue handed out, the
        opening lookups excepted."""
        return sum(store.admissions for store in self._built)

    def extend(self, texts: Sequence[str], site: str) -> None:
        if self.backend != "postgres":
            return
        key = (tuple(texts), site)
        found = _EXTENDED.get(key)
        if found is None:
            from support.pg_statements import extended_registry

            name = self.server.create_database()
            try:
                with psycopg.connect(
                    self.server.database(name).conninfo().reveal()
                ) as admin:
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
            if adopted == resolved:
                return name
        if resolved.parent == self.root.resolve() and resolved.exists():
            return resolved.name
        return None

    def config(self, name: str, instance_id: UUID) -> CairnConfig:
        return _config(self.path(name), instance_id)

    def _require_new(self, name: str) -> Path:
        path = self.path(name)
        if path.exists():
            raise ValueError(f"catalogue {name!r} exists")
        path.mkdir(parents=True)
        return path

    def create(self, name: str, instance_id: UUID, now: datetime) -> None:
        self._initialise(name, self._require_new(name), instance_id, now)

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
        if name in self._adopted or (resolved / CATALOGUE_FILENAME).exists():
            raise ValueError(f"catalogue {name!r} exists")
        resolved.mkdir(parents=True, exist_ok=True)
        self._adopted[name] = resolved
        self._initialise(name, resolved, instance_id, now)
        return name

    def _initialise(
        self, name: str, path: Path, instance_id: UUID, now: datetime
    ) -> None:
        if self.backend == "sqlite":
            migrate_catalogue(_config(path, instance_id), lambda: now)
            self._register(name)
            return
        database = self.server.database(self.server.create_database())
        self._databases[name] = database
        initialise_instance(database.owner.login(), instance_id, now)
        self._register(name)

    def database(self, name: str) -> Any:
        if self.backend != "postgres":
            raise TypeError("database() is PostgreSQL's")
        return self._databases[name]

    def store(self, name: str) -> CatalogueStore:
        found = self._stores.get(name)
        if found is not None:
            return found
        if not self.path(name).exists():
            raise KeyError(name)
        built: CatalogueStore
        if self.backend == "sqlite":
            built = SqliteStore(self.path(name))
        else:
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
    ) -> CatalogueStore:
        """PostgreSQL only: another store for ``name``, built as ``store``
        builds one but with the statement and lock timeouts given, for a
        test that needs one of them to end a statement first (the custody
        verifier's timeout mapping, slice 5); closed at teardown. The
        product's timeouts are the store's defaults."""
        if self.backend != "postgres":
            raise TypeError("timed() is PostgreSQL's")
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
            blobs = self._blobs[name] = blob_columns(
                self._databases[name].conninfo().reveal()
            )
        return blobs

    def _register(self, name: str) -> None:
        """From now on ``catalogue_store(path)`` is this catalogue's store,
        built when first asked for and again after a copy closed it."""
        store_factory.register(self.path(name), lambda: self.store(name))

    def broken(self, name: str) -> CatalogueStore:
        path = self._require_new(name)
        if self.backend == "sqlite":
            return SqliteStore(path / "nowhere")
        database = self.server.database(self.server.create_database())
        built = CheckedStore(
            database.app.login(),
            blob_columns(database.conninfo().reveal()),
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
        found = self._stores.pop(name, None)
        if isinstance(found, CheckedStore):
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
        A no-op on SQLite but for the close."""
        self._close(name)
        database = self._databases.get(name)
        if database is not None:
            from support.served import lease_free

            lease_free(database)

    def served(self, name: str, handle: Any) -> None:
        """Record the handle of an application composed on ``name``
        (``support.served.composed``), for the run-time check."""
        if self.backend != "postgres":
            raise TypeError("served() is PostgreSQL's")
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
        """Close the catalogue's store and, on PostgreSQL, drop its
        database, for a test that makes many catalogues."""
        self._close(name)
        store_factory.unregister(self.path(name))
        database = self._databases.pop(name, None)
        if database is not None:
            self.server.drop_database(database.dbname)

    def copy(self, source: str, name: str) -> None:
        if not self.path(source).exists():
            raise KeyError(source)
        path = self._require_new(name)
        if self.backend == "sqlite":
            source_connection = sqlite3.connect(self.path(source) / CATALOGUE_FILENAME)
            target_connection = sqlite3.connect(path / CATALOGUE_FILENAME)
            try:
                source_connection.backup(target_connection)
            finally:
                target_connection.close()
                source_connection.close()
            os.chmod(path / CATALOGUE_FILENAME, 0o660)
            self._register(name)
            return
        self._close(source)
        copied = self.server.copy_database(self._databases[source].dbname)
        self._databases[name] = self.server.database(copied)
        self._register(name)

    @property
    def schema_version(self) -> int:
        """What a verification report names: SQLite's thirteenth migration,
        PostgreSQL's one baseline."""
        return 13 if self.backend == "sqlite" else 1

    def _postgres_store(self, name: str) -> CheckedStore:
        found = self.store(name)
        assert isinstance(found, CheckedStore)
        return found

    def verify(self, name: str, instance_id: UUID) -> VerificationReport:
        if self.backend == "sqlite":
            return verify_catalogue(self.config(name, instance_id))
        return verify_store(self._postgres_store(name), instance_id)

    def rebuild_scope_index(self, name: str, instance_id: UUID) -> VerificationReport:
        if self.backend == "sqlite":
            return _rebuild_scope_index(self.config(name, instance_id))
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
        if self.backend == "sqlite":
            return tamper.tamper_sqlite(
                self.path(name) / CATALOGUE_FILENAME,
                mode,
                constraint=constraint,
            )
        return tamper.tamper_postgres(
            self._databases[name], mode, table=table, constraint=constraint
        )

    def close(self) -> None:
        for name in list(self._stores):
            self._close(name)
        for path in [*self.root.iterdir(), *self._adopted.values()]:
            store_factory.unregister(path)
        for broken in self._broken:
            broken.close()
        self._broken.clear()
        for timed in self._timed:
            timed.close()
        self._timed.clear()
        self._leases.close()
        if self.server is not None:
            for database in self._databases.values():
                self.server.drop_database(database.dbname)
        self._databases.clear()


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """A test marked to stay on SQLite keeps its SQLite case only."""
    kept: list[pytest.Item] = []
    dropped: list[pytest.Item] = []
    for item in items:
        callspec = getattr(item, "callspec", None)
        stays = any(item.get_closest_marker(name) for name in STAYS_ON_SQLITE)
        if (
            stays
            and callspec is not None
            and callspec.params.get("store_backend") == "postgres"
        ):
            dropped.append(item)
        else:
            kept.append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept


def _jointly_parametrised(item: pytest.Item) -> bool:
    """Whether a ``parametrize`` mark of the case names ``store_backend``
    together with another argument. Such a mark lists its own pairs of
    backend and value, so the cases are no product and counting them per
    backend proves nothing."""
    for mark in item.iter_markers("parametrize"):
        names = mark.args[0] if mark.args else mark.kwargs.get("argnames", ())
        if isinstance(names, str):
            names = [name.strip() for name in names.split(",") if name.strip()]
        if "store_backend" in names and len(names) > 1:
            return True
    return False


def _generators(item: pytest.Item) -> list[str]:
    """Every source that can parametrise the case without leaving a mark,
    as pytest holds them: the implementations of ``pytest_generate_tests``
    in its plugin registry, conftest files included, other than its own
    two; and the attribute of that name pytest calls on the case's module
    and class, whatever function is bound to it."""
    found = [
        f"plugin {implementation.plugin_name}"
        for implementation in (
            item.config.pluginmanager.hook.pytest_generate_tests.get_hookimpls()
        )
        if implementation.plugin is not _pytest_python
        and type(implementation.plugin) is not FixtureManager
    ]
    for owner in (getattr(item, "module", None), getattr(item, "cls", None)):
        if (
            owner is not None
            and getattr(owner, "pytest_generate_tests", None) is not None
        ):
            found.append(f"{owner.__name__}.pytest_generate_tests")
    return found


def _collection_record(item: pytest.Item) -> dict[str, Any]:
    callspec = getattr(item, "callspec", None)
    params = {} if callspec is None else callspec.params
    return {
        "joint": _jointly_parametrised(item),
        "generators": _generators(item),
        "node": item.nodeid,
        "module": item.path.name,
        "function": getattr(item, "originalname", None) or item.name,
        "backend": params.get("store_backend"),
        "postgres_mark": item.get_closest_marker("postgres") is not None,
        "catalogue": "catalogue" in getattr(item, "fixturenames", ()),
        "stays": sorted(
            name for name in STAYS_ON_SQLITE if item.get_closest_marker(name)
        ),
        # Whatever their condition: a mark that may keep the case from
        # running is refused where the case must run.
        "skips": sorted(name for name in SKIPPING if item.get_closest_marker(name)),
        # The identity of each other parameter's value: the backend cases
        # of one combination hold the same objects. Two combinations can
        # hold the same objects too (two ``None`` values, say), so these
        # are counted, never taken for a key that names one case. pytest's
        # own indices number the whole product, backend included, and its
        # ids are labels. Counting is sound only for a product, which is
        # why ``joint`` and ``generators`` are recorded and refused.
        "others": sorted(
            [name, id(value)]
            for name, value in params.items()
            if name != "store_backend"
        ),
    }


_DESELECTED: list[dict[str, Any]] = []


def pytest_deselected(items: Sequence[pytest.Item]) -> None:
    if os.environ.get(COLLECTED_ENV):
        _DESELECTED.extend(_collection_record(item) for item in items)


def pytest_collection_finish(session: pytest.Session) -> None:
    """With ``COLLECTED_ENV`` naming a file, write what was collected and
    what was deselected, by any hook or option, as pytest holds it, one
    record per case: the value of its ``store_backend`` parameter, not its
    id; whether it carries the ``postgres`` mark that ``-m postgres``
    selects by; whether it asks for ``catalogue``; its stays-on-SQLite
    marks; its ``skip``, ``skipif`` and ``xfail`` marks; and which objects
    its other parameters hold. pytest generates
    the whole product of a test's parameters, so a combination can be
    missing on one backend only by being deselected, and then it is in the
    second list. ``tests/catalogue/test_backend_split.py`` reads it."""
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


@pytest.fixture(
    params=[
        pytest.param("sqlite", id="sqlite"),
        pytest.param("postgres", id="postgres", marks=pytest.mark.postgres),
    ]
)
def store_backend(request: pytest.FixtureRequest) -> Backend:
    backend: Backend = request.param
    return backend


def agreed_backend(backend: str, marked: bool) -> None:
    """Fail unless a case's backend value and its ``postgres`` mark agree.
    ``-m postgres`` and ``CAIRN_REQUIRE_POSTGRES`` select by the mark; only
    here, and in the collection record, is the value it stands for. A
    case's id plays no part: it is a label, and may hold any word."""
    if marked != (backend == "postgres"):
        pytest.fail(
            f"a catalogue on {backend} for a case "
            f"{'with' if marked else 'without'} the postgres mark",
            pytrace=False,
        )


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
_GUARDS: list[SqliteRefused] = []
_GUARDS_LOCK = threading.Lock()
_HOOKED = False
_IN_HOOK = threading.local()
# ``os.open`` as the process had it when this module was imported, and how
# many entered guards judge ordinary opens (``opens``): while any does,
# ``os.open`` is ``_resolving_open``, and the original again once none does.
_OS_OPEN = os.open
_SCOPED = 0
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
    """The one audit hook of the process, installed with the first guard
    and never removed, as no audit hook can be. It does nothing while no
    guard is entered.

    Measured on this Python (3.14): ``sqlite3.connect``, a ``connect``
    bound by ``from sqlite3 import connect``, ``sqlite3.dbapi2.connect``
    and ``sqlite3.Connection(...)`` each raise the event ``sqlite3.connect``
    once, before the database is opened, in the thread that opens it, with
    the database argument exactly as given: a path's ``str``, ``bytes`` as
    bytes, a ``PathLike`` as the object itself and a ``file:`` URI as its
    text, ``uri`` passed by keyword or by position alike. What the hook
    raises propagates out of the call and nothing is opened. ``os.open``
    and ``open`` raise ``open`` with the path as given, a bare name when a
    ``dir_fd`` is used, which is why a catalogue file is told by its name.

    The database argument of ``sqlite3.connect`` is classified by its
    exact type (``_as_text``), and no method of the caller's object is
    called, so an object that would answer differently to the hook and to
    SQLite is never asked. Of the text: exactly ``""`` or ``":memory:"``
    is allowed; text beginning with ``file:`` in any letter case is
    refused whatever follows, a pathlib path's text included, since the
    event does not say whether ``uri`` was set and a URI is not parsed
    here; any other text is a file name, refused if a guard covers it
    (``SqliteRefused.guards``). An argument of any other type, another
    ``os.PathLike`` or a subclass of ``str``, ``bytes`` or a path, is
    refused under a diagnostic that names only its type's name.

    The name of an ``open`` is classified the same way. Only text is
    judged: a name of any other type (a descriptor, another
    ``os.PathLike``, a subclass) is let through unjudged, as a descriptor
    always was, so that no caller's ``__fspath__`` runs here and no open
    that is not of a catalogue file changes. ``Path.open`` raises the event with the path's
    text, an exact ``str`` (measured on Python 3.14), and is judged."""
    if not _GUARDS or event not in ("sqlite3.connect", "open"):
        return
    if getattr(_IN_HOOK, "active", False):
        return
    _IN_HOOK.active = True
    try:
        guards = list(_GUARDS)
        name = args[0]
        text = _as_text(name)
        if event == "sqlite3.connect":
            if text is None:
                what = (
                    f"sqlite3.connect() of a {type(name).__name__}, which is "
                    "not exactly str, bytes or a pathlib path"
                )
                refusing = guards
            elif text in ("", ":memory:"):
                return
            elif text[:5].lower() == "file:":
                what = f"sqlite3.connect({name!r}), a file: URI"
                refusing = guards
            else:
                what = f"sqlite3.connect({name!r})"
                refusing = [g for g in guards if g.guards(Path(text))]
        else:
            if text is None:
                return
            if Path(text).name == CATALOGUE_FILENAME:
                what = f"open({text!r}), a file named as the catalogue"
                refusing = guards
            else:
                found = getattr(_RESOLVED, "found", None)
                target = found[1] if found is not None and found[0] == text else text
                what = f"open({target!r}), under a directory no file may be opened in"
                refusing = [g for g in guards if g.opens_under(Path(target))]
        for guard in refusing:
            guard.refused.append(what)
    finally:
        _IN_HOOK.active = False
    if refusing:
        _fail(what)


def _fail(what: str) -> None:
    pytest.fail(f"refused: {what}; this test may not reach SQLite", pytrace=False)


class SqliteRefused:
    """(b): while entered, in any thread, no ``SqliteStore`` is built, no
    SQLite database is opened that is a file named as the catalogue or a
    file under ``directories``, and no file named as the catalogue is
    opened at all, which also stops ``_prepare_catalogue_path`` before its
    ``os.open``. Each attempt fails where it is made, in the thread that
    makes it, and is kept in ``refused``, so that one a caller swallowed
    still fails the test at teardown.

    The opens are judged by ``_audit``, at the operation: no binding of
    ``connect`` escapes it. For ``_prepare_catalogue_path`` the ``open``
    event of a file named as the catalogue is used rather than a patch of
    the function, for the same reason: it holds for any caller, however it
    reached the function, and for any other opener of such a file. The
    event names a bare file when a directory descriptor is used, so the
    name alone decides. ``SqliteStore`` is refused at its constructor,
    whatever its arguments.

    What a guarded ``sqlite3.connect`` may name: ``""`` or ``":memory:"``,
    or a file name no guard covers, given as exactly ``str``, ``bytes``, a
    ``PosixPath`` or a ``WindowsPath``. Every ``file:`` URI is refused,
    ``file::memory:?cache=shared`` and ``mode=memory`` included, and so is
    any argument of another type, without calling it (``_audit``).

    With ``opens``, a test that composes a server for a ``store:``
    configuration also has every ordinary ``open`` of one of those
    directories, or of anything under them, refused, so that a file the
    server creates, uses and unlinks there fails the test though the
    directory is empty afterwards. Judged: the ``open`` audit event, which
    ``open``, ``io.open``, ``Path.open`` and ``os.open`` raise; for an
    ``os.open`` relative to a ``dir_fd`` (directly, or as an ``opener``
    calls it), the real target read from the descriptor, because the event
    names only the relative name. That needs ``/proc/self/fd``; where the
    descriptor cannot be read, and for a plain relative ``open``, the name
    is judged against the working directory. Not judged: ``mkdir``,
    ``rename``, ``unlink``, ``scandir`` and the like, an ``os.open`` bound
    by name before the guard was entered, and an ``openat`` reached by any
    other route (``ctypes``, an extension module). While a guard with
    ``opens`` is entered, ``os.open`` is ``_resolving_open``; the last such
    guard to leave restores the original, unless something else has
    rebound ``os.open`` meanwhile, which is then left as it is.

    It guards against a test reaching SQLite by accident, not against one
    built to evade it. Stated limits, not defended: it covers this
    process's ``sqlite3.connect``, the ``SqliteStore`` constructor and a
    Python ``open`` of a file named as the catalogue whose name is of one
    of the four types above. It does not cover ``ATTACH``, ``VACUUM
    INTO``, a hard link under another name, a child process, a connection
    opened before the guard was entered (by a fixture set up earlier, say),
    an extension module that opens SQLite itself, or an ``open`` given a
    descriptor or a name of another type. A store-free test is covered
    from the set-up of its function-scoped fixtures only: a fixture of a
    wider scope is set up outside the guard."""

    def __init__(
        self, directories: Sequence[Path], *, opens: Sequence[Path] = ()
    ) -> None:
        self._directories = [Path(d).resolve() for d in directories]
        self._opens = [Path(d).resolve() for d in opens]
        self.refused: list[str] = []
        self._patch = pytest.MonkeyPatch()

    def opens_under(self, file: Path) -> bool:
        """Whether any ``open`` of ``file`` is refused: it is one of
        ``opens`` or under one. ``file`` is the real target of a
        descriptor-relative ``os.open`` (``_resolving_open``); a relative
        name with no such resolution, a plain ``open("name")``, is judged
        against the working directory, which is then its real base."""
        resolved = file.resolve()
        return any(resolved.is_relative_to(d) for d in self._opens)

    def guards(self, file: Path) -> bool:
        """Whether opening ``file`` as a SQLite database is refused."""
        resolved = file.resolve()
        return resolved.name == CATALOGUE_FILENAME or any(
            resolved.is_relative_to(d) for d in self._directories
        )

    def __enter__(self) -> SqliteRefused:
        build = SqliteStore.__init__

        def refusing_store(store: Any, *args: Any, **kwargs: Any) -> None:
            shown = ", ".join(
                [repr(a) for a in args] + [f"{k}={v!r}" for k, v in kwargs.items()]
            )
            what = f"SqliteStore({shown})"
            self.refused.append(what)
            _fail(what)
            build(store, *args, **kwargs)

        global _HOOKED, _SCOPED
        with _GUARDS_LOCK:
            if not _HOOKED:
                sys.addaudithook(_audit)
                _HOOKED = True
            _GUARDS.append(self)
            if self._opens:
                _SCOPED += 1
                if _SCOPED == 1:
                    os.open = _resolving_open
        self._patch.setattr(SqliteStore, "__init__", refusing_store)
        return self

    def __exit__(self, *exc: object) -> None:
        global _SCOPED
        self._patch.undo()
        with _GUARDS_LOCK:
            _GUARDS.remove(self)
            if self._opens:
                _SCOPED -= 1
                if _SCOPED == 0 and os.open is _resolving_open:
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


@pytest.fixture
def catalogue(
    store_backend: Backend,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    pytestconfig: pytest.Config,
    request: pytest.FixtureRequest,
    _statement_log_parent: Path | None,
) -> Iterator[Catalogue]:
    agreed_backend(
        store_backend, request.node.get_closest_marker("postgres") is not None
    )
    root = tmp_path / "catalogues"
    root.mkdir()
    if store_backend == "sqlite":
        built = Catalogue("sqlite", root)
    else:
        from support.postgres import server_for

        built = Catalogue(
            "postgres",
            root,
            statement_log=_statement_log_parent,
            server=server_for(pytestconfig, "catalogue"),
        )
    refusal: SqliteRefused | None = None
    if store_backend == "postgres" and checked(request.node.path):
        refusal = SqliteRefused([tmp_path_factory.getbasetemp()])
        refusal.__enter__()
    catalogue_rows.enter(built)
    try:
        yield built
    finally:
        catalogue_rows.leave(built)
        try:
            built.close()
        finally:
            if refusal is not None:
                refusal.__exit__()
    if refusal is not None:
        if refusal.refused:
            pytest.fail(f"refused: {refusal.refused}", pytrace=False)
        problem = admission_problem(
            identity(request.node.nodeid), built.admissions, built.applications
        )
        if problem is not None:
            pytest.fail(problem, pytrace=False)


@pytest.fixture(autouse=True)
def _store_free_refused(request: pytest.FixtureRequest) -> Iterator[None]:
    """(b) for a test of ``CHECKED_PACKAGES`` that ``INVENTORY`` marks
    ``store-free``: autouse, so set up before the test's other
    function-scoped fixtures and torn down after them."""
    if not checked(request.node.path) or (
        identity(request.node.nodeid) not in _store_free()
    ):
        yield
        return
    factory: pytest.TempPathFactory = request.getfixturevalue("tmp_path_factory")
    refusal = SqliteRefused([factory.getbasetemp()])
    with refusal:
        yield
    if refusal.refused:
        pytest.fail(
            f"refused: {refusal.refused}; the inventory marks this test {STORE_FREE}",
            pytrace=False,
        )
