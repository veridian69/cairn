"""Writes a catalogue's own store would never make, for the tests of what
the verifier finds afterwards (plan slice 3, PR E).

``catalogue.tamper(name, mode)`` is a context manager. It yields a
connection whose ``execute(sql, parameters)`` takes portable SQL with ``?``
and returns the rows already read; on PostgreSQL it also takes
``accept=``, applied to the result inside the statement's own savepoint so
that what it raises takes the statement back with it (``_Postgres._run``),
and SQLite refuses one. A block is one transaction on both
backends: it commits when it closes and its rules hold, and leaves nothing
when it raises or a rule fails; in the modes other than ``ordinary`` a
PostgreSQL sequence it advanced is set back to where it stood when the block
opened. Four modes, by what the write defeats:

* ``ordinary``: nothing. The application role's own session, with every
  control of the database in force: on PostgreSQL a session of
  ``cairn_app``; on SQLite a connection with foreign keys on and every
  trigger in place. For an inconsistency that is a legal write.
* ``data``: the triggers and the foreign keys. On PostgreSQL a superuser's
  session with ``session_replication_role = replica``; on SQLite foreign
  keys off for the block and every trigger dropped for the length of each
  statement and put back from its own text.
* ``unchecked`` (with ``table`` and ``constraint``): one named CHECK, and
  nothing else: other CHECKs, triggers and foreign keys stay in force.
  Afterwards the catalogue still says the constraint holds. On PostgreSQL
  the constraint is dropped, the row written, the constraint added back
  ``NOT VALID`` from the baseline's own text and its validated flag set in
  ``pg_constraint``; on SQLite the table's definition in ``sqlite_schema``
  is written without the constraint for the length of the statement and
  then put back. Either way the three steps are one savepoint: a failed
  write takes the drop with it.
* ``schema``: the definition itself: DDL as the owner on PostgreSQL, on the
  file on SQLite. The statements are the backend's own; ``backend`` says
  which.

**Every statement of ``data``, ``unchecked`` and ``schema`` is tried
first without the bypass,** on the same connection so that it sees what
the block has written so far, in a savepoint that is rolled back: for
``data`` and ``unchecked`` as the schema's owner with triggers, CHECKs and
foreign keys in force, so that what refuses is a control of the schema and
never a missing privilege; for ``schema`` on PostgreSQL as the role
``cairn_app``. A foreign key the schema defers to the commit cannot be judged
statement by statement, since a later statement of the block may supply the
parent; it is judged when a ``data`` block closes (below). A sequence the
trial advanced is set back. ``refusals`` holds what refused each statement.

**When a block closes,** before anything is committed: in ``data``, a
reference that dangles when the block ends and did not when it began (a
child's key values, found by a query of each foreign key of the schema, on
both backends) is recorded as a ``foreign_key`` refusal, so that a block
which moves a dangling reference from one missing parent to another counts;
the definition (the
pinned definition digest on PostgreSQL; ``sqlite_schema`` and the two
header fields on SQLite) must be what it was when the block opened, except
in ``schema``, where it must differ, which on SQLite, where nothing
refuses a change of definition to whoever holds the file, ``refusals``
records as ``definition_changed``; after ``unchecked`` no constraint is
left unvalidated. A block of ``data`` or ``schema`` in which nothing was
refused, or of ``unchecked`` in which the named CHECK refused nothing,
fails: such a write needs a weaker mode, and a test cannot leave the proof
out. These rules guard against a test in the wrong mode by mistake, not
against a test written to deceive them.

**Limits.** A block assumes the catalogue to itself: the sequences it puts
back are put back to where they stood when it opened, which would rewind a
draw another session committed meanwhile. An ``ordinary`` block puts
nothing back, as a failed transaction of the application would not. On
SQLite a reference that is immediate and left dangling is seen only if it
is still dangling when a ``data`` block closes: one the block writes and
removes again is not a refusal. A dangling row is told from another by its
key (and on SQLite its ``rowid``): on PostgreSQL a row replaced by another
for the same missing parent is not seen. Each leaves the block in the wrong
mode, which fails loudly, and never credits a refusal a normal session
would not have given.

**Values.** A bytes-like value goes to a BLOB column and ``str`` to a text
column. Seven columns are text on SQLite and ``bytea`` holding UTF-8 on
PostgreSQL (the manifest's ``utf8_bytes_columns``); a value for one of
them is ``utf8(text)``, and one read from it goes through ``text_of``. On
PostgreSQL each parameter's type is asked of the server before the
statement runs and compared with the type the driver would send the value
as: a value the driver sends as ``bytea`` for any other parameter, or any
other value for a ``bytea`` one, is a ``TypeError``.

The superuser's login is used here and nowhere above ``tests/support``.
Its connection string is held as a ``Conninfo``, revealed only to libpq,
and a failed connect is re-raised without it.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, Literal, Protocol

import psycopg
from psycopg import sql as pgsql
from psycopg.adapt import PyFormat, Transformer
from psycopg.conninfo import conninfo_to_dict

from cairn.catalogue.pg_definition import definition_digest
from cairn.catalogue.sql_scan import to_numbered, to_pyformat
from support import pg_catalogue
from support.postgres import Conninfo

Mode = Literal["ordinary", "data", "unchecked", "schema"]
MODES: tuple[Mode, ...] = ("ordinary", "data", "unchecked", "schema")

SEARCH_PATH = "pg_catalog, cairn, cairn_index, pg_temp"
_BYTEA = 17
_TABLE = re.compile(r"^CREATE TABLE (cairn(?:_index)?)\.(\w+) \($", re.MULTILINE)
_CHECK = re.compile(r"CONSTRAINT (ck_\w+) (CHECK \()")
_DIGEST_PATH = "pg_catalog, pg_temp"


class Utf8(str):
    """Text for one of the columns that hold UTF-8 as ``bytea`` on
    PostgreSQL and as text on SQLite."""

    __slots__ = ()


def utf8(text: str) -> Utf8:
    return Utf8(text)


def text_of(value: Any) -> Any:
    """A value read from one of those columns, as text on both backends."""
    return value.decode("utf-8") if isinstance(value, bytes) else value


class WrongMode(AssertionError):
    """The block's writes did not need the mode it asked for."""


@dataclass(frozen=True)
class Result:
    rows: tuple[Any, ...]
    rowcount: int
    # Per result column, on PostgreSQL, the (table OID, column number) the
    # server reports it came from, 0 for an expression; empty on SQLite.
    columns: tuple[tuple[int, int], ...] = ()
    # Per result column, on PostgreSQL, its type's OID; empty on SQLite.
    types: tuple[int, ...] = ()

    def fetchone(self) -> Any:
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[Any]:
        return list(self.rows)

    def __iter__(self) -> Iterator[Any]:
        return iter(self.rows)


# Applied to a statement's result inside the statement's own savepoint,
# returning the result the caller gets (PostgreSQL only).
Accept = Callable[[Result], Result]


class TamperConnection(Protocol):
    backend: str
    refusals: list[str]

    def execute(
        self,
        sql: str,
        parameters: Sequence[Any] = (),
        /,
        *,
        accept: Accept | None = None,
    ) -> Result: ...


@cache
def baseline_checks() -> dict[tuple[str, str], str]:
    """Every CHECK of the PostgreSQL baseline as (table, constraint) -> its
    own text, ``CHECK (...)``, cut from the packaged SQL by balancing
    parentheses outside string literals. Of the ``cairn`` schema's tables
    alone: the one in ``cairn_index`` (slice 6's chunk ordinal) is not the
    tamper's to forge."""
    text = pg_catalogue.baseline_sql()
    tables = [
        (match.start(), match.group(1), match.group(2))
        for match in _TABLE.finditer(text)
    ]
    found: dict[tuple[str, str], str] = {}
    for match in _CHECK.finditer(text):
        _, schema, table = max(t for t in tables if t[0] < match.start())
        if schema != "cairn":
            continue
        found[table, match.group(1)] = text[
            match.start(2) : _closed(text, match.end(2))
        ]
    return found


def _closed(text: str, index: int) -> int:
    """The index just past the parenthesis that closes the one before
    ``index``, counting only parentheses outside string literals."""
    depth, quoted = 1, False
    while depth:
        character = text[index]
        if character == "'":
            quoted = not quoted
        elif not quoted and character == "(":
            depth += 1
        elif not quoted and character == ")":
            depth -= 1
        index += 1
    return index


def without_check(definition: str, name: str) -> str:
    """A SQLite ``CREATE TABLE`` text with the named CHECK constraint, and
    the comma and any comment lines before it, cut out."""
    found = list(
        re.finditer(
            rf",(?:\s|--[^\n]*\n)*CONSTRAINT {re.escape(name)} CHECK \(", definition
        )
    )
    if len(found) != 1:
        raise KeyError(f"{len(found)} CHECK constraints named {name}")
    return (
        definition[: found[0].start()]
        + definition[_closed(definition, found[0].end()) :]
    )


def connect(conninfo: Conninfo) -> psycopg.Connection[Any]:
    """A connection, with a failure re-raised as a ``ConnectionError`` that
    holds neither the connection string nor a frame with it: the raise is
    outside the handler, so not even the driver's error is a local then."""
    failure = ""
    try:
        return psycopg.connect(conninfo.reveal())
    except psycopg.OperationalError as error:
        failure = _scrubbed(str(error), conninfo)
    raise ConnectionError(f"tamper: no connection: {failure}")


def _scrubbed(message: str, conninfo: Conninfo) -> str:
    line = message.splitlines()[0] if message else "no message"
    secret = conninfo_to_dict(conninfo.reveal()).get("password")
    return line.replace(str(secret), "***") if secret else line


def forge(connection: psycopg.Connection[Any], table: str, name: str) -> None:
    """Add the dropped CHECK back unvalidated from the baseline's text and
    mark it validated, in the caller's transaction."""
    connection.execute(
        pgsql.SQL("ALTER TABLE {} ADD CONSTRAINT {} {} NOT VALID").format(
            pgsql.Identifier("cairn", table),
            pgsql.Identifier(name),
            pgsql.SQL(baseline_checks()[table, name]),
        )
    )
    updated = connection.execute(
        "UPDATE pg_catalog.pg_constraint SET convalidated = true "
        "WHERE conname = %s AND conrelid = %s::pg_catalog.regclass",
        (name, f"cairn.{table}"),
    )
    assert updated.rowcount == 1


def drop_check(connection: psycopg.Connection[Any], table: str, name: str) -> None:
    connection.execute(
        pgsql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
            pgsql.Identifier("cairn", table), pgsql.Identifier(name)
        )
    )


def _closing(mode: Mode, refusals: list[str], constraint: str | None) -> None:
    if mode == "ordinary":
        return
    if mode == "unchecked":
        if f"check:{constraint}" not in refusals:
            raise WrongMode(
                f"no statement of this block is refused by {constraint}: {refusals}"
            )
        return
    if not any(refusals):
        raise WrongMode(
            f"no statement of this {mode} block is refused without the bypass"
        )


def _definition_rule(mode: Mode, same: bool) -> None:
    if mode == "schema" and same:
        raise WrongMode("this schema block left the definition as it was")
    if mode != "schema" and not same:
        raise WrongMode(f"this {mode} block changed the definition")


# --------------------------------------------------------------------------
# SQLite


def _sqlite_refusal(error: sqlite3.Error) -> str:
    message = str(error)
    if message.startswith("CHECK constraint failed: "):
        return "check:" + message.removeprefix("CHECK constraint failed: ")
    if message == "FOREIGN KEY constraint failed":
        return "foreign_key"
    return "refused:" + message


@dataclass
class _Sqlite:
    """One raw connection; the block is one transaction, with foreign keys
    off for ``data`` and on otherwise, since ``PRAGMA foreign_keys`` cannot
    change inside a transaction."""

    path: Path
    mode: Mode
    constraint: str | None
    backend: str = "sqlite"
    refusals: list[str] = field(default_factory=list)
    _raw: Any = None
    _definition: Any = None
    _references: Counter[Any] = field(default_factory=Counter)

    def open(self) -> None:
        self._raw = sqlite3.connect(self.path, isolation_level=None)
        self._raw.execute(f"PRAGMA foreign_keys = {int(self.mode != 'data')}")
        self._raw.execute("BEGIN IMMEDIATE")
        self._definition = self._defined()
        if self.mode == "data":
            self._references = self._dangling()

    def close(self, *, commit: bool) -> None:
        try:
            if commit:
                if self.mode == "data" and self._dangling() - self._references:
                    self.refusals.append("foreign_key")
                same = self._defined() == self._definition
                if self.mode == "schema" and not same:
                    self.refusals.append("definition_changed")
                _definition_rule(self.mode, same)
                _closing(self.mode, self.refusals, self.constraint)
                self._raw.execute("COMMIT")
                commit = False
        finally:
            if self._raw.in_transaction:
                self._raw.execute("ROLLBACK")
            self._raw.close()

    def _defined(self) -> tuple[Any, ...]:
        """The file's schema and the two header fields the verifier reads."""
        return (
            self._raw.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_schema "
                "ORDER BY type, name"
            ).fetchall(),
            self._raw.execute("PRAGMA application_id").fetchone(),
            self._raw.execute("PRAGMA user_version").fetchone(),
        )

    def _dangling(self) -> Counter[Any]:
        """Each child key that has no parent, by foreign key: what a commit
        with foreign keys on would refuse, found by a query of each
        reference of the schema, so that the key's values are compared and
        not only that a row dangles."""
        found: Counter[Any] = Counter()
        tables = [
            name
            for (name,) in self._raw.execute(
                "SELECT name FROM sqlite_schema "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        for table in tables:
            keys: dict[int, list[Any]] = {}
            for row in self._raw.execute(f'PRAGMA foreign_key_list("{table}")'):
                keys.setdefault(row[0], []).append(row)
            for key, rows in keys.items():
                rows.sort(key=lambda row: row[1])
                parent = rows[0][2]
                child = [row[3] for row in rows]
                target = [row[4] for row in rows]
                if None in target:
                    target = [
                        info[1]
                        for info in sorted(
                            (
                                info
                                for info in self._raw.execute(
                                    f'PRAGMA table_info("{parent}")'
                                )
                                if info[5]
                            ),
                            key=lambda info: info[5],
                        )
                    ]
                # The child's row identity (``rowid``; no table of the
                # schema is WITHOUT ROWID) and the octets of its key in hex,
                # which survive a text value that is not UTF-8. A row
                # deleted and written again gets another identity (while
                # an update of a column outside the key keeps it, as a
                # normal session's would pass), and a replacement that
                # reuses the last rowid is not told apart: the block is then
                # in the wrong mode, which is loud.
                query = (
                    "SELECT c.rowid, "
                    + ", ".join(f'hex(c."{name}")' for name in child)
                    + f' FROM "{table}" AS c WHERE '
                    + " AND ".join(f'c."{name}" IS NOT NULL' for name in child)
                    + f' AND NOT EXISTS (SELECT 1 FROM "{parent}" AS p WHERE '
                    + " AND ".join(
                        f'p."{p}" = c."{c}"' for p, c in zip(target, child, strict=True)
                    )
                    + ")"
                )
                for values in self._raw.execute(query).fetchall():
                    found[(table, key, tuple(values))] += 1
        return found

    def _trial(self, sql: str, parameters: Sequence[Any]) -> str:
        """What refuses the statement with every control in force, or ''.
        In ``data`` foreign keys are off for the block, and a reference
        deferred to the commit cannot be judged here either: both are
        judged when the block closes."""
        self._raw.execute("SAVEPOINT tamper_trial")
        try:
            self._raw.execute(sql, tuple(parameters)).fetchall()
        except sqlite3.Error as error:
            return _sqlite_refusal(error)
        finally:
            self._raw.execute("ROLLBACK TO tamper_trial")
            self._raw.execute("RELEASE tamper_trial")
        return ""

    def _run(self, sql: str, parameters: Sequence[Any]) -> Result:
        cursor = self._raw.execute(sql, tuple(parameters))
        rows = tuple(cursor.fetchall()) if cursor.description else ()
        return Result(rows, cursor.rowcount)

    def _table_of(self, constraint: str) -> tuple[str, str]:
        found = [
            (name, text)
            for name, text in self._raw.execute(
                "SELECT name, sql FROM sqlite_schema WHERE type = 'table'"
            )
            if re.search(rf"\bCONSTRAINT {re.escape(constraint)} CHECK\b", text or "")
        ]
        if len(found) != 1:
            raise KeyError(f"{len(found)} tables hold a CHECK named {constraint}")
        return found[0]

    def _defined_as(self, table: str, text: str) -> None:
        self._raw.execute("PRAGMA writable_schema = ON")
        try:
            self._raw.execute(
                "UPDATE sqlite_schema SET sql = ? WHERE type = 'table' AND name = ?",
                (text, table),
            )
        finally:
            self._raw.execute("PRAGMA writable_schema = RESET")

    def _unchecked(self, sql: str, parameters: Sequence[Any]) -> Result:
        assert self.constraint is not None
        table, definition = self._table_of(self.constraint)
        self._raw.execute("SAVEPOINT tamper_write")
        try:
            self._defined_as(table, without_check(definition, self.constraint))
            try:
                result = self._run(sql, parameters)
            finally:
                self._defined_as(table, definition)
        except BaseException:
            self._raw.execute("ROLLBACK TO tamper_write")
            self._raw.execute("RELEASE tamper_write")
            # The connection's parsed schema is not rolled back with the
            # rows of sqlite_schema; read it again.
            self._raw.execute("PRAGMA writable_schema = RESET")
            raise
        self._raw.execute("RELEASE tamper_write")
        return result

    def _data(self, sql: str, parameters: Sequence[Any]) -> Result:
        self._raw.execute("SAVEPOINT tamper_write")
        try:
            triggers = self._raw.execute(
                "SELECT name, sql FROM sqlite_schema WHERE type = 'trigger'"
            ).fetchall()
            for name, _ in triggers:
                self._raw.execute(f'DROP TRIGGER "{name}"')
            result = self._run(sql, parameters)
            for _, text in triggers:
                self._raw.execute(text)
        except BaseException:
            self._raw.execute("ROLLBACK TO tamper_write")
            self._raw.execute("RELEASE tamper_write")
            raise
        self._raw.execute("RELEASE tamper_write")
        return result

    def execute(
        self,
        sql: str,
        parameters: Sequence[Any] = (),
        /,
        *,
        accept: Accept | None = None,
    ) -> Result:
        if accept is not None:
            raise TypeError("accept is taken on PostgreSQL only")
        if self.mode in ("ordinary", "schema"):
            return self._run(sql, parameters)
        refusal = self._trial(sql, parameters)
        self.refusals.append(refusal)
        if self.mode == "data":
            return self._data(sql, parameters)
        if refusal == f"check:{self.constraint}":
            return self._unchecked(sql, parameters)
        return self._run(sql, parameters)


# --------------------------------------------------------------------------
# PostgreSQL


def _postgres_refusal(error: psycopg.Error) -> str:
    state = error.sqlstate or ""
    if state == "23514":
        return f"check:{error.diag.constraint_name}"
    if state == "23503":
        return "foreign_key"
    if state == "42501":
        return "privilege"
    return f"refused:{state}"


@dataclass
class _Postgres:
    """One transaction, committed when the block closes and its rules
    hold."""

    conninfo: Conninfo
    mode: Mode
    table: str | None
    constraint: str | None
    owner: str
    app: str
    backend: str = "postgres"
    refusals: list[str] = field(default_factory=list)
    _raw: Any = None
    _digest: str = ""
    _references: Counter[Any] = field(default_factory=Counter)
    _opened: list[tuple[int, Any, Any]] = field(default_factory=list)

    def open(self) -> None:
        self._raw = connect(self.conninfo)
        self._raw.execute(f"SET LOCAL search_path = {SEARCH_PATH}")
        self._digest = self._definition()
        if self.mode == "ordinary":
            return
        self._opened = self._positions()
        if self.mode == "data":
            self._references = self._dangling()
            self._raw.execute("SET LOCAL session_replication_role = replica")
        elif self.mode == "schema":
            self._raw.execute(
                pgsql.SQL("SET LOCAL ROLE {}").format(pgsql.Identifier(self.owner))
            )

    def _definition(self) -> str:
        """The definition digest, read under the verifier's search path."""
        with self._raw.transaction(force_rollback=True):
            self._raw.execute(f"SET LOCAL search_path = {_DIGEST_PATH}")
            return definition_digest(self._raw)

    def _dangling(self) -> Counter[Any]:
        """Each child key that has no parent, by foreign key (see
        ``_Sqlite._dangling``). The keys are read from the catalogue as it
        stands."""
        found: Counter[Any] = Counter()
        references = self._raw.execute(
            "SELECT con.conname, cn.nspname, cc.relname, pn.nspname, pc.relname, "
            "(SELECT array_agg(a.attname ORDER BY k.ord) "
            " FROM unnest(con.conkey) WITH ORDINALITY AS k(num, ord) "
            " JOIN pg_catalog.pg_attribute a "
            "  ON a.attrelid = con.conrelid AND a.attnum = k.num), "
            "(SELECT array_agg(a.attname ORDER BY k.ord) "
            " FROM unnest(con.confkey) WITH ORDINALITY AS k(num, ord) "
            " JOIN pg_catalog.pg_attribute a "
            "  ON a.attrelid = con.confrelid AND a.attnum = k.num) "
            "FROM pg_catalog.pg_constraint con "
            "JOIN pg_catalog.pg_class cc ON cc.oid = con.conrelid "
            "JOIN pg_catalog.pg_namespace cn ON cn.oid = cc.relnamespace "
            "JOIN pg_catalog.pg_class pc ON pc.oid = con.confrelid "
            "JOIN pg_catalog.pg_namespace pn ON pn.oid = pc.relnamespace "
            "WHERE con.contype = 'f' AND cn.nspname IN ('cairn', 'cairn_index')"
        ).fetchall()
        for name, c_schema, c_table, p_schema, p_table, child, target in references:
            query = pgsql.SQL(
                "SELECT ROW({columns})::pg_catalog.text FROM {child} AS c "
                "WHERE {present} AND NOT EXISTS "
                "(SELECT 1 FROM {parent} AS p WHERE {same})"
            ).format(
                columns=pgsql.SQL(", ").join(
                    pgsql.SQL("c.") + pgsql.Identifier(column) for column in child
                ),
                child=pgsql.Identifier(c_schema, c_table),
                present=pgsql.SQL(" AND ").join(
                    pgsql.SQL("c.")
                    + pgsql.Identifier(column)
                    + pgsql.SQL(" IS NOT NULL")
                    for column in child
                ),
                parent=pgsql.Identifier(p_schema, p_table),
                same=pgsql.SQL(" AND ").join(
                    pgsql.SQL("p.")
                    + pgsql.Identifier(p)
                    + pgsql.SQL(" = c.")
                    + pgsql.Identifier(c)
                    for p, c in zip(target, child, strict=True)
                ),
            )
            for (values,) in self._raw.execute(query).fetchall():
                found[(name, c_schema, c_table, values)] += 1
        return found

    def _unwind(self) -> None:
        """Roll the block back and put the sequences where they stood when
        it opened: ``setval`` is not undone by a rollback, and neither is
        ``nextval``."""
        self._raw.rollback()
        if self.mode != "ordinary":
            self._restore(self._opened)
            self._raw.rollback()

    def close(self, *, commit: bool) -> None:
        try:
            if commit:
                if self.mode == "data" and self._dangling() - self._references:
                    self.refusals.append("foreign_key")
                _definition_rule(self.mode, self._definition() == self._digest)
                if self.mode == "unchecked":
                    left = self._raw.execute(
                        "SELECT count(*) FROM pg_catalog.pg_constraint "
                        "WHERE NOT convalidated"
                    ).fetchone()
                    if left != (0,):
                        raise WrongMode("a constraint is left unvalidated")
                _closing(self.mode, self.refusals, self.constraint)
                self._raw.commit()
            else:
                self._unwind()
        except BaseException:
            self._unwind()
            raise
        finally:
            self._raw.close()

    def _bound(self, sql: str, parameters: Sequence[Any]) -> tuple[Any, ...]:
        """The parameters as the driver is to send them, each checked
        against the type the server gives its placeholder. Run inside a
        savepoint: a statement the server cannot prepare raises there."""
        numbered, count = to_numbered(sql)
        if count != len(parameters):
            raise TypeError(f"{count} placeholders, {len(parameters)} parameters")
        pgconn = self._raw.pgconn
        prepared = pgconn.prepare(b"", numbered.encode("utf-8"))
        if prepared.status != psycopg.pq.ExecStatus.COMMAND_OK:
            raise psycopg.errors.lookup(
                (
                    prepared.error_field(psycopg.pq.DiagnosticField.SQLSTATE) or b""
                ).decode("ascii")
                or "XX000"
            )(prepared.error_message.decode("utf-8", "replace"))
        described = pgconn.describe_prepared(b"")
        dumpers = Transformer(self._raw)
        bound: list[Any] = []
        for index, value in enumerate(parameters):
            binary = described.param_type(index) == _BYTEA
            if isinstance(value, Utf8):
                if not binary:
                    raise TypeError(f"parameter {index + 1}: utf8() for a text column")
                bound.append(value.encode("utf-8"))
                continue
            if value is not None:
                sent = dumpers.get_dumper(value, PyFormat.AUTO).oid == _BYTEA
                if sent != binary:
                    raise TypeError(
                        f"parameter {index + 1}: {type(value).__name__}, sent as "
                        f"{'bytea' if sent else 'non-bytea'}, for a "
                        f"{'bytea' if binary else 'non-bytea'} parameter"
                    )
            bound.append(value)
        return tuple(bound)

    def _run(
        self, sql: str, parameters: Sequence[Any], accept: Accept | None = None
    ) -> Result:
        """The statement, in a savepoint of its own. ``accept``, if given,
        is applied to the result inside that savepoint and gives the result
        returned: if it raises, the savepoint is rolled back and released,
        taking the statement with it, and the exception propagates."""
        with self._raw.transaction():
            bound = self._bound(sql, parameters)
            cursor = self._raw.execute(to_pyformat(sql), bound)
            if not cursor.description:
                found = Result((), cursor.rowcount)
            else:
                result = cursor.pgresult
                assert result is not None
                columns = tuple(
                    (result.ftable(i), result.ftablecol(i))
                    for i in range(result.nfields)
                )
                types = tuple(result.ftype(i) for i in range(result.nfields))
                found = Result(
                    tuple(cursor.fetchall()), cursor.rowcount, columns, types
                )
            return found if accept is None else accept(found)

    def _positions(self) -> list[tuple[int, Any, Any]]:
        """Where each sequence of the schema stands, by its OID, which a
        rename and a quoted name leave alone; found by the names it has
        now."""
        found = self._raw.execute(
            "SELECT c.oid::pg_catalog.int8, n.nspname, c.relname "
            "FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind = 'S' AND n.nspname IN ('cairn', 'cairn_index') "
            "ORDER BY c.oid"
        ).fetchall()
        return [
            (
                oid,
                *self._raw.execute(
                    pgsql.SQL("SELECT last_value, is_called FROM {}").format(
                        pgsql.Identifier(schema, name)
                    )
                ).fetchone(),
            )
            for oid, schema, name in found
        ]

    def _restore(self, positions: list[tuple[int, Any, Any]]) -> None:
        """Set every sequence of ``positions`` back to where it stood. A
        sequence it names that no longer exists is left alone."""
        for oid, value, called in positions:
            self._raw.execute(
                "SELECT pg_catalog.setval(c.oid::pg_catalog.regclass, %s, %s) "
                "FROM pg_catalog.pg_class c "
                "WHERE c.oid = %s::pg_catalog.int8::pg_catalog.oid "
                "AND c.relkind = 'S'",
                (value, called, oid),
            )

    def _trial(self, sql: str, parameters: Sequence[Any], role: str) -> str:
        """What refuses the statement for ``role`` with triggers and
        foreign keys in force, or ''. A reference deferred to the commit is
        not judged here (a later statement may supply the parent): a
        ``data`` block is judged for it when it closes. The savepoint's
        rollback undoes the statement, the role and the replication role;
        sequences, which a rollback leaves advanced, are set back."""
        positions = self._positions()
        try:
            with self._raw.transaction(force_rollback=True):
                if self.mode == "data":
                    self._raw.execute("SET LOCAL session_replication_role = origin")
                self._raw.execute(
                    pgsql.SQL("SET LOCAL ROLE {}").format(pgsql.Identifier(role))
                )
                bound = self._bound(sql, parameters)
                self._raw.execute(to_pyformat(sql), bound)
        except psycopg.Error as error:
            return _postgres_refusal(error)
        finally:
            if self._positions() != positions:
                self._restore(positions)
        return ""

    def execute(
        self,
        sql: str,
        parameters: Sequence[Any] = (),
        /,
        *,
        accept: Accept | None = None,
    ) -> Result:
        if self.mode == "ordinary":
            return self._run(sql, parameters, accept)
        if self.mode == "schema":
            # The session user is the superuser, so the trial may take the
            # application's role; its rollback gives the owner's back.
            self.refusals.append(self._trial(sql, parameters, self.app))
            return self._run(sql, parameters, accept)
        refusal = self._trial(sql, parameters, self.owner)
        self.refusals.append(refusal)
        if self.mode == "unchecked" and refusal == f"check:{self.constraint}":
            assert self.table is not None and self.constraint is not None
            with self._raw.transaction():
                drop_check(self._raw, self.table, self.constraint)
                result = self._run(sql, parameters, accept)
                forge(self._raw, self.table, self.constraint)
            return result
        return self._run(sql, parameters, accept)


# --------------------------------------------------------------------------


@contextmanager
def tamper_sqlite(
    path: Path,
    mode: Mode,
    *,
    constraint: str | None,
) -> Iterator[TamperConnection]:
    connection = _Sqlite(path, mode, constraint)
    connection.open()
    try:
        yield connection
    except BaseException:
        connection.close(commit=False)
        raise
    connection.close(commit=True)


@contextmanager
def tamper_postgres(
    database: Any,
    mode: Mode,
    *,
    table: str | None,
    constraint: str | None,
) -> Iterator[TamperConnection]:
    """``database`` is the fixture's ``PostgresDatabase``. Only ``ordinary``
    logs in as the application; the other modes are the bootstrap
    superuser's, which takes the owner's role where a mode says so."""
    if mode == "unchecked" and (table, constraint) not in baseline_checks():
        raise KeyError(f"no CHECK {constraint} on {table} in the baseline")
    login = database.app if mode == "ordinary" else database
    connection = _Postgres(
        login.conninfo(),
        mode,
        table,
        constraint,
        owner=database.owner.user,
        app=database.app.user,
    )
    connection.open()
    try:
        yield connection
    except BaseException:
        connection.close(commit=False)
        raise
    connection.close(commit=True)
