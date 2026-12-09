"""SQLite's side of the PostgreSQL baseline comparison, read from a real
catalogue.

The catalogue is built by the packaged migrations, so what is read is the
final schema, never the migration files. Pragmas give tables, columns,
primary keys, foreign keys and indexes. They do not give a key's timing, a
CHECK's text or ``AUTOINCREMENT``, so each table's ``sql`` from
``sqlite_schema`` is also parsed, with a small tokeniser that tells string
literals, quoted identifiers and comments apart from the words around them.

The parser is held to an independent count in ``test_sqlite_ddl.py``.
"""

from __future__ import annotations

import functools
import re
import sqlite3
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from cairn.catalogue.migration import (
    _PACKAGED_MIGRATIONS,
    execute_migration_statements,
    load_migration_set,
    migrate_catalogue,
)
from cairn.catalogue.sqlite import CATALOGUE_FILENAME, _open_write_connection
from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
BUILT_AT = datetime(2026, 11, 26, 12, 0, 0, tzinfo=UTC)


class DdlError(Exception):
    """The table's ``sql`` is not in a shape this parser understands."""


# --- What is read ------------------------------------------------------------


@dataclass(frozen=True)
class Column:
    name: str
    declared_type: str
    not_null: bool
    # 1-based position in the primary key, 0 when not part of it.
    primary_key: int


@dataclass(frozen=True)
class Check:
    table: str
    name: str | None
    # The text between the CHECK's parentheses, whitespace outside literals
    # collapsed to single spaces.
    expression: str

    def identity(self) -> tuple[str, str, str]:
        """The table and the name, or for an unnamed CHECK the table and
        its expression."""
        if self.name is not None:
            return (self.table, "name", self.name)
        return (self.table, "expression", self.expression)


@dataclass(frozen=True)
class ParsedReference:
    """A ``REFERENCES`` clause as written in the table's ``sql``."""

    columns: tuple[str, ...]
    parent: str
    # Empty when the clause names no columns: the parent's primary key.
    parent_columns: tuple[str, ...]
    on_update: str
    on_delete: str
    match: str
    # The words of the deferrable clause, upper-cased, empty when absent.
    deferrable: tuple[str, ...]

    @property
    def deferred(self) -> bool:
        """SQLite defers a key only for ``DEFERRABLE INITIALLY DEFERRED``."""
        return self.deferrable == ("DEFERRABLE", "INITIALLY", "DEFERRED")


@dataclass(frozen=True)
class ForeignKey:
    table: str
    columns: tuple[str, ...]
    parent: str
    parent_columns: tuple[str, ...]
    on_update: str
    on_delete: str
    deferred: bool


@dataclass(frozen=True)
class Index:
    name: str
    table: str
    columns: tuple[str, ...]
    unique: bool
    # 'c' CREATE INDEX, 'u' UNIQUE constraint, 'pk' PRIMARY KEY.
    origin: str
    # Written as CREATE INDEX: sqlite_schema holds its sql.
    explicit: bool


@dataclass(frozen=True)
class ParsedTable:
    checks: tuple[Check, ...]
    references: tuple[ParsedReference, ...]
    autoincrement: tuple[str, ...]


@dataclass(frozen=True)
class Table:
    name: str
    sql: str
    columns: tuple[Column, ...]
    primary_key: tuple[str, ...]
    foreign_keys: tuple[ForeignKey, ...]
    checks: tuple[Check, ...]
    indexes: tuple[Index, ...]
    autoincrement: tuple[str, ...]

    def column(self, name: str) -> Column:
        (found,) = [column for column in self.columns if column.name == name]
        return found


@dataclass(frozen=True)
class Trigger:
    """A trigger as written in its ``sql``. Clauses keep their source text,
    whitespace outside literals collapsed."""

    name: str
    table: str
    timing: str  # 'BEFORE', 'AFTER' or 'INSTEAD OF'
    event: str  # 'INSERT', 'UPDATE' or 'DELETE'
    # UPDATE OF columns, empty when the trigger fires on any UPDATE.
    columns: tuple[str, ...]
    # The WHEN expression, None when absent.
    when: str | None
    # The statements between BEGIN and END.
    body: str
    # The one RAISE(ABORT, '...') message in the body.
    message: str


@dataclass(frozen=True)
class Schema:
    tables: dict[str, Table]
    triggers: tuple[Trigger, ...] = ()

    def checks(self) -> list[Check]:
        return [check for table in self.tables.values() for check in table.checks]

    def foreign_keys(self) -> list[ForeignKey]:
        return [key for table in self.tables.values() for key in table.foreign_keys]

    def indexes(self) -> list[Index]:
        return [index for table in self.tables.values() for index in table.indexes]


# --- Building and reading the catalogue ------------------------------------


def catalogue_config(directory: Path) -> CairnConfig:
    """A test configuration whose data directory is ``directory``."""
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=INSTANCE_ID,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=directory, credentials=directory / "credentials"),
    )


def build_catalogue(directory: Path) -> Path:
    """Migrates a fresh catalogue in ``directory`` with the packaged
    migrations and returns its file."""
    migrate_catalogue(catalogue_config(directory), lambda: BUILT_AT)
    return directory / CATALOGUE_FILENAME


def build_empty_catalogue(directory: Path) -> Path:
    """Schema 13 in ``directory``, from the packaged migrations run by the
    migration runner's own statement executor, without the rows the runner
    writes beside them: ``catalogue_metadata``, the instance's audit head
    and ``schema_migrations``. Every table starts empty, so a row that a
    CHECK allows can be inserted into any of them, the singletons
    included. ``test_pg_checks.py`` holds its schema to ``build_catalogue``'s.
    """
    migrations = load_migration_set(_PACKAGED_MIGRATIONS)
    with _open_write_connection(directory, create=True) as connection:
        connection.execute("BEGIN IMMEDIATE")
        for migration in migrations:
            execute_migration_statements(connection, migration.statements)
        connection.execute("COMMIT")
    return directory / CATALOGUE_FILENAME


@functools.cache
def final_schema() -> Schema:
    """Schema 13 as the packaged migrations leave it, built once per
    process."""
    with tempfile.TemporaryDirectory() as directory:
        path = build_catalogue(Path(directory))
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        try:
            return read_schema(connection)
        finally:
            connection.close()


def table_names(connection: sqlite3.Connection) -> list[str]:
    """User tables, without SQLite's own (``sqlite_sequence``)."""
    return [
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name"
        )
    ]


def table_sql(connection: sqlite3.Connection, table: str) -> str:
    row = connection.execute(
        "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    if row is None or not isinstance(row[0], str):
        raise DdlError(f"{table}: no sql")
    return str(row[0])


def pragma_foreign_keys(
    connection: sqlite3.Connection, table: str
) -> list[tuple[tuple[str, ...], str, tuple[str | None, ...], str, str, str]]:
    """``pragma_foreign_key_list`` grouped into one row per key: columns,
    parent, parent columns (None where the clause named none), ON UPDATE,
    ON DELETE and MATCH."""
    grouped: dict[int, list[tuple[int, str, str, str | None, str, str, str]]] = {}
    for row in connection.execute(
        'SELECT id, seq, "table", "from", "to", on_update, on_delete, match '
        "FROM pragma_foreign_key_list(?) ORDER BY id, seq",
        (table,),
    ):
        grouped.setdefault(row[0], []).append(row[1:])
    keys = []
    for rows in grouped.values():
        _, parent, _, _, on_update, on_delete, match = rows[0]
        keys.append(
            (
                tuple(row[2] for row in rows),
                parent,
                tuple(row[3] for row in rows),
                on_update,
                on_delete,
                match,
            )
        )
    return keys


def read_schema(connection: sqlite3.Connection) -> Schema:
    tables: dict[str, Table] = {}
    names = table_names(connection)
    primary_keys = {name: _primary_key(connection, name) for name in names}
    for name in names:
        sql = table_sql(connection, name)
        parsed = parse_table(name, sql)
        columns = tuple(
            Column(row[1], row[2], bool(row[3]), row[5])
            for row in connection.execute(
                'SELECT cid, name, type, "notnull", dflt_value, pk '
                "FROM pragma_table_info(?) ORDER BY cid",
                (name,),
            )
        )
        keys = []
        for (
            columns_from,
            parent,
            columns_to,
            on_update,
            on_delete,
            _,
        ) in pragma_foreign_keys(connection, name):
            resolved = (
                primary_keys[parent]
                if all(column is None for column in columns_to)
                else tuple(str(column) for column in columns_to)
            )
            matches = [
                reference
                for reference in parsed.references
                if reference.columns == columns_from
                and reference.parent == parent
                and (reference.parent_columns or primary_keys[parent]) == resolved
            ]
            if len(matches) != 1:
                raise DdlError(
                    f"{name}: {len(matches)} parsed clauses for the key "
                    f"{columns_from} -> {parent}{resolved}"
                )
            keys.append(
                ForeignKey(
                    name,
                    columns_from,
                    parent,
                    resolved,
                    on_update,
                    on_delete,
                    matches[0].deferred,
                )
            )
        tables[name] = Table(
            name=name,
            sql=sql,
            columns=columns,
            primary_key=primary_keys[name],
            foreign_keys=tuple(keys),
            checks=parsed.checks,
            indexes=tuple(_indexes(connection, name)),
            autoincrement=parsed.autoincrement,
        )
    triggers = tuple(
        parse_trigger(str(sql))
        for (sql,) in connection.execute(
            "SELECT sql FROM sqlite_schema WHERE type = 'trigger' ORDER BY name"
        )
    )
    return Schema(tables, triggers)


def _primary_key(connection: sqlite3.Connection, table: str) -> tuple[str, ...]:
    rows = connection.execute(
        "SELECT name FROM pragma_table_info(?) WHERE pk > 0 ORDER BY pk", (table,)
    ).fetchall()
    return tuple(row[0] for row in rows)


def _indexes(connection: sqlite3.Connection, table: str) -> Iterator[Index]:
    for _, name, unique, origin, partial in connection.execute(
        'SELECT seq, name, "unique", origin, partial FROM pragma_index_list(?) '
        "ORDER BY name",
        (table,),
    ).fetchall():
        if partial:
            raise DdlError(f"{name}: partial indexes are not read")
        columns = connection.execute(
            "SELECT name FROM pragma_index_info(?) ORDER BY seqno", (name,)
        ).fetchall()
        if any(column[0] is None for column in columns):
            raise DdlError(f"{name}: expression indexes are not read")
        sql = connection.execute(
            "SELECT sql FROM sqlite_schema WHERE type = 'index' AND name = ?",
            (name,),
        ).fetchone()
        yield Index(
            name=name,
            table=table,
            columns=tuple(column[0] for column in columns),
            unique=bool(unique),
            origin=origin,
            explicit=sql is not None and sql[0] is not None,
        )


# --- The tokeniser -------------------------------------------------------------


@dataclass(frozen=True)
class Token:
    kind: str  # 'word', 'string', 'quoted', 'number', 'punct'
    text: str
    start: int
    end: int

    def is_word(self, *words: str) -> bool:
        return self.kind == "word" and self.text.upper() in words

    @property
    def identifier(self) -> str:
        """The name a word or quoted identifier stands for."""
        if self.kind == "word":
            return self.text
        if self.kind == "quoted":
            body = self.text[1:-1]
            if self.text[0] == "[":
                return body
            return body.replace(self.text[0] * 2, self.text[0])
        raise DdlError(f"expected a name at {self.start}, found {self.text!r}")


_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?|0[xX][0-9A-Fa-f]+")


def tokenise(sql: str) -> list[Token]:
    tokens: list[Token] = []
    position = 0
    while position < len(sql):
        character = sql[position]
        if character.isspace():
            position += 1
        elif sql.startswith("--", position):
            newline = sql.find("\n", position)
            position = len(sql) if newline < 0 else newline + 1
        elif sql.startswith("/*", position):
            close = sql.find("*/", position + 2)
            if close < 0:
                raise DdlError(f"unterminated comment at {position}")
            position = close + 2
        elif character in "'\"`":
            end = position + 1
            while True:
                end = sql.find(character, end)
                if end < 0:
                    raise DdlError(f"unterminated literal at {position}")
                if sql.startswith(character * 2, end):
                    end += 2
                    continue
                break
            kind = "string" if character == "'" else "quoted"
            tokens.append(Token(kind, sql[position : end + 1], position, end + 1))
            position = end + 1
        elif character == "[":
            end = sql.find("]", position)
            if end < 0:
                raise DdlError(f"unterminated identifier at {position}")
            tokens.append(Token("quoted", sql[position : end + 1], position, end + 1))
            position = end + 1
        elif (match := _NUMBER.match(sql, position)) is not None:
            tokens.append(Token("number", match[0], position, match.end()))
            position = match.end()
        elif (match := _WORD.match(sql, position)) is not None:
            tokens.append(Token("word", match[0], position, match.end()))
            position = match.end()
        else:
            # Two-character operators are kept whole so that a collapsed
            # expression reads as written.
            pair = sql[position : position + 2]
            width = 2 if pair in ("!=", "<>", "<=", ">=", "==", "||", "<<", ">>") else 1
            tokens.append(Token("punct", pair[:width], position, position + width))
            position += width
    return tokens


def collapse(sql: str, tokens: Sequence[Token]) -> str:
    """The source text of ``tokens``, with every run of whitespace or
    comment between two of them reduced to one space."""
    parts: list[str] = []
    for index, token in enumerate(tokens):
        if index and token.start > tokens[index - 1].end:
            parts.append(" ")
        parts.append(sql[token.start : token.end])
    return "".join(parts)


def split_top_level(sql: str, word: str) -> list[str]:
    """``sql`` split at each ``word`` (``AND`` or ``OR``) outside any
    parentheses, each part collapsed and with one pair of enclosing
    parentheses removed. The ``AND`` of a ``BETWEEN`` is not a split."""
    tokens = tokenise(sql)
    parts: list[list[Token]] = [[]]
    depth = 0
    between = 0
    for token in tokens:
        if token.text == "(":
            depth += 1
        elif token.text == ")":
            depth -= 1
        if depth == 0 and token.is_word("BETWEEN"):
            between += 1
        elif depth == 0 and token.is_word("AND") and between:
            between -= 1
        elif depth == 0 and token.is_word(word):
            parts.append([])
            continue
        parts[-1].append(token)
    found = []
    for part in parts:
        if part and part[0].text == "(" and _closing(part, 0) == len(part) - 1:
            part = part[1:-1]
        found.append(collapse(sql, part))
    return found


def _closing(tokens: Sequence[Token], opening: int) -> int:
    """The index of the parenthesis that closes the one at ``opening``."""
    if tokens[opening].text != "(":
        raise DdlError(f"expected '(' at {tokens[opening].start}")
    depth = 0
    for index in range(opening, len(tokens)):
        if tokens[index].text == "(":
            depth += 1
        elif tokens[index].text == ")":
            depth -= 1
            if depth == 0:
                return index
    raise DdlError("unbalanced parentheses")


def _split_items(tokens: Sequence[Token]) -> list[list[Token]]:
    """The comma-separated items of a parenthesised body, without the
    outer parentheses."""
    items: list[list[Token]] = [[]]
    depth = 0
    for token in tokens:
        if token.text == "(":
            depth += 1
        elif token.text == ")":
            depth -= 1
        if token.text == "," and depth == 0:
            items.append([])
        else:
            items[-1].append(token)
    return [item for item in items if item]


def _names(tokens: Sequence[Token]) -> tuple[str, ...]:
    """The names inside ``( a, b, … )``, each optionally with COLLATE or
    ASC/DESC, which are dropped."""
    return tuple(item[0].identifier for item in _split_items(tokens[1:-1]))


# --- The parser ------------------------------------------------------------------

_TABLE_CONSTRAINT = ("CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "FOREIGN")
_ACTIONS = {
    ("SET", "NULL"): "SET NULL",
    ("SET", "DEFAULT"): "SET DEFAULT",
    ("CASCADE",): "CASCADE",
    ("RESTRICT",): "RESTRICT",
    ("NO", "ACTION"): "NO ACTION",
}


def parse_table(table: str, sql: str) -> ParsedTable:
    tokens = tokenise(sql)
    if not (
        len(tokens) > 3 and tokens[0].is_word("CREATE") and tokens[1].is_word("TABLE")
    ):
        raise DdlError(f"{table}: not a CREATE TABLE statement")
    opening = next(
        (index for index, token in enumerate(tokens) if token.text == "("), None
    )
    if opening is None:
        raise DdlError(f"{table}: no column list")
    closing = _closing(tokens, opening)
    checks: list[Check] = []
    references: list[ParsedReference] = []
    autoincrement: list[str] = []
    for item in _split_items(tokens[opening + 1 : closing]):
        column = None if item[0].is_word(*_TABLE_CONSTRAINT) else item[0].identifier
        index = 0 if column is None else 1
        pending: str | None = None
        foreign: tuple[str, ...] | None = None
        while index < len(item):
            token = item[index]
            if token.is_word("CONSTRAINT"):
                pending = item[index + 1].identifier
                index += 2
            elif token.is_word("CHECK"):
                end = _closing(item, index + 1)
                checks.append(
                    Check(table, pending, collapse(sql, item[index + 2 : end]))
                )
                pending = None
                index = end + 1
            elif token.is_word("FOREIGN"):
                if not item[index + 1].is_word("KEY"):
                    raise DdlError(f"{table}: FOREIGN without KEY")
                end = _closing(item, index + 2)
                foreign = _names(item[index + 2 : end + 1])
                index = end + 1
            elif token.is_word("REFERENCES"):
                if foreign is None and column is None:
                    raise DdlError(f"{table}: REFERENCES outside a key or column")
                reference, index = _reference(
                    table, item, index, foreign if foreign is not None else (column,)
                )
                references.append(reference)
                foreign = None
                pending = None
            elif token.is_word("AUTOINCREMENT"):
                if column is None:
                    raise DdlError(f"{table}: AUTOINCREMENT outside a column")
                autoincrement.append(column)
                index += 1
            elif token.text == "(":
                # A key's column list, a type's size or a DEFAULT expression.
                index = _closing(item, index) + 1
            else:
                if token.is_word("PRIMARY", "UNIQUE", "NOT", "DEFAULT", "COLLATE"):
                    pending = None
                index += 1
        if pending is not None or foreign is not None:
            raise DdlError(f"{table}: a constraint name or key without a body")
    return ParsedTable(tuple(checks), tuple(references), tuple(autoincrement))


def parse_trigger(sql: str) -> Trigger:
    """``CREATE TRIGGER name timing event [OF cols] ON table [FOR EACH ROW]
    [WHEN expr] BEGIN body END``, whose body raises exactly one
    ``RAISE(ABORT, 'message')``."""
    tokens = tokenise(sql)
    if not (tokens[0].is_word("CREATE") and tokens[1].is_word("TRIGGER")):
        raise DdlError("not a CREATE TRIGGER statement")
    index = 2
    if tokens[index].is_word("IF"):
        index += 3
    name = tokens[index].identifier
    index += 1
    timing = "BEFORE"
    if tokens[index].is_word("BEFORE", "AFTER"):
        timing = tokens[index].text.upper()
        index += 1
    elif tokens[index].is_word("INSTEAD"):
        timing = "INSTEAD OF"
        index += 2
    if not tokens[index].is_word("INSERT", "UPDATE", "DELETE"):
        raise DdlError(f"{name}: no event")
    event = tokens[index].text.upper()
    index += 1
    columns: list[str] = []
    if tokens[index].is_word("OF"):
        index += 1
        while True:
            columns.append(tokens[index].identifier)
            index += 1
            if tokens[index].text != ",":
                break
            index += 1
    if not tokens[index].is_word("ON"):
        raise DdlError(f"{name}: no ON")
    table = tokens[index + 1].identifier
    index += 2
    if tokens[index].is_word("FOR"):
        index += 3
    begin = next(
        (i for i in range(index, len(tokens)) if tokens[i].is_word("BEGIN")), None
    )
    if begin is None or not tokens[-1].is_word("END"):
        raise DdlError(f"{name}: no BEGIN ... END")
    when = None
    if tokens[index].is_word("WHEN"):
        when = collapse(sql, tokens[index + 1 : begin])
    elif index != begin:
        raise DdlError(f"{name}: unexpected {tokens[index].text!r}")
    body = tokens[begin + 1 : -1]
    raises = [i for i, token in enumerate(body) if token.is_word("RAISE")]
    if len(raises) != 1:
        raise DdlError(f"{name}: {len(raises)} RAISE calls")
    (at,) = raises
    call = body[at + 1 : at + 6]
    if not (
        len(call) == 5
        and call[0].text == "("
        and call[1].is_word("ABORT")
        and call[2].text == ","
        and call[3].kind == "string"
        and call[4].text == ")"
    ):
        raise DdlError(f"{name}: RAISE is not RAISE(ABORT, 'message')")
    message = call[3].text[1:-1].replace("''", "'")
    return Trigger(
        name=name,
        table=table,
        timing=timing,
        event=event,
        columns=tuple(columns),
        when=when,
        body=collapse(sql, body),
        message=message,
    )


def _reference(
    table: str, item: Sequence[Token], index: int, columns: tuple[str | None, ...]
) -> tuple[ParsedReference, int]:
    """Parses ``REFERENCES parent [(cols)] [clauses]`` from ``index`` and
    returns the clause and the index after it."""
    parent = item[index + 1].identifier
    index += 2
    parent_columns: tuple[str, ...] = ()
    if index < len(item) and item[index].text == "(":
        end = _closing(item, index)
        parent_columns = _names(item[index : end + 1])
        index = end + 1
    on_update = on_delete = "NO ACTION"
    match = "NONE"
    deferrable: list[str] = []
    while index < len(item):
        token = item[index]
        if token.is_word("ON") and index + 2 < len(item):
            event = item[index + 1].text.upper()
            following = tuple(t.text.upper() for t in item[index + 2 : index + 4])
            known = [
                (words, action)
                for words, action in _ACTIONS.items()
                if following[: len(words)] == words
            ]
            if not known:
                raise DdlError(f"{table}: unknown action after ON {event}")
            ((words, named),) = known
            if event == "DELETE":
                on_delete = named
            elif event == "UPDATE":
                on_update = named
            else:
                raise DdlError(f"{table}: ON {event}")
            index += 2 + len(words)
        elif token.is_word("MATCH"):
            match = item[index + 1].text.upper()
            index += 2
        elif (
            token.is_word("NOT")
            and index + 1 < len(item)
            and item[index + 1].is_word("DEFERRABLE")
        ):
            deferrable.extend(["NOT", "DEFERRABLE"])
            index += 2
        elif token.is_word("DEFERRABLE"):
            deferrable.append("DEFERRABLE")
            index += 1
        elif token.is_word("INITIALLY"):
            deferrable.extend(["INITIALLY", item[index + 1].text.upper()])
            index += 2
        else:
            break
    if any(column is None for column in columns):
        raise DdlError(f"{table}: a key without columns")
    return (
        ParsedReference(
            columns=tuple(str(column) for column in columns),
            parent=parent,
            parent_columns=parent_columns,
            on_update=on_update,
            on_delete=on_delete,
            match=match,
            deferrable=tuple(deferrable),
        ),
        index,
    )
