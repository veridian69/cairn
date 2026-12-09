"""The PostgreSQL migration runner (plan slice 3, Task B2, with "PR B:
answers to the open findings" and its three scoped reviews).

The loader, the splitter and the allowlist are tested without a server.
Every runner case states its preconditions, asserts the closed code, and
reads the database afterwards. The allowlist and mid-migration cases build
their migration set in ``tmp_path`` with a manifest whose hashes match, so
the hash check cannot be what refuses; the two hash cases are the only ones
whose hashes differ. A database from ``postgres_empty_database`` holds
nothing; one from ``postgres_database`` holds the recorded baseline.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import shutil
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from psycopg import sql
from support import pg_catalogue, served
from support.postgres import EmptyDatabase, PostgresDatabase

from cairn.catalogue import pg_migration
from cairn.catalogue.migration import Created, Current, migrate_catalogue
from cairn.catalogue.pg_definition import definition_digest
from cairn.catalogue.pg_migration import (
    PgLogin,
    PgMigrationError,
    Secret,
    apply_baseline,
    check_statement,
    initialise_instance,
    load_pg_migration_set,
    split_statements,
)
from cairn.catalogue.sqlite import CATALOGUE_FILENAME
from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig

type Connection = psycopg.Connection[Any]

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
OTHER_INSTANCE = UUID("22222222-2222-4222-8222-222222222222")
NOW = datetime(2026, 8, 5, 10, 11, 12, 123456, tzinfo=UTC)
APPLIED_AT = "2026-08-05T10:11:12.123456Z"
PACKAGED = Path(pg_migration.__file__).with_name("pg")
ROLES = {"owner": "cairn_owner", "app": "cairn_app", "backup": "cairn_backup"}
PINNED_DIGEST = pg_catalogue.manifest()["definition_digest"]
SCHEMAS_FIRST = "CREATE SCHEMA cairn;\nCREATE SCHEMA cairn_index;\n"


def _clock() -> datetime:
    return NOW


# A definition digest no database has: a set that pins it is refused at the
# runner's last confirmation, so a test that must get further pins its own
# with _pin_definition.
UNPINNED = "0" * 64


def _write_set(
    root: Path,
    text: str | bytes,
    *,
    digest: str | None = None,
    definition: str = UNPINNED,
) -> Path:
    """A migration set in ``root``: one baseline holding ``text``, and a
    manifest whose hash matches it unless ``digest`` is given, pinning the
    definition digest ``definition``."""
    root.mkdir(parents=True, exist_ok=True)
    data = text.encode() if isinstance(text, str) else text
    (root / "0001_baseline.sql").write_bytes(data)
    manifest = {
        "baseline": [
            {
                "version": 1,
                "name": "baseline",
                "resource": "0001_baseline.sql",
                "sha256": digest or hashlib.sha256(data).hexdigest(),
            }
        ],
        "roles": ROLES,
        "definition_digest": definition,
    }
    (root / "manifest.json").write_text(json.dumps(manifest))
    return root


def _superuser(database: PostgresDatabase) -> Connection:
    return psycopg.connect(database.conninfo().reveal(), autocommit=True)


def _contents(database: PostgresDatabase) -> tuple[list[str], list[str]]:
    """What a test could have created: the schemas beyond the built-in
    ones, and the relations in ``public``."""
    with _superuser(database) as connection:
        schemas = [
            row[0]
            for row in connection.execute(
                "SELECT nspname::text FROM pg_namespace "
                "WHERE nspname NOT IN ('public', 'information_schema') "
                "AND nspname NOT LIKE 'pg\\_%' ORDER BY 1"
            )
        ]
        public = [
            row[0]
            for row in connection.execute(
                "SELECT relname::text FROM pg_class "
                "WHERE relnamespace = 'public'::regnamespace ORDER BY 1"
            )
        ]
    return schemas, public


def _assert_empty(database: PostgresDatabase) -> None:
    assert _contents(database) == ([], [])


def _recorded(database: PostgresDatabase) -> list[tuple[Any, ...]]:
    with _superuser(database) as connection:
        return connection.execute(
            "SELECT * FROM cairn.schema_migrations ORDER BY version"
        ).fetchall()


def _digest(database: PostgresDatabase) -> str:
    with _superuser(database) as connection:
        return definition_digest(connection)


def _refused(code: str, run: Any) -> PgMigrationError:
    with pytest.raises(PgMigrationError) as caught:
        run()
    assert caught.value.code == code, caught.value
    return caught.value


# --- The loader -------------------------------------------------------------------


def test_the_packaged_set_loads_and_the_baseline_is_allowed_whole() -> None:
    loaded = load_pg_migration_set()
    (baseline,) = loaded.migrations
    entry = pg_catalogue.manifest()["baseline"][0]
    assert (baseline.version, baseline.name, baseline.resource) == (
        1,
        "baseline",
        "0001_baseline.sql",
    )
    data = (PACKAGED / "0001_baseline.sql").read_bytes()
    assert baseline.sha256 == hashlib.sha256(data).digest()
    assert baseline.sha256.hex() == entry["sha256"]
    assert loaded.roles == pg_migration.Roles(**ROLES)
    for statement in baseline.statements:
        check_statement(statement.tokens)
    kinds = {tuple(t.value for t in s.tokens[:2]) for s in baseline.statements}
    assert kinds == {
        ("create", "schema"),
        ("create", "table"),
        ("create", "index"),
        ("create", "unique"),
        ("create", "function"),
        ("create", "trigger"),
        ("insert", "into"),
    }


def _manifest_text(tmp_path: Path) -> Path:
    root = _write_set(tmp_path / "set", SCHEMAS_FIRST)
    return root


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (
            lambda root: (root / "manifest.json").unlink(),
            "migration_manifest_unavailable",
        ),
        (
            lambda root: (root / "manifest.json").write_bytes(b'{"baseline": "\xff"}'),
            "invalid_manifest",
        ),
        (
            lambda root: (root / "manifest.json").write_text(
                (root / "manifest.json").read_text()[:-1]
                + ', "roles": {"owner": "x", "app": "y", "backup": "z"}}'
            ),
            "invalid_manifest",
        ),
        (
            lambda root: (root / "0001_baseline.sql").unlink(),
            "migration_resource_unavailable",
        ),
        (
            lambda root: (root / "0002_extra.sql").write_text("SELECT 1;"),
            "invalid_manifest",
        ),
        (
            lambda root: (root / "0001_baseline.sql").write_text(
                "CREATE SCHEMA cairn;"
            ),
            "migration_digest_mismatch",
        ),
    ],
    ids=[
        "no-manifest",
        "manifest-utf8",
        "duplicate-key",
        "no-resource",
        "unlisted",
        "digest",
    ],
)
def test_the_loader_shares_sqlites_file_checks(
    tmp_path: Path, change: Any, code: str
) -> None:
    root = _manifest_text(tmp_path)
    change(root)
    _refused(code, lambda: load_pg_migration_set(root))


def test_invalid_utf8_sql_is_refused(tmp_path: Path) -> None:
    root = _write_set(tmp_path / "set", b"CREATE SCHEMA cairn\xff;")
    _refused("invalid_migration_sql", lambda: load_pg_migration_set(root))


@pytest.mark.parametrize(
    "roles",
    [
        {"owner": "cairn_owner", "app": "cairn_app"},
        {**ROLES, "extra": "cairn_extra"},
        {**ROLES, "app": "cairn_owner"},
        {**ROLES, "owner": "pg_owner"},
        {**ROLES, "owner": "Cairn"},
        {**ROLES, "owner": 1},
    ],
    ids=["missing", "extra", "duplicate", "reserved", "case", "type"],
)
def test_the_roles_entry_is_strict(tmp_path: Path, roles: dict[str, Any]) -> None:
    root = _write_set(tmp_path / "set", SCHEMAS_FIRST)
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["roles"] = roles
    (root / "manifest.json").write_text(json.dumps(manifest))
    _refused("invalid_manifest", lambda: load_pg_migration_set(root))


def test_an_unknown_manifest_section_is_refused(tmp_path: Path) -> None:
    root = _write_set(tmp_path / "set", SCHEMAS_FIRST)
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["grants"] = []
    (root / "manifest.json").write_text(json.dumps(manifest))
    _refused("invalid_manifest", lambda: load_pg_migration_set(root))


# --- The splitter -------------------------------------------------------------------


def _texts(text: str) -> list[str]:
    return [statement.text for statement in split_statements(text)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("SELECT 'a;b'; SELECT 2;", ["SELECT 'a;b'", "SELECT 2"]),
        ("SELECT 'it''s;'; SELECT 2;", ["SELECT 'it''s;'", "SELECT 2"]),
        # standard_conforming_strings on: a backslash is an ordinary character.
        ("SELECT '\\'; SELECT 2;", ["SELECT '\\'", "SELECT 2"]),
        ("SELECT E'\\';x'; SELECT 2;", ["SELECT E'\\';x'", "SELECT 2"]),
        ('SELECT 1 AS "a;""b"; SELECT 2;', ['SELECT 1 AS "a;""b"', "SELECT 2"]),
        ("SELECT $$a;b$$; SELECT 2;", ["SELECT $$a;b$$", "SELECT 2"]),
        ("SELECT $x$ $$; $x$; SELECT 2;", ["SELECT $x$ $$; $x$", "SELECT 2"]),
        ("SELECT a$b; SELECT $1;", ["SELECT a$b", "SELECT $1"]),
        ("SELECT 1 -- ;\n; SELECT 2;", ["SELECT 1 -- ;", "SELECT 2"]),
        # The server's scanner ends a line comment at CR as well as LF.
        ("SELECT 1 -- x\r; SELECT 2;", ["SELECT 1 -- x", "SELECT 2"]),
        ("SELECT 1 -- x\r\n; SELECT 2;", ["SELECT 1 -- x", "SELECT 2"]),
        ("SELECT N'a;b'; SELECT 2;", ["SELECT N'a;b'", "SELECT 2"]),
        (
            "SELECT /* /* ; */ ; */ 1; SELECT 2;",
            ["SELECT /* /* ; */ ; */ 1", "SELECT 2"],
        ),
        ("SELECT 1; -- trailing\n/* comment */\n", ["SELECT 1"]),
    ],
    ids=[
        "string",
        "doubled-quote",
        "backslash",
        "escape-string",
        "quoted-identifier",
        "dollar",
        "tagged-dollar",
        "dollar-in-identifier",
        "line-comment",
        "line-comment-cr",
        "line-comment-crlf",
        "national-string",
        "nested-comment",
        "trailing-comment",
    ],
)
def test_the_splitter_knows_postgresqls_lexical_rules(
    text: str, expected: list[str]
) -> None:
    assert _texts(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "SELECT 'open;",
        'SELECT "open;',
        "SELECT $$open;",
        "SELECT /* /* */ open;",
        "SELECT 1; SELECT 2",
        "SELECT 1;;",
        "",
        "-- nothing\n",
        "SELECT 1\x00;",
        'SELECT "";',
        "SELECT \\;",
        "SELECT $;",
        "SELECT U&'d\\0061t';",
        'SELECT U&"d\\0061t";',
        "SELECT u&'x';",
        "SELECT 1\x01;",
        "SELECT 1\x0b;",
        "SELECT 1\x0c;",
        "SELECT 1\x7f;",
        "SELECT '\x85';",
    ],
    ids=[
        "string",
        "identifier",
        "dollar",
        "nested-comment",
        "unterminated-statement",
        "empty-statement",
        "empty",
        "only-a-comment",
        "nul",
        "empty-identifier",
        "stray-backslash",
        "stray-dollar",
        "unicode-string",
        "unicode-identifier",
        "unicode-string-lower",
        "control-soh",
        "vertical-tab",
        "form-feed",
        "delete",
        "c1-control",
    ],
)
def test_the_splitter_refuses_what_it_cannot_split(text: str) -> None:
    _refused("invalid_migration_sql", lambda: split_statements(text))


@pytest.mark.parametrize(
    "text",
    [
        "SELECT 'a'\n'b';",
        "SELECT 'a'\r'b';",
        "SELECT 'a'\r\n  'b';",
        "SELECT E'x'\n'\\'' AS b --';",
        "SELECT 'a' -- c\n'b';",
        "SELECT 'a' /* \n */ 'b';",
        "SELECT B'1'\n'0';",
        "SELECT X'1F'\n'0';",
        "SELECT N'a'\n'b';",
    ],
    ids=[
        "lf",
        "cr",
        "crlf",
        "escape-string",
        "line-comment",
        "block-comment",
        "bits",
        "hex",
        "national",
    ],
)
def test_a_continued_string_literal_is_refused(text: str) -> None:
    _refused("forbidden_migration_sql", lambda: split_statements(text))


def test_what_is_not_a_continuation_is_split() -> None:
    # On one line the server reads two literals (and refuses them); another
    # prefix on the next line starts a new literal.
    assert _texts("SELECT 'a' 'b'; SELECT 'a'\nE'b';") == [
        "SELECT 'a' 'b'",
        "SELECT 'a'\nE'b'",
    ]


def test_a_bit_string_ends_at_its_first_quote_as_on_the_server() -> None:
    (statement,) = split_statements("SELECT X'1F''x';")
    assert [(t.kind, t.text) for t in statement.tokens] == [
        ("word", "SELECT"),
        ("string", "X'1F'"),
        ("string", "'x'"),
    ]


_LITERAL_CHARACTERS = st.characters(
    codec="utf-8", exclude_characters="\x00", categories=("L", "N", "P", "S", "Zs")
)
_COMMENT_CHARACTERS = st.characters(
    codec="utf-8",
    exclude_characters="\x00\n*/",
    categories=("L", "N", "P", "S", "Zs"),
)


@st.composite
def _dollar(draw: st.DrawFn) -> str:
    tag = draw(st.from_regex(r"[a-z_]{0,3}", fullmatch=True))
    body = draw(st.text(_LITERAL_CHARACTERS | st.sampled_from("$;\n"), max_size=12))
    closer = f"${tag}$"
    if (body + closer).find(closer) != len(body):
        body = ""
    return f"{closer}{body}{closer}"


def _block(children: st.SearchStrategy[str]) -> st.SearchStrategy[str]:
    return st.builds(
        lambda a, inner, b: f"/*{a}{inner}{b}*/",
        st.text(_COMMENT_CHARACTERS, max_size=6),
        children,
        st.text(_COMMENT_CHARACTERS, max_size=6),
    )


_WORDS = st.from_regex(r"[A-Za-z_][A-Za-z0-9_$]{0,6}", fullmatch=True)
_NEWLINE = st.sampled_from(["\n", "\r", "\r\n"])
_STANDARD_STRINGS = st.builds(
    lambda prefix, s: prefix + "'" + s.replace("'", "''") + "'",
    st.sampled_from(["", "N", "n"]),
    st.text(_LITERAL_CHARACTERS | st.just(";"), max_size=8),
)
_ESCAPE_STRINGS = st.lists(
    st.characters(codec="utf-8", exclude_characters="\x00\\'", categories=("L", "P"))
    | st.sampled_from(["\\'", "\\\\", "''", ";"]),
    max_size=6,
).map(lambda parts: "E'" + "".join(parts) + "'")
_BIT_STRINGS = st.from_regex(r"[bB]'[01]{0,6}'|[xX]'[0-9A-F]{0,6}'", fullmatch=True)
# (kind, text): a "string" piece is a literal that a later quote could
# continue; a "break" piece is a comment holding a line break.
_PIECES = st.one_of(
    _WORDS.map(lambda s: ("word", s)),
    st.one_of(_STANDARD_STRINGS, _ESCAPE_STRINGS, _BIT_STRINGS).map(
        lambda s: ("string", s)
    ),
    st.text(_LITERAL_CHARACTERS | st.just(";"), min_size=1, max_size=8).map(
        lambda s: ("word", '"' + s.replace('"', '""') + '"')
    ),
    _dollar().map(lambda s: ("word", s)),
    st.builds(
        lambda s, end: ("break", f"--{s}{end}"),
        st.text(_COMMENT_CHARACTERS | st.just(";"), max_size=8),
        _NEWLINE,
    ),
    st.recursive(st.just(""), _block, max_leaves=3).map(lambda s: ("comment", s)),
    st.integers(min_value=0, max_value=10**6).map(lambda n: ("word", str(n))),
    st.sampled_from(["(", ")", ",", "=", "+", "::", ".", "$1", "0x1F"]).map(
        lambda s: ("word", s)
    ),
)


def _continues(pieces: list[tuple[str, str]]) -> bool:
    """Whether a string piece is followed, across comments of which one
    breaks the line, by a piece that opens with a quote: the server's
    continuation, which the splitter refuses."""
    for index, (kind, _) in enumerate(pieces):
        if kind != "string":
            continue
        broken = False
        for later_kind, later in pieces[index + 1 :]:
            if later_kind in ("break", "comment"):
                broken = broken or later_kind == "break"
                continue
            if broken and later.startswith("'"):
                return True
            break
    return False


_STATEMENTS = st.builds(
    lambda first, middle, last: [("word", first), *middle, ("word", last)],
    _WORDS,
    st.lists(_PIECES, max_size=8),
    _WORDS,
)


@settings(max_examples=300, deadline=None)
@given(
    st.lists(_STATEMENTS, min_size=1, max_size=5),
    st.lists(
        st.sampled_from(["", " ", "\n", "\r", "\r\n", "\n\n  "]),
        min_size=5,
        max_size=5,
    ),
)
def test_generated_statements_round_trip_through_the_splitter(
    statements: list[list[tuple[str, str]]], gaps: list[str]
) -> None:
    """The statements come back as written, each one's tokens the same
    when split alone; a statement holding a continued literal is refused
    with forbidden_migration_sql and nothing else is."""
    texts = [" ".join(text for _, text in pieces) for pieces in statements]
    text = "".join(f"{s};{gap}" for s, gap in zip(texts, gaps, strict=False))
    if any(_continues(pieces) for pieces in statements):
        _refused("forbidden_migration_sql", lambda: split_statements(text))
        return
    split = split_statements(text)
    assert [s.text for s in split] == texts
    for statement in split:
        assert split_statements(statement.text + ";")[0].tokens == statement.tokens


# Literal values the server can hold: no NUL and no control character the
# splitter refuses, but line breaks, quotes, backslashes, dollars and ';'.
_VALUES = st.lists(
    st.characters(codec="utf-8", categories=("L", "N", "P", "S", "Zs"))
    | st.sampled_from(["'", "\\", "$", ";", "\n", "\r", "\t", "--", "/*", "*/"]),
    max_size=10,
).map("".join)
_SEPARATORS = st.sampled_from(
    [
        "",
        " -- x;'\n",
        " -- x;'\r",
        " -- x;'\r\n",
        " /* x;' */",
        " /* /* ; */ '\r */",
        "\r",
    ]
)


def _literal(value: str, encoding: str) -> str:
    if encoding == "escape":
        return "E'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
    if encoding == "dollar" and (value + "$q$").find("$q$") == len(value):
        return f"$q${value}$q$"
    return "'" + value.replace("'", "''") + "'"


@pytest.fixture
def server_session(postgres_server: Any) -> Iterator[Connection]:
    with psycopg.connect(
        postgres_server.conninfo().reveal(), autocommit=True
    ) as connection:
        connection.execute("SET standard_conforming_strings = on")
        yield connection


@pytest.mark.postgres
@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    st.lists(
        st.tuples(
            _VALUES, st.sampled_from(["standard", "escape", "dollar"]), _SEPARATORS
        ),
        min_size=1,
        max_size=6,
    )
)
def test_the_splitters_literals_and_comments_agree_with_the_server(
    server_session: Connection, items: list[tuple[str, str, str]]
) -> None:
    """What this proves: for a SELECT list of generated literals, each
    followed by a generated comment (line comments ending in LF, CR or
    CRLF, nested block comments, all holding quotes and ';'), the splitter
    finds one statement whose literal tokens are exactly the literals
    written, in order, and the server evaluates the same text to exactly
    the values encoded. Both agree with the construction, so they agree
    with each other on where every literal and comment begins and ends. It
    does not prove agreement for forms the generator does not write."""
    literals = [_literal(value, encoding) for value, encoding, _ in items]
    text = "SELECT " + ", ".join(
        f"{literal}{separator}"
        for literal, (_, _, separator) in zip(literals, items, strict=True)
    )
    (statement,) = split_statements(text + ";")
    assert [t.text for t in statement.tokens if t.kind in ("string", "dollar")] == (
        literals
    )
    row = server_session.execute(text).fetchone()
    assert row == tuple(value for value, _, _ in items)


# --- The allowlist -------------------------------------------------------------------

ACCEPTED = {
    "identity": "CREATE TABLE cairn.t (a bigint GENERATED ALWAYS AS IDENTITY)",
    "like-operator": "CREATE TABLE cairn.t (a text CHECK (a LIKE 'x%'))",
    "quoted-schema": 'CREATE TABLE "cairn".t (a bigint)',
    "index-schema": "CREATE TABLE cairn_index.t (a bigint)",
    "references": "CREATE TABLE cairn.t (a bigint REFERENCES cairn.u (a))",
    "unique-index": "CREATE UNIQUE INDEX i ON cairn.t (a) WHERE a > 0",
    "function": "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql AS $$ SELECT 1 $$",
    "trigger": "CREATE TRIGGER x BEFORE UPDATE OF a ON cairn.t FOR EACH ROW "
    "WHEN (NEW.a IS DISTINCT FROM OLD.a) EXECUTE FUNCTION cairn.refuse('m')",
    "insert": "INSERT INTO cairn.instance_gate (singleton, epoch, run_id) "
    "VALUES (1, 0, NULL)",
    "insert-no-columns": "INSERT INTO cairn.store_marker VALUES (1, 0x43414952)",
    # The two function settings the baseline pins.
    "function-set": "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql "
    "SET search_path = pg_catalog, pg_temp SET standard_conforming_strings = on "
    "AS $$ SELECT 1 $$",
    "function-set-to": "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql "
    'SET "search_path" TO pg_catalog, pg_temp AS $$ SELECT 1 $$',
}

REFUSED = {
    # Task B2 Step 2.
    "drop": "DROP TABLE cairn.t",
    "grant": "GRANT SELECT ON cairn.t TO PUBLIC",
    "copy": "COPY cairn.t FROM PROGRAM 'true'",
    "do": "DO $$ BEGIN END $$",
    "call": "CALL cairn.p()",
    "set-role": "SET ROLE postgres",
    "create-extension": "CREATE EXTENSION vector",
    "alter-system": "ALTER SYSTEM SET work_mem = '1MB'",
    "begin": "BEGIN",
    "commit": "COMMIT",
    "alter-table": "ALTER TABLE cairn.t ADD COLUMN b bigint",
    "comment": "COMMENT ON TABLE cairn.t IS 'x'",
    # Round 1, answer 1.
    "schema-grant": "CREATE SCHEMA cairn GRANT SELECT ON TABLES TO PUBLIC",
    "schema-table": "CREATE SCHEMA cairn CREATE TABLE t (a bigint)",
    "schema-authorization": "CREATE SCHEMA cairn AUTHORIZATION cairn_owner",
    "schema-if-not-exists": "CREATE SCHEMA IF NOT EXISTS cairn",
    "schema-other": "CREATE SCHEMA public2",
    "table-public": "CREATE TABLE public.t (a bigint)",
    "table-unqualified": "CREATE TABLE t (a bigint)",
    "table-temp": "CREATE TEMP TABLE t (a bigint)",
    "table-unlogged": "CREATE UNLOGGED TABLE cairn.t (a bigint)",
    "table-inherits": "CREATE TABLE cairn.t (a bigint) INHERITS (cairn.u)",
    "table-partition": "CREATE TABLE cairn.t (a bigint) PARTITION BY RANGE (a)",
    "table-partition-of": "CREATE TABLE cairn.t PARTITION OF cairn.u DEFAULT",
    "table-tablespace": "CREATE TABLE cairn.t (a bigint) TABLESPACE pg_default",
    "table-if-not-exists": "CREATE TABLE IF NOT EXISTS cairn.t (a bigint)",
    "index-pg-catalog": "CREATE INDEX i ON pg_catalog.pg_class (relname)",
    "index-unqualified": "CREATE INDEX i ON t (a)",
    "index-concurrently": "CREATE INDEX CONCURRENTLY i ON cairn.t (a)",
    "index-concurrently-unnamed": "CREATE INDEX CONCURRENTLY ON cairn.t (a)",
    "index-unnamed": "CREATE INDEX ON cairn.t (a)",
    "index-tablespace": "CREATE INDEX i ON cairn.t (a) TABLESPACE pg_default",
    "trigger-other-table": "CREATE TRIGGER x BEFORE DELETE ON public.t "
    "FOR EACH ROW EXECUTE FUNCTION cairn.refuse('m')",
    "trigger-other-function": "CREATE TRIGGER x BEFORE DELETE ON cairn.t "
    "FOR EACH ROW EXECUTE FUNCTION public.f()",
    "trigger-unqualified-function": "CREATE TRIGGER x BEFORE DELETE ON cairn.t "
    "FOR EACH ROW EXECUTE FUNCTION f()",
    "trigger-procedure": "CREATE TRIGGER x BEFORE DELETE ON cairn.t "
    "FOR EACH ROW EXECUTE PROCEDURE cairn.refuse('m')",
    "trigger-or-replace": "CREATE OR REPLACE TRIGGER x BEFORE DELETE ON cairn.t "
    "FOR EACH ROW EXECUTE FUNCTION cairn.refuse('m')",
    "trigger-constraint": "CREATE CONSTRAINT TRIGGER x AFTER DELETE ON cairn.t "
    "FOR EACH ROW EXECUTE FUNCTION cairn.refuse('m')",
    "trigger-trailing": "CREATE TRIGGER x BEFORE DELETE ON cairn.t "
    "FOR EACH ROW EXECUTE FUNCTION cairn.refuse('m') x",
    "function-security-definer": "CREATE FUNCTION cairn.f() RETURNS int "
    "LANGUAGE sql SECURITY DEFINER AS $$ SELECT 1 $$",
    "function-language-c": "CREATE FUNCTION cairn.f() RETURNS int "
    "LANGUAGE c AS 'lib', 'f'",
    "function-no-language": "CREATE FUNCTION cairn.f() RETURNS int AS $$ SELECT 1 $$",
    "function-or-replace": "CREATE OR REPLACE FUNCTION cairn.f() RETURNS int "
    "LANGUAGE sql AS $$ SELECT 1 $$",
    "function-public": "CREATE FUNCTION public.f() RETURNS int "
    "LANGUAGE sql AS $$ SELECT 1 $$",
    # Any other function-level SET.
    "function-set-role": "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql "
    "SET role = postgres AS $$ SELECT 1 $$",
    "function-set-replication-role": "CREATE FUNCTION cairn.f() RETURNS int "
    "LANGUAGE sql SET session_replication_role = replica AS $$ SELECT 1 $$",
    "function-set-quoted-role": "CREATE FUNCTION cairn.f() RETURNS int "
    'LANGUAGE sql SET "role" TO postgres AS $$ SELECT 1 $$',
    "function-set-after-allowed": "CREATE FUNCTION cairn.f() RETURNS int "
    "LANGUAGE sql SET search_path = pg_catalog SET role = postgres "
    "AS $$ SELECT 1 $$",
    # A function-level SET of an allowed name with another value.
    "function-set-path-public": "CREATE FUNCTION cairn.f() RETURNS int "
    "LANGUAGE sql SET search_path = public AS $$ SELECT 1 $$",
    "function-set-path-short": "CREATE FUNCTION cairn.f() RETURNS int "
    "LANGUAGE sql SET search_path = pg_catalog AS $$ SELECT 1 $$",
    "function-set-path-longer": "CREATE FUNCTION cairn.f() RETURNS int "
    "LANGUAGE sql SET search_path = pg_catalog, pg_temp, public AS $$ SELECT 1 $$",
    "function-set-path-qualified": "CREATE FUNCTION cairn.f() RETURNS int "
    "LANGUAGE sql SET search_path = pg_catalog, pg_temp.x AS $$ SELECT 1 $$",
    "function-set-path-string": "CREATE FUNCTION cairn.f() RETURNS int "
    "LANGUAGE sql SET search_path = 'pg_catalog, pg_temp' AS $$ SELECT 1 $$",
    "function-set-path-from-current": "CREATE FUNCTION cairn.f() RETURNS int "
    "LANGUAGE sql SET search_path FROM CURRENT AS $$ SELECT 1 $$",
    "function-set-strings-off": "CREATE FUNCTION cairn.f() RETURNS int "
    "LANGUAGE sql SET standard_conforming_strings = off AS $$ SELECT 1 $$",
    "table-index-tablespace": "CREATE TABLE cairn.t (a bigint PRIMARY KEY "
    "USING INDEX TABLESPACE pg_default)",
    "table-unique-tablespace": "CREATE TABLE cairn.t (a bigint, "
    "UNIQUE (a) USING INDEX TABLESPACE pg_default)",
    "insert-select": "INSERT INTO cairn.store_marker SELECT 1, 0x43414952",
    "insert-subquery": "INSERT INTO cairn.store_marker VALUES ((SELECT 1), 2)",
    "insert-other-table": "INSERT INTO cairn.realms VALUES ('a', 'b')",
    "insert-on-conflict": "INSERT INTO cairn.store_marker VALUES (1, 2) "
    "ON CONFLICT DO NOTHING",
    "insert-returning": "INSERT INTO cairn.store_marker VALUES (1, 2) RETURNING *",
    # Round 2, answer 1.
    "table-as": "CREATE TABLE cairn.t AS SELECT 1",
    "table-columns-as": "CREATE TABLE cairn.t (a) AS SELECT 1",
    "references-public": "CREATE TABLE cairn.t (a bigint REFERENCES public.parent (a))",
    "references-unqualified": "CREATE TABLE cairn.t (a bigint REFERENCES parent (a))",
    "foreign-key-public": "CREATE TABLE cairn.t (a bigint, "
    "FOREIGN KEY (a) REFERENCES public.parent (a))",
    "like": "CREATE TABLE cairn.t (LIKE cairn.u)",
    "like-later": "CREATE TABLE cairn.t (a bigint, LIKE cairn.u INCLUDING ALL)",
}


def _tokens(text: str) -> Any:
    (statement,) = split_statements(text + ";")
    return statement.tokens


@pytest.mark.parametrize("text", ACCEPTED.values(), ids=ACCEPTED.keys())
def test_the_grammar_accepts_each_form(text: str) -> None:
    check_statement(_tokens(text))


@pytest.mark.parametrize("text", REFUSED.values(), ids=REFUSED.keys())
def test_the_grammar_refuses_what_is_outside_the_forms(text: str) -> None:
    _refused("forbidden_migration_sql", lambda: check_statement(_tokens(text)))


def test_the_baselines_projection_outbox_statement_is_accepted() -> None:
    (baseline,) = load_pg_migration_set().migrations
    (statement,) = [
        s
        for s in baseline.statements
        if [t.value for t in s.tokens[:5]]
        == ["create", "table", "cairn", ".", "projection_outbox"]
    ]
    assert "GENERATED ALWAYS AS IDENTITY" in statement.text
    check_statement(statement.tokens)


HIDDEN = {
    # A third statement after two allowed ones.
    "third": SCHEMAS_FIRST + "DROP SCHEMA public;\n",
    # With standard_conforming_strings on, '\' is a whole literal, so the
    # DROP is a statement of its own: a splitter that took the backslash as
    # an escape would see one INSERT.
    "backslash": SCHEMAS_FIRST
    + "INSERT INTO cairn.store_marker (singleton, marker) "
    + "VALUES (1, '\\'); DROP SCHEMA public; --');\n",
}


# The clauses the security review hid from the grammar, each behind a line
# comment ended by CR alone and behind a string literal the next line
# continues (in E'' mode, so that '\'' reads on as code).
CLAUSES = {
    "security-definer": (
        "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql "
        "SET search_path = pg_catalog, pg_temp",
        "SECURITY DEFINER",
        "AS $$ SELECT 1 $$",
    ),
    "set-role": (
        "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql "
        "SET search_path = pg_catalog, pg_temp",
        "SET role = postgres",
        "AS $$ SELECT 1 $$",
    ),
    "second-language": (
        "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql",
        "LANGUAGE internal",
        "AS 'int4in'",
    ),
    "references-public": (
        "CREATE TABLE cairn.t (a text DEFAULT 'x'",
        "REFERENCES public.parent (a)",
        ")",
    ),
    "inherits": (
        "CREATE TABLE cairn.t (a text DEFAULT 'x')",
        "INHERITS (public.p)",
        "",
    ),
    "authorization": ("CREATE SCHEMA cairn_index", "AUTHORIZATION cairn_app", ""),
    "on-conflict": (
        "INSERT INTO cairn.store_marker VALUES (1, 'x')",
        "ON CONFLICT DO NOTHING",
        "",
    ),
}
HIDDEN_BEHIND_CR = {
    f"cr-{key}": f"{head} -- x\r {clause}\n{tail};\n"
    for key, (head, clause, tail) in CLAUSES.items()
}
HIDDEN_BEHIND_CONTINUATION = {
    f"continued-{key}": f"{head} E'x'\n'\\'' {clause} --'\n{tail};\n"
    for key, (head, clause, tail) in CLAUSES.items()
}


def test_each_hidden_clause_is_refused_without_a_server() -> None:
    for text in (*HIDDEN_BEHIND_CR.values(), *HIDDEN_BEHIND_CONTINUATION.values()):
        with pytest.raises(PgMigrationError) as caught:
            for statement in split_statements(text):
                check_statement(statement.tokens)
        assert caught.value.code == "forbidden_migration_sql", text


@pytest.mark.postgres
@pytest.mark.parametrize(
    "text",
    [SCHEMAS_FIRST + f"{text};\n" for text in REFUSED.values()]
    + list(HIDDEN.values())
    + [SCHEMAS_FIRST + text for text in HIDDEN_BEHIND_CR.values()]
    + [SCHEMAS_FIRST + text for text in HIDDEN_BEHIND_CONTINUATION.values()],
    ids=[
        *REFUSED.keys(),
        *(f"hidden-{key}" for key in HIDDEN),
        *HIDDEN_BEHIND_CR,
        *HIDDEN_BEHIND_CONTINUATION,
    ],
)
def test_a_statement_outside_the_allowlist_is_refused_before_any_runs(
    tmp_path: Path, postgres_empty_database: PostgresDatabase, text: str
) -> None:
    root = _write_set(tmp_path / "set", text)
    _refused(
        "forbidden_migration_sql",
        lambda: pg_migration.migrate_catalogue(
            postgres_empty_database.owner.login(), INSTANCE_ID, _clock, root=root
        ),
    )
    # The two CREATE SCHEMA statements before it did not run either.
    _assert_empty(postgres_empty_database)


# --- The runner: applying -------------------------------------------------------------


def test_on_an_empty_database_the_owner_applies_and_a_second_run_is_current(
    postgres_empty_database: PostgresDatabase,
) -> None:
    login = postgres_empty_database.owner.login()
    result = pg_migration.migrate_catalogue(login, INSTANCE_ID, _clock)
    assert result == Created(version=1)
    entry = pg_catalogue.manifest()["baseline"][0]
    recorded = _recorded(postgres_empty_database)
    assert recorded == [(1, "baseline", bytes.fromhex(entry["sha256"]), APPLIED_AT)]
    digest = _digest(postgres_empty_database)
    assert digest == PINNED_DIGEST
    with _superuser(postgres_empty_database) as connection:
        owners = connection.execute(
            "SELECT DISTINCT pg_get_userbyid(c.relowner)::text FROM pg_class c "
            "WHERE c.relnamespace::regnamespace::text IN ('cairn', 'cairn_index')"
        ).fetchall()
        metadata = connection.execute(
            "SELECT * FROM cairn.catalogue_metadata"
        ).fetchall()
        (receipt,) = connection.execute(
            "SELECT * FROM cairn.store_activation"
        ).fetchall()
    assert owners == [("cairn_owner",)]
    assert metadata == [(1, "cairn.catalogue/v1", str(INSTANCE_ID), APPLIED_AT)]
    singleton, run_id, archive, created_at = receipt
    assert isinstance(run_id, str)
    parsed_run_id = UUID(run_id)
    assert parsed_run_id.version == 4 and str(parsed_run_id) == run_id
    assert (singleton, archive, created_at) == (1, None, APPLIED_AT)

    later = lambda: datetime(2027, 1, 1, tzinfo=UTC)  # noqa: E731
    assert pg_migration.migrate_catalogue(login, INSTANCE_ID, later) == Current(1)
    assert _recorded(postgres_empty_database) == recorded
    assert _digest(postgres_empty_database) == digest
    with _superuser(postgres_empty_database) as connection:
        assert connection.execute(
            "SELECT * FROM cairn.store_activation"
        ).fetchall() == [receipt]


def test_apply_baseline_writes_no_instance_and_a_second_run_is_current(
    postgres_empty_database: PostgresDatabase,
) -> None:
    login = postgres_empty_database.owner.login()
    assert apply_baseline(login, _clock) == Created(version=1)
    assert apply_baseline(login, _clock) == Current(version=1)
    with _superuser(postgres_empty_database) as connection:
        for table in ("catalogue_metadata", "audit_heads", "store_activation"):
            query = sql.SQL("SELECT count(*) FROM cairn.{}").format(
                sql.Identifier(table)
            )
            assert connection.execute(query).fetchone() == (0,)
    assert len(_recorded(postgres_empty_database)) == 1


def test_a_naive_clock_is_refused_before_connecting(
    postgres_empty_database: PostgresDatabase,
) -> None:
    _refused(
        "invalid_clock",
        lambda: apply_baseline(
            postgres_empty_database.owner.login(), lambda: datetime(2026, 1, 1)
        ),
    )
    _assert_empty(postgres_empty_database)


def _sqlite_rows(tmp_path: Path) -> dict[str, list[dict[str, Any]]]:
    data = tmp_path / "sqlite"
    data.mkdir()
    config = CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=INSTANCE_ID,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=data, credentials=data / "credentials"),
    )
    migrate_catalogue(config, _clock)
    connection = sqlite3.connect(
        f"{(data / CATALOGUE_FILENAME).as_uri()}?mode=ro", uri=True
    )
    try:
        return {
            table: [
                dict(zip([c[0] for c in cursor.description], row, strict=True))
                for row in cursor.fetchall()
            ]
            for table in ("catalogue_metadata", "audit_heads", "schema_migrations")
            for cursor in [connection.execute(f"SELECT * FROM {table} ORDER BY 1")]
        }
    finally:
        connection.close()


def _postgres_rows(database: PostgresDatabase) -> dict[str, list[dict[str, Any]]]:
    with _superuser(database) as connection:
        rows = {}
        for table in (
            "catalogue_metadata",
            "audit_heads",
            "schema_migrations",
            "store_activation",
        ):
            cursor = connection.execute(
                sql.SQL("SELECT * FROM cairn.{} ORDER BY 1").format(
                    sql.Identifier(table)
                )
            )
            assert cursor.description is not None
            names = [column.name for column in cursor.description]
            rows[table] = [dict(zip(names, row, strict=True)) for row in cursor]
        return rows


def _assert_rows_equal_sqlites(
    lite: dict[str, list[dict[str, Any]]], postgres: dict[str, list[dict[str, Any]]]
) -> None:
    for table in ("catalogue_metadata", "audit_heads"):
        assert lite[table] and postgres[table], table
        assert len(lite[table]) == len(postgres[table]), table
        for sqlite_row, postgres_row in zip(lite[table], postgres[table], strict=True):
            assert list(sqlite_row) == list(postgres_row), table
            for column, value in sqlite_row.items():
                assert postgres_row[column] == value, (table, column)
    # schema_migrations keeps its columns' meaning: the same names, the
    # applied time from the same clock, and the digest of the bytes applied.
    (recorded,) = postgres["schema_migrations"]
    assert list(recorded) == list(lite["schema_migrations"][0])
    assert {row["applied_at"] for row in lite["schema_migrations"]} == {
        recorded["applied_at"]
    }
    data = (PACKAGED / "0001_baseline.sql").read_bytes()
    assert recorded["sql_sha256"] == hashlib.sha256(data).digest()


def test_the_instance_rows_equal_sqlites_for_the_same_identity_and_clock(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    lite = _sqlite_rows(tmp_path)
    pg_migration.migrate_catalogue(
        postgres_empty_database.owner.login(), INSTANCE_ID, _clock
    )
    _assert_rows_equal_sqlites(lite, _postgres_rows(postgres_empty_database))


def test_a_clone_is_initialised_with_its_own_identity_and_clock(
    tmp_path: Path, postgres_database: PostgresDatabase
) -> None:
    login = postgres_database.owner.login()
    before = _postgres_rows(postgres_database)
    assert before["catalogue_metadata"] == [] and before["audit_heads"] == []
    assert before["store_activation"] == []
    assert initialise_instance(login, INSTANCE_ID, NOW) == Current(version=1)
    after = _postgres_rows(postgres_database)
    lite = _sqlite_rows(tmp_path)
    for table in ("catalogue_metadata", "audit_heads"):
        assert after[table] == lite[table], table
    (receipt,) = after["store_activation"]
    assert receipt["archive_sha256"] is None
    assert receipt["created_at"] == APPLIED_AT
    # The same identity again changes nothing; another is refused.
    assert initialise_instance(login, INSTANCE_ID, NOW) == Current(version=1)
    _refused(
        "instance_mismatch",
        lambda: initialise_instance(login, OTHER_INSTANCE, NOW),
    )
    assert _postgres_rows(postgres_database) == after


def test_an_initialisation_that_rolls_back_leaves_no_receipt_or_instance(
    postgres_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _postgres_rows(postgres_database)

    def abort(connection: Connection) -> None:
        for table in ("catalogue_metadata", "audit_heads", "store_activation"):
            query = sql.SQL("SELECT count(*) FROM cairn.{}").format(
                sql.Identifier(table)
            )
            assert connection.execute(query).fetchone() == (1,)
        raise PgMigrationError("migration_failed")

    monkeypatch.setattr(pg_migration, "_before_commit", abort)
    _refused(
        "migration_failed",
        lambda: initialise_instance(postgres_database.owner.login(), INSTANCE_ID, NOW),
    )
    assert _postgres_rows(postgres_database) == before


def test_initialising_needs_the_baseline(
    postgres_empty_database: PostgresDatabase,
) -> None:
    _refused(
        "catalogue_not_migrated",
        lambda: initialise_instance(
            postgres_empty_database.owner.login(), INSTANCE_ID, NOW
        ),
    )
    _assert_empty(postgres_empty_database)


def test_a_last_statement_that_fails_leaves_nothing_behind(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    root = _write_set(
        tmp_path / "set",
        SCHEMAS_FIRST
        + "CREATE TABLE cairn.t (a bigint);\n"
        + "INSERT INTO cairn.store_marker (singleton, marker) VALUES (1, 2);\n",
    )
    error = _refused(
        "migration_execution_failed",
        lambda: pg_migration.migrate_catalogue(
            postgres_empty_database.owner.login(), INSTANCE_ID, _clock, root=root
        ),
    )
    assert isinstance(error.__cause__, psycopg.errors.UndefinedTable)
    _assert_empty(postgres_empty_database)


def test_the_server_refuses_a_text_holding_two_commands_in_the_pipeline(
    postgres_empty_database: PostgresDatabase,
) -> None:
    """The runner sends its statements in a pipeline, so with the extended
    protocol: a splitter that merged two statements could not run both."""
    with psycopg.connect(
        postgres_empty_database.owner.conninfo().reveal()
    ) as connection:
        with pytest.raises(psycopg.errors.SyntaxError):
            with connection.pipeline():
                connection.execute("SELECT 1; SELECT 2")


# --- The hash cases ---------------------------------------------------------------


def test_baseline_bytes_that_differ_from_the_manifest_are_refused(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    root = tmp_path / "set"
    shutil.copytree(PACKAGED, root, ignore=shutil.ignore_patterns("__*"))
    baseline = root / "0001_baseline.sql"
    baseline.write_bytes(baseline.read_bytes().replace(b"\\.", b".", 1))
    _refused(
        "migration_digest_mismatch",
        lambda: pg_migration.migrate_catalogue(
            postgres_empty_database.owner.login(), INSTANCE_ID, _clock, root=root
        ),
    )
    _assert_empty(postgres_empty_database)


def test_a_recorded_hash_that_differs_is_refused_and_says_to_recreate(
    tmp_path: Path, postgres_database: PostgresDatabase
) -> None:
    """The clone records the packaged baseline; this set's baseline differs
    by one trailing comment, and its manifest matches it."""
    data = (PACKAGED / "0001_baseline.sql").read_bytes() + b"-- amended\n"
    root = _write_set(tmp_path / "set", data, definition=PINNED_DIGEST)
    before = (_digest(postgres_database), _recorded(postgres_database))
    error = _refused(
        "catalogue_history_mismatch",
        lambda: pg_migration.migrate_catalogue(
            postgres_database.owner.login(), INSTANCE_ID, _clock, root=root
        ),
    )
    assert "recreate the database" in str(error)
    assert (_digest(postgres_database), _recorded(postgres_database)) == before


# --- The preflight ------------------------------------------------------------------


@pytest.mark.parametrize("postgres_empty_database", ["granted", "owner"], indirect=True)
def test_the_owner_role_applies_with_create_granted_or_as_the_database_owner(
    postgres_empty_database: PostgresDatabase,
) -> None:
    login = postgres_empty_database.owner.login()
    assert pg_migration.migrate_catalogue(login, INSTANCE_ID, _clock) == Created(1)
    assert _digest(postgres_empty_database) == PINNED_DIGEST


@pytest.mark.parametrize("postgres_empty_database", ["no_create"], indirect=True)
def test_connect_without_create_is_refused(
    postgres_empty_database: PostgresDatabase,
) -> None:
    _refused(
        "database_create_missing",
        lambda: pg_migration.migrate_catalogue(
            postgres_empty_database.owner.login(), INSTANCE_ID, _clock
        ),
    )
    _assert_empty(postgres_empty_database)


def test_the_bootstrap_superuser_is_refused(
    postgres_empty_database: PostgresDatabase,
) -> None:
    _refused(
        "migration_role_is_superuser",
        lambda: pg_migration.migrate_catalogue(
            postgres_empty_database.login(), INSTANCE_ID, _clock
        ),
    )
    _assert_empty(postgres_empty_database)


@pytest.fixture
def scratch_login(postgres_empty_database: PostgresDatabase) -> Iterator[PgLogin]:
    """A login role made for this test, with CONNECT and CREATE on this
    test's database and nothing else; its login is returned, the password
    kept out of its repr."""
    role = f"cairn_test_scratch_{uuid.uuid4().hex[:12]}"
    password = uuid.uuid4().hex
    with _superuser(postgres_empty_database) as admin:
        verifier = admin.pgconn.encrypt_password(
            password.encode(), role.encode(), b"scram-sha-256"
        )
        created = False
        try:
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(verifier.decode())
                )
            )
            created = True
            admin.execute(
                sql.SQL("GRANT CONNECT, CREATE ON DATABASE {} TO {}").format(
                    sql.Identifier(postgres_empty_database.dbname), sql.Identifier(role)
                )
            )
            yield dataclasses.replace(
                postgres_empty_database.login(), user=role, password=Secret(password)
            )
        finally:
            if created:
                admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


# --- The runner's owner preflight (plan slice 4, PR D, Step 4) ---------------------


def _owned_by(root: Path, owner: str) -> Path:
    """A migration set whose manifest names ``owner`` as the owner role,
    for a scratch login standing for cairn_owner: no real role changes."""
    _write_set(root, SCHEMAS_FIRST)
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["roles"] = {**ROLES, "owner": owner}
    (root / "manifest.json").write_text(json.dumps(manifest))
    return root


@pytest.mark.parametrize(
    "attribute", ["CREATEROLE", "CREATEDB", "REPLICATION", "BYPASSRLS"]
)
def test_an_owner_role_with_an_elevated_attribute_is_refused_first(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    scratch_login: PgLogin,
    attribute: str,
) -> None:
    root = _owned_by(tmp_path / "set", scratch_login.user)
    with _superuser(postgres_empty_database) as admin:
        admin.execute(
            sql.SQL("ALTER ROLE {} {}").format(
                sql.Identifier(scratch_login.user), sql.SQL(attribute)
            )
        )
    _refused(
        "migration_owner_invalid",
        lambda: pg_migration.apply_baseline(scratch_login, _clock, root=root),
    )
    _assert_empty(postgres_empty_database)


@pytest.mark.parametrize("direction", ["member", "group"])
def test_an_owner_role_in_a_membership_is_refused_first(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    scratch_login: PgLogin,
    direction: str,
) -> None:
    root = _owned_by(tmp_path / "set", scratch_login.user)
    other = f"cairn_test_member_{uuid.uuid4().hex[:12]}"
    with _superuser(postgres_empty_database) as admin:
        admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(other)))
        try:
            group, member = (
                (other, scratch_login.user)
                if direction == "member"
                else (scratch_login.user, other)
            )
            admin.execute(
                sql.SQL("GRANT {} TO {}").format(
                    sql.Identifier(group), sql.Identifier(member)
                )
            )
            _refused(
                "migration_owner_invalid",
                lambda: pg_migration.apply_baseline(scratch_login, _clock, root=root),
            )
        finally:
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(other)))
    _assert_empty(postgres_empty_database)


def test_the_scratch_owner_passes_the_preflight_untouched(
    tmp_path: Path, postgres_empty_database: PostgresDatabase, scratch_login: PgLogin
) -> None:
    """The two tests above can fail: without the fault the same set gets
    past the owner preflight and applies, refused only at the definition
    digest it pins (UNPINNED)."""
    root = _owned_by(tmp_path / "set", scratch_login.user)
    _refused(
        "definition_digest_mismatch",
        lambda: pg_migration.apply_baseline(scratch_login, _clock, root=root),
    )


def test_a_cairn_schema_another_role_owns_is_migration_owner_invalid(
    postgres_database: PostgresDatabase,
) -> None:
    role = f"cairn_test_owner_{uuid.uuid4().hex[:12]}"
    created = False
    try:
        with _superuser(postgres_database) as admin:
            admin.execute(
                sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role))
            )
            created = True
            admin.execute(
                sql.SQL("ALTER SCHEMA cairn OWNER TO {}").format(sql.Identifier(role))
            )
        _refused(
            "migration_owner_invalid",
            lambda: pg_migration.migrate_catalogue(
                postgres_database.owner.login(), INSTANCE_ID, _clock
            ),
        )
    finally:
        if created:
            _drop_role(postgres_database, role)


def test_another_role_with_create_is_refused(
    postgres_empty_database: PostgresDatabase, scratch_login: PgLogin
) -> None:
    with psycopg.connect(**scratch_login.keywords()) as probe:
        assert probe.execute(
            "SELECT session_user::text, has_database_privilege("
            "current_database(), 'CREATE')"
        ).fetchone() == (probe.info.user, True)
    _refused(
        "migration_role_mismatch",
        lambda: pg_migration.migrate_catalogue(scratch_login, INSTANCE_ID, _clock),
    )
    _assert_empty(postgres_empty_database)


@pytest.mark.parametrize(
    "postgres_empty_database", [EmptyDatabase(encoding="SQL_ASCII")], indirect=True
)
def test_a_database_that_is_not_utf8_is_refused(
    postgres_empty_database: PostgresDatabase,
) -> None:
    with _superuser(postgres_empty_database) as connection:
        # psycopg returns text from a SQL_ASCII database as bytes.
        assert connection.execute("SHOW server_encoding").fetchone() == (b"SQL_ASCII",)
    _refused(
        "server_encoding_not_utf8",
        lambda: pg_migration.migrate_catalogue(
            postgres_empty_database.owner.login(), INSTANCE_ID, _clock
        ),
    )
    _assert_empty(postgres_empty_database)


def test_a_session_with_a_temporary_schema_is_refused(
    postgres_empty_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner opens its own fresh session, which has no temporary
    schema. The seam gives that session one, as a caller's session could
    hold, and the current_schemas check refuses it."""
    with _superuser(postgres_empty_database) as admin:
        admin.execute(
            sql.SQL("GRANT TEMPORARY ON DATABASE {} TO cairn_owner").format(
                sql.Identifier(postgres_empty_database.dbname)
            )
        )

    def temporary(connection: Connection) -> None:
        connection.execute("CREATE TEMP TABLE held (a bigint)")

    monkeypatch.setattr(pg_migration, "_session_opened", temporary)
    _refused(
        "search_path_unsafe",
        lambda: pg_migration.migrate_catalogue(
            postgres_empty_database.owner.login(), INSTANCE_ID, _clock
        ),
    )
    _assert_empty(postgres_empty_database)


def test_adverse_role_defaults_in_the_database_do_not_reach_the_baseline(
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adverse per-database defaults include a type named text ahead of pg_catalog."""
    database = sql.Identifier(postgres_empty_database.dbname)
    settings = {
        "standard_conforming_strings": ("off", "on"),
        "check_function_bodies": ("off", "on"),
        "default_tablespace": ("pg_global", ""),
        "default_table_access_method": ("cairn_test_heap", "heap"),
        "default_toast_compression": ("lz4", "pglz"),
        "transform_null_equals": ("on", "off"),
        "DateStyle": ("German, DMY", "ISO, MDY"),
        "IntervalStyle": ("iso_8601", "postgres"),
        "TimeZone": ("Europe/Zurich", "UTC"),
    }
    with _superuser(postgres_empty_database) as admin:
        admin.execute("CREATE SCHEMA shadow")
        admin.execute("CREATE TABLE shadow.text (a bigint)")
        admin.execute("GRANT USAGE ON SCHEMA shadow TO cairn_owner")
        admin.execute(
            "CREATE ACCESS METHOD cairn_test_heap TYPE TABLE HANDLER heap_tableam_handler"
        )
        for setting, (stored, _) in settings.items():
            admin.execute(
                sql.SQL("ALTER ROLE cairn_owner IN DATABASE {} SET {} = {}").format(
                    database, sql.Identifier(setting), sql.Literal(stored)
                )
            )
        admin.execute(
            sql.SQL(
                "ALTER ROLE cairn_owner IN DATABASE {} SET search_path = shadow, pg_catalog"
            ).format(database)
        )
    login = postgres_empty_database.owner.login()
    with psycopg.connect(**login.keywords()) as probe:
        # An ordinary owner session resolves text through the shadow schema.
        assert probe.execute(
            "SELECT to_regtype('text')::oid = 'shadow.text'::regtype::oid"
        ).fetchone() == (True,)
        for setting, (stored, _) in settings.items():
            assert probe.execute(
                "SELECT pg_catalog.current_setting(%s)", (setting,)
            ).fetchone() == (stored,), setting

    def observe(connection: Connection) -> None:
        for setting, (_, pinned) in settings.items():
            assert connection.execute(
                "SELECT pg_catalog.current_setting(%s)", (setting,)
            ).fetchone() == (pinned,), setting

    monkeypatch.setattr(pg_migration, "_before_commit", observe)
    assert pg_migration.migrate_catalogue(login, INSTANCE_ID, _clock) == Created(1)
    assert _digest(postgres_empty_database) == PINNED_DIGEST


# --- The server's confirmation -------------------------------------------------------


CONFIRMATION = {
    "foreign-key": SCHEMAS_FIRST
    + "CREATE TABLE cairn.child (a bigint REFERENCES public.parent (a));\n",
    "trigger": SCHEMAS_FIRST
    + "CREATE TABLE cairn.t (a bigint);\n"
    + "CREATE TRIGGER x BEFORE DELETE ON cairn.t "
    + "FOR EACH ROW EXECUTE FUNCTION outside.outside();\n",
}
# A schema of its own for what the confirmation cases plant: since slice 6,
# public holds pgvector, and a function beside it is extension_invalid.
_OUTSIDE = "CREATE SCHEMA outside; GRANT USAGE ON SCHEMA outside TO PUBLIC"


@pytest.mark.parametrize("text", CONFIRMATION.values(), ids=CONFIRMATION.keys())
def test_the_server_confirms_keys_and_triggers_stay_inside(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
) -> None:
    triggers = (
        "SELECT count(*) FROM pg_trigger WHERE tgrelid = 'public.parent'::regclass"
    )
    with _superuser(postgres_empty_database) as admin:
        admin.execute("CREATE TABLE public.parent (a bigint PRIMARY KEY)")
        admin.execute("GRANT REFERENCES ON public.parent TO cairn_owner")
        admin.execute(_OUTSIDE)
        admin.execute(
            "CREATE FUNCTION outside.outside() RETURNS trigger LANGUAGE plpgsql "
            "AS $$ BEGIN RETURN OLD; END $$"
        )
        assert admin.execute(triggers).fetchone() == (0,)
    root = _write_set(tmp_path / "set", text)
    login = postgres_empty_database.owner.login()
    # The grammar refuses it first.
    _refused(
        "forbidden_migration_sql",
        lambda: pg_migration.migrate_catalogue(login, INSTANCE_ID, _clock, root=root),
    )
    monkeypatch.setattr(pg_migration, "_check_grammar", lambda statements: None)
    _refused(
        "migration_leaves_schemas",
        lambda: pg_migration.migrate_catalogue(login, INSTANCE_ID, _clock, root=root),
    )
    assert _contents(postgres_empty_database) == (
        ["outside"],
        ["parent", "parent_pkey"],
    )
    with _superuser(postgres_empty_database) as admin:
        assert admin.execute(triggers).fetchone() == (0,)


# --- Two runners -------------------------------------------------------------------


@pytest.mark.parametrize("isolation", [None, "repeatable read", "serializable"])
def test_two_runners_serialise_on_the_advisory_lock(
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    isolation: str | None,
) -> None:
    """The first holds its transaction open before committing; the second
    is seen waiting on the runner's advisory lock, then reports Current.
    With a role default of a stricter isolation the second would read the
    snapshot it took before the wait; the runner begins READ COMMITTED."""
    if isolation is not None:
        _role_setting(
            postgres_empty_database, "default_transaction_isolation", isolation
        )
    inside, release = threading.Event(), threading.Event()
    first = threading.Lock()

    def hold(connection: Connection) -> None:
        if first.acquire(blocking=False):
            inside.set()
            # Set by the finally below, however the test ends.
            release.wait()

    monkeypatch.setattr(pg_migration, "_before_commit", hold)
    login = postgres_empty_database.owner.login()
    results: dict[str, Any] = {}

    def run(name: str) -> None:
        try:
            results[name] = pg_migration.migrate_catalogue(login, INSTANCE_ID, _clock)
        except BaseException as error:  # noqa: BLE001 - reported below
            results[name] = error

    threads = {name: threading.Thread(target=run, args=(name,)) for name in "ab"}
    # By the simple protocol, the key written in.
    waiting = (
        "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
        "WHERE l.locktype = 'advisory' AND NOT l.granted "
        f"AND l.objid::bigint = {int(pg_migration.MIGRATION_LOCK)} "
        "AND a.datname = current_database()"
    )
    try:
        threads["a"].start()
        _until(inside.is_set, threads["a"], results, "the first runner never held")
        threads["b"].start()
        # Each connection attempt and read is bounded on the client: a
        # stalled server fails the observer, so the finally below always
        # runs and lets the first runner go.
        with served.probing(postgres_empty_database, "observer") as observer:
            _until(
                lambda: served.probe(observer, waiting, "observer") == b"1",
                threads["b"],
                results,
                "the second runner never waited",
            )
    finally:
        release.set()
        for thread in threads.values():
            if thread.ident is not None:
                thread.join(60)
    assert results == {"a": Created(version=1), "b": Current(version=1)}
    assert len(_recorded(postgres_empty_database)) == 1


def _until(
    condition: Callable[[], bool],
    runner: threading.Thread,
    results: dict[str, Any],
    failure: str,
) -> None:
    """Returns once ``condition`` holds. A runner that ends first fails at
    once with every outcome so far, its own refusal included, rather than
    leaving the wait to run out with nothing to show for it."""
    deadline = time.monotonic() + 30
    while not condition():
        assert runner.is_alive(), f"{failure}: it ended with {results!r}"
        assert time.monotonic() < deadline, failure
        time.sleep(0.02)


def _role_setting(database: PostgresDatabase, name: str, value: str) -> None:
    """``ALTER ROLE cairn_owner IN DATABASE <db> SET <name> = <value>``."""
    with _superuser(database) as admin:
        admin.execute(
            sql.SQL("ALTER ROLE cairn_owner IN DATABASE {} SET {} = {}").format(
                sql.Identifier(database.dbname),
                sql.Identifier(name),
                sql.Literal(value),
            )
        )


# --- The session, the lock and the error boundary ----------------------------------


def test_a_replica_replication_role_is_refused(
    postgres_empty_database: PostgresDatabase,
) -> None:
    """With session_replication_role = replica no ordinary trigger fires,
    the baseline's immutability triggers among them."""
    _role_setting(postgres_empty_database, "session_replication_role", "replica")
    with psycopg.connect(postgres_empty_database.owner.conninfo().reveal()) as probe:
        assert probe.execute("SHOW session_replication_role").fetchone() == ("replica",)
    error = _refused(
        "session_settings_unsafe",
        lambda: pg_migration.migrate_catalogue(
            postgres_empty_database.owner.login(), INSTANCE_ID, _clock
        ),
    )
    assert error.detail == "session_replication_role"
    _assert_empty(postgres_empty_database)


@pytest.mark.parametrize(
    ("table", "cause"),
    [
        (None, psycopg.errors.UndefinedTable),
        ("(version bigint)", psycopg.errors.UndefinedColumn),
    ],
    ids=["no-schema-migrations", "incompatible-schema-migrations"],
)
def test_a_runner_owned_insert_that_fails_is_a_closed_refusal(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    table: str | None,
    cause: type[Exception],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The set passes the grammar, every confirmation and the definition
    digest (pinned: the runner's own INSERT into schema_migrations follows
    the digest comparison), and then that INSERT fails."""
    text = SCHEMAS_FIRST + "CREATE TABLE cairn.store_marker (singleton bigint);\n"
    if table is not None:
        text += f"CREATE TABLE cairn.schema_migrations {table};\n"
    root = _write_set(tmp_path / "set", text)
    _pin_definition(root, postgres_empty_database, monkeypatch)
    error = _refused(
        "migration_failed",
        lambda: pg_migration.migrate_catalogue(
            postgres_empty_database.owner.login(), INSTANCE_ID, _clock, root=root
        ),
    )
    assert isinstance(error.__cause__, cause)
    _assert_empty(postgres_empty_database)


def test_a_connection_lost_during_commit_is_an_unknown_outcome(
    postgres_empty_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    def kill(connection: Connection) -> None:
        with _superuser(postgres_empty_database) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(%s)", (connection.info.backend_pid,)
            )

    monkeypatch.setattr(pg_migration, "_before_commit", kill)
    error = _refused(
        "migration_outcome_unknown",
        lambda: pg_migration.migrate_catalogue(
            postgres_empty_database.owner.login(), INSTANCE_ID, _clock
        ),
    )
    assert "unknown" in str(error)
    assert "rolled back" not in str(error)
    assert isinstance(error.__cause__, psycopg.OperationalError)


def test_a_runner_waits_on_the_lock_for_a_bounded_time(
    postgres_empty_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg_migration, "LOCK_TIMEOUT", "300ms")
    with _superuser(postgres_empty_database) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (pg_migration.MIGRATION_LOCK,))
        started = time.monotonic()
        _refused(
            "migration_lock_timeout",
            lambda: pg_migration.migrate_catalogue(
                postgres_empty_database.owner.login(), INSTANCE_ID, _clock
            ),
        )
        assert time.monotonic() - started < 10
    _assert_empty(postgres_empty_database)


# --- The definition digest and Current ----------------------------------------------


def _pin_definition(
    root: Path, database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> str:
    """Pins, in ``root``'s manifest, the definition digest the set builds:
    a first run on ``database`` with the digest comparison replaced by one
    that records the live digest and rolls the run back, so ``database`` is
    left as it was."""
    seen: list[str] = []

    class Recorded(Exception):
        pass

    def record(connection: Connection, migration_set: Any, applied: bool) -> None:
        seen.append(definition_digest(connection))
        raise Recorded

    with monkeypatch.context() as patch:
        patch.setattr(pg_migration, "_check_definition", record)
        with pytest.raises(Recorded):
            pg_migration.apply_baseline(database.owner.login(), _clock, root=root)
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["definition_digest"] = seen[0]
    (root / "manifest.json").write_text(json.dumps(manifest))
    return seen[0]


# The least a baseline holds: the history, and the gate row, which the
# runner locks on a catalogue that exists.
SMALL_SET = (
    SCHEMAS_FIRST
    + "CREATE TABLE cairn.schema_migrations (version bigint PRIMARY KEY, "
    + "name text, sql_sha256 bytea, applied_at text);\n"
    + "CREATE TABLE cairn.instance_gate (singleton bigint PRIMARY KEY, "
    + "epoch bigint, run_id text);\n"
    + "INSERT INTO cairn.instance_gate (singleton, epoch, run_id) "
    + "VALUES (1, 0, NULL);\n"
)


def test_a_set_is_created_only_with_its_own_definition_pinned(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _write_set(tmp_path / "set", SMALL_SET)
    login = postgres_empty_database.owner.login()
    _refused(
        "definition_digest_mismatch",
        lambda: pg_migration.apply_baseline(login, _clock, root=root),
    )
    _assert_empty(postgres_empty_database)
    pinned = _pin_definition(root, postgres_empty_database, monkeypatch)
    _assert_empty(postgres_empty_database)
    assert pinned not in (UNPINNED, PINNED_DIGEST)
    assert pg_migration.apply_baseline(login, _clock, root=root) == Created(1)
    assert pg_migration.apply_baseline(login, _clock, root=root) == Current(1)
    assert _digest(postgres_empty_database) == pinned


def test_the_packaged_baseline_with_a_wrong_pinned_digest_is_refused(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    """The hashes match the packaged bytes; only the pinned definition
    digest is wrong, so everything but the last confirmation passes."""
    root = tmp_path / "set"
    shutil.copytree(PACKAGED, root, ignore=shutil.ignore_patterns("__*"))
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["definition_digest"] = "f" * 64
    (root / "manifest.json").write_text(json.dumps(manifest))
    _refused(
        "definition_digest_mismatch",
        lambda: pg_migration.migrate_catalogue(
            postgres_empty_database.owner.login(), INSTANCE_ID, _clock, root=root
        ),
    )
    _assert_empty(postgres_empty_database)


def _drop_index_schema(admin: Connection) -> None:
    admin.execute("DROP SCHEMA cairn_index CASCADE")


def _drop_trigger(admin: Connection) -> None:
    admin.execute("DROP TRIGGER trg_assertions_no_update ON cairn.assertions")


def _add_column(admin: Connection) -> None:
    admin.execute("ALTER TABLE cairn.realms ADD COLUMN extra text")


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (_drop_index_schema, "catalogue_incomplete"),
        (_drop_trigger, "catalogue_definition_mismatch"),
        (_add_column, "catalogue_definition_mismatch"),
    ],
    ids=["dropped-cairn-index", "dropped-trigger", "added-column"],
)
def test_current_needs_both_schemas_the_history_and_the_pinned_definition(
    postgres_database: PostgresDatabase, change: Any, code: str
) -> None:
    with _superuser(postgres_database) as admin:
        change(admin)
    before = (_contents(postgres_database), _digest(postgres_database))
    error = _refused(
        code,
        lambda: pg_migration.migrate_catalogue(
            postgres_database.owner.login(), INSTANCE_ID, _clock
        ),
    )
    assert "recreate the database" in str(error)
    assert (_contents(postgres_database), _digest(postgres_database)) == before
    with _superuser(postgres_database) as admin:
        rows = admin.execute("SELECT count(*) FROM cairn.catalogue_metadata")
        assert rows.fetchone() == (0,)


# --- What the grammar does not bound ------------------------------------------------

HEAD = (
    SCHEMAS_FIRST
    + "CREATE TABLE cairn.schema_migrations (version bigint, name text, "
    + "sql_sha256 bytea, applied_at text);\n"
    + "CREATE TABLE cairn.store_marker (singleton bigint, marker bigint);\n"
)


def _fired(body: str) -> str:
    """A set whose allowed INSERT fires a trigger running ``body``."""
    return HEAD + (
        "CREATE FUNCTION cairn.f() RETURNS trigger LANGUAGE plpgsql "
        "SET search_path = pg_catalog, pg_temp "
        f"AS $$ BEGIN {body} RETURN NEW; END $$;\n"
        "CREATE TRIGGER t BEFORE INSERT ON cairn.store_marker FOR EACH ROW "
        "EXECUTE FUNCTION cairn.f();\n"
        "INSERT INTO cairn.store_marker VALUES (1, 2);\n"
    )


def _default_acls(database: PostgresDatabase) -> list[tuple[Any, ...]]:
    with _superuser(database) as admin:
        return admin.execute("SELECT defaclacl::text FROM pg_default_acl").fetchall()


def _large_objects(database: PostgresDatabase) -> int:
    with _superuser(database) as admin:
        row = admin.execute("SELECT count(*) FROM pg_largeobject_metadata").fetchone()
        assert row is not None
        return int(row[0])


def _role_settings(database: PostgresDatabase) -> list[tuple[Any, ...]]:
    with _superuser(database) as admin:
        return admin.execute(
            # This database's and every database's: other workers set the
            # role's settings in their own databases at any moment.
            "SELECT setconfig::text FROM pg_db_role_setting "
            "WHERE setrole = 'cairn_owner'::regrole AND setdatabase IN "
            "(0, (SELECT oid FROM pg_database WHERE datname = current_database()))"
        ).fetchall()


DO_UNDER_ANOTHER_NAME = (
    "EXECUTE 'CREATE SCHEMA outside_probe'; "
    "EXECUTE 'CREATE FUNCTION outside_probe.g() RETURNS int LANGUAGE sql "
    "SECURITY DEFINER AS ''SELECT 1'''; "
    "EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE cairn_owner "
    "GRANT ALL ON TABLES TO PUBLIC'; "
    "PERFORM pg_catalog.set_config('standard_conforming_strings', 'off', true);"
)


def test_a_do_under_another_name_is_refused_by_the_ownership_confirmation(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    """The security review's case: a function body, fired by a trigger on
    the allowed INSERT, creates a schema, a SECURITY DEFINER function in it
    and a default ACL. The grammar passes it; the third confirmation, of
    what the owner role owns outside the two schemas, refuses it."""
    text = _fired(DO_UNDER_ANOTHER_NAME)
    for statement in split_statements(text):
        check_statement(statement.tokens)
    root = _write_set(tmp_path / "set", text)
    error = _refused(
        "migration_leaves_schemas",
        lambda: pg_migration.apply_baseline(
            postgres_empty_database.owner.login(), _clock, root=root
        ),
    )
    assert error.detail == "owned object"
    _assert_empty(postgres_empty_database)
    assert _default_acls(postgres_empty_database) == []


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        (
            "EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE cairn_owner "
            "GRANT ALL ON TABLES TO PUBLIC';",
            # pg_shdepend records a default ACL's role as its owner.
            "owned object",
        ),
        ("EXECUTE 'ALTER ROLE cairn_owner SET work_mem = ''1MB''';", "shared state"),
        ("PERFORM pg_catalog.lo_create(0);", "owned object"),
    ],
    ids=["default-acl", "role-setting", "large-object"],
)
def test_a_body_that_changes_state_outside_the_schemas_is_refused(
    tmp_path: Path, postgres_empty_database: PostgresDatabase, body: str, detail: str
) -> None:
    root = _write_set(tmp_path / "set", _fired(body))
    error = _refused(
        "migration_leaves_schemas",
        lambda: pg_migration.apply_baseline(
            postgres_empty_database.owner.login(), _clock, root=root
        ),
    )
    assert error.detail == detail
    _assert_empty(postgres_empty_database)
    assert _default_acls(postgres_empty_database) == []
    assert _large_objects(postgres_empty_database) == 0
    assert _role_settings(postgres_empty_database) == []


EXPRESSIONS = {
    "default": "CREATE TABLE cairn.t (a bigint DEFAULT outside.outside_v());\n",
    "check": "CREATE TABLE cairn.t (a bigint CHECK (outside.outside_b(a)));\n",
    "index": "CREATE TABLE cairn.t (a bigint);\n"
    "CREATE INDEX i ON cairn.t ((outside.outside_b(a)));\n",
    "predicate": "CREATE TABLE cairn.t (a bigint);\n"
    "CREATE INDEX i ON cairn.t (a) WHERE outside.outside_b(a);\n",
    "when": "CREATE TABLE cairn.t (a bigint);\n"
    "CREATE FUNCTION cairn.tf() RETURNS trigger LANGUAGE plpgsql "
    "AS $$ BEGIN RETURN NEW; END $$;\n"
    "CREATE TRIGGER w BEFORE INSERT ON cairn.t FOR EACH ROW "
    "WHEN (outside.outside_b(NEW.a)) EXECUTE FUNCTION cairn.tf();\n",
}


@pytest.mark.parametrize("text", EXPRESSIONS.values(), ids=EXPRESSIONS.keys())
def test_an_expression_that_reaches_outside_is_refused_by_the_dependency_check(
    tmp_path: Path, postgres_empty_database: PostgresDatabase, text: str
) -> None:
    """A default, a CHECK, an index expression and predicate, and a
    trigger's WHEN clause each call a function outside the two schemas:
    the grammar does not bound expressions, and the second confirmation
    refuses."""
    with _superuser(postgres_empty_database) as admin:
        admin.execute(_OUTSIDE)
        admin.execute(
            "CREATE FUNCTION outside.outside_v() RETURNS bigint "
            "LANGUAGE sql IMMUTABLE AS $$ SELECT 1 $$"
        )
        admin.execute(
            "CREATE FUNCTION outside.outside_b(x bigint) RETURNS boolean "
            "LANGUAGE sql IMMUTABLE AS $$ SELECT true $$"
        )
    for statement in split_statements(HEAD + text):
        check_statement(statement.tokens)
    root = _write_set(tmp_path / "set", HEAD + text)
    error = _refused(
        "migration_leaves_schemas",
        lambda: pg_migration.apply_baseline(
            postgres_empty_database.owner.login(), _clock, root=root
        ),
    )
    assert error.detail == "dependency"
    schemas, _ = _contents(postgres_empty_database)
    assert schemas == ["outside"]


@pytest.mark.parametrize(
    "function",
    [
        "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql SECURITY DEFINER "
        "AS $$ SELECT 1 $$",
        "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql "
        "SET search_path = public AS $$ SELECT 1 $$",
        "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql "
        "SET work_mem = '1MB' AS $$ SELECT 1 $$",
    ],
    ids=["security-definer", "search-path", "other-setting"],
)
def test_an_unsafe_function_is_refused_by_the_server_with_the_grammar_off(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    function: str,
) -> None:
    root = _write_set(tmp_path / "set", HEAD + function + ";\n")
    login = postgres_empty_database.owner.login()
    _refused(
        "forbidden_migration_sql",
        lambda: pg_migration.apply_baseline(login, _clock, root=root),
    )
    monkeypatch.setattr(pg_migration, "_check_grammar", lambda statements: None)
    _refused(
        "migration_function_unsafe",
        lambda: pg_migration.apply_baseline(login, _clock, root=root),
    )
    _assert_empty(postgres_empty_database)


def test_the_baselines_functions_carry_exactly_the_allowed_settings(
    postgres_database: PostgresDatabase,
) -> None:
    with _superuser(postgres_database) as admin:
        configs = admin.execute(
            "SELECT DISTINCT proconfig::text[], prosecdef FROM pg_proc "
            "WHERE pronamespace::regnamespace::text IN ('cairn', 'cairn_index')"
        ).fetchall()
    assert sorted(configs) == [
        (["search_path=pg_catalog, pg_temp"], False),
        (["search_path=pg_catalog, pg_temp", "standard_conforming_strings=on"], False),
    ]
    held = {setting for config, _ in configs for setting in config}
    assert held == pg_migration.FUNCTION_CONFIG


# --- Second security review: Unicode, ordering, commit, dependencies, state --------

# Each is a character the server reads as part of an identifier, which a
# Unicode-aware str method would classify differently: the splitter refuses
# every one outside literals, quoted identifiers and comments.
UNICODE_TRAPS = {
    # str.strip() took a trailing no-break space off the text sent, while
    # the tokeniser read "DEFINER " as a word that is not DEFINER.
    "no-break-space": HEAD + "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql "
    "AS $$ SELECT 1 $$ SECURITY DEFINER ;\n",
    "em-space": HEAD + "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql "
    "AS $$ SELECT 1 $$ SECURITY DEFINER;\n",
    # Kelvin sign: str.lower() makes it "k", so "LIKE" would be LIKE.
    "kelvin-sign": HEAD + "CREATE TABLE cairn.t (LIKE cairn.store_marker);\n",
    # Dotted capital I: str.lower() makes it "i" and a combining dot.
    "dotted-capital-i": HEAD + "CREATE TABLE cairn.t (a bigint) "
    "INHERİTS (cairn.store_marker);\n",
    "fullwidth-digit": HEAD + "INSERT INTO cairn.store_marker VALUES (１, 2);\n",
    "dollar-tag": HEAD + "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql "
    "AS $é$ SELECT 1 $é$;\n",
}


@pytest.mark.parametrize("text", UNICODE_TRAPS.values(), ids=UNICODE_TRAPS.keys())
def test_a_non_ascii_character_outside_literals_is_refused_before_any_sql_runs(
    tmp_path: Path, postgres_empty_database: PostgresDatabase, text: str
) -> None:
    """``forbidden_migration_sql``, not ``invalid_migration_sql``: the
    server would read each as an identifier, so the text is valid SQL that
    the rule refuses, as it refuses a continued literal."""
    with pytest.raises(PgMigrationError) as caught:
        split_statements(text)
    assert caught.value.code == "forbidden_migration_sql"
    root = _write_set(tmp_path / "set", text)
    _refused(
        "forbidden_migration_sql",
        lambda: apply_baseline(
            postgres_empty_database.owner.login(), _clock, root=root
        ),
    )
    _assert_empty(postgres_empty_database)


def test_non_ascii_inside_literals_identifiers_and_comments_is_kept() -> None:
    text = (
        "-- café\nINSERT INTO cairn.store_marker VALUES (1, 'café');\n"
        'CREATE TABLE cairn."café" (a bigint /*   */);\n'
        "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql "
        "AS $$ SELECT ' ' $$;\n"
    )
    assert [s.text for s in split_statements(text)] == [
        "-- café\nINSERT INTO cairn.store_marker VALUES (1, 'café')",
        'CREATE TABLE cairn."café" (a bigint /*   */)',
        "CREATE FUNCTION cairn.f() RETURNS int LANGUAGE sql AS $$ SELECT ' ' $$",
    ]


def test_the_text_sent_is_the_text_checked_less_only_the_servers_whitespace() -> None:
    (statement,) = split_statements(" \t\r\nSELECT 1 \t\r\n;")
    assert statement.text == "SELECT 1"


def test_a_drifted_trigger_on_an_existing_catalogue_runs_no_code_before_the_pin(
    postgres_database: PostgresDatabase,
) -> None:
    """A trigger added after the migration, on catalogue_metadata, would
    advance a sequence (which no rollback undoes) if the runner's
    initialising INSERT ran before the definition was compared."""
    with _superuser(postgres_database) as admin:
        admin.execute("CREATE SEQUENCE public.probe_drift")
        admin.execute(
            "CREATE FUNCTION cairn.probe_drift() RETURNS trigger LANGUAGE plpgsql "
            "SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$ BEGIN "
            "PERFORM pg_catalog.nextval('public.probe_drift'); RETURN NEW; END $$"
        )
        admin.execute(
            "CREATE TRIGGER probe_drift BEFORE INSERT ON cairn.catalogue_metadata "
            "FOR EACH ROW EXECUTE FUNCTION cairn.probe_drift()"
        )
    _refused(
        "catalogue_definition_mismatch",
        lambda: initialise_instance(postgres_database.owner.login(), INSTANCE_ID, NOW),
    )
    with _superuser(postgres_database) as admin:
        called = admin.execute("SELECT is_called FROM public.probe_drift").fetchone()
        rows = admin.execute("SELECT count(*) FROM cairn.catalogue_metadata").fetchone()
    assert called == (False,)
    assert rows == (0,)


def _drop_role(database: PostgresDatabase, role: str) -> None:
    """Drops a scratch role, its objects handed back to the owner role
    first, since the clone is dropped after the test anyway."""
    with _superuser(database) as admin:
        admin.execute(
            sql.SQL("REASSIGN OWNED BY {} TO cairn_owner").format(sql.Identifier(role))
        )
        admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
        admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@pytest.mark.parametrize("foreign_owner", [False, True], ids=["owned", "foreign"])
def test_a_drifted_policy_on_the_history_runs_no_code_before_the_pin(
    postgres_database: PostgresDatabase, foreign_owner: bool
) -> None:
    """An unforced row-security policy on cairn.schema_migrations, calling a
    function that advances a sequence. Owned by another role, which grants
    the owner role SELECT, the policy would run on the runner's history
    read; owned by the owner role, it would not, and the digest refuses.
    Either way the refusal comes before the read."""
    role = f"cairn_test_holder_{uuid.uuid4().hex[:12]}"
    created = False
    try:
        with _superuser(postgres_database) as admin:
            admin.execute("CREATE SEQUENCE public.probe_policy")
            admin.execute(
                "CREATE FUNCTION public.probe_policy() RETURNS boolean "
                "LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog "
                "AS $$ SELECT pg_catalog.nextval('public.probe_policy') > 0 $$"
            )
            admin.execute(
                "ALTER TABLE cairn.schema_migrations ENABLE ROW LEVEL SECURITY"
            )
            admin.execute(
                "CREATE POLICY probe ON cairn.schema_migrations "
                "USING (public.probe_policy())"
            )
            if foreign_owner:
                admin.execute(
                    sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role))
                )
                created = True
                admin.execute(
                    sql.SQL("ALTER TABLE cairn.schema_migrations OWNER TO {}").format(
                        sql.Identifier(role)
                    )
                )
                admin.execute("GRANT SELECT ON cairn.schema_migrations TO cairn_owner")
        error = _refused(
            "catalogue_definition_mismatch",
            lambda: pg_migration.migrate_catalogue(
                postgres_database.owner.login(), INSTANCE_ID, _clock
            ),
        )
        if foreign_owner:
            assert error.detail.startswith("cairn.schema_migrations is not owned")
        with _superuser(postgres_database) as admin:
            called = admin.execute("SELECT is_called FROM public.probe_policy")
            assert called.fetchone() == (False,)
    finally:
        if created:
            _drop_role(postgres_database, role)


@pytest.mark.parametrize("target", ["SCHEMA cairn_index", "TABLE cairn.realms"])
def test_a_cairn_object_another_role_owns_is_refused_before_the_history(
    postgres_database: PostgresDatabase, target: str
) -> None:
    """The digest leaves ownership out; discovery reads it from the
    catalogues and names the first object the owner role does not own."""
    role = f"cairn_test_owner_{uuid.uuid4().hex[:12]}"
    created = False
    try:
        with _superuser(postgres_database) as admin:
            admin.execute(
                sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role))
            )
            created = True
            admin.execute(
                sql.SQL("ALTER {} OWNER TO {}").format(
                    sql.SQL(target), sql.Identifier(role)
                )
            )
        assert _digest(postgres_database) == PINNED_DIGEST
        error = _refused(
            "catalogue_definition_mismatch",
            lambda: pg_migration.migrate_catalogue(
                postgres_database.owner.login(), INSTANCE_ID, _clock
            ),
        )
        assert error.detail.startswith(f"{target.split()[1]} is not owned")
    finally:
        if created:
            _drop_role(postgres_database, role)


def test_a_table_access_method_outside_the_baseline_is_refused_before_the_digest(
    postgres_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A runner-owned table in schema cairn using a table access method the
    baseline does not: discovery names it and its method from the raw
    catalogue rows, before any deparser could open the table."""
    method = f"cairn_test_am_{uuid.uuid4().hex[:12]}"
    created = False
    calls: list[object] = []

    def record(connection: Connection) -> str:
        calls.append(connection)
        return str(PINNED_DIGEST)

    monkeypatch.setattr(pg_migration, "definition_digest", record)
    try:
        with _superuser(postgres_database) as admin:
            admin.execute(
                sql.SQL(
                    "CREATE ACCESS METHOD {} TYPE TABLE HANDLER heap_tableam_handler"
                ).format(sql.Identifier(method))
            )
            created = True
            admin.execute(
                sql.SQL("CREATE TABLE cairn.probe_am (value text) USING {}").format(
                    sql.Identifier(method)
                )
            )
            admin.execute("ALTER TABLE cairn.probe_am OWNER TO cairn_owner")
        error = _refused(
            "catalogue_definition_mismatch",
            lambda: pg_migration.migrate_catalogue(
                postgres_database.owner.login(), INSTANCE_ID, _clock
            ),
        )
        assert error.detail.startswith(f"cairn.probe_am uses access method {method}")
        assert calls == []
    finally:
        if created:
            with _superuser(postgres_database) as admin:
                admin.execute(
                    sql.SQL("DROP ACCESS METHOD {} CASCADE").format(
                        sql.Identifier(method)
                    )
                )


@pytest.mark.parametrize(
    ("index", "found"),
    [
        ("USING btree (created_at)", None),
        ("USING gin (to_tsvector('simple', created_at))", None),
        ("USING hash (created_at)", "hash"),
        ("USING brin (created_at)", "brin"),
    ],
    ids=["btree", "gin", "hash", "brin"],
)
def test_an_index_access_method_outside_btree_and_gin_is_named(
    postgres_database: PostgresDatabase, index: str, found: str | None
) -> None:
    """The raw-row guard admits the two built-in index methods the baseline
    uses, gin since slice 5's search vectors; which index uses which is the
    definition digest's to pin. Any other is named before a deparser runs."""
    with psycopg.connect(postgres_database.conninfo().reveal()) as admin:
        assert pg_migration.first_foreign_access_method(admin) is None
        admin.execute(f"CREATE INDEX probe_method ON cairn.realms {index}")
        assert pg_migration.first_foreign_access_method(admin) == (
            None if found is None else ("cairn.probe_method", found)
        )
        admin.rollback()


def test_another_sessions_temporary_table_does_not_fail_a_migration(
    postgres_empty_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second session holds a temporary table at the runner's first
    outside snapshot, and between the two drops it and creates another:
    temporary schemas are outside what the snapshot compares."""
    original = pg_migration._outside_state
    with _superuser(postgres_empty_database) as other:
        other.execute("CREATE TEMPORARY TABLE probe_before (a int)")
        calls: list[int] = []

        def interleaved(connection: Connection, roles: Any) -> Any:
            state = original(connection, roles)
            if not calls:
                other.execute("DROP TABLE probe_before")
                other.execute("CREATE TEMPORARY TABLE probe_after (a int)")
            calls.append(1)
            return state

        monkeypatch.setattr(pg_migration, "_outside_state", interleaved)
        result = pg_migration.migrate_catalogue(
            postgres_empty_database.owner.login(), INSTANCE_ID, _clock
        )
    assert calls == [1, 1]
    assert result == Created(version=1)


def test_the_runner_uses_no_digest_function() -> None:
    """A server with FIPS-enabled OpenSSL refuses the digest function the
    outside snapshot once folded its rows through; it now calls none."""
    source = Path(pg_migration.__file__).read_text(encoding="utf-8")
    assert "md5" not in source.lower()
    constants = [v for v in vars(pg_migration).values() if isinstance(v, str)]
    assert constants and not any("md5(" in v.lower() for v in constants)


def test_a_secret_cannot_be_pickled() -> None:
    import pickle

    with pytest.raises(TypeError):
        pickle.dumps(Secret("a-value"))


def test_a_secrets_hash_is_not_its_values() -> None:
    secret = Secret("a-value")
    assert hash(secret) != hash("a-value")
    assert hash(secret) == hash(Secret("another"))


DEFERRED = (
    SMALL_SET
    + "CREATE TABLE cairn.parent (a bigint PRIMARY KEY);\n"
    + "CREATE TABLE cairn.store_marker (singleton bigint, marker bigint "
    + "REFERENCES cairn.parent (a) DEFERRABLE INITIALLY DEFERRED);\n"
    + "INSERT INTO cairn.store_marker VALUES (1, 2);\n"
)


def test_a_deferred_constraint_failing_at_commit_is_a_failed_migration(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server refuses the COMMIT itself (23503) and the session
    survives: the outcome is known, the transaction rolled back."""
    root = _write_set(tmp_path / "set", DEFERRED)
    _pin_definition(root, postgres_empty_database, monkeypatch)
    error = _refused(
        "migration_failed",
        lambda: apply_baseline(
            postgres_empty_database.owner.login(), _clock, root=root
        ),
    )
    assert isinstance(error.__cause__, psycopg.errors.ForeignKeyViolation)
    assert "rolled back" in error.detail
    _assert_empty(postgres_empty_database)


def test_an_unnamespaced_dependency_is_refused_with_the_grammar_off(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A table using an access method that is not pinned depends on it
    through pg_depend, and an access method has no schema: the null-safe
    comparison refuses it. pg_am is per database, so the method is this
    database's alone; it is named for this test all the same."""
    method = f"probe_heap_{uuid.uuid4().hex[:12]}"
    with _superuser(postgres_empty_database) as admin:
        try:
            admin.execute(
                sql.SQL(
                    "CREATE ACCESS METHOD {} TYPE TABLE HANDLER heap_tableam_handler"
                ).format(sql.Identifier(method))
            )
            text = HEAD + f"CREATE TABLE cairn.t (a bigint) USING {method};\n"
            root = _write_set(tmp_path / "set", text)
            monkeypatch.setattr(pg_migration, "_check_grammar", lambda statements: None)
            error = _refused(
                "migration_leaves_schemas",
                lambda: apply_baseline(
                    postgres_empty_database.owner.login(), _clock, root=root
                ),
            )
            assert error.detail == "dependency"
            assert _contents(postgres_empty_database) == ([], [])
        finally:
            admin.execute(
                sql.SQL("DROP ACCESS METHOD IF EXISTS {}").format(
                    sql.Identifier(method)
                )
            )


def test_the_baseline_depends_on_no_unnamespaced_object_but_plpgsql(
    postgres_database: PostgresDatabase,
) -> None:
    """The allowances the dependency check makes beside pg_catalog are the
    plpgsql language and, since slice 6, pgvector's type (in public in the
    test template): every other target of an edge leaving a Cairn object,
    in the baseline as built, has a schema, and it is pg_catalog."""
    with _superuser(postgres_database) as admin:
        rows = admin.execute(
            pg_migration._MEMBERS
            + """
SELECT DISTINCT (pg_catalog.pg_identify_object(d.refclassid, d.refobjid, 0)).type,
       (pg_catalog.pg_identify_object(d.refclassid, d.refobjid, 0)).schema
FROM pg_catalog.pg_depend d
WHERE (d.classid, d.objid) IN (SELECT classid, objid FROM members)
  AND (d.refclassid, d.refobjid) NOT IN (SELECT classid, objid FROM members)
ORDER BY 1, 2
""",
            {"schemas": ["cairn", "cairn_index"]},
        ).fetchall()
    unnamespaced = [kind for kind, schema in rows if schema is None]
    assert unnamespaced == ["language"]
    assert [row for row in rows if row[1] == "public"] == [("type", "public")]
    assert {schema for _, schema in rows} <= {None, "pg_catalog", "public"}


def _outside_snapshot(database: PostgresDatabase) -> tuple[Any, ...]:
    with _superuser(database) as admin:
        return (
            admin.execute(
                "SELECT oid, nspname::text, nspowner, nspacl::text FROM pg_namespace "
                "ORDER BY oid"
            ).fetchall(),
            admin.execute(
                "SELECT datdba, datconnlimit, datallowconn, datacl::text, "
                "shobj_description(oid, 'pg_database') FROM pg_database "
                "WHERE datname = current_database()"
            ).fetchall(),
            admin.execute(
                "SELECT relname::text, relacl::text FROM pg_class "
                "WHERE relnamespace = 'public'::regnamespace ORDER BY 1"
            ).fetchall(),
        )


_DATABASE = "pg_catalog.quote_ident(pg_catalog.current_database())"
OWNER_BODIES = {
    "public-create-to-public": (
        "EXECUTE 'GRANT CREATE ON SCHEMA public TO PUBLIC';",
        "outside schema",
    ),
    "public-usage-revoked": (
        "EXECUTE 'REVOKE USAGE ON SCHEMA public FROM PUBLIC';",
        "outside schema",
    ),
    "public-dropped": ("EXECUTE 'DROP SCHEMA public CASCADE';", "outside schema"),
    "public-renamed": (
        "EXECUTE 'ALTER SCHEMA public RENAME TO probe_renamed';",
        "outside schema",
    ),
    "connection-limit": (
        f"EXECUTE 'ALTER DATABASE ' || {_DATABASE} || ' CONNECTION LIMIT 0';",
        "database",
    ),
    "database-comment": (
        f"EXECUTE 'COMMENT ON DATABASE ' || {_DATABASE} || ' IS ''x''';",
        "database",
    ),
}


@pytest.mark.parametrize("postgres_empty_database", ["owner"], indirect=True)
@pytest.mark.parametrize(
    ("body", "detail"), OWNER_BODIES.values(), ids=OWNER_BODIES.keys()
)
def test_a_body_changing_the_database_it_owns_is_refused(
    tmp_path: Path, postgres_empty_database: PostgresDatabase, body: str, detail: str
) -> None:
    before = _outside_snapshot(postgres_empty_database)
    root = _write_set(tmp_path / "set", _fired(body))
    error = _refused(
        "migration_leaves_schemas",
        lambda: apply_baseline(
            postgres_empty_database.owner.login(), _clock, root=root
        ),
    )
    assert error.detail == detail
    assert _outside_snapshot(postgres_empty_database) == before
    _assert_empty(postgres_empty_database)


@pytest.mark.parametrize(
    "body",
    [
        "EXECUTE 'GRANT INSERT ON public.probe_rows TO cairn_app';",
        "EXECUTE 'GRANT SELECT (a) ON public.probe_rows TO PUBLIC';",
    ],
    ids=["table-to-app", "column-to-public"],
)
def test_a_body_granting_on_an_outside_object_is_refused(
    tmp_path: Path, postgres_empty_database: PostgresDatabase, body: str
) -> None:
    with _superuser(postgres_empty_database) as admin:
        admin.execute("CREATE TABLE public.probe_rows (a int)")
        admin.execute(
            "GRANT INSERT, SELECT ON public.probe_rows TO cairn_owner WITH GRANT OPTION"
        )
    before = _outside_snapshot(postgres_empty_database)
    root = _write_set(tmp_path / "set", _fired(body))
    error = _refused(
        "migration_leaves_schemas",
        lambda: apply_baseline(
            postgres_empty_database.owner.login(), _clock, root=root
        ),
    )
    assert error.detail == "outside privilege"
    assert _outside_snapshot(postgres_empty_database) == before
    assert _contents(postgres_empty_database)[0] == []


# The review's case: a trigger body turns standard_conforming_strings off
# for the rest of the transaction; the later statement's literal then reads
# differently to the server, which sees SECURITY DEFINER the grammar did
# not. The pins are not re-issued between statements.
SCS_OFF = HEAD + (
    "CREATE FUNCTION cairn.flip() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
    "PERFORM pg_catalog.set_config('standard_conforming_strings', 'off', true); "
    "RETURN NEW; END $$;\n"
    "CREATE TRIGGER t BEFORE INSERT ON cairn.store_marker FOR EACH ROW "
    "EXECUTE FUNCTION cairn.flip();\n"
    "INSERT INTO cairn.store_marker VALUES (1, 2);\n"
    "CREATE FUNCTION cairn.g() RETURNS int LANGUAGE sql "
    "AS 'SELECT 1 --\\'' SECURITY DEFINER --'\n;\n"
)


def test_a_body_turning_conforming_strings_off_is_caught_after_the_pipeline(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    """The grammar passes the whole set; the function-safety confirmation
    refuses the SECURITY DEFINER the server built."""
    for statement in split_statements(SCS_OFF):
        check_statement(statement.tokens)
    root = _write_set(tmp_path / "set", SCS_OFF)
    _refused(
        "migration_function_unsafe",
        lambda: apply_baseline(
            postgres_empty_database.owner.login(), _clock, root=root
        ),
    )
    _assert_empty(postgres_empty_database)


# --- pgvector's place (slice 6, design note 1, decision 4) ----------------------------


def _place_extension(database: PostgresDatabase, schema: str) -> None:
    """pgvector, from public into a new schema each Cairn role may use."""
    with _superuser(database) as admin:
        place = sql.Identifier(schema)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(place))
        admin.execute(sql.SQL("ALTER EXTENSION vector SET SCHEMA {}").format(place))
        admin.execute(
            sql.SQL(
                "GRANT USAGE ON SCHEMA {} TO cairn_owner, cairn_app, cairn_backup"
            ).format(place)
        )


@pytest.mark.parametrize("schema", ["public", "probe_ext", "user"])
def test_the_baseline_migrates_wherever_pgvector_is(
    postgres_empty_database: PostgresDatabase, schema: str
) -> None:
    """``"user"`` passes the name rule and is a reserved word: the runner
    quotes it. One digest wherever the extension is; only the two vector
    tables' statements were widened, so every other one resolved under
    pg_catalog alone."""
    if schema != "public":
        _place_extension(postgres_empty_database, schema)
    login = postgres_empty_database.owner.login()
    assert pg_migration.migrate_catalogue(login, INSTANCE_ID, _clock) == Created(1)
    assert _digest(postgres_empty_database) == PINNED_DIGEST


@pytest.mark.parametrize(
    "fault",
    [
        "DROP EXTENSION vector",
        "GRANT CREATE ON SCHEMA public TO cairn_app",
        "GRANT CREATE ON SCHEMA public TO PUBLIC",
        "CREATE FUNCTION public.probe() RETURNS int LANGUAGE sql RETURN 1",
        'CREATE SCHEMA "Probe"; ALTER EXTENSION vector SET SCHEMA "Probe"',
    ],
    ids=["absent", "create-app", "create-public", "a-foreign-function", "mixed-case"],
)
def test_an_unsound_extension_is_extension_invalid_and_creates_nothing(
    postgres_empty_database: PostgresDatabase, fault: str
) -> None:
    with _superuser(postgres_empty_database) as admin:
        admin.execute(fault)
    login = postgres_empty_database.owner.login()
    _refused(
        "extension_invalid",
        lambda: pg_migration.migrate_catalogue(login, INSTANCE_ID, _clock),
    )
    assert _contents(postgres_empty_database)[0] in ([], ["Probe"])
    assert _contents(postgres_empty_database)[1] == []


@pytest.mark.parametrize(
    "text",
    [
        "CREATE TABLE cairn.t (a probe_other.hstore);\n",
        "CREATE TABLE cairn.t (a public.halfvec(3));\n",
        "CREATE FUNCTION cairn.f(v public.vector) RETURNS bigint LANGUAGE sql "
        "AS $$ SELECT 1 $$;\n",
    ],
    ids=["another-extensions-type", "another-pgvector-type", "a-routine-of-vector"],
)
def test_any_other_reference_to_an_extension_is_a_dependency(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
) -> None:
    """The one edge admitted to an extension is a Cairn column's to the
    vector type EXTENSION_STATE found: not to halfvec, not to another
    extension's type, and not a routine's to vector itself. The grammar is
    set aside: this is the server's confirmation."""
    with _superuser(postgres_empty_database) as admin:
        admin.execute("CREATE SCHEMA probe_other")
        admin.execute("CREATE EXTENSION hstore WITH SCHEMA probe_other")
        admin.execute("GRANT USAGE ON SCHEMA probe_other TO cairn_owner")
    monkeypatch.setattr(pg_migration, "_check_grammar", lambda statements: None)
    root = _write_set(tmp_path / "set", HEAD + text)
    error = _refused(
        "migration_leaves_schemas",
        lambda: pg_migration.apply_baseline(
            postgres_empty_database.owner.login(), _clock, root=root
        ),
    )
    assert error.detail == "dependency"


def test_only_the_two_vector_tables_see_the_extensions_schema(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    """A table naming one of pgvector's types unqualified (halfvec, so
    that the error names which statement failed), straight after a vector
    table's CREATE that succeeded with the extension's schema on the path,
    runs under pg_catalog alone again (42704): the path was widened for
    the first and pinned back for the second."""
    root = _write_set(
        tmp_path / "set",
        HEAD
        + "CREATE TABLE cairn_index.fact_state (fact_id text, pooled vector(3));\n"
        + "CREATE TABLE cairn_index.t (a halfvec(3));\n",
    )
    error = _refused(
        "migration_execution_failed",
        lambda: pg_migration.apply_baseline(
            postgres_empty_database.owner.login(), _clock, root=root
        ),
    )
    assert isinstance(error.__cause__, psycopg.errors.UndefinedObject)
    assert error.__cause__.diag.message_primary == 'type "halfvec" does not exist'


_RUNBOOK = Path(__file__).resolve().parents[2] / "docs/operations/postgres-store.md"


def test_the_owner_needs_usage_on_the_type_where_public_lost_it(
    postgres_empty_database: PostgresDatabase,
) -> None:
    """The operations guide's row for cairn_owner's USAGE on the type: with
    it revoked from PUBLIC and not granted to the owner, the runner fails at
    the vector tables' CREATE; after the guide's own command, the same
    database migrates."""
    (grant,) = re.findall(
        r"`(GRANT USAGE ON TYPE <schema>\.vector TO cairn_owner)`",
        _RUNBOOK.read_text(),
    )
    with _superuser(postgres_empty_database) as admin:
        admin.execute("REVOKE USAGE ON TYPE public.vector FROM PUBLIC")
    login = postgres_empty_database.owner.login()

    def run() -> Any:
        return pg_migration.migrate_catalogue(login, INSTANCE_ID, _clock)

    error = _refused("migration_execution_failed", run)
    assert isinstance(error.__cause__, psycopg.errors.InsufficientPrivilege)
    assert error.__cause__.diag.message_primary == "permission denied for type vector"
    assert _contents(postgres_empty_database) == ([], [])
    with _superuser(postgres_empty_database) as admin:
        admin.execute(grant.replace("<schema>", "public"))
    assert run() == Created(1)


@pytest.mark.parametrize(
    ("usage", "code"),
    [("cairn_app, cairn_backup", "migration_execution_failed"), ("cairn_owner", None)],
    ids=["no-owner-usage", "owner-usage-and-a-table"],
)
def test_what_migration_does_not_check_about_pgvectors_schema(
    postgres_empty_database: PostgresDatabase, usage: str, code: str | None
) -> None:
    """As the operations guide says: no role's USAGE on the schema is
    checked, so the owner's absence fails at the vector tables' CREATE,
    and cairn_backup's passes; and a table beside pgvector passes. Once
    the owner holds USAGE, the same database migrates: the refusal was
    the USAGE, not the path."""
    with _superuser(postgres_empty_database) as admin:
        admin.execute("CREATE SCHEMA probe_ext")
        admin.execute("ALTER EXTENSION vector SET SCHEMA probe_ext")
        admin.execute(f"GRANT USAGE ON SCHEMA probe_ext TO {usage}")
        admin.execute("CREATE TABLE probe_ext.beside (a bigint)")
    login = postgres_empty_database.owner.login()

    def run() -> Any:
        return pg_migration.migrate_catalogue(login, INSTANCE_ID, _clock)

    if code is None:
        assert run() == Created(1)
    else:
        error = _refused(code, run)
        # Without USAGE the schema is not searched: the type is not found.
        assert isinstance(error.__cause__, psycopg.errors.UndefinedObject)
        assert error.__cause__.diag.message_primary == 'type "vector" does not exist'
        with _superuser(postgres_empty_database) as admin:
            admin.execute("GRANT USAGE ON SCHEMA probe_ext TO cairn_owner")
        assert run() == Created(1)
