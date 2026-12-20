"""Read and seed ordinary rows in a registered fixture catalogue.

The application session retains the database's write controls. It bypasses
the store's statement registry and is never counted as an application
admission. Use a privileged tamper mode for rows the application could
not write. Paths resolve to their registered fixture, or for create_at
to the innermost active fixture that owns the directory.

The manifest names the bytea columns that carry UTF-8 text. A utf8()
parameter may target only one of those columns in a plain INSERT with an
explicit column list and a single VALUES row. Reads decode those columns
by provenance. A bytea expression without provenance is refused. The
decoding happens inside the statement savepoint so a refused result
cannot leave its write behind.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from support import store, tamper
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
    """The PostgreSQL catalogue fixture whose directory holds ``path``, if
    one is active: the one that has a catalogue at ``path``, otherwise the
    innermost directory. Two can hold it when a helper roots a catalogue of
    its own inside the test's directory (``support.disposable``)."""
    resolved = Path(path).resolve()
    holding = [
        catalogue
        for catalogue in _ACTIVE
        if resolved.is_relative_to(catalogue.root.parent.resolve())
    ]
    for catalogue in holding:
        if catalogue.name_of(resolved) is not None:
            return catalogue
    return max(
        holding,
        key=lambda catalogue: len(catalogue.root.parent.resolve().parts),
        default=None,
    )


def named(path: Path) -> tuple[Catalogue, str]:
    catalogue = _owner(path)
    if catalogue is not None and (name := catalogue.name_of(path)) is not None:
        return catalogue, name
    raise store.Unregistered(f"{path} has no registered PostgreSQL catalogue")


def create_at(path: Path, instance_id: UUID, now: datetime) -> None:
    catalogue = _owner(path)
    if catalogue is None:
        raise store.Unregistered(f"{path} is outside every active PostgreSQL fixture")
    catalogue.create_at(path, instance_id, now)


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
    catalogue, name = named(path)
    with catalogue.tamper(name, "ordinary") as connection:
        yield _Decoding(connection)


def rows(path: Path, sql: str, parameters: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
    with write(path) as connection:
        return list(connection.execute(sql, parameters).fetchall())


def tables(path: Path) -> list[str]:
    """The tables of both Cairn schemas, by name."""
    return [str(name) for (name,) in rows(path, _PG_TABLES)]
