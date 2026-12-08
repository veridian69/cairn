"""Proof that a rejected secret is absent from a catalogue, on either backend
(plan slice 4, PR C, decision 3 and "What the logical scan proves").

* ``backend_of(path)``: the one backend decision, used by everything
  below. A path is PostgreSQL's when a PostgreSQL catalogue fixture
  registered it, SQLite's when it holds a catalogue file; a path that is
  both (a stray file beside a registered database) or neither is refused
  with ``ScanError``, not guessed.
* ``scan(path)``: every value of every column of every application table,
  discovered from the database's own catalogue, independently of the code
  under test: on PostgreSQL every table (plain, partitioned or
  materialised) of both Cairn schemas, ``cairn`` and ``cairn_index``,
  generated columns included; on SQLite every table but SQLite's own, by
  SQLite's exact rule (a name that begins with ``sqlite_``, without
  case), each with ``table_xinfo``'s columns, hidden and generated ones
  included. Values are read as stored: the seven ``bytea`` columns of
  PostgreSQL as their bytes, not decoded. ``Scan.find`` names each place
  a needle occurs, by one matching function for a scalar and for every
  leaf and key of a structure alike: in raw bytes, in text (searched as
  its UTF-8, so that a needle that is not UTF-8 is found inside a
  character too), in the bytes decoded as UTF-8, and in the strings and
  keys of JSON the text holds (so that an escaped spelling such as
  ``\\u0070`` is found too); an array, tuple or document the driver gives
  is searched leaf by leaf in all those ways. The scan fails on an empty
  discovery, on a table with no column, on a table it cannot read and on a
  value, or an element of a structure at any depth, of a type it does not
  know.
* ``recording(path)``: everything the store sends to the database while
  the block runs, each statement's text and its bound values: on
  PostgreSQL at ``postgres_store._send``, the store's one call into libpq;
  on SQLite the store connection's ``execute`` and ``executemany`` with
  their parameters, and the connection's trace for the statements the
  store issues itself. ``Sent.find`` matches each needle, as UTF-8 and as
  its hexadecimal spellings, by the scan's matching function, and fails if
  nothing was recorded; the block itself fails when it closes if a store
  transaction was admitted while it ran and nothing was recorded.
* ``failing_at(path, statement, position, value, constraint)``: a
  constraint violation injected at the store's send, for a test whose
  SQLite case makes a statement fail with a trigger, which on PostgreSQL
  would change the definition digest (plan slice 4, decision 6). PostgreSQL
  only; it records as ``recording`` does, through the same wrapper of
  ``postgres_store._send``, and its limits are its own docstring's.
* ``sqlite_file_bytes(path)``: the bytes of the SQLite catalogue file and
  its journals, for the file-byte assertions that stay SQLite's; it fails
  where the path is not SQLite's, so that it can never read nothing.
  ``sqlite_sidecars(path)``, as strict, names the files beside it.

**Stated limits.** A logical scan sees committed rows only: not the
write-ahead log, dead tuples or obsolete out-of-line data. A scenario that
claims a secret never reached persistence also asserts, with
``recording``, that the secret was in nothing the store sent. Ordinary
views and foreign tables are not scanned: a view holds no rows of its
own, and a foreign table's rows are not in this database.

On PostgreSQL the reads are the application role's own session
(``catalogue.tamper(name, "ordinary")``, found as ``support.catalogue_rows``
finds it, without that module's decoding); a table that role cannot read is
a failure of the scan, not a table skipped.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg import pq
from psycopg import sql as pgsql

from cairn.catalogue import postgres_store, sqlite_store
from cairn.catalogue.pg_statements import RegisteredStatement, packaged_registry
from cairn.catalogue.sql_scan import to_numbered
from cairn.catalogue.sqlite import CATALOGUE_FILENAME
from support import catalogue_rows

if TYPE_CHECKING:
    from support.catalogue_fixture import Catalogue

Needle = str | bytes

# Every column of every table of both Cairn schemas: plain, partitioned
# and materialised, the relations that hold rows. A LEFT JOIN, so that a
# table with no column is discovered and then refused, not left out;
# generated columns are attributes like any other.
_PG_COLUMNS = (
    "SELECT n.nspname::pg_catalog.text, c.relname::pg_catalog.text, "
    "a.attname::pg_catalog.text "
    "FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid "
    "AND a.attnum > 0 AND NOT a.attisdropped "
    "WHERE n.nspname IN ('cairn', 'cairn_index') AND c.relkind IN ('r', 'p', 'm') "
    "ORDER BY 1, 2, a.attnum"
)
# table_xinfo, not table_info, so that hidden and generated columns are
# read too. SQLite reserves exactly the names that begin with "sqlite_",
# compared without case (sqlite3CheckObjectName); LIKE would read the
# underscore as a wildcard and leave out a table named sqliteproof.
_SQLITE_COLUMNS = (
    "SELECT 'main', m.name, p.name FROM sqlite_master m "
    "LEFT JOIN pragma_table_xinfo(m.name) p "
    "WHERE m.type = 'table' AND lower(substr(m.name, 1, 7)) <> 'sqlite_' "
    "ORDER BY m.name, p.cid"
)


class ScanError(AssertionError):
    """The scan could not prove anything: nothing discovered, a table
    unreadable or a value it does not know."""


@dataclass(frozen=True)
class _Backend:
    """Which database ``path`` is, decided once by ``backend_of`` for the
    scan, the recorder and the file bytes alike: PostgreSQL's with the
    fixture and the name it registered, or SQLite's file."""

    path: Path
    postgres: tuple[Catalogue, str] | None

    @property
    def sqlite(self) -> bool:
        return self.postgres is None

    @property
    def file(self) -> Path:
        return Path(self.path) / CATALOGUE_FILENAME


def backend_of(path: Path) -> _Backend:
    """The one backend decision of this module. A path is PostgreSQL's
    when a PostgreSQL catalogue fixture registered it
    (``support.catalogue_rows``' rule), SQLite's when it holds a catalogue
    file; one that is both (a stray file beside a registered database) or
    neither is refused, not guessed."""
    registered = catalogue_rows._named(path)
    file = Path(path) / CATALOGUE_FILENAME
    present = file.exists() or file.is_symlink()
    if registered is not None and present:
        raise ScanError(
            f"{path} is a registered PostgreSQL catalogue and also holds "
            f"{CATALOGUE_FILENAME}: which one to prove is ambiguous"
        )
    if registered is None and not file.is_file():
        raise ScanError(f"{path} holds no catalogue the scan can reach")
    return _Backend(Path(path), registered)


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@contextmanager
def _session(path: Path) -> Iterator[tuple[bool, Callable[[str], list[Any]]]]:
    """One session on the catalogue at ``path`` and whether it is SQLite's,
    reading every value as the driver gives it: on PostgreSQL the
    application role's own session (``catalogue.tamper(name, "ordinary")``)
    without ``support.catalogue_rows``' decoding, so that the seven
    ``bytea`` columns are read as their bytes."""
    backend = backend_of(path)
    if backend.postgres is not None:
        catalogue, name = backend.postgres
        with catalogue.tamper(name, "ordinary") as connection:
            yield False, lambda sql: list(connection.execute(sql).rows)
        return
    raw = sqlite3.connect(backend.file)
    try:
        yield True, lambda sql: raw.execute(sql).fetchall()
    finally:
        raw.close()


def _discovered(
    sqlite: bool, run: Callable[[str], list[Any]]
) -> dict[tuple[str, str], tuple[str, ...]]:
    found: dict[tuple[str, str], list[str]] = {}
    for schema, table, column in run(_SQLITE_COLUMNS if sqlite else _PG_COLUMNS):
        columns = found.setdefault((str(schema), str(table)), [])
        if column is not None:
            columns.append(str(column))
    return {key: tuple(columns) for key, columns in found.items()}


def discover(path: Path) -> dict[tuple[str, str], tuple[str, ...]]:
    """(schema, table) -> its columns in order, from the database's own
    catalogue; a table with no column maps to ``()``."""
    with _session(path) as (sqlite, run):
        return _discovered(sqlite, run)


def _structure(text: str) -> Any:
    """The JSON structure ``text`` holds, or None if it holds none."""
    if not text.lstrip().startswith(("{", "[", '"')):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _raw(needle: Needle) -> bytes:
    return needle.encode("utf-8") if isinstance(needle, str) else bytes(needle)


def _in_text(raw: bytes, text: str) -> bool:
    """Whether ``raw`` occurs in the UTF-8 of ``text``: for a needle that
    is UTF-8 the same as a search of the text, and for one that is not (a
    lone continuation byte, say) the only search there is."""
    return raw in text.encode("utf-8", "surrogatepass")


def _leaves(value: Any) -> Iterator[Any]:
    """Every scalar a structure holds, keys included, each typed by the
    rule of ``matches``: a value of a type the scan does not know raises
    ``ScanError`` at any depth."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(key)
            yield from _leaves(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _leaves(item)
    elif value is None or isinstance(
        value, (bool, int, float, str, bytes, bytearray, memoryview)
    ):
        yield value
    else:
        raise ScanError(f"a stored value of type {type(value).__name__} is not known")


def _in_leaves(raw: bytes, structure: Any) -> list[str]:
    """How ``raw`` occurs in the leaves of a structure, each leaf matched by
    ``_matches`` as a scalar is (raw bytes, text, decoded text, JSON),
    once per way, in order. Every leaf is typed, even after a find."""
    found: list[str] = []
    for leaf in _leaves(structure):
        for how in _matches(leaf, raw):
            if how not in found:
                found.append(how)
    return found


def _matches(value: Any, raw: bytes) -> list[str]:
    """The one matching function, for a stored value, a bound value and
    every leaf of a structure alike."""
    if value is None or isinstance(value, (bool, int, float)):
        return []
    if isinstance(value, (bytes, bytearray, memoryview)):
        octets = bytes(value)
        found = ["bytes"] if raw in octets else []
        try:
            decoded = octets.decode("utf-8")
        except UnicodeDecodeError:
            return found
        return found + [f"decoded {how}" for how in _matches(decoded, raw)]
    if isinstance(value, str):
        found = ["text"] if _in_text(raw, value) else []
        structure = _structure(value)
        if structure is not None and _in_leaves(raw, structure):
            found.append("structure")
        return found
    if isinstance(value, (dict, list, tuple)):
        return [f"element {how}" for how in _in_leaves(raw, value)]
    raise ScanError(f"a stored value of type {type(value).__name__} is not known")


def matches(value: Any, needle: Needle) -> list[str]:
    """How ``needle`` occurs in one stored value: ``bytes``, ``text`` or
    ``structure`` (JSON the text holds), each of the last two also of the
    value's bytes decoded as UTF-8 (``decoded ...``), and for an array,
    tuple or document the driver gives, each way one of its leaves or keys
    matches, as a scalar would (``element ...``); empty if it does not. A
    needle is searched as its bytes, so one that is not UTF-8 is found
    inside a character's encoding too. A value, or an element of a
    structure at any depth, of a type the scan does not know raises
    ``ScanError``."""
    return _matches(value, _raw(needle))


@dataclass(frozen=True)
class Scan:
    tables: dict[tuple[str, str], tuple[str, ...]]
    values: list[tuple[str, str, Any]]

    def find(self, *needles: Needle) -> list[str]:
        """``schema.table.column: how`` for every occurrence of a needle."""
        if not needles:
            raise ScanError("no needle to look for")
        return [
            f"{where}.{column}: {how}"
            for where, column, value in self.values
            for needle in needles
            for how in matches(value, needle)
        ]


def scan(
    path: Path, columns: dict[tuple[str, str], tuple[str, ...]] | None = None
) -> Scan:
    """Every value of the catalogue at ``path``, as stored; ``columns``
    replaces the discovery, for the scan's own tests."""
    values: list[tuple[str, str, Any]] = []
    with _session(path) as (sqlite, run):
        tables = _discovered(sqlite, run) if columns is None else columns
        empty = sorted(".".join(key) for key, names in tables.items() if not names)
        if not tables or empty:
            raise ScanError(
                f"discovery found no table or a table with no column: {empty}"
            )
        for (schema, table), names in tables.items():
            qualified = (
                _quoted(table) if sqlite else f"{_quoted(schema)}.{_quoted(table)}"
            )
            sql = f"SELECT {', '.join(_quoted(n) for n in names)} FROM {qualified}"
            try:
                rows = run(sql)
            except Exception as error:
                raise ScanError(
                    f"{schema}.{table} could not be read: {error}"
                ) from error
            for row in rows:
                for name, value in zip(names, row, strict=True):
                    _matches(value, b"\x00")  # a type it does not know fails here
                    values.append((f"{schema}.{table}", name, value))
    return Scan(tables, values)


# --- What the store sends ---------------------------------------------------------


@dataclass
class Sent:
    statements: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)

    def find(self, *needles: Needle) -> list[str]:
        """Each recorded statement in which a needle occurs, in its text or
        a bound value, each matched as the scan matches a stored value
        (``_matches``: raw bytes, text, decoded text and JSON), the needle
        as UTF-8 and as its hexadecimal spellings."""
        if not self.statements:
            raise ScanError("nothing was recorded, so nothing is proved absent")
        if not needles:
            raise ScanError("no needle to look for")
        found = []
        for index, (text, values) in enumerate(self.statements):
            for needle in needles:
                raw = _raw(needle)
                spellings = (raw, raw.hex().encode(), raw.hex().upper().encode())
                if any(
                    _matches(item, spelling)
                    for spelling in spellings
                    for item in (text, *values)
                ):
                    found.append(f"statement {index}: {text[:80]!r}")
        return found

    def carrying(self, *needles: Needle) -> list[str]:
        """The full text of each recorded statement ``find`` names, once per
        statement, for a test that must say which statements may carry a
        needle."""
        indices = sorted(
            {int(place.split(":", 1)[0].split()[1]) for place in self.find(*needles)}
        )
        return [self.statements[index][0] for index in indices]


Values = Sequence[bytes | None] | None
# What ``failing_at`` puts around one PostgreSQL send: given the send of the
# values it chooses (recorded as sent), the connection, the text, the
# values the store bound and the rest of the call's arguments.
_Around = Callable[[Callable[[Values], Any], Any, bytes, Values, tuple[Any, ...]], Any]


@contextmanager
def recording(path: Path) -> Iterator[Sent]:
    """What the store sent while the block ran, on the backend
    ``backend_of`` decides. A block in which a store transaction was
    admitted and nothing was recorded fails when it closes, whether it
    closes normally or by an ordinary exception: a recorder that heard
    nothing cannot pass for a proof. A ``KeyboardInterrupt``, a
    ``SystemExit`` and a ``GeneratorExit`` pass through untouched. Admissions are the
    fixture's count on PostgreSQL and, on SQLite, the store's ``read``,
    ``write`` and ``resolve`` calls while the block runs."""
    with _recording(backend_of(path)) as sent:
        yield sent


@contextmanager
def _recording(backend: _Backend, around: _Around | None = None) -> Iterator[Sent]:
    """``recording``'s body, the one wrapper of ``postgres_store._send``;
    ``around``, PostgreSQL's only, is ``failing_at``'s."""
    sent = Sent()
    patch = pytest.MonkeyPatch()
    admitted: list[str] = []
    before = 0 if backend.postgres is None else backend.postgres[0].admissions
    interrupted = False
    try:
        if backend.postgres is None:
            _record_sqlite(patch, sent, admitted)
        else:
            send = postgres_store._send

            def recorded(pgconn: Any, text: bytes, values: Values, *args: Any) -> Any:
                def sending(chosen: Values) -> Any:
                    sent.statements.append(
                        (
                            bytes(text).decode("utf-8", "surrogateescape"),
                            tuple(chosen or ()),
                        )
                    )
                    return send(pgconn, text, chosen, *args)

                if around is None:
                    return sending(values)
                return around(sending, pgconn, bytes(text), values, args)

            patch.setattr(postgres_store, "_send", recorded)
        yield sent
    except BaseException as error:
        # An interrupt, an exit or the closing of an enclosing generator
        # goes on as itself: pytest must see its KeyboardInterrupt.
        interrupted = not isinstance(error, Exception)
        raise
    finally:
        patch.undo()
        # Judged when the block ends normally or by an ordinary exception:
        # a body that raises what its test expects must not carry a silent
        # recorder past the check.
        if not interrupted:
            if backend.postgres is not None:
                admitted.extend(
                    ["admission"] * (backend.postgres[0].admissions - before)
                )
            if admitted and not sent.statements:
                raise ScanError(
                    f"{len(admitted)} store transactions were admitted while "
                    "the recording ran and it recorded nothing"
                )


# --- A constraint violation at the store's send -----------------------------------


class FaultError(AssertionError):
    """The injection proved no fault: it did not fire, fired more than
    once, the server did not refuse the send as named, or the block
    raised, so that the evidence would have been judged inside the
    caller's ``pytest.raises``."""


@dataclass
class Fault:
    """What the fixture's store sent on its own connections while a
    ``failing_at`` block ran: each send's text and the status of each of
    its results, in order. ``index`` is the injected send's place in
    ``trace``; ``evidence`` is, per result of that send, its status, the
    SQLSTATE and the constraint name, as the server's result gives them.
    No bound value is kept here; ``sent`` is ``recording``'s, values
    included."""

    statement: str
    constraint: str
    sent: Sent
    trace: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    index: int | None = None
    matched: int = 0
    evidence: list[tuple[str, str | None, str | None]] = field(default_factory=list)

    def _fired(self) -> int:
        if self.index is None:
            raise FaultError("the injection did not fire")
        return self.index

    def before(self) -> list[tuple[str, tuple[str, ...]]]:
        """The sends before the injected one."""
        return self.trace[: self._fired()]

    def after(self) -> list[tuple[str, tuple[str, ...]]]:
        """The sends after the injected one."""
        return self.trace[self._fired() + 1 :]


def _target(statement: str, position: int, value: bytes) -> tuple[bytes, int]:
    """The wire text of the one product statement ``statement`` is, and its
    number of parameters; refused unless the text is exactly one
    registered statement's, compared numbered as the store numbers it,
    the position one of its text parameters and the value that
    parameter's wire form, non-null UTF-8."""
    registered, numbered = _registered(statement)
    parameters = registered.parameters
    if type(position) is not int or not 1 <= position <= len(parameters):
        raise IndexError(f"the statement has no parameter ${position}")
    if parameters[position - 1].type != "text":
        raise TypeError(f"${position} is {parameters[position - 1].type}, not text")
    if type(value) is not bytes:
        raise TypeError("the replacement is a text parameter's wire form, bytes")
    value.decode("utf-8")
    return numbered.encode("utf-8"), len(parameters)


def _registered(statement: str) -> tuple[RegisteredStatement, str]:
    """The one registered statement whose text is exactly ``statement``, as
    the registry holds it (``?`` placeholders), and its text numbered as
    the store sends it. Matched before numbering, so that a numbered or
    otherwise rewritten spelling is no alias; a statement with an IN list
    has no one wire text and is refused."""
    if type(statement) is not str:
        raise TypeError("the statement is its registered text")
    found: list[RegisteredStatement] = [
        registered
        for registered in packaged_registry("postgres").statements
        if "".join(registered.shape.segments) == statement
    ]
    if len(found) != 1:
        raise LookupError(
            f"{len(found)} registered statements have exactly this text; "
            "exactly one must"
        )
    (registered,) = found
    if registered.shape.lists != 0:
        raise LookupError("the statement has an IN list: no one text is sent")
    return registered, to_numbered(statement)[0]


# The refusals a replaced text value can be judged by: a CHECK, a foreign
# key whose parent the value does not name, and a text search vector too
# large to represent (54000, which names no constraint). Anything else is
# refused.
SQLSTATES = frozenset({"23514", "23503", "54000"})
_UNNAMED = "54000"


@contextmanager
def failing_at(
    path: Path,
    statement: str,
    position: int,
    value: bytes,
    constraint: str | None,
    *,
    sqlstate: str = "23514",
) -> Iterator[Fault]:
    """For the length of the block, the first extended send of
    ``statement`` on a connection the fixture's store for ``path`` admitted
    in the block goes out with bound parameter ``$position`` replaced by
    ``value``, inside the product's own transaction, so that the server
    refuses it with ``constraint``; every other send, a later matching one
    included, goes out as the store made it. ``statement`` is the text the
    product registers (``src/cairn/catalogue/pg/statements.json``), exactly.

    The block fails (``FaultError``) when it ends unless exactly one send
    matched and its one result was a ``FATAL_ERROR`` carrying ``sqlstate``
    (23514, a CHECK, unless 23503, a foreign key, is given) and
    ``constraint``, read from the server's result; for 54000, a text search
    vector too large to represent, ``constraint`` is None, since the server
    names none; and when the
    block raises, so that a caller's ``pytest.raises`` sits inside it and
    this check is made outside. It records as ``recording`` does, and fails
    as that does if it heard nothing.

    Entry is refused before anything is patched: ``LookupError`` for a text
    that is not exactly one registered statement without an IN list,
    ``IndexError`` for a position it lacks, ``TypeError`` for a position
    that is not text, a value that is not bytes, a ``sqlstate`` outside
    ``SQLSTATES``, or a catalogue that is SQLite's, where the test keeps its
    trigger.

    **Stated limits.** It injects a constraint violation or 54000 only: no
    connection loss, no timeout (those are ``pg_relay``'s). It cannot target
    a statement the product does not register, one with an IN list, or one
    with no text parameter. A transaction admitted before the block opened
    is not one of the store's connections for it. It guards against a test
    that injects nothing or the wrong thing by mistake, not against one
    written to deceive it."""
    wire, count = _target(statement, position, value)
    if type(sqlstate) is not str or sqlstate not in SQLSTATES:
        raise TypeError(f"the SQLSTATE is one of {sorted(SQLSTATES)}")
    if sqlstate == _UNNAMED:
        if constraint is not None:
            raise TypeError("54000 names no constraint")
    elif type(constraint) is not str or not constraint:
        raise TypeError("the constraint is the name the server must give")
    backend = backend_of(path)
    if backend.postgres is None:
        raise TypeError(
            "failing_at is PostgreSQL's; on SQLite the test keeps its trigger"
        )
    catalogue, name = backend.postgres
    store = catalogue.store(name)
    assert isinstance(store, postgres_store.PostgresStore)
    borrowed: list[Any] = []
    fault: Fault | None = None

    def around(
        sending: Callable[[Values], Any],
        pgconn: Any,
        text: bytes,
        values: Values,
        args: tuple[Any, ...],
    ) -> Any:
        assert fault is not None
        if not any(pgconn is ours for ours in borrowed):
            return sending(values)
        extended = bool(args) and args[0] is not None
        injected = False
        if extended and text == wire:
            fault.matched += 1
            injected = fault.matched == 1 and len(values or ()) == count
        if injected:
            chosen = list(values or ())
            chosen[position - 1] = value
            results = sending(chosen)
            fault.index = len(fault.trace)
            fault.evidence = [_diagnosis(result) for result in results]
        else:
            results = sending(values)
        fault.trace.append(
            (
                text.decode("utf-8", "surrogateescape"),
                tuple(pq.ExecStatus(result.status).name for result in results),
            )
        )
        return results

    admit = store._admit

    def admitted(connection: Any, /, **options: Any) -> None:
        borrowed.append(connection._pgconn)
        admit(connection, **options)

    patch = pytest.MonkeyPatch()
    patch.setattr(store, "_admit", admitted)
    try:
        with _recording(backend, around) as sent:
            fault = Fault(statement, constraint or "", sent)
            try:
                yield fault
            # pytest's own failure too: a pytest.raises inside the block
            # that saw nothing is reported as what it most likely means.
            except (Exception, pytest.fail.Exception) as error:
                why = (
                    f"the block raised (the injected send's results were "
                    f"{fault.evidence})"
                    if fault.index is not None
                    else "the injection did not fire "
                    f"({fault.matched} sends matched the statement) and the block raised"
                )
                raise FaultError(
                    f"{why}: a pytest.raises belongs inside the block, so that the "
                    "fault's evidence is judged outside it"
                ) from error
    finally:
        patch.undo()
    assert fault is not None
    if fault.index is None:
        raise FaultError(
            f"the injection did not fire ({fault.matched} sends matched the statement)"
        )
    if fault.matched != 1:
        raise FaultError(
            f"{fault.matched} sends matched the statement; exactly one must"
        )
    wanted = [("FATAL_ERROR", sqlstate, constraint)]
    if fault.evidence != wanted:
        raise FaultError(
            f"the injected send's results were {fault.evidence}, not {wanted}"
        )


def _diagnosis(result: Any) -> tuple[str, str | None, str | None]:
    """A result's status, SQLSTATE and constraint name, from the server's
    result; nothing of its message, which may quote a value."""

    def field_of(code: pq.DiagnosticField) -> str | None:
        raw = result.error_field(code)
        return None if raw is None else bytes(raw).decode("utf-8", "replace")

    return (
        pq.ExecStatus(result.status).name,
        field_of(pq.DiagnosticField.SQLSTATE),
        field_of(pq.DiagnosticField.CONSTRAINT_NAME),
    )


def _record_sqlite(patch: pytest.MonkeyPatch, sent: Sent, admitted: list[str]) -> None:
    execute = sqlite_store._Connection.execute
    executemany = sqlite_store._WriteConnection.executemany

    def recorded_execute(
        self: Any, sql: str, parameters: Sequence[object] = (), /
    ) -> Any:
        sent.statements.append((sql, tuple(parameters)))
        return execute(self, sql, parameters)

    def recorded_executemany(
        self: Any, sql: str, parameters: Sequence[Sequence[object]], /
    ) -> Any:
        rows = [tuple(row) for row in parameters]
        sent.statements.append((sql, tuple(v for row in rows for v in row)))
        return executemany(self, sql, rows)

    def traced(opener: Any) -> Any:
        @contextmanager
        def opened(*args: Any, **kwargs: Any) -> Iterator[sqlite3.Connection]:
            with opener(*args, **kwargs) as raw:
                raw.set_trace_callback(lambda text: sent.statements.append((text, ())))
                yield raw

        return opened

    def counted(method: str) -> Any:
        original = getattr(sqlite_store.SqliteStore, method)

        def admit(self: Any, *args: Any, **kwargs: Any) -> Any:
            admitted.append(method)
            return original(self, *args, **kwargs)

        return admit

    for method in ("read", "write", "resolve"):
        patch.setattr(sqlite_store.SqliteStore, method, counted(method))
    patch.setattr(sqlite_store._Connection, "execute", recorded_execute)
    patch.setattr(sqlite_store._WriteConnection, "executemany", recorded_executemany)
    # The names the SQLite store opens its connections by, in its module.
    for opener in ("read_connection", "_open_write_connection"):
        patch.setattr(sqlite_store, opener, traced(getattr(sqlite_store, opener)))


def sqlite_sidecars(path: Path) -> list[str]:
    """The name of every file beside the SQLite catalogue file whose name
    begins with its name (a journal, a copy), sorted, where ``backend_of``
    decides the path is SQLite's: empty when the file stands alone."""
    _sqlite_file(path)
    return sorted(
        found.name
        for found in Path(path).iterdir()
        if found.name.startswith(CATALOGUE_FILENAME)
        and found.name != CATALOGUE_FILENAME
    )


def _sqlite_file(path: Path) -> None:
    try:
        sqlite = backend_of(path).sqlite
    except ScanError as error:
        raise ScanError(f"{path} holds no SQLite catalogue file: {error}") from error
    if not sqlite:
        raise ScanError(f"{path} holds no SQLite catalogue file")


def sqlite_file_bytes(path: Path) -> bytes:
    """The SQLite catalogue file and every journal beside it, where
    ``backend_of`` decides the path is SQLite's."""
    _sqlite_file(path)
    return b"".join(
        found.read_bytes()
        for found in sorted(Path(path).iterdir())
        if found.is_file() and found.name.startswith(CATALOGUE_FILENAME)
    )


# --- A different value, or a lost connection, at the store's send ---------------


@contextmanager
def _intercepting(
    path: Path,
    statement: str,
    act: Callable[[Callable[[Values], Any], Any, Values], Any],
    *,
    every: bool = False,
) -> Iterator[Fault]:
    """For the block, ``act`` takes the place of the first extended send of
    ``statement`` on a connection the fixture's store for ``path`` admitted
    in the block; every other send goes out as made. The block fails unless
    exactly one send matched. With ``every``, ``act`` takes the place of
    every matching send, and the block fails unless at least one matched."""
    registered, numbered = _registered(statement)
    wire = numbered.encode("utf-8")
    backend = backend_of(path)
    if backend.postgres is None:
        raise TypeError("the interception is PostgreSQL's")
    catalogue, name = backend.postgres
    store = catalogue.store(name)
    assert isinstance(store, postgres_store.PostgresStore)
    borrowed: list[Any] = []
    fault: Fault | None = None

    def around(
        sending: Callable[[Values], Any],
        pgconn: Any,
        text: bytes,
        values: Values,
        args: tuple[Any, ...],
    ) -> Any:
        assert fault is not None
        ours = any(pgconn is held for held in borrowed)
        if not (ours and bool(args) and args[0] is not None and text == wire):
            return sending(values)
        fault.matched += 1
        if fault.matched != 1 and not every:
            return sending(values)
        fault.index = len(fault.trace)
        fault.trace.append((text.decode("utf-8", "surrogateescape"), ()))
        return act(sending, pgconn, values)

    admit = store._admit

    def admitted(connection: Any, /, **options: Any) -> None:
        borrowed.append(connection._pgconn)
        admit(connection, **options)

    patch = pytest.MonkeyPatch()
    patch.setattr(store, "_admit", admitted)
    try:
        with _recording(backend, around) as sent:
            fault = Fault(statement, "", sent)
            try:
                yield fault
            except (Exception, pytest.fail.Exception) as error:
                raise FaultError(
                    "the block raised: a pytest.raises belongs inside it, so that "
                    "the fault's evidence is judged outside it"
                ) from error
    finally:
        patch.undo()
    assert fault is not None
    if fault.matched == 0 if every else fault.matched != 1:
        raise FaultError(
            f"{fault.matched} sends matched the statement; "
            + ("at least one" if every else "exactly one")
            + " must"
        )


def _wire(type_: str, value: object) -> bytes:
    """A replacement's binary wire form, for the two kinds it may replace."""
    if type_ == "text" and type(value) is str:
        return value.encode("utf-8")
    if type_ == "bigint" and type(value) is int:
        return value.to_bytes(8, "big", signed=True)
    raise TypeError(
        f"a {type_} parameter takes a {'str' if type_ == 'text' else 'int'}"
    )


@contextmanager
def replacing_at(
    path: Path, statement: str, position: int, value: str | int
) -> Iterator[Fault]:
    """For the block, the first extended send of ``statement``, an UPDATE
    or a DELETE, through the fixture's store for ``path`` goes out with
    ``$position``, a text or a bigint parameter, replaced by ``value``, so
    that a valid but different identity or attempt count reaches
    PostgreSQL. The block fails when it ends unless exactly one send
    matched, the value replaced differed from the one bound, and the
    server's command tag says the statement affected no row: it was sent,
    and its predicate held nothing. ``evidence`` is each result's status and
    command tag. Refused before anything is patched as ``failing_at`` is,
    and for a SELECT or a parameter of another type.

    Stated limit, as ``failing_at``'s: it guards against a test that
    injects nothing or the wrong thing by mistake."""
    registered, _ = _registered(statement)
    if registered.verb not in ("update", "delete"):
        raise TypeError("only an UPDATE or a DELETE has an affected-row count")
    parameters = registered.parameters
    if type(position) is not int or not 1 <= position <= len(parameters):
        raise IndexError(f"the statement has no parameter ${position}")
    replacement = _wire(parameters[position - 1].type, value)
    unchanged: list[bool] = []

    def act(sending: Callable[[Values], Any], pgconn: Any, values: Values) -> Any:
        chosen = list(values or ())
        unchanged.append(chosen[position - 1] == replacement)
        chosen[position - 1] = replacement
        results = sending(chosen)
        fault.evidence = [
            (
                pq.ExecStatus(result.status).name,
                bytes(result.command_status or b"").decode("ascii", "replace"),
                None,
            )
            for result in results
        ]
        return results

    with _intercepting(path, statement, act) as fault:
        yield fault
    if unchanged != [False]:
        raise FaultError("the replacement is the value the store bound")
    status = "TUPLES_OK" if "RETURNING" in statement else "COMMAND_OK"
    wanted = [(status, f"{registered.verb.upper()} 0", None)]
    if fault.evidence != wanted:
        raise FaultError(f"the replaced send's results were {fault.evidence}")


@contextmanager
def disconnecting_at(path: Path, statement: str) -> Iterator[Fault]:
    """For the block, the backend of the store connection about to send
    ``statement`` first is terminated by the database's superuser
    immediately before the send, so that the send meets a lost connection:
    a disconnect inside that transaction's own work, at that statement. The
    send goes out only once the termination was granted and the backend's
    process number has left ``pg_stat_activity``; otherwise the block fails
    and nothing is sent. When it ends, the block fails unless exactly one
    send matched and the connection was lost at it. ``evidence`` is the
    terminated process number and what the send met."""
    backend = backend_of(path)
    if backend.postgres is None:
        raise TypeError("the interception is PostgreSQL's")
    _registered(statement)
    catalogue, name = backend.postgres
    conninfo = catalogue.database(name).conninfo().reveal()

    def act(sending: Callable[[Values], Any], pgconn: Any, values: Values) -> Any:
        pid = pgconn.backend_pid
        with psycopg.connect(conninfo, autocommit=True) as admin:
            granted = admin.execute(
                "SELECT pg_terminate_backend(%s)", (pid,)
            ).fetchone()
            if granted != (True,):
                raise FaultError(f"the termination of {pid} was not granted")
            # Well inside the store's idle bounds (6 s by default), so that
            # the backend's own idle timeout cannot pass for the termination.
            deadline = time.monotonic() + 2
            while admin.execute(
                "SELECT 1 FROM pg_stat_activity WHERE pid = %s", (pid,)
            ).fetchone():
                if time.monotonic() > deadline:
                    raise FaultError(f"backend {pid} did not end")
                time.sleep(0.01)
        try:
            results = sending(values)
        except Exception:
            lost = pgconn.status != pq.ConnStatus.OK
            fault.evidence = [("sent", str(pid), "lost" if lost else "raised")]
            raise
        lost = pgconn.status != pq.ConnStatus.OK
        fault.evidence = [("sent", str(pid), "lost" if lost else "answered")]
        return results

    with _intercepting(path, statement, act) as fault:
        yield fault
    if [what for _, _, what in fault.evidence] != ["lost"]:
        raise FaultError(f"the send did not meet a lost connection: {fault.evidence}")


@contextmanager
def timing_out_at(
    path: Path, statement: str, *, occurrence: int = 1
) -> Iterator[Fault]:
    """For the block, immediately before the ``occurrence``-th extended send
    of ``statement`` on a connection the fixture's store for ``path``
    admitted in the block, ``SET LOCAL statement_timeout = 1`` is sent on
    that connection, in that statement's own transaction, so that the
    statement is cancelled by its timeout once it runs for more than a
    millisecond; give it work that takes longer. Every other send goes out
    as made. The block fails when it ends unless that send was made and its
    one result was a ``FATAL_ERROR`` with 57014, read from the server's
    result (``evidence``). Stated limit, as ``failing_at``'s: it guards
    against a test that times out nothing or the wrong send by mistake."""
    seen: list[int] = []

    def act(sending: Callable[[Values], Any], pgconn: Any, values: Values) -> Any:
        seen.append(1)
        if len(seen) != occurrence:
            return sending(values)
        (setting,) = postgres_store._libpq(
            pgconn, b"SET LOCAL statement_timeout = 1", None, None, 5.0
        )
        if setting.status != pq.ExecStatus.COMMAND_OK:
            raise FaultError("the statement timeout was not set")
        results = sending(values)
        fault.evidence = [_diagnosis(result) for result in results]
        return results

    with _intercepting(path, statement, act, every=True) as fault:
        yield fault
    if [(status, state) for status, state, _ in fault.evidence] != [
        ("FATAL_ERROR", "57014")
    ]:
        raise FaultError(f"the send did not time out: {fault.evidence}")


# What a statement that waited for a lock it was not given ends with: the
# store's lock timeout (55P03) or its statement timeout (57014).
TIMEOUT_STATES = frozenset({"55P03", "57014"})


@contextmanager
def blocked_at(path: Path, statement: str, table: str) -> Iterator[Fault]:
    """For the block, immediately before the first extended send of
    ``statement`` by any PostgreSQL store of this process (the fixture's,
    or one an owner built from a configuration, the CLI's or a server's),
    the database's superuser takes ``ACCESS EXCLUSIVE`` on
    ``cairn.<table>`` in a transaction of its own, and holds it until that
    send has returned: the statement waits for the lock until the store's
    lock or statement timeout ends it. The lock is asked for with a lock
    timeout of its own, so that a table the store's transaction already
    holds fails the block instead of waiting on it; the superuser's
    transaction is rolled back whatever the send did. Every other send goes
    out as made.

    The block fails (``FaultError``) when it ends unless exactly one send
    matched and its one result was a ``FATAL_ERROR`` whose SQLSTATE is one
    of ``TIMEOUT_STATES``; ``evidence`` is that result's status and
    SQLSTATE, read from the server's result, and ``trace`` the matched
    send. Refused on entry, before anything is patched: a text that is not
    exactly one registered statement without an IN list (``LookupError``),
    a table the registry does not list among the statement's reads, or a
    catalogue that is SQLite's (``TypeError``). It records as ``recording``
    does. Stated limit: it guards against a test that blocks nothing or the
    wrong statement by mistake, not against one written to deceive it."""
    _, numbered = _registered(statement)
    wire = numbered.encode("utf-8")
    from cairn.catalogue.pg_statements import load_document

    (entry,) = [
        found
        for found in load_document()["statements"]
        if "".join(found["text"]) == statement
    ]
    if f"cairn.{table}" not in entry["reads"]:
        raise TypeError(f"the statement does not read cairn.{table}")
    backend = backend_of(path)
    if backend.postgres is None:
        raise TypeError("the block is PostgreSQL's")
    catalogue, name = backend.postgres
    conninfo = catalogue.database(name).conninfo().reveal()
    fault: Fault | None = None

    def around(
        sending: Callable[[Values], Any],
        pgconn: Any,
        text: bytes,
        values: Values,
        args: tuple[Any, ...],
    ) -> Any:
        assert fault is not None
        if not (bool(args) and args[0] is not None and text == wire):
            return sending(values)
        fault.matched += 1
        if fault.matched != 1:
            return sending(values)
        with psycopg.connect(conninfo) as admin:
            admin.execute("SET LOCAL lock_timeout = 2000")
            admin.execute(
                pgsql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(
                    pgsql.Identifier("cairn", table)
                )
            )
            results = sending(values)
            admin.rollback()
        fault.index = len(fault.trace)
        fault.trace.append((text.decode("utf-8", "surrogateescape"), ()))
        fault.evidence = [_diagnosis(result) for result in results]
        return results

    with _recording(backend, around) as sent:
        fault = Fault(statement, "", sent)
        try:
            yield fault
        except (Exception, pytest.fail.Exception) as error:
            raise FaultError(
                "the block raised: a pytest.raises belongs inside it, so that "
                "the fault's evidence is judged outside it"
            ) from error
    if fault.matched != 1:
        raise FaultError(
            f"{fault.matched} sends matched the statement; exactly one must"
        )
    if [(status, state in TIMEOUT_STATES) for status, state, _ in fault.evidence] != [
        ("FATAL_ERROR", True)
    ]:
        raise FaultError(f"the blocked send's results were {fault.evidence}")
