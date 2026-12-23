"""The provisioned PostgreSQL catalogue and its structural guarantees.

CHECK and trigger behaviour are covered in test_pg_checks and test_pg_triggers.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import errors
from support import pg_catalogue
from support.pg_schema_expectations import (
    COLUMNS,
    EXPLICIT_INDEXES,
    FOREIGN_KEYS,
    IDENTITIES,
    PRIMARY_KEYS,
    UNIQUE_CONSTRAINTS,
    ForeignKey,
)
from support.postgres import PostgresDatabase
from support.tamper import connect as pg_connect

from cairn.operations.pg_tables import CATALOGUE_COPIES, TARGET_TABLES

ROOT = Path(__file__).resolve().parents[2]
SOURCE_ROOT = ROOT / "src" / "cairn"
SCHEMA = pg_catalogue.SCHEMA


@dataclass(frozen=True)
class PgColumn:
    name: str
    type: str
    not_null: bool
    collation: str | None
    identity: str


@dataclass(frozen=True)
class PgIndex:
    name: str
    columns: tuple[str, ...]
    unique: bool
    primary: bool
    # 'p' or 'u' when the index backs a constraint, '' for CREATE INDEX.
    constraint: str


@dataclass(frozen=True)
class PgForeignKey:
    name: str
    columns: tuple[str, ...]
    parent: str
    parent_columns: tuple[str, ...]
    on_update: str
    on_delete: str
    deferrable: bool
    deferred: bool


@dataclass(frozen=True)
class PgTable:
    columns: tuple[PgColumn, ...] = ()
    primary_key: tuple[str, ...] = ()
    indexes: tuple[PgIndex, ...] = ()
    foreign_keys: tuple[PgForeignKey, ...] = ()
    checks: tuple[str, ...] = ()
    # Expression indexes: name and pg_get_indexdef(), held to the departures.
    expression_indexes: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class PgSchema:
    tables: dict[str, PgTable] = field(default_factory=dict)


_ACTIONS = {
    "a": "NO ACTION",
    "r": "RESTRICT",
    "c": "CASCADE",
    "n": "SET NULL",
    "d": "SET DEFAULT",
}


def _names(attribute_array: str) -> str:
    """SQL for the column names of ``attribute_array`` on relation
    ``{rel}``, in array order."""
    return (
        "array(SELECT a.attname::text FROM unnest({array}) WITH ORDINALITY "
        "AS k(attnum, ord) JOIN pg_attribute a ON a.attrelid = {rel} "
        "AND a.attnum = k.attnum ORDER BY k.ord)"
    ).replace("{array}", attribute_array)


def read_pg(connection: psycopg.Connection[Any], schema: str = SCHEMA) -> PgSchema:
    relations = connection.execute(
        "SELECT c.oid, c.relname FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relkind IN ('r', 'p') ORDER BY c.relname",
        (schema,),
    ).fetchall()
    tables: dict[str, PgTable] = {}
    for oid, name in relations:
        columns = tuple(
            PgColumn(*row)
            for row in connection.execute(
                "SELECT a.attname::text, format_type(a.atttypid, a.atttypmod), "
                "a.attnotnull, co.collname::text, a.attidentity::text "
                "FROM pg_attribute a "
                "LEFT JOIN pg_collation co ON co.oid = a.attcollation "
                "WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped "
                "ORDER BY a.attnum",
                (oid,),
            )
        )
        indexes = tuple(
            PgIndex(row[0], tuple(row[1]), row[2], row[3], row[4] or "")
            for row in connection.execute(
                "SELECT ic.relname::text, "
                + _names("i.indkey::int2[]").replace("{rel}", "i.indrelid")
                + ", i.indisunique, i.indisprimary, con.contype::text "
                "FROM pg_index i JOIN pg_class ic ON ic.oid = i.indexrelid "
                "LEFT JOIN pg_constraint con ON con.conindid = i.indexrelid "
                "AND con.conrelid = i.indrelid AND con.contype IN ('p', 'u') "
                "WHERE i.indrelid = %s AND i.indexprs IS NULL AND i.indpred IS NULL "
                "ORDER BY ic.relname",
                (oid,),
            )
        )
        # Expression or partial indexes would be silently left out above.
        odd = connection.execute(
            "SELECT count(*) FROM pg_index WHERE indrelid = %s AND indpred IS NOT NULL",
            (oid,),
        ).fetchone()
        assert odd == (0,), f"{name} has a partial index"
        expression_indexes = tuple(
            (row[0], row[1])
            for row in connection.execute(
                "SELECT indexrelid::regclass::text, pg_get_indexdef(indexrelid) "
                "FROM pg_index WHERE indrelid = %s AND indexprs IS NOT NULL "
                "ORDER BY 1",
                (oid,),
            )
        )
        keys = tuple(
            PgForeignKey(
                row[0],
                tuple(row[1]),
                row[2],
                tuple(row[3]),
                _ACTIONS[row[4]],
                _ACTIONS[row[5]],
                row[6],
                row[7],
            )
            for row in connection.execute(
                "SELECT con.conname::text, "
                + _names("con.conkey").replace("{rel}", "con.conrelid")
                + ", p.relname::text, "
                + _names("con.confkey").replace("{rel}", "con.confrelid")
                + ", con.confupdtype::text, con.confdeltype::text, "
                "con.condeferrable, con.condeferred "
                "FROM pg_constraint con JOIN pg_class p ON p.oid = con.confrelid "
                "JOIN pg_namespace pn ON pn.oid = p.relnamespace "
                "WHERE con.conrelid = %s AND con.contype = 'f' AND pn.nspname = %s "
                "ORDER BY con.conname",
                (oid, schema),
            )
        )
        all_keys = connection.execute(
            "SELECT count(*) FROM pg_constraint WHERE conrelid = %s AND contype = 'f'",
            (oid,),
        ).fetchone()
        assert all_keys == (len(keys),), f"{name} references outside {schema}"
        checks = tuple(
            row[0]
            for row in connection.execute(
                "SELECT conname::text FROM pg_constraint "
                "WHERE conrelid = %s AND contype = 'c' ORDER BY conname",
                (oid,),
            )
        )
        primary = [index.columns for index in indexes if index.primary]
        tables[name] = PgTable(
            columns=columns,
            primary_key=primary[0] if primary else (),
            indexes=indexes,
            foreign_keys=keys,
            checks=checks,
            expression_indexes=expression_indexes,
        )
    return PgSchema(tables)


@pytest.fixture
def pg(postgres_database: PostgresDatabase) -> Iterator[psycopg.Connection[Any]]:
    with pg_connect(postgres_database.conninfo()) as connection:
        yield connection


# --- Task A1 ---------------------------------------------------------------------


def test_the_template_holds_both_schemas(pg: psycopg.Connection[Any]) -> None:
    found = {
        row[0]
        for row in pg.execute(
            "SELECT nspname::text FROM pg_namespace WHERE nspname IN (%s, %s)",
            (SCHEMA, pg_catalogue.INDEX_SCHEMA),
        )
    }
    assert found == {SCHEMA, pg_catalogue.INDEX_SCHEMA}


# --- Tables ----------------------------------------------------------------------


def test_move_inventory_copies_in_baseline_order() -> None:
    tables = re.findall(
        r"^CREATE TABLE (cairn(?:_index)?)\.(\w+)\s*\(",
        pg_catalogue.baseline_sql(),
        re.MULTILINE,
    )
    assert (
        tuple(
            table
            for schema, table in tables
            if TARGET_TABLES.get((schema, table)) == "copied"
            and table != "attic_payloads"
        )
        == CATALOGUE_COPIES
    )


def test_cairn_holds_exactly_the_catalogue_tables(pg: psycopg.Connection[Any]) -> None:
    assert set(read_pg(pg).tables) == set(COLUMNS)


def _in_index_schema(
    pg: psycopg.Connection[Any], query: str, *parameters: Any
) -> list[tuple[Any, ...]]:
    return pg.execute(query, (pg_catalogue.INDEX_SCHEMA, *parameters)).fetchall()


def test_cairn_index_holds_the_search_and_vector_tables_alone(
    pg: psycopg.Connection[Any],
) -> None:
    """Slice 5, design note 3, decision 17: the Attic's search vectors;
    slice 6, design note 1, decisions 1 and 2: the semantic index's state
    and chunks, inline, with no index beyond their keys; recall v2's
    question vectors, keyed to the fact, likewise; and the embedding
    drift check's references and record, keyed by space, with no key to the
    vector tables. Nothing else, read from pg_catalog; read_pg reads one
    schema's keys and refuses a key into another, so these are read here."""
    relations = (
        "SELECT c.relname::text, c.relkind::text FROM pg_class c "
        "WHERE c.relnamespace = %s::regnamespace ORDER BY 1"
    )
    assert _in_index_schema(pg, relations) == [
        ("attic_search", "r"),
        ("attic_search_pkey", "i"),
        ("embedding_drift", "r"),
        ("embedding_reference", "r"),
        ("fact_chunk", "r"),
        ("fact_question", "r"),
        ("fact_state", "r"),
        ("fact_state_pkey", "i"),
        ("ix_attic_search_vector", "i"),
        ("pk_embedding_drift", "i"),
        ("pk_embedding_reference", "i"),
        ("pk_fact_chunk", "i"),
        ("pk_fact_question", "i"),
    ]
    # Each table's row type and its array; no function and no type of its own.
    types = (
        "SELECT t.typname::text, t.typtype::text FROM pg_type t "
        "WHERE t.typnamespace = %s::regnamespace ORDER BY 1"
    )
    assert _in_index_schema(pg, types) == [
        ("_attic_search", "b"),
        ("_embedding_drift", "b"),
        ("_embedding_reference", "b"),
        ("_fact_chunk", "b"),
        ("_fact_question", "b"),
        ("_fact_state", "b"),
        ("attic_search", "c"),
        ("embedding_drift", "c"),
        ("embedding_reference", "c"),
        ("fact_chunk", "c"),
        ("fact_question", "c"),
        ("fact_state", "c"),
    ]
    functions = "SELECT count(*) FROM pg_proc WHERE pronamespace = %s::regnamespace"
    assert _in_index_schema(pg, functions) == [(0,)]
    columns = (
        "SELECT c.relname::text, a.attname::text, "
        "format_type(a.atttypid, a.atttypmod), a.attnotnull, a.attidentity::text, "
        "a.attgenerated::text, a.atthasdef, a.attstorage::text "
        "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "WHERE c.relnamespace = %s::regnamespace AND c.relkind = 'r' "
        "AND a.attnum > 0 AND NOT a.attisdropped ORDER BY 1, a.attnum"
    )
    assert _in_index_schema(pg, columns) == [
        ("attic_search", "payload_id", "bigint", True, "", "", False, "p"),
        ("attic_search", "vector", "tsvector", False, "", "", False, "x"),
        ("embedding_drift", "space", "text", True, "", "", False, "x"),
        ("embedding_drift", "state", "text", True, "", "", False, "x"),
        ("embedding_drift", "detected_at", "text", True, "", "", False, "x"),
        ("embedding_drift", "similarity", "double precision", True, "", "", False, "p"),
        ("embedding_drift", "canary", "bigint", True, "", "", False, "p"),
        ("embedding_reference", "space", "text", True, "", "", False, "x"),
        ("embedding_reference", "side", "text", True, "", "", False, "x"),
        ("embedding_reference", "canary", "bigint", True, "", "", False, "p"),
        ("embedding_reference", "canary_sha256", "text", True, "", "", False, "x"),
        ("embedding_reference", "vector", "bytea", True, "", "", False, "x"),
        ("embedding_reference", "taken_at", "text", True, "", "", False, "x"),
        ("fact_chunk", "fact_id", "text", True, "", "", False, "x"),
        ("fact_chunk", "ordinal", "bigint", True, "", "", False, "p"),
        ("fact_chunk", "embedding", "vector", True, "", "", False, "m"),
        ("fact_question", "fact_id", "text", True, "", "", False, "x"),
        ("fact_question", "source", "text", True, "", "", False, "x"),
        ("fact_question", "ordinal", "bigint", True, "", "", False, "p"),
        ("fact_question", "space", "text", True, "", "", False, "x"),
        ("fact_question", "identity", "text", True, "", "", False, "x"),
        ("fact_question", "fingerprint", "text", True, "", "", False, "x"),
        ("fact_question", "embedding", "vector", True, "", "", False, "m"),
        ("fact_state", "fact_id", "text", True, "", "", False, "x"),
        ("fact_state", "identity", "text", True, "", "", False, "x"),
        ("fact_state", "space", "text", True, "", "", False, "x"),
        ("fact_state", "fingerprint", "text", True, "", "", False, "x"),
        ("fact_state", "slot_count", "bigint", True, "", "", False, "p"),
        ("fact_state", "pooled", "vector", True, "", "", False, "m"),
    ]
    # Immediate keys, never cascading; two CHECKs, the chunk's and the
    # question's ordinal.
    constraints = (
        "SELECT conname::text, pg_get_constraintdef(oid), condeferrable, "
        "condeferred FROM pg_constraint WHERE connamespace = %s::regnamespace "
        "ORDER BY 1"
    )
    assert _in_index_schema(pg, constraints) == [
        ("attic_search_pkey", "PRIMARY KEY (payload_id)", False, False),
        ("ck_fact_chunk_ordinal", "CHECK ((ordinal >= 0))", False, False),
        ("ck_fact_question_ordinal", "CHECK ((ordinal >= 0))", False, False),
        ("fact_state_pkey", "PRIMARY KEY (fact_id)", False, False),
        (
            "fk_attic_search_payload",
            "FOREIGN KEY (payload_id) REFERENCES cairn.attic_payloads(id)",
            False,
            False,
        ),
        (
            "fk_fact_chunk_state",
            "FOREIGN KEY (fact_id) REFERENCES cairn_index.fact_state(fact_id)",
            False,
            False,
        ),
        (
            "fk_fact_question_fact",
            "FOREIGN KEY (fact_id) REFERENCES cairn.facts(fact_id)",
            False,
            False,
        ),
        (
            "fk_fact_state_fact",
            "FOREIGN KEY (fact_id) REFERENCES cairn.facts(fact_id)",
            False,
            False,
        ),
        ("pk_embedding_drift", "PRIMARY KEY (space, state)", False, False),
        (
            "pk_embedding_reference",
            "PRIMARY KEY (space, side, canary)",
            False,
            False,
        ),
        ("pk_fact_chunk", "PRIMARY KEY (fact_id, ordinal)", False, False),
        (
            "pk_fact_question",
            "PRIMARY KEY (fact_id, source, ordinal)",
            False,
            False,
        ),
    ]
    indexes = (
        "SELECT i.indexrelid::regclass::text, pg_get_indexdef(i.indexrelid) "
        "FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid "
        "WHERE c.relnamespace = %s::regnamespace ORDER BY 1"
    )
    assert _in_index_schema(pg, indexes) == [
        (
            "cairn_index.attic_search_pkey",
            "CREATE UNIQUE INDEX attic_search_pkey ON cairn_index.attic_search "
            "USING btree (payload_id)",
        ),
        (
            "cairn_index.fact_state_pkey",
            "CREATE UNIQUE INDEX fact_state_pkey ON cairn_index.fact_state "
            "USING btree (fact_id)",
        ),
        (
            "cairn_index.ix_attic_search_vector",
            "CREATE INDEX ix_attic_search_vector ON cairn_index.attic_search "
            "USING gin (vector) WITH (fastupdate=off)",
        ),
        (
            "cairn_index.pk_embedding_drift",
            "CREATE UNIQUE INDEX pk_embedding_drift ON "
            "cairn_index.embedding_drift USING btree (space, state)",
        ),
        (
            "cairn_index.pk_embedding_reference",
            "CREATE UNIQUE INDEX pk_embedding_reference ON "
            "cairn_index.embedding_reference USING btree (space, side, canary)",
        ),
        (
            "cairn_index.pk_fact_chunk",
            "CREATE UNIQUE INDEX pk_fact_chunk ON cairn_index.fact_chunk "
            "USING btree (fact_id, ordinal)",
        ),
        (
            "cairn_index.pk_fact_question",
            "CREATE UNIQUE INDEX pk_fact_question ON cairn_index.fact_question "
            "USING btree (fact_id, source, ordinal)",
        ),
    ]
    # No trigger of their own; the keys' internal ones are test_pg_triggers'.
    triggers = (
        "SELECT count(*) FROM pg_trigger g JOIN pg_class c ON c.oid = g.tgrelid "
        "WHERE NOT g.tgisinternal AND c.relnamespace = %s::regnamespace"
    )
    assert _in_index_schema(pg, triggers) == [(0,)]


def test_the_vector_tables_keys_and_check_refuse_by_name(
    pg: psycopg.Connection[Any],
) -> None:
    """Design note 1, decision 1: each constraint refuses what it exists
    for, named; a fact's state with chunks cannot be deleted first."""
    fact = "00000000-0000-4000-8000-000000000001"
    pg.execute("SET session_replication_role = replica")
    pg.execute(
        "INSERT INTO cairn.facts (fact_id, realm_id, scope_segments, body, trust, "
        "classification, assertion_id, recorded_at) VALUES (%s, 'r', "
        """'[{"id":"s","kind":"probe"}]', 'x', 'validated', 'internal', %s, """
        "'2026-11-30T00:00:00.000000Z')",
        (fact, fact),
    )
    pg.execute("RESET session_replication_role")
    one = "'[" + ",".join(["1"] * 1024) + "]'"
    state = (
        "INSERT INTO cairn_index.fact_state VALUES (%s, 'i', 's', 'p', 1, " + one + ")"
    )
    chunk = "INSERT INTO cairn_index.fact_chunk VALUES (%s, %s, " + one + ")"
    cases: list[tuple[str, Any, type[psycopg.Error], str | None]] = [
        (state, ("unknown",), errors.ForeignKeyViolation, "fk_fact_state_fact"),
        (chunk, (fact, 0), errors.ForeignKeyViolation, "fk_fact_chunk_state"),
        (state, (fact,), errors.UniqueViolation, "fact_state_pkey"),
        (chunk, (fact, -1), errors.CheckViolation, "ck_fact_chunk_ordinal"),
        (chunk, (fact, 0), errors.UniqueViolation, "pk_fact_chunk"),
        (
            "DELETE FROM cairn_index.fact_state WHERE fact_id = %s",
            (fact,),
            errors.ForeignKeyViolation,
            "fk_fact_chunk_state",
        ),
    ]
    for number, (statement, values, refusal, name) in enumerate(cases):
        if number == 2:
            pg.execute(state, (fact,))
        if number == 4:
            pg.execute(chunk, (fact, 0))
        pg.execute("SAVEPOINT probe")
        with pytest.raises(refusal) as caught:
            pg.execute(statement, values)
        assert caught.value.diag.constraint_name == name
        pg.execute("ROLLBACK TO SAVEPOINT probe")
    # A question row's key is to the fact, not to its state row: deleting
    # the state leaves it, and a fact that is not there refuses it.
    question = (
        "INSERT INTO cairn_index.fact_question VALUES "
        "(%s, 'author', %s, 's', 'i', 'p', " + one + ")"
    )
    pg.execute("DELETE FROM cairn_index.fact_chunk WHERE fact_id = %s", (fact,))
    pg.execute("DELETE FROM cairn_index.fact_state WHERE fact_id = %s", (fact,))
    pg.execute(question, (fact, 0))
    for values, refusal, name in (
        (("unknown", 0), errors.ForeignKeyViolation, "fk_fact_question_fact"),
        ((fact, -1), errors.CheckViolation, "ck_fact_question_ordinal"),
        ((fact, 0), errors.UniqueViolation, "pk_fact_question"),
    ):
        pg.execute("SAVEPOINT probe")
        with pytest.raises(refusal) as caught:
            pg.execute(question, values)
        assert caught.value.diag.constraint_name == name
        pg.execute("ROLLBACK TO SAVEPOINT probe")


def test_read_pg_of_cairn_index_refuses_its_cross_schema_key(
    pg: psycopg.Connection[Any],
) -> None:
    """``read_pg`` sees cairn_index's table, but reads keys within one
    schema: its own guard refuses rather than drop the key silently."""
    with pytest.raises(AssertionError, match="attic_search references outside"):
        read_pg(pg, pg_catalogue.INDEX_SCHEMA)
    assert "attic_search" not in read_pg(pg).tables


def test_column_order_types_nullability_collation_and_identity(
    pg: psycopg.Connection[Any],
) -> None:
    live = read_pg(pg).tables
    assert {table: held.columns for table, held in live.items()} == {
        table: tuple(
            PgColumn(
                column.name,
                column.type,
                column.not_null,
                column.collation,
                column.identity,
            )
            for column in columns
        )
        for table, columns in COLUMNS.items()
    }


def test_primary_keys(pg: psycopg.Connection[Any]) -> None:
    assert {
        table: held.primary_key for table, held in read_pg(pg).tables.items()
    } == PRIMARY_KEYS


def _live_move_tables(pg: psycopg.Connection[Any]) -> set[tuple[str, str]]:
    return set(
        pg.execute(
            "SELECT n.nspname::text, c.relname::text "
            "FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname IN (%s, %s) AND c.relkind IN ('r', 'p')",
            (SCHEMA, pg_catalogue.INDEX_SCHEMA),
        )
    )


def test_move_inventory_detects_an_unclassified_partitioned_table(
    pg: psycopg.Connection[Any],
) -> None:
    pg.execute(
        'CREATE TABLE IF NOT EXISTS cairn_index."move_inventory_probe" (id bigint) '
        "PARTITION BY RANGE (id)"
    )
    assert _live_move_tables(pg) - TARGET_TABLES.keys() == {
        (pg_catalogue.INDEX_SCHEMA, "move_inventory_probe")
    }


def test_every_live_table_is_classified_for_backup_and_restore(
    pg: psycopg.Connection[Any],
) -> None:
    """The PostgreSQL backup and restore read every table's disposition
    from ``TARGET_TABLES``; the baseline holds no table it leaves out."""
    assert _live_move_tables(pg) == set(TARGET_TABLES)


def test_every_collatable_column_has_collation_c(pg: psycopg.Connection[Any]) -> None:
    rows = pg.execute(
        "SELECT n.nspname::text, c.relname::text, a.attname::text, "
        "co.collname::text "
        "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_type t ON t.oid = a.atttypid "
        "LEFT JOIN pg_collation co ON co.oid = a.attcollation "
        "WHERE n.nspname IN (%s, %s) AND c.relkind IN ('r', 'p') "
        "AND a.attnum > 0 AND NOT a.attisdropped AND t.typcollation <> 0",
        (SCHEMA, pg_catalogue.INDEX_SCHEMA),
    ).fetchall()
    assert rows, "no text column found at all"
    assert [row for row in rows if row[3] != "C"] == []


# --- Generated values ------------------------------------------------------------


def _integer_primary_keys() -> list[tuple[str, str]]:
    """Integer keys that the application must provide."""
    return [
        (table, columns[0])
        for table, columns in PRIMARY_KEYS.items()
        if len(columns) == 1
        and any(
            column.name == columns[0] and column.type == "bigint"
            for column in COLUMNS[table]
        )
        and (table, columns[0]) not in IDENTITIES
        and table not in {"store_marker", "instance_gate", "store_activation"}
    ]


def _insert_sites(table: str) -> list[tuple[str, int, str | None]]:
    """Every INSERT into ``table`` in a string under ``src/cairn``: the
    module, the line and the column list, or None when it names none."""
    pattern = re.compile(
        rf'\bINSERT\s+INTO\s+(?:"?(?:cairn|cairn_index)"?\s*\.\s*)?'
        rf'"?{re.escape(table)}\b"?\s*(\([^)]*\))?',
        re.IGNORECASE,
    )
    sites = []
    for module in sorted(SOURCE_ROOT.rglob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                text = "".join(
                    str(part.value) if isinstance(part, ast.Constant) else "{}"
                    for part in node.values
                )
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                text = node.value
            else:
                continue
            for match in pattern.finditer(text):
                sites.append(
                    (str(module.relative_to(SOURCE_ROOT)), node.lineno, match[1])
                )
    return sites


@pytest.mark.parametrize(("table", "column"), _integer_primary_keys())
def test_integer_primary_keys_are_named_in_every_insert(
    table: str, column: str
) -> None:
    sites = _insert_sites(table)
    assert sites, f"no INSERT into {table} found: the scan saw nothing"
    unnamed = [
        (module, line)
        for module, line, columns in sites
        if columns is None
        or column not in [name.strip().strip('"') for name in columns[1:-1].split(",")]
    ]
    assert unnamed == []


# --- Keys and indexes ------------------------------------------------------------


def test_unique_column_sets(pg: psycopg.Connection[Any]) -> None:
    assert {
        table: Counter(
            index.columns for index in held.indexes if index.constraint == "u"
        )
        for table, held in read_pg(pg).tables.items()
        if any(index.constraint == "u" for index in held.indexes)
    } == {table: Counter(columns) for table, columns in UNIQUE_CONSTRAINTS.items()}


# Scope segments can exceed PostgreSQL's B-tree entry limit. The digest is
# immutable and works with FIPS-mode OpenSSL. Queries still compare the full
# scope because the digest can collide.
SCOPE_INDEX_EXPRESSION = "hashtextextended(scope_segments, (0)::bigint)"


def test_the_scope_index_uses_immutable_functions_without_openssl(
    pg: psycopg.Connection[Any],
) -> None:
    names = set(re.findall(r"(\w+)\(", SCOPE_INDEX_EXPRESSION))
    assert names and "md5" not in names, SCOPE_INDEX_EXPRESSION
    held = pg.execute(
        "SELECT proname::text, provolatile::text FROM pg_proc WHERE proname = ANY(%s)",
        (sorted(names),),
    ).fetchall()
    assert {name for name, _ in held} == names, held
    assert {volatile for _, volatile in held} == {"i"}, held


def test_explicit_indexes_match_by_name_columns_and_uniqueness(
    pg: psycopg.Connection[Any],
) -> None:
    live = read_pg(pg).tables
    assert {
        index.name: (table, index.columns, index.unique)
        for table, held in live.items()
        for index in held.indexes
        if not index.constraint
    } == EXPLICIT_INDEXES
    assert {
        name.removeprefix(f"{SCHEMA}."): definition
        for held in live.values()
        for name, definition in held.expression_indexes
    } == {
        "memory_proposals_source": (
            f"CREATE INDEX memory_proposals_source ON {SCHEMA}.memory_proposals "
            f"USING btree (realm_id, {SCOPE_INDEX_EXPRESSION}, classification, proposal_id)"
        )
    }


def test_foreign_keys_with_their_actions_and_timing(
    pg: psycopg.Connection[Any],
) -> None:
    live = read_pg(pg).tables
    for table, held in live.items():
        actual = Counter(
            (
                key.columns,
                key.parent,
                key.parent_columns,
                key.on_update,
                key.on_delete,
                key.deferrable,
                key.deferred,
            )
            for key in held.foreign_keys
        )
        expected = Counter(
            (
                key.columns,
                key.parent,
                key.parent_columns,
                key.on_update,
                key.on_delete,
                key.deferrable,
                key.deferred,
            )
            for key in FOREIGN_KEYS
            if key.table == table
        )
        assert actual == expected, table


# --- Foreign-key and identity behaviour ------------------------------------------


class PostgresBackend:
    def __init__(self, connection: psycopg.Connection[Any]) -> None:
        self.connection = connection

    def execute(self, sql: str, params: Sequence[object] = ()) -> list[Any]:
        cursor = self.connection.execute(sql, params)
        return cursor.fetchall() if cursor.description else []

    def commit(self) -> None:
        self.connection.commit()


@pytest.fixture
def postgres_backend(
    postgres_database: PostgresDatabase,
) -> Iterator[PostgresBackend]:
    with pg_connect(postgres_database.conninfo()) as connection:
        connection.execute(f"SET search_path TO {SCHEMA}")
        connection.commit()
        yield PostgresBackend(connection)


def _uuid(n: int) -> str:
    return f"{n:08x}-0000-4000-8000-{n:012x}"


AT = "2026-11-26T12:00:00.000000Z"
DIGEST = bytes(32)
REALM = "default"
INSTANCE = "11111111-1111-4111-8111-111111111111"
PRINCIPAL = _uuid(1)
EVENT = _uuid(2)
ASSERTION = _uuid(3)
FACT = _uuid(4)
SESSION = _uuid(5)
TURN = _uuid(6)
ATTEMPT = _uuid(7)
PREPARATION = _uuid(8)
CLAIM_KEY = _uuid(9)
PROPOSAL = _uuid(10)
CHILD_KEY = _uuid(20)
CHILD_MUTATION = _uuid(21)
OTHER_KEY = _uuid(22)
OTHER_MUTATION = _uuid(23)
_SERIAL = iter(range(100, 1_000_000))


@pytest.fixture(autouse=True)
def _serial_per_case() -> None:
    """Give each case the same sequence of fixture identifiers."""
    global _SERIAL
    _SERIAL = iter(range(100, 1_000_000))


def _idempotency(
    operation: str, key: str, mutation: str
) -> tuple[str, tuple[Any, ...]]:
    return (
        "INSERT INTO idempotency_records (principal_id, operation, "
        "idempotency_key, command_digest, result_schema, result_bytes, "
        "result_digest, mutation_id, original_event_id, created_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            PRINCIPAL,
            operation,
            key,
            DIGEST,
            "cairn.test/v1",
            b"{}",
            DIGEST,
            mutation,
            EVENT,
            AT,
        ),
    )


def _session_operation(operation: str) -> tuple[str, list[tuple[str, tuple[Any, ...]]]]:
    key, mutation = _uuid(next(_SERIAL)), _uuid(next(_SERIAL))
    return mutation, [
        _idempotency(operation, key, mutation),
        (
            "INSERT INTO memory_session_operations (mutation_id, principal_id, "
            "operation, idempotency_key, command_digest, recorded_at) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (mutation, PRINCIPAL, operation, key, DIGEST, AT),
        ),
    ]


def _world() -> tuple[list[tuple[str, tuple[Any, ...]]], str]:
    """The parents every case needs, valid under PostgreSQL CHECKs and insert
    guards; and the preparation's mutation identifier."""
    opened, open_rows = _session_operation("session-open")
    begun, begin_rows = _session_operation("session-begin")
    prepared, prepare_rows = _session_operation("session-prepare")
    claim = _uuid(next(_SERIAL))
    proposed = _uuid(next(_SERIAL))
    proposal_key = _uuid(next(_SERIAL))
    rows: list[tuple[str, tuple[Any, ...]]] = [
        ("INSERT INTO realms (realm_id, created_at) VALUES (%s, %s)", (REALM, AT)),
        (
            "INSERT INTO principals (principal_id, kind, label, created_at) "
            "VALUES (%s, 'human', 'tester', %s)",
            (PRINCIPAL, AT),
        ),
        (
            "INSERT INTO audit_events (chain_kind, chain_identity, sequence, "
            "event_id, recorded_at, previous_hash, event_hash, action_kind, "
            "action_code, outcome, reason_code, canonical_event) "
            "VALUES ('instance', %s, 1, %s, %s, %s, %s, 'system', 'test', 'allow', "
            "'test', %s)",
            (INSTANCE, EVENT, AT, DIGEST, DIGEST, b"{}"),
        ),
        (
            "INSERT INTO assertions (assertion_id, realm_id, scope_segments, "
            "classification, source_type, principal_id, observed_at, metadata, "
            "recorded_at) VALUES (%s, %s, '[]', 'internal', 'human', %s, NULL, "
            "NULL, %s)",
            (ASSERTION, REALM, PRINCIPAL, AT),
        ),
        (
            "INSERT INTO facts (fact_id, realm_id, scope_segments, body, trust, "
            "classification, assertion_id, derived_from, promoted_by, "
            "evidence_id, valid_from, valid_to, recorded_at) VALUES (%s, %s, '[]', "
            "%s, 'candidate', 'internal', %s, NULL, NULL, NULL, NULL, NULL, %s)",
            (FACT, REALM, b"a fact", ASSERTION, AT),
        ),
        *open_rows,
        (
            "INSERT INTO memory_sessions (session_id, instance_id, principal_id, "
            "realm_id, scope_segments, classification, mutation_id) "
            "VALUES (%s, %s, %s, %s, '[]', 'internal', %s)",
            (SESSION, INSTANCE, PRINCIPAL, REALM, opened),
        ),
        *begin_rows,
        (
            "INSERT INTO memory_session_turns (session_id, turn_id, attempt_id, "
            "replaces_turn_id, mutation_id) VALUES (%s, %s, %s, NULL, %s)",
            (SESSION, TURN, ATTEMPT, begun),
        ),
        *prepare_rows,
        (
            "INSERT INTO memory_session_preparations (session_id, turn_id, "
            "payload, payload_digest, mutation_id) VALUES (%s, %s, %s, %s, %s)",
            (SESSION, TURN, b"{}", DIGEST, prepared),
        ),
        _idempotency("session-commit-claim", CLAIM_KEY, claim),
        (
            "INSERT INTO memory_session_commit_claims (principal_id, operation, "
            "idempotency_key, command_digest, session_id, turn_id, "
            "preparation_mutation_id, preparation_digest, mutation_id) "
            "VALUES (%s, 'session-commit-claim', %s, %s, %s, %s, %s, %s, %s)",
            (PRINCIPAL, CLAIM_KEY, DIGEST, SESSION, TURN, prepared, DIGEST, claim),
        ),
        _idempotency("memory-propose", proposal_key, proposed),
    ]
    rows.append(
        (
            "INSERT INTO memory_proposals (proposal_id, source_fact_id, realm_id, "
            "scope_segments, target_segments, classification, reason, "
            "principal_id, operation, idempotency_key, command_digest, "
            "mutation_id, recorded_at) VALUES (%s, %s, %s, '[]', '[]', 'internal', "
            "%s, %s, 'memory-propose', %s, %s, %s, %s)",
            (
                PROPOSAL,
                FACT,
                REALM,
                b"why",
                PRINCIPAL,
                proposal_key,
                DIGEST,
                proposed,
                AT,
            ),
        )
    )
    return rows, prepared


@dataclass(frozen=True)
class Child:
    """A row whose deferred keys reference ``idempotency_records``: its
    operation and idempotency key, and the INSERT given the preparation's
    mutation identifier."""

    operation: str
    key: str
    sql: str
    params: Any


CHILDREN: dict[str, Child] = {
    "memory_session_operations": Child(
        "session-abandon",
        CHILD_KEY,
        "INSERT INTO memory_session_operations (mutation_id, principal_id, "
        "operation, idempotency_key, command_digest, recorded_at) "
        "VALUES (%s, %s, 'session-abandon', %s, %s, %s)",
        lambda prepared: (CHILD_MUTATION, PRINCIPAL, CHILD_KEY, DIGEST, AT),
    ),
    "memory_session_commit_claims": Child(
        "session-commit-claim",
        CHILD_KEY,
        "INSERT INTO memory_session_commit_claims (principal_id, operation, "
        "idempotency_key, command_digest, session_id, turn_id, "
        "preparation_mutation_id, preparation_digest, mutation_id) "
        "VALUES (%s, 'session-commit-claim', %s, %s, %s, %s, %s, %s, %s)",
        lambda prepared: (
            PRINCIPAL,
            CHILD_KEY,
            DIGEST,
            SESSION,
            TURN,
            prepared,
            DIGEST,
            CHILD_MUTATION,
        ),
    ),
    # The insert guard needs the world's commit claim, so the terminal uses
    # the claim's idempotency key.
    "memory_session_terminals": Child(
        "session-commit",
        CLAIM_KEY,
        "INSERT INTO memory_session_terminals (session_id, turn_id, "
        "preparation_mutation_id, preparation_digest, state, mutation_id, "
        "principal_id, operation, idempotency_key, command_digest, recorded_at, "
        "result, custody_mutation_id, custody_event_id, custody_assertion_id) "
        "VALUES (%s, %s, %s, %s, 'skipped', %s, %s, 'session-commit', %s, %s, %s, %s, "
        "NULL, NULL, NULL)",
        lambda prepared: (
            SESSION,
            TURN,
            prepared,
            DIGEST,
            CHILD_MUTATION,
            PRINCIPAL,
            CLAIM_KEY,
            DIGEST,
            AT,
            b"{}",
        ),
    ),
    "memory_proposals": Child(
        "memory-propose",
        CHILD_KEY,
        "INSERT INTO memory_proposals (proposal_id, source_fact_id, realm_id, "
        "scope_segments, target_segments, classification, reason, principal_id, "
        "operation, idempotency_key, command_digest, mutation_id, recorded_at) "
        "VALUES (%s, %s, %s, '[]', '[]', 'internal', %s, %s, 'memory-propose', %s, %s, "
        "%s, %s)",
        lambda prepared: (
            _uuid(11),
            FACT,
            REALM,
            b"another",
            PRINCIPAL,
            CHILD_KEY,
            DIGEST,
            CHILD_MUTATION,
            AT,
        ),
    ),
    "memory_proposal_decisions": Child(
        "memory-proposal-reject",
        CHILD_KEY,
        "INSERT INTO memory_proposal_decisions (proposal_id, state, principal_id, "
        "operation, idempotency_key, command_digest, mutation_id, recorded_at, "
        "reason, evidence_id, promoted_fact_id, target_classification) "
        "VALUES (%s, 'rejected', %s, 'memory-proposal-reject', %s, %s, %s, %s, %s, "
        "NULL, NULL, NULL)",
        lambda prepared: (
            PROPOSAL,
            PRINCIPAL,
            CHILD_KEY,
            DIGEST,
            CHILD_MUTATION,
            AT,
            b"no",
        ),
    ),
}
MUTATION_KEY = ("mutation_id",)
COMMAND_KEY = ("principal_id", "operation", "idempotency_key")


def _deferred_keys() -> list[ForeignKey]:
    return [key for key in FOREIGN_KEYS if key.deferred]


def _key_id(key: ForeignKey) -> str:
    return f"{key.table}({','.join(key.columns)})"


def test_every_deferred_key_has_a_behavioural_case() -> None:
    keys = _deferred_keys()
    assert keys, "no deferred key found at all"
    for key in keys:
        assert key.table in CHILDREN, f"no case for {_key_id(key)}"
        assert key.parent == "idempotency_records", _key_id(key)
        assert (key.columns, key.parent_columns) in (
            (MUTATION_KEY, MUTATION_KEY),
            (COMMAND_KEY, COMMAND_KEY),
        ), _key_id(key)


def _write_world(backend: PostgresBackend) -> str:
    """Commits the world and returns the preparation's mutation identifier."""
    rows, prepared = _world()
    for sql, params in rows:
        backend.execute(sql, params)
    backend.commit()
    return prepared


def _deferred_case(
    backend: PostgresBackend, key: ForeignKey, parent_later: bool
) -> None:
    """After the world, opens a transaction holding the child with only its
    *other* deferred key satisfied and, when ``parent_later``, then the
    parent this key needs. Leaves the transaction for the caller to commit:
    every statement here must be accepted."""
    child = CHILDREN[key.table]
    prepared = _write_world(backend)
    if key.columns == MUTATION_KEY:
        other = _idempotency(child.operation, child.key, OTHER_MUTATION)
        parent = _idempotency(child.operation, OTHER_KEY, CHILD_MUTATION)
    else:
        other = _idempotency(child.operation, OTHER_KEY, CHILD_MUTATION)
        parent = _idempotency(child.operation, child.key, OTHER_MUTATION)
    backend.execute(*other)
    backend.execute(child.sql, child.params(prepared))
    if parent_later:
        backend.execute(*parent)


def _children(backend: PostgresBackend, table: str) -> int:
    (row,) = backend.execute(
        f"SELECT count(*) FROM {table} WHERE mutation_id = %s", (CHILD_MUTATION,)
    )
    return int(row[0])


@pytest.mark.parametrize("key", _deferred_keys(), ids=_key_id)
def test_deferred_key_child_before_parent_commits_on_postgres(
    key: ForeignKey, postgres_backend: PostgresBackend
) -> None:
    _deferred_case(postgres_backend, key, parent_later=True)
    postgres_backend.commit()
    assert _children(postgres_backend, key.table) == 1


@pytest.mark.parametrize("key", _deferred_keys(), ids=_key_id)
def test_deferred_key_child_without_parent_fails_at_commit_on_postgres(
    key: ForeignKey, postgres_backend: PostgresBackend
) -> None:
    _deferred_case(postgres_backend, key, parent_later=False)
    with pytest.raises(errors.ForeignKeyViolation) as refused:
        postgres_backend.commit()
    assert refused.value.diag.constraint_name == key.name
    assert _children(postgres_backend, key.table) == 0


def test_projection_work_sequence_increases(postgres_backend: PostgresBackend) -> None:
    _write_world(postgres_backend)
    values = []
    for work in (_uuid(30), _uuid(31)):
        ((value,),) = postgres_backend.execute(
            "INSERT INTO projection_outbox (work_id, kind, fact_id, "
            "mutation_id, created_at, attempts) "
            "VALUES (%s, 'fact-rebuild', %s, NULL, %s, 0) RETURNING sequence",
            (work, FACT, AT),
        )
        values.append(value)
    postgres_backend.commit()
    assert values[0] < values[1]


def _run_without_docker(tmp_path: Path, required: bool) -> str:
    empty = tmp_path / ("required" if required else "ordinary")
    empty.mkdir()
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PYTEST_", "CAIRN_"))
    }
    # No docker client on PATH: the PostgreSQL plugin finds none
    # (``docker_unavailable``).
    environment["PATH"] = str(empty)
    if required:
        environment["CAIRN_REQUIRE_POSTGRES"] = "1"
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--no-cov",
            "-p",
            "no:cacheprovider",
            "-n",
            "0",
            "-rA",
            "tests/catalogue/test_pg_baseline.py::test_primary_keys",
            "tests/catalogue/test_pg_baseline.py::test_every_deferred_key_has_a_behavioural_case",
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    return run.stdout + run.stderr


def test_required_postgres_changes_outcome_without_docker(
    tmp_path: Path,
) -> None:
    ordinary = _run_without_docker(tmp_path, required=False)
    required = _run_without_docker(tmp_path, required=True)
    summary = ordinary.strip().splitlines()[-1]
    assert " skipped" in summary and "error" not in summary, summary
    assert " passed" in summary, summary
    assert " failed" not in summary, summary
    assert "docker_unavailable" in ordinary
    summary = required.strip().splitlines()[-1]
    assert " skipped" not in summary and (" failed" in summary or " error" in summary)
    assert " passed" in summary, summary
    assert "docker_unavailable" in required


# --- Store singletons ------------------------------------------------------------


def _singleton_rows(pg: psycopg.Connection[Any], table: str) -> list[tuple[Any, ...]]:
    return pg.execute(f"SELECT * FROM {SCHEMA}.{table}").fetchall()


def test_store_marker_holds_the_marker_alone(pg: psycopg.Connection[Any]) -> None:
    assert _singleton_rows(pg, "store_marker") == [(1, pg_catalogue.STORE_MARKER)]


def test_instance_gate_holds_one_unowned_row(pg: psycopg.Connection[Any]) -> None:
    assert _singleton_rows(pg, "instance_gate") == [(1, 0, None)]


def test_the_activation_receipt_requires_canonical_values(
    pg: psycopg.Connection[Any],
) -> None:
    assert _singleton_rows(pg, "store_activation") == []
    # Only the table's owner may insert one.
    pg.execute("SET ROLE cairn_owner")
    insert = "INSERT INTO cairn.store_activation VALUES (%s, %s, %s, %s)"
    run_id = _uuid(0xAB)
    digest = bytes(range(32))
    for values, constraint in (
        ((2, run_id, digest, AT), "ck_store_activation_singleton"),
        ((1, run_id.upper(), digest, AT), "ck_store_activation_run_id"),
        (
            (1, run_id.replace("-4000-", "-7000-"), digest, AT),
            "ck_store_activation_run_id",
        ),
        ((1, run_id, digest[:-1], AT), "ck_store_activation_archive"),
        (
            (1, run_id, digest, AT.replace("Z", "+00:00")),
            "ck_store_activation_created_at",
        ),
    ):
        with pytest.raises(errors.CheckViolation) as refused, pg.transaction():
            pg.execute(insert, values)
        assert refused.value.diag.constraint_name == constraint
    pg.execute(insert, (1, run_id, digest, AT))
    with pytest.raises(errors.UniqueViolation) as duplicate, pg.transaction():
        pg.execute(insert, (1, _uuid(0xAC), digest, AT))
    assert duplicate.value.diag.constraint_name == "pk_store_activation"
    assert _singleton_rows(pg, "store_activation") == [(1, run_id, digest, AT)]


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE cairn.store_activation SET created_at = '2026-11-27T12:00:00.000000Z'",
        "DELETE FROM cairn.store_activation",
        "TRUNCATE cairn.store_activation",
    ],
    ids=["update", "delete", "truncate"],
)
def test_the_owner_cannot_change_or_remove_a_receipt(
    postgres_database: PostgresDatabase, statement: str
) -> None:
    with pg_connect(postgres_database.owner.conninfo()) as owner:
        owner.execute(
            "INSERT INTO cairn.store_activation VALUES (1, %s, NULL, %s)",
            (_uuid(1), AT),
        )
        before = _singleton_rows(owner, "store_activation")
        with pytest.raises(psycopg.Error) as refused, owner.transaction():
            owner.execute(statement)
        assert (refused.value.sqlstate, refused.value.diag.message_primary) == (
            "23Q01",
            "immutable_store_activation",
        )
        assert _singleton_rows(owner, "store_activation") == before


@pytest.mark.parametrize(
    ("table", "values", "refusal", "constraint"),
    [
        ("store_marker", (1, 0x43414952), errors.UniqueViolation, "pk_store_marker"),
        (
            "store_marker",
            (2, 0x43414952),
            errors.CheckViolation,
            "ck_store_marker_singleton",
        ),
        # A wrong marker in the one legal position: the CHECK refuses it
        # before the primary key is consulted.
        ("store_marker", (1, 0), errors.CheckViolation, "ck_store_marker_marker"),
        ("instance_gate", (1, 0, None), errors.UniqueViolation, "pk_instance_gate"),
        (
            "instance_gate",
            (2, 0, None),
            errors.CheckViolation,
            "ck_instance_gate_singleton",
        ),
    ],
)
def test_a_second_row_is_refused(
    table: str,
    values: tuple[Any, ...],
    refusal: type[psycopg.Error],
    constraint: str,
    pg: psycopg.Connection[Any],
) -> None:
    placeholders = ", ".join(["%s"] * len(values))
    with pytest.raises(refusal) as refused:
        pg.execute(f"INSERT INTO {SCHEMA}.{table} VALUES ({placeholders})", values)
    assert refused.value.diag.constraint_name == constraint
    pg.rollback()
    assert len(_singleton_rows(pg, table)) == 1


@pytest.mark.parametrize(
    ("table", "assignment", "constraint"),
    [
        ("instance_gate", "singleton = 2", "ck_instance_gate_singleton"),
        ("instance_gate", "epoch = -1", "ck_instance_gate_epoch"),
    ],
)
def test_the_singleton_constraints_refuse_a_changed_row(
    table: str, assignment: str, constraint: str, pg: psycopg.Connection[Any]
) -> None:
    # With the triggers held off: the gate's ownership trigger would refuse
    # a changed epoch before the CHECK is reached.
    pg.execute("SET LOCAL session_replication_role = replica")
    with pytest.raises(errors.CheckViolation) as refused:
        pg.execute(f"UPDATE {SCHEMA}.{table} SET {assignment}")
    assert refused.value.diag.constraint_name == constraint


@pytest.mark.parametrize(
    ("table", "event", "sql"),
    [
        ("instance_gate", "DELETE", f"DELETE FROM {SCHEMA}.instance_gate"),
        ("store_marker", "DELETE", f"DELETE FROM {SCHEMA}.store_marker"),
        ("store_marker", "UPDATE", f"UPDATE {SCHEMA}.store_marker SET marker = marker"),
    ],
    ids=["gate-delete", "marker-delete", "marker-update"],
)
def test_a_singleton_row_is_refused_by_its_trigger(
    table: str, event: str, sql: str, pg: psycopg.Connection[Any]
) -> None:
    """By trg_<table>_no_delete or _no_update, with the message the manifest
    lists; test_pg_triggers.py shows the same as a plain role and for
    TRUNCATE."""
    (message,) = {
        entry["message"]
        for entry in pg_catalogue.manifest()["triggers"]
        if (entry["table"], entry["event"]) == (table, event)
    }
    before = _singleton_rows(pg, table)
    sqlstate = text = None
    try:
        pg.execute(sql)
    except psycopg.Error as error:
        sqlstate, text = error.sqlstate, error.diag.message_primary
    pg.rollback()
    assert (sqlstate, text) == ("23Q01", message)
    assert _singleton_rows(pg, table) == before
