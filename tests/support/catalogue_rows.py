"""A test's own rows in a catalogue, on either backend (plan slice 4, PR C,
decision 2 and "Rules for the conversion").

The authority and administration tests seed their catalogues and read them
back with statements of their own, beside the store. These functions are
those tests' only way to do that:

* ``create_at(path, instance_id, now)``: a catalogue at the data path the
  test chose;
* ``write(path)``: one transaction for committed fixture rows, a context
  manager whose connection takes ``?`` parameters;
* ``rows(path, sql, parameters)``: every row of one read, as tuples;
* ``tables(path)``: the application's tables, by name.

**Which backend.** A path is PostgreSQL's when the test asked for the
``catalogue`` fixture on PostgreSQL and the path lies in that test's own
directory: ``create_at`` then makes the fixture's database for it and every
other call goes through ``catalogue.tamper(name, "ordinary")``, the
application role's own session with every control of the database in
force. Every other path is SQLite's, and these functions do there exactly
what the tests did before (``migrate_catalogue``, ``_open_write_connection``
with ``BEGIN IMMEDIATE``, ``sqlite3.connect`` on the catalogue file), so
that no SQLite assertion moves and a caller not yet converted is untouched.
A PostgreSQL case whose helper falls back to SQLite is refused by the
fixture's run-time check, not here.

**What a write here is for.** A committed fixture row that ``cairn_app``
may legally write, and reading rows back. The session passes no admission
and no statement registry, so it never stands in for what the code under
test sends; a write PostgreSQL refuses is a ``catalogue.tamper`` write in
the narrowest mode that stores it, never one of these.

**Values.** Seven columns are text on SQLite and ``bytea`` holding UTF-8 on
PostgreSQL (the manifest's ``utf8_bytes_columns``). A value written to one
is ``utf8(text)``, a ``str`` on SQLite; a value read from one is decoded,
strictly, by the column it came from, as the server reports it, so a read
gives ``str`` for them on both backends. Every other value is left exactly
as the driver gives it: a ``bytea`` column's bytes stay bytes, and a wrong
bind (text for a ``bytea`` column outside the seven, bytes for a text
column) is the ``TypeError`` of ``support.tamper``.

On PostgreSQL, two refusals keep the seven apart from every other column,
each a ``TypeError``:

* A statement with a ``utf8()`` parameter must be, as a whole, one
  statement of the fixed form ``utf8_columns`` matches:
  ``INSERT INTO table (column, ...) VALUES (item, ...)``, each item a
  bare ``?``, ``NULL``, an integer or a quoted literal of ASCII letters,
  digits, spaces and ``_.:+/=-``, with spaces, tabs and line ends (LF or
  CRLF) between tokens and nothing else: no comment, quoted identifier, schema, cast, expression,
  second row, ``RETURNING`` or ``ON CONFLICT``. It must have as many
  items as columns and as many ``?`` as parameters, and each ``utf8()``
  parameter's column must be one of the seven. Anything else is refused
  before anything is sent; the form is not parsed further, so text it
  does not match is refused, not interpreted. A statement with no
  ``utf8()`` parameter is not looked at. A ``utf8()`` value for any other
  column, ``credentials.verifier`` say, is refused.
* A result column of type ``bytea`` for which the server reports no
  origin (an expression, a ``UNION``) is refused rather than returned as
  bytes where SQLite would give text: select the column plainly.

That refusal and the strict decoding of the seven are applied inside the
statement's own savepoint (``accept`` of ``support.tamper``): a statement
whose result is refused or does not decode is rolled back with the
error, so a caller that catches it inside ``write`` keeps nothing of it.

On SQLite ``utf8()`` is the text itself and both kinds of column are text,
so neither refusal can be made there; the PostgreSQL case of a converted
test is what holds it.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from cairn.catalogue.migration import migrate_catalogue
from cairn.catalogue.sqlite import CATALOGUE_FILENAME, _open_write_connection
from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig
from support import tamper
from support.pg_catalogue import UTF8_BYTES_COLUMNS

if TYPE_CHECKING:
    from support.catalogue_fixture import Catalogue

utf8 = tamper.utf8

# The catalogue fixtures of the running test, entered and left by the
# fixture itself.
_ACTIVE: list[Catalogue] = []

_COLUMNS = (
    "SELECT c.oid::pg_catalog.int8, a.attnum::pg_catalog.int4, "
    "c.relname::pg_catalog.text, a.attname::pg_catalog.text "
    "FROM pg_catalog.pg_attribute a "
    "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'cairn' AND c.relkind = 'r' "
    "AND a.attnum > 0 AND NOT a.attisdropped"
)
_PG_TABLES = (
    "SELECT c.relname::pg_catalog.text FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname IN ('cairn', 'cairn_index') AND c.relkind = 'r' "
    "ORDER BY 1"
)
_SQLITE_TABLES = (
    "SELECT name FROM sqlite_master WHERE type = 'table' "
    # SQLite's own are those whose name begins with ``sqlite_``, without
    # case. Not LIKE: its ``_`` is a wildcard and would take ``sqliteproof``.
    "AND lower(substr(name, 1, 7)) <> 'sqlite_' ORDER BY name"
)
# The one form a statement with a utf8() parameter may take (see "Values").
# No item can hold a comma or a parenthesis, so a list is split on commas.
# Space, tab, LF and CRLF only: a bare CR, a form feed or a vertical tab is
# refused here, before anything is sent, not left for the scanner.
_WS = r"(?:[ \t\n]|\r\n)"
_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
_ITEM = r"(?:\?|NULL|-?[0-9]+|'[A-Za-z0-9 _.:+/=-]*')"
_UTF8_FORM = re.compile(
    rf"INSERT{_WS}+INTO{_WS}+({_IDENT}){_WS}*"
    rf"\(({_WS}*{_IDENT}{_WS}*(?:,{_WS}*{_IDENT}{_WS}*)*)\){_WS}*"
    rf"VALUES{_WS}*\(({_WS}*{_ITEM}{_WS}*(?:,{_WS}*{_ITEM}{_WS}*)*)\)",
    re.IGNORECASE | re.ASCII,
)
_BYTEA = 17


class Rows(Protocol):
    """What ``write`` yields: ``execute`` with ``?`` parameters, whose
    result has ``fetchone``, ``fetchall`` and ``rowcount``."""

    def execute(self, sql: str, parameters: Sequence[Any] = (), /) -> Any: ...


def enter(catalogue: Catalogue) -> None:
    _ACTIVE.append(catalogue)


def leave(catalogue: Catalogue) -> None:
    _ACTIVE.remove(catalogue)


def _owner(path: Path) -> Catalogue | None:
    """The PostgreSQL catalogue fixture whose test directory holds
    ``path``, if one is active."""
    resolved = Path(path).resolve()
    for catalogue in _ACTIVE:
        if catalogue.backend == "postgres" and resolved.is_relative_to(
            catalogue.root.parent.resolve()
        ):
            return catalogue
    return None


def _named(path: Path) -> tuple[Catalogue, str] | None:
    catalogue = _owner(path)
    if catalogue is None:
        return None
    name = catalogue.name_of(path)
    return None if name is None else (catalogue, name)


def create_at(path: Path, instance_id: UUID, now: datetime) -> None:
    catalogue = _owner(path)
    if catalogue is not None:
        catalogue.create_at(path, instance_id, now)
        return
    Path(path).mkdir(parents=True, exist_ok=True)
    migrate_catalogue(
        CairnConfig(
            schema_version="cairn.config/v1",
            instance_id=instance_id,
            mode="test",
            http=HttpConfig(host="127.0.0.1", port=8000),
            paths=PathConfig(data=path, credentials=path / "credentials"),
        ),
        lambda: now,
    )


def decoded(row: Sequence[Any], columns: frozenset[int]) -> tuple[Any, ...]:
    """``row`` with each value of ``columns`` that is bytes decoded as
    UTF-8, strictly: a value that is not UTF-8 raises."""
    return tuple(
        bytes(value).decode("utf-8")
        if index in columns and isinstance(value, (bytes, memoryview))
        else value
        for index, value in enumerate(row)
    )


def utf8_columns(sql: str) -> dict[int, tuple[str, str]] | None:
    """Per ``?`` of ``sql``, by parameter index, the (table, column) it is
    written to, when the whole of ``sql`` is the one form of "Values" with
    as many items as columns; otherwise None."""
    match = _UTF8_FORM.fullmatch(sql)
    if match is None:
        return None
    table = match.group(1).lower()
    columns = [column.strip().lower() for column in match.group(2).split(",")]
    items = [item.strip() for item in match.group(3).split(",")]
    if len(items) != len(columns):
        return None
    marks = [column for column, item in zip(columns, items, strict=True) if item == "?"]
    return {index: (table, column) for index, column in enumerate(marks)}


class _Decoding:
    """The tamper connection, with what it reads from the seven columns
    decoded by provenance, and the two refusals of "Values"."""

    def __init__(self, inner: tamper.TamperConnection) -> None:
        self._inner = inner
        found = {
            (table, column): (oid, number)
            for oid, number, table, column in inner.execute(_COLUMNS).rows
        }
        if not UTF8_BYTES_COLUMNS <= found.keys():
            raise LookupError("a utf8 bytes column is missing")
        self._utf8 = frozenset(found[name] for name in UTF8_BYTES_COLUMNS)

    def execute(self, sql: str, parameters: Sequence[Any] = (), /) -> tamper.Result:
        if any(isinstance(value, tamper.Utf8) for value in parameters):
            self._attributed(sql, parameters)

        def accept(result: tamper.Result) -> tamper.Result:
            for index, (origin, kind) in enumerate(
                zip(result.columns, result.types, strict=True)
            ):
                if origin[0] == 0 and kind == _BYTEA:
                    raise TypeError(
                        f"result column {index + 1} of {sql[:160]!r} is bytea with "
                        "no origin the server reports, so whether to decode it "
                        "cannot be told; select the column plainly"
                    )
            columns = frozenset(
                index
                for index, origin in enumerate(result.columns)
                if origin in self._utf8
            )
            return tamper.Result(
                tuple(decoded(row, columns) for row in result.rows),
                result.rowcount,
                result.columns,
                result.types,
            )

        return self._inner.execute(sql, parameters, accept=accept)

    @staticmethod
    def _attributed(sql: str, parameters: Sequence[Any]) -> None:
        """Refuse, before anything is sent, a statement with a ``utf8()``
        parameter that is not of the one form, or whose ``utf8()`` is not
        for one of the seven."""
        attributed = utf8_columns(sql)
        if attributed is None:
            raise TypeError(
                "utf8() in a statement that is not, as a whole, INSERT INTO "
                f"table (columns) VALUES (items) of the one form: {sql[:160]!r}"
            )
        if len(attributed) != len(parameters):
            raise TypeError(
                f"{len(attributed)} placeholders, {len(parameters)} parameters"
            )
        for index, value in enumerate(parameters):
            column = attributed[index]
            if isinstance(value, tamper.Utf8) and column not in UTF8_BYTES_COLUMNS:
                raise TypeError(
                    f"parameter {index + 1}: utf8() for {'.'.join(column)}, which "
                    "is not one of the seven utf8 bytes columns"
                )


@contextmanager
def write(path: Path) -> Iterator[Rows]:
    found = _named(path)
    if found is not None:
        catalogue, name = found
        with catalogue.tamper(name, "ordinary") as connection:
            yield _Decoding(connection)
        return
    with _open_write_connection(Path(path), create=False) as raw:
        raw.execute("BEGIN IMMEDIATE")
        yield raw
        raw.commit()


def rows(path: Path, sql: str, parameters: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
    if _named(path) is not None:
        with write(path) as connection:
            return list(connection.execute(sql, parameters).fetchall())
    raw = sqlite3.connect(Path(path) / CATALOGUE_FILENAME)
    try:
        return raw.execute(sql, tuple(parameters)).fetchall()
    finally:
        raw.close()


def tables(path: Path) -> list[str]:
    """Every application table, from the database's own catalogue: on
    PostgreSQL the tables of both Cairn schemas, on SQLite every table but
    SQLite's own."""
    query = _PG_TABLES if _named(path) is not None else _SQLITE_TABLES
    return [str(name) for (name,) in rows(path, query)]
