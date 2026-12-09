"""``sqlite_ddl`` against a second count of the final schema.

The parser reads CHECKs, references and ``AUTOINCREMENT`` from each table's
``sql``. Here every table's final ``sql`` is counted again a different way,
by stripping literals and comments with one regular expression and counting
words, and the references are compared with ``pragma_foreign_key_list`` row
for row. A parser that drops a clause fails one of these. The migration files
are never counted: they write more CHECKs than the final schema keeps.

Which keys are deferred is confirmed by behaviour, on both backends, in
``tests/catalogue/test_pg_baseline.py``.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

from support import sqlite_ddl

# Literals, quoted identifiers and comments, in the order SQLite reads them.
_OPAQUE = re.compile(
    r"'(?:[^']|'')*'"
    r'|"(?:[^"]|"")*"'
    r"|`(?:[^`]|``)*`"
    r"|\[[^\]]*\]"
    r"|--[^\n]*"
    r"|/\*.*?\*/",
    re.DOTALL,
)
_NAME = r'(?:[A-Za-z_][A-Za-z0-9_$]*|"(?:[^"]|"")*"|`(?:[^`]|``)*`|\[[^\]]*\])'


def _bare(sql: str) -> str:
    return _OPAQUE.sub(" ", sql)


@pytest.fixture(scope="module")
def catalogue(tmp_path_factory: pytest.TempPathFactory) -> Iterator[sqlite3.Connection]:
    path = sqlite_ddl.build_catalogue(tmp_path_factory.mktemp("ddl"))
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        yield connection
    finally:
        connection.close()


def _tables() -> list[str]:
    return sorted(sqlite_ddl.final_schema().tables)


def test_the_catalogue_has_tables() -> None:
    # Every parametrised test below would pass vacuously over none.
    assert _tables()


@pytest.mark.parametrize("table", _tables())
def test_checks_parsed_equal_check_keywords_outside_literals(table: str) -> None:
    parsed = sqlite_ddl.final_schema().tables[table]
    keywords = re.findall(r"\bCHECK\b", _bare(parsed.sql), re.IGNORECASE)
    assert len(parsed.checks) == len(keywords)


@pytest.mark.parametrize("table", _tables())
def test_named_checks_equal_constraint_name_check_occurrences(table: str) -> None:
    parsed = sqlite_ddl.final_schema().tables[table]
    written = re.findall(
        rf"\bCONSTRAINT\s+({_NAME})\s+CHECK\b", _bare(parsed.sql), re.IGNORECASE
    )
    assert sorted(check.name for check in parsed.checks if check.name) == sorted(
        written
    )


@pytest.mark.parametrize("table", _tables())
def test_autoincrement_parsed_equals_keyword_occurrences(table: str) -> None:
    parsed = sqlite_ddl.final_schema().tables[table]
    keywords = re.findall(r"\bAUTOINCREMENT\b", _bare(parsed.sql), re.IGNORECASE)
    assert len(parsed.autoincrement) == len(keywords)


@pytest.mark.parametrize("table", _tables())
def test_references_equal_pragma_foreign_key_list_row_for_row(
    table: str, catalogue: sqlite3.Connection
) -> None:
    sql = sqlite_ddl.table_sql(catalogue, table)
    parsed = sqlite_ddl.parse_table(table, sql)
    keywords = re.findall(r"\bREFERENCES\b", _bare(sql), re.IGNORECASE)
    assert len(parsed.references) == len(keywords)
    pragma = Counter(
        (columns, parent, tuple(c or "" for c in to), update, delete, match)
        for columns, parent, to, update, delete, match in sqlite_ddl.pragma_foreign_keys(
            catalogue, table
        )
    )
    written = Counter(
        (
            reference.columns,
            reference.parent,
            reference.parent_columns or ("",) * len(reference.columns),
            reference.on_update,
            reference.on_delete,
            reference.match,
        )
        for reference in parsed.references
    )
    assert written == pragma


@pytest.mark.parametrize("table", _tables())
def test_deferrable_words_equal_their_occurrences(table: str) -> None:
    parsed = sqlite_ddl.final_schema().tables[table]
    bare = _bare(parsed.sql)
    deferred = re.findall(r"\bDEFERRABLE\s+INITIALLY\s+DEFERRED\b", bare, re.IGNORECASE)
    deferrable = re.findall(r"\bDEFERRABLE\b", bare, re.IGNORECASE)
    keys = parsed.foreign_keys
    assert sum(key.deferred for key in keys) == len(deferred)
    # Every DEFERRABLE written is one of the deferred clauses: none is
    # spelt another way that SQLite would treat as immediate.
    assert len(deferrable) == len(deferred)


def test_check_identities_are_unique() -> None:
    checks = sqlite_ddl.final_schema().checks()
    counted = Counter(check.identity() for check in checks)
    assert [identity for identity, n in counted.items() if n > 1] == []


# --- The parser on its own -------------------------------------------------------


_SYNTHETIC = """CREATE TABLE "t" (
    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    a TEXT NOT NULL CHECK(length(a) = 36)
        REFERENCES p(id) DEFERRABLE INITIALLY DEFERRED,
    b TEXT CONSTRAINT ck_t_b CHECK (b IN ('CHECK (', ')' , 'x''y')),
    -- CHECK in a comment, REFERENCES too
    c TEXT DEFAULT ('(') REFERENCES p ON DELETE SET NULL ON UPDATE CASCADE,
    d TEXT REFERENCES p(id) DEFERRABLE INITIALLY IMMEDIATE,
    e TEXT REFERENCES p(id) NOT DEFERRABLE INITIALLY DEFERRED,
    /* CONSTRAINT ck_hidden CHECK (1) */
    CONSTRAINT fk_t_pair FOREIGN KEY (a, b) REFERENCES q (x, y)
        MATCH SIMPLE DEFERRABLE,
    CHECK ( a   !=
      b ),
    CONSTRAINT ck_t_nested CHECK ((a IS NULL) OR (length(a) > (1)))
) STRICT"""


def test_parser_reads_checks_with_and_without_names() -> None:
    parsed = sqlite_ddl.parse_table("t", _SYNTHETIC)
    assert [(check.name, check.expression) for check in parsed.checks] == [
        (None, "length(a) = 36"),
        ("ck_t_b", "b IN ('CHECK (', ')' , 'x''y')"),
        (None, "a != b"),
        ("ck_t_nested", "(a IS NULL) OR (length(a) > (1))"),
    ]


def test_parser_reads_references_with_their_timing_words() -> None:
    parsed = sqlite_ddl.parse_table("t", _SYNTHETIC)
    assert [
        (
            reference.columns,
            reference.parent,
            reference.parent_columns,
            reference.on_update,
            reference.on_delete,
            reference.deferrable,
            reference.deferred,
        )
        for reference in parsed.references
    ] == [
        (
            ("a",),
            "p",
            ("id",),
            "NO ACTION",
            "NO ACTION",
            ("DEFERRABLE", "INITIALLY", "DEFERRED"),
            True,
        ),
        (("c",), "p", (), "CASCADE", "SET NULL", (), False),
        (
            ("d",),
            "p",
            ("id",),
            "NO ACTION",
            "NO ACTION",
            ("DEFERRABLE", "INITIALLY", "IMMEDIATE"),
            False,
        ),
        (
            ("e",),
            "p",
            ("id",),
            "NO ACTION",
            "NO ACTION",
            ("NOT", "DEFERRABLE", "INITIALLY", "DEFERRED"),
            False,
        ),
        (("a", "b"), "q", ("x", "y"), "NO ACTION", "NO ACTION", ("DEFERRABLE",), False),
    ]


def test_parser_reads_autoincrement() -> None:
    assert sqlite_ddl.parse_table("t", _SYNTHETIC).autoincrement == ("id",)


def test_parser_counts_agree_with_the_second_count_on_the_synthetic_table() -> None:
    parsed = sqlite_ddl.parse_table("t", _SYNTHETIC)
    bare = _bare(_SYNTHETIC)
    assert len(parsed.checks) == len(re.findall(r"\bCHECK\b", bare))
    assert len(parsed.references) == len(re.findall(r"\bREFERENCES\b", bare))


def test_sqlite_reads_the_synthetic_table_as_the_parser_does(tmp_path: Path) -> None:
    connection = sqlite3.connect(tmp_path / "t.sqlite3")
    try:
        connection.execute("CREATE TABLE p (id TEXT PRIMARY KEY) STRICT")
        connection.execute("CREATE TABLE q (x TEXT, y TEXT, UNIQUE (x, y)) STRICT")
        connection.execute(_SYNTHETIC)
        pragma = sqlite_ddl.pragma_foreign_keys(connection, "t")
    finally:
        connection.close()
    parsed = sqlite_ddl.parse_table("t", _SYNTHETIC)
    assert sorted(
        (columns, parent, update, delete)
        for columns, parent, _, update, delete, _ in pragma
    ) == sorted(
        (reference.columns, reference.parent, reference.on_update, reference.on_delete)
        for reference in parsed.references
    )


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE VIEW v AS SELECT 1",
        "CREATE TABLE t (a TEXT CHECK (a = 'x')",
        "CREATE TABLE t (a TEXT, CONSTRAINT dangling)",
        "CREATE TABLE t (a TEXT CHECK ('unterminated))",
    ],
)
def test_parser_refuses_what_it_does_not_understand(sql: str) -> None:
    with pytest.raises(sqlite_ddl.DdlError):
        sqlite_ddl.parse_table("t", sql)
