"""Write PostgreSQL fixture rows under explicit tamper controls.

A block commits only if its mode's checks pass. Ordinary uses the
application login, data bypasses replication triggers with the fixture's
superuser, unchecked removes and then restores exactly one named CHECK
for the violating statement, and schema acts as the database owner.

A privileged block must prove a write needed the bypass. Definition
changes are confined to schema mode. New dangling references in data mode
must correspond to the expected constraint bypass. The result records
column provenance and OIDs for the fixture's UTF-8 byte-column checks.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache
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
    """Text for one of the columns that hold UTF-8 as bytea."""

    __slots__ = ()


def utf8(text: str) -> Utf8:
    return Utf8(text)


def text_of(value: Any) -> Any:
    """Decode a UTF-8 bytea value to its text form."""
    return value.decode("utf-8") if isinstance(value, bytes) else value


class WrongMode(AssertionError):
    """The block's writes did not need the mode it asked for."""


@dataclass(frozen=True)
class Result:
    rows: tuple[Any, ...]
    rowcount: int
    # Per result column, on PostgreSQL, the (table OID, column number) the
    # server reports it came from, 0 for an expression.
    columns: tuple[tuple[int, int], ...] = ()
    # Each result column's type OID.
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


def connect(
    conninfo: Conninfo,
    *,
    autocommit: bool = False,
    connect_timeout: int | None = None,
) -> psycopg.Connection[Any]:
    """A connection, with a failure re-raised as a ``ConnectionError`` that
    holds neither the connection string nor a frame with it: the raise is
    outside the handler, so not even the driver's error is a local then.
    The options are named, not passed through, so that a misspelt one fails
    before the string is revealed."""
    failure = ""
    try:
        return psycopg.connect(
            conninfo.reveal_conninfo(),
            autocommit=autocommit,
            connect_timeout=connect_timeout,
        )
    except psycopg.OperationalError as error:
        failure = _scrubbed(str(error), conninfo)
    raise ConnectionError(f"tamper: no connection: {failure}")


def _scrubbed(message: str, conninfo: Conninfo) -> str:
    line = message.splitlines()[0] if message else "no message"
    secret = conninfo_to_dict(conninfo.reveal_conninfo()).get("password")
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
    refusals: list[str] = field(default_factory=list)
    _raw: Any = None
    _digest: str = ""
    _references: Counter[Any] = field(default_factory=Counter)
    _opened: list[tuple[int, Any, Any]] = field(default_factory=list)

    def open(self) -> None:
        self._raw = connect(self.conninfo)
        try:
            self._set_up()
        except BaseException:
            # No block is entered, so ``close`` is never called.
            self._raw.close()
            raise

    def _set_up(self) -> None:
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
        """Each child key that has no parent, grouped by foreign key."""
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
