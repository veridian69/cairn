"""The definition digest of the PostgreSQL baseline (plan slice 3, Task B4).

``cairn.catalogue.pg_definition`` reads what the two Cairn schemas define
from ``pg_catalog`` and hashes a canonical form of it. These tests hold it
to four things: the same baseline built twice gives the digest the
manifest pins; so does its first restore from a pg_dump archive; each kind
of definition change moves it; and what is not
definition (rows, grants, statistics, a constraint's validation state, a
sequence's value, the session's search_path) does not.

Every mutation runs as the bootstrap superuser on the test's own clone, and
is first shown to have taken effect in the catalogue, so a digest that
stays equal is never explained by a statement that did nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from psycopg import sql
from support import pg_catalogue
from support.pg_tools import postgres_tools
from support.postgres import PostgresDatabase, PostgresServer, server_for

from cairn.catalogue.pg_definition import (
    SCHEMAS,
    definition_digest,
    definition_document,
)
from cairn.catalogue.pg_migration import apply_baseline, initialise_instance
from cairn.catalogue.pg_privileges import apply_privileges

type Connection = psycopg.Connection[Any]


def _one(
    connection: Connection, query: str | sql.Composed, parameters: Any = None
) -> Any:
    row = connection.execute(query, parameters).fetchone()
    assert row is not None, query
    return row[0]


@pytest.fixture
def pg(postgres_database: PostgresDatabase) -> Iterator[Connection]:
    with psycopg.connect(
        postgres_database.conninfo().reveal(), autocommit=True
    ) as connection:
        yield connection


@pytest.fixture(params=["public"])
def fresh(
    postgres_server: PostgresServer, request: pytest.FixtureRequest
) -> Iterator[Connection]:
    """A database built from nothing, as the template step builds the
    template, after a throwaway object has moved the OID counter on, so its
    OIDs cannot match a clone's; pgvector in the schema the parameter names,
    quoted, on the build's path after public."""
    schema = request.param
    name = f"t_fresh_{uuid.uuid4().hex}"
    with psycopg.connect(
        postgres_server.conninfo().reveal(), autocommit=True
    ) as maintenance:
        maintenance.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            with psycopg.connect(postgres_server.conninfo(name).reveal()) as build:
                place = sql.Identifier(schema)
                if schema != "public":
                    build.execute(sql.SQL("CREATE SCHEMA {}").format(place))
                build.execute(
                    sql.SQL("CREATE EXTENSION vector WITH SCHEMA {}").format(place)
                )
                build.execute(sql.SQL("SET search_path = public, {}").format(place))
                build.execute("CREATE TABLE public.throwaway (a bigint, b text)")
                build.execute("DROP TABLE public.throwaway")
                build.execute(pg_catalogue.baseline_sql())
            with psycopg.connect(
                postgres_server.conninfo(name).reveal(), autocommit=True
            ) as connection:
                yield connection
        finally:
            maintenance.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(name)
                )
            )


# --- Separate builds ------------------------------------------------------------


@pytest.mark.parametrize("fresh", ["public", "probe_ext", "user"], indirect=True)
def test_separate_builds_give_the_pinned_digest(
    pg: Connection, fresh: Connection
) -> None:
    """Design note 1, decision 6: wherever pgvector is, ``"user"`` (which
    passes the name rule but must be quoted) among them, one digest. The
    vector columns record the extension, not the schema."""
    oid = "SELECT 'cairn.assertions'::regclass::oid"
    assert _one(pg, oid) != _one(fresh, oid), "the builds share an OID history"
    assert definition_document(pg) == definition_document(fresh)
    assert definition_digest(pg) == definition_digest(fresh)
    assert definition_digest(pg) == pg_catalogue.manifest()["definition_digest"]
    columns = [
        (relation["name"], column["name"], column["type"], column["type_schema"])
        + (column["type_extension"], column["type_name"])
        + (column["type_modifier"], column["storage"])
        for relation in definition_document(fresh)["relations"]
        for column in relation["columns"]
        if column["type_extension"] is not None
    ]
    assert columns == [
        ("fact_chunk", "embedding", None, None, "vector", "vector", -1, "m"),
        ("fact_question", "embedding", None, None, "vector", "vector", -1, "m"),
        ("fact_state", "pooled", None, None, "vector", "vector", -1, "m"),
    ]


def test_the_document_covers_each_kind_of_definition(pg: Connection) -> None:
    document = definition_document(pg)
    assert document["schemas"] == sorted(SCHEMAS)
    for section in ("relations", "constraints", "indexes", "functions", "triggers"):
        assert document[section], section
    owners = sorted(
        (sequence["owned_by"]["table"], sequence["owned_by"]["column"])
        for sequence in document["sequences"]
    )
    assert owners == [("attic_payloads", "id"), ("projection_outbox", "sequence")]
    assert {
        (sequence["owned_by"]["schema"], sequence["owned_by"]["dependency"])
        for sequence in document["sequences"]
    } == {("cairn", "i")}
    # Foreign keys' internal triggers carry OIDs in their names; they are
    # left out, and the constraint they serve is present.
    assert not any("RI_ConstraintTrigger" in t["name"] for t in document["triggers"])
    assert any(c["kind"] == "f" for c in document["constraints"])
    # Held so that adding one moves the digest; the baseline has none.
    assert document["rules"] == document["policies"] == document["inheritance"] == []


# --- A dump and its first restore -----------------------------------------------


@contextmanager
def _provisioned(
    pytestconfig: pytest.Config, schema: str, *, cairn: bool
) -> Iterator[PostgresDatabase]:
    """A database provisioned as every test database is (the roles, then
    the manifest's database privileges), with pgvector in ``schema`` and
    ``USAGE`` on it for the three roles; with ``cairn``, the baseline
    applied by the runner as ``cairn_owner``, the object grants and an
    initialised instance; without, nothing of Cairn's, as a restore's
    target is. Dropped afterwards."""
    server = server_for(pytestconfig, "postgres_server")
    server.ensure_server()
    name = f"t_round_trip_{uuid.uuid4().hex}"
    with psycopg.connect(
        server.public().conninfo().reveal(), autocommit=True
    ) as maintenance:
        maintenance.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(
                sql.Identifier(name)
            )
        )
    try:
        server.provision_database(name, "granted")
        database = server.database(name)
        with psycopg.connect(database.conninfo().reveal(), autocommit=True) as build:
            place = sql.Identifier(schema)
            if schema != "public":
                build.execute(sql.SQL("CREATE SCHEMA {}").format(place))
            build.execute(
                sql.SQL("CREATE EXTENSION vector WITH SCHEMA {}").format(place)
            )
            build.execute(
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}, {}, {}").format(
                    place,
                    sql.Identifier(pg_catalogue.OWNER),
                    sql.Identifier(pg_catalogue.APP),
                    sql.Identifier(pg_catalogue.BACKUP),
                )
            )
        if cairn:
            owner = database.owner.login()
            apply_baseline(owner, lambda: datetime.now(UTC))
            apply_privileges(owner)
            initialise_instance(owner, uuid.uuid4(), datetime.now(UTC))
        yield database
    finally:
        server.drop_database(name)


@pytest.mark.postgres
@pytest.mark.parametrize("schema", ["public", "probe_ext"])
def test_the_first_restore_of_a_dump_gives_the_pinned_digest(
    pytestconfig: pytest.Config, schema: str
) -> None:
    """Plan slice 8, PR 8.0: a backup is a pg_dump archive restored by
    pg_restore, and restore and start-up both require the pinned digest.
    So the baseline's definitions must read back from their own printed
    form unchanged: a database the runner built, dumped by ``cairn_backup``
    and restored once by ``cairn_owner`` into an empty database, with the
    pinned image's own tools, holds exactly the pinned definitions, with
    pgvector in ``public`` or in another schema on both sides. A CHECK that
    used BETWEEN inside an AND did not (the baseline's header says why)."""
    tools = postgres_tools(pytestconfig)
    pinned = pg_catalogue.manifest()["definition_digest"]
    with _provisioned(pytestconfig, schema, cairn=True) as source:
        archive = tools.dump(source.backup, "--schema=cairn", "--schema=cairn_index")
        with _provisioned(pytestconfig, schema, cairn=False) as target:
            tools.restore(
                target.owner,
                archive,
                "--single-transaction",
                "--no-owner",
                "--no-acl",
                "--exit-on-error",
            )
            with psycopg.connect(target.conninfo().reveal()) as restored:
                instances = _one(
                    restored, "SELECT count(*) FROM cairn.catalogue_metadata"
                )
                restored_digest = definition_digest(restored)
        with psycopg.connect(source.conninfo().reveal()) as built:
            source_digest = definition_digest(built)
    assert instances == 1
    assert source_digest == pinned
    assert restored_digest == pinned


# --- Changes that move the digest -------------------------------------------------


def _column(pg: Connection, table: str, column: str, expression: str) -> Any:
    return _one(
        pg,
        f"SELECT {expression} FROM pg_attribute a "
        "LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
        "LEFT JOIN pg_collation co ON co.oid = a.attcollation "
        "WHERE a.attrelid = %s::regclass AND a.attname = %s",
        (table, column),
    )


def _constraint(pg: Connection, name: str, expression: str) -> Any:
    return _one(
        pg,
        f"SELECT {expression} FROM pg_constraint k "
        "WHERE k.connamespace = 'cairn'::regnamespace AND k.conname = %s",
        (name,),
    )


def _trigger(pg: Connection, table: str, name: str) -> tuple[Any, ...] | None:
    return pg.execute(
        "SELECT pg_get_triggerdef(oid), tgenabled FROM pg_trigger "
        "WHERE tgrelid = %s::regclass AND tgname = %s",
        (table, name),
    ).fetchone()


def _function(pg: Connection, signature: str, column: str) -> Any:
    return _one(
        pg, f"SELECT {column} FROM pg_proc WHERE oid = %s::regprocedure", (signature,)
    )


def _column_type(pg: Connection) -> None:
    pg.execute("ALTER TABLE cairn.projection_outbox ALTER COLUMN attempts TYPE integer")
    assert (
        _column(
            pg,
            "cairn.projection_outbox",
            "attempts",
            "format_type(a.atttypid, a.atttypmod)",
        )
        == "integer"
    )


def _column_default(pg: Connection) -> None:
    assert _column(pg, "cairn.projection_outbox", "attempts", "d.adbin") is None
    pg.execute(
        "ALTER TABLE cairn.projection_outbox ALTER COLUMN attempts SET DEFAULT 0"
    )
    assert (
        _column(
            pg, "cairn.projection_outbox", "attempts", "pg_get_expr(d.adbin, d.adrelid)"
        )
        == "0"
    )


def _check_expression(pg: Connection) -> None:
    pg.execute(
        "ALTER TABLE cairn.projection_outbox "
        "DROP CONSTRAINT ck_projection_outbox_attempts, "
        "ADD CONSTRAINT ck_projection_outbox_attempts CHECK (attempts >= 1)"
    )
    assert (
        _constraint(pg, "ck_projection_outbox_attempts", "pg_get_constraintdef(k.oid)")
        == "CHECK ((attempts >= 1))"
    )


def _key_timing(pg: Connection) -> None:
    assert _constraint(pg, "fk_projection_outbox_fact", "k.condeferrable") is False
    pg.execute(
        "ALTER TABLE cairn.projection_outbox ALTER CONSTRAINT "
        "fk_projection_outbox_fact DEFERRABLE INITIALLY DEFERRED"
    )
    assert _constraint(pg, "fk_projection_outbox_fact", "k.condeferrable") is True
    assert _constraint(pg, "fk_projection_outbox_fact", "k.condeferred") is True


def _index_column(pg: Connection) -> None:
    pg.execute("DROP INDEX cairn.ix_projection_outbox_created")
    pg.execute(
        "CREATE INDEX ix_projection_outbox_created ON cairn.projection_outbox (attempts)"
    )
    assert _one(
        pg, "SELECT pg_get_indexdef('cairn.ix_projection_outbox_created'::regclass)"
    ).endswith("(attempts)")


def _index_fastupdate(pg: Connection) -> None:
    # The search index takes each vector at once (design note 3, decision
    # 17); a pending list would defer that work to a later write.
    index = "cairn_index.ix_attic_search_vector"
    options = "SELECT reloptions FROM pg_class WHERE oid = %s::regclass"
    assert _one(pg, options, (index,)) == ["fastupdate=off"]
    pg.execute(f"ALTER INDEX {index} SET (fastupdate = on)")
    assert _one(pg, options, (index,)) == ["fastupdate=on"]
    assert _one(pg, "SELECT pg_get_indexdef(%s::regclass)", (index,)).endswith(
        "USING gin (vector) WITH (fastupdate='on')"
    )


def _trigger_message(pg: Connection) -> None:
    before = _trigger(pg, "cairn.assertions", "trg_assertions_no_delete")
    assert before is not None and "'immutable_assertion'" in before[0]
    pg.execute("DROP TRIGGER trg_assertions_no_delete ON cairn.assertions")
    pg.execute(before[0].replace("'immutable_assertion'", "'immutable_altered'"))
    after = _trigger(pg, "cairn.assertions", "trg_assertions_no_delete")
    assert after is not None and "'immutable_altered'" in after[0]


def _function_body(pg: Connection) -> None:
    body = _function(pg, "cairn.refuse()", "prosrc")
    definition = _function(pg, "cairn.refuse()", "pg_get_functiondef(oid)")
    marker = "AS $function$"
    assert marker in definition
    pg.execute(definition.replace(marker, marker + "\n-- altered", 1))
    assert _function(pg, "cairn.refuse()", "prosrc") == "\n-- altered" + body


def _dropped_trigger(pg: Connection) -> None:
    pg.execute("DROP TRIGGER trg_assertions_no_update ON cairn.assertions")
    assert _trigger(pg, "cairn.assertions", "trg_assertions_no_update") is None


def _function_config(pg: Connection) -> None:
    assert _function(pg, "cairn.json_valid(text)", "proconfig") == [
        "search_path=pg_catalog, pg_temp",
        "standard_conforming_strings=on",
    ]
    pg.execute("ALTER FUNCTION cairn.json_valid(text) SET search_path = pg_catalog")
    assert "search_path=pg_catalog" in _function(
        pg, "cairn.json_valid(text)", "proconfig"
    )


def _column_collation(pg: Connection) -> None:
    assert _column(pg, "cairn.principals", "kind", "co.collname") == "C"
    pg.execute(
        'ALTER TABLE cairn.principals ALTER COLUMN kind TYPE text COLLATE "POSIX"'
    )
    assert _column(pg, "cairn.principals", "kind", "co.collname") == "POSIX"


def _disabled_trigger(pg: Connection) -> None:
    # Kept in the digest by choice (see the module): a disabled immutability
    # trigger enforces nothing while its definition reads the same.
    pg.execute("ALTER TABLE cairn.assertions DISABLE TRIGGER trg_assertions_no_update")
    after = _trigger(pg, "cairn.assertions", "trg_assertions_no_update")
    assert after is not None and after[1] == "D"


def _external_cascading_key(pg: Connection) -> None:
    # A key in another schema that cascades a delete into a Cairn table's
    # referencing rows is an edge on the Cairn table.
    pg.execute(
        "CREATE TABLE public.outside (s bigint "
        "REFERENCES cairn.projection_outbox (sequence) ON DELETE CASCADE)"
    )
    assert (
        _one(
            pg,
            "SELECT count(*) FROM pg_constraint WHERE contype = 'f' "
            "AND confrelid = 'cairn.projection_outbox'::regclass "
            "AND conrelid = 'public.outside'::regclass",
        )
        == 1
    )


def _internal_triggers_disabled(pg: Connection) -> None:
    # ENABLE TRIGGER USER does not re-enable the engine's own triggers, so
    # the key on cairn.credentials is left unenforced.
    pg.execute("ALTER TABLE cairn.credentials DISABLE TRIGGER ALL")
    pg.execute("ALTER TABLE cairn.credentials ENABLE TRIGGER USER")
    states = pg.execute(
        "SELECT DISTINCT tgisinternal, tgenabled::text FROM pg_trigger "
        "WHERE tgrelid = 'cairn.credentials'::regclass ORDER BY 1"
    ).fetchall()
    assert states == [(False, "O"), (True, "D")]


def _added_rule(pg: Connection) -> None:
    # A rule that writes on: every insert into realms also runs its action.
    pg.execute(
        "CREATE RULE probe_also AS ON INSERT TO cairn.realms "
        "DO ALSO SELECT pg_catalog.now()"
    )
    assert (
        _one(
            pg,
            "SELECT count(*) FROM pg_rewrite "
            "WHERE ev_class = 'cairn.realms'::regclass AND rulename = 'probe_also'",
        )
        == 1
    )


def _added_policy(pg: Connection) -> None:
    pg.execute("CREATE POLICY probe_hide ON cairn.principals USING (false)")
    assert (
        _one(
            pg,
            "SELECT count(*) FROM pg_policy "
            "WHERE polrelid = 'cairn.principals'::regclass AND polname = 'probe_hide'",
        )
        == 1
    )


def _vector_typmod(pg: Connection) -> None:
    # A vector of another size (design note 1, decision 6), still inline: a
    # change of type resets the storage to the type's own.
    pg.execute(
        "ALTER TABLE cairn_index.fact_chunk ALTER COLUMN embedding TYPE vector(1023), "
        "ALTER COLUMN embedding SET STORAGE PLAIN"
    )
    assert _column(pg, "cairn_index.fact_chunk", "embedding", "a.attstorage") == "p"
    assert _column(pg, "cairn_index.fact_chunk", "embedding", "a.atttypmod") == 1023


def _vector_storage(pg: Connection) -> None:
    # Out of line: a scan would detoast every vector it reads.
    pg.execute(
        "ALTER TABLE cairn_index.fact_state ALTER COLUMN pooled SET STORAGE EXTERNAL"
    )
    assert _column(pg, "cairn_index.fact_state", "pooled", "a.attstorage") == "e"


def _added_child_table(pg: Connection) -> None:
    # The child lives outside the two schemas; its rows join the parent's.
    pg.execute("CREATE TABLE public.probe_child () INHERITS (cairn.realms)")
    assert pg.execute(
        "SELECT inhparent::regclass::text, inhrelid::regclass::text "
        "FROM pg_inherits WHERE inhrelid = 'public.probe_child'::regclass"
    ).fetchall() == [("cairn.realms", "probe_child")]


CHANGES: dict[str, Callable[[Connection], None]] = {
    "column type": _column_type,
    "column default": _column_default,
    "check expression": _check_expression,
    "key timing": _key_timing,
    "index column": _index_column,
    "index fastupdate": _index_fastupdate,
    "trigger message": _trigger_message,
    "function body": _function_body,
    "dropped trigger": _dropped_trigger,
    "function config": _function_config,
    "column collation": _column_collation,
    "disabled trigger": _disabled_trigger,
    "an external cascading key": _external_cascading_key,
    "internal triggers disabled": _internal_triggers_disabled,
    "an added rule": _added_rule,
    "an added policy": _added_policy,
    "an added child table": _added_child_table,
    "vector typmod": _vector_typmod,
    "vector storage": _vector_storage,
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES.keys())
def test_a_definition_change_moves_the_digest(
    pg: Connection, change: Callable[[Connection], None]
) -> None:
    before = definition_digest(pg)
    change(pg)
    assert definition_digest(pg) != before


# --- Changes that do not ----------------------------------------------------------


def _rows(pg: Connection) -> None:
    pg.execute(
        "INSERT INTO cairn.realms (realm_id, created_at) "
        "VALUES ('alpha', '2026-11-27T00:00:00.000000Z')"
    )
    assert _one(pg, "SELECT count(*) FROM cairn.realms") == 1


def _grant(pg: Connection) -> None:
    # The template holds the privilege manifest's grants, so the ACL is
    # not empty; PUBLIC holds none of these, and the ACL changes.
    acl = "SELECT relacl::text[] FROM pg_class WHERE oid = 'cairn.realms'::regclass"
    before = _one(pg, acl)
    assert (
        _one(
            pg,
            "SELECT has_schema_privilege('public', 'cairn', 'USAGE') "
            "OR has_table_privilege('public', 'cairn.realms', 'SELECT') "
            "OR has_function_privilege('public', 'cairn.refuse()', 'EXECUTE')",
        )
        is False
    )
    pg.execute("GRANT USAGE ON SCHEMA cairn TO PUBLIC")
    pg.execute("GRANT SELECT, INSERT ON cairn.realms TO PUBLIC")
    pg.execute("GRANT EXECUTE ON FUNCTION cairn.refuse() TO PUBLIC")
    assert _one(pg, acl) != before


def _analyze(pg: Connection) -> None:
    query = "SELECT reltuples FROM pg_class WHERE oid = 'cairn.store_marker'::regclass"
    assert _one(pg, query) == -1
    pg.execute("ANALYZE cairn.store_marker")
    assert _one(pg, query) == 1


def _not_valid(constraint: str) -> Callable[[Connection], None]:
    def change(pg: Connection) -> None:
        # Dropped and added back NOT VALID: convalidated is false and the
        # definition is the same. The digest leaves validation state out;
        # the verifier's engine check reports it (Task D1, a later PR).
        definition = _constraint(pg, constraint, "pg_get_constraintdef(k.oid)")
        pg.execute(
            sql.SQL(
                "ALTER TABLE cairn.projection_outbox DROP CONSTRAINT {name}, "
                "ADD CONSTRAINT {name} {definition} NOT VALID"
            ).format(name=sql.Identifier(constraint), definition=sql.SQL(definition))
        )
        assert _constraint(pg, constraint, "k.convalidated") is False
        assert _constraint(pg, constraint, "pg_get_constraintdef(k.oid)") == (
            definition + " NOT VALID"
        )

    return change


def _sequence_value(pg: Connection) -> None:
    sequence = _one(
        pg, "SELECT pg_get_serial_sequence('cairn.projection_outbox', 'sequence')"
    )
    pg.execute("SELECT setval(%s, 42)", (sequence,))
    assert (
        _one(pg, sql.SQL("SELECT last_value FROM {}").format(sql.SQL(sequence))) == 42
    )


UNCHANGED: dict[str, Callable[[Connection], None]] = {
    "rows": _rows,
    "grant": _grant,
    "analyze": _analyze,
    "check not valid": _not_valid("ck_projection_outbox_attempts"),
    "key not valid": _not_valid("fk_projection_outbox_fact"),
    "sequence value": _sequence_value,
}


@pytest.mark.parametrize("change", UNCHANGED.values(), ids=UNCHANGED.keys())
def test_what_is_not_definition_leaves_the_digest(
    pg: Connection, change: Callable[[Connection], None]
) -> None:
    before = definition_document(pg)
    change(pg)
    assert definition_document(pg) == before


def test_the_session_search_path_does_not_reach_the_digest(pg: Connection) -> None:
    probe = "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s"
    key = ("fk_projection_outbox_fact",)
    pg.execute("SET search_path = cairn, cairn_index, public")
    qualified_off = _one(pg, probe, key)
    inside = definition_document(pg)
    assert _one(pg, "SHOW search_path") == "cairn, cairn_index, public"
    pg.execute("RESET search_path")
    qualified_on = _one(pg, probe, key)
    # The deparser does qualify by search_path, so the case can fail.
    assert qualified_off != qualified_on
    assert definition_document(pg) == inside


def test_the_document_restores_the_callers_transaction_settings(
    postgres_database: PostgresDatabase,
) -> None:
    with psycopg.connect(postgres_database.conninfo().reveal()) as connection:
        connection.execute("SET LOCAL search_path = cairn")
        connection.execute("SET LOCAL quote_all_identifiers = on")
        definition_digest(connection)
        assert _one(connection, "SHOW search_path") == "cairn"
        assert _one(connection, "SHOW quote_all_identifiers") == "on"


def test_a_callers_search_path_cannot_shadow_the_functions_the_pin_uses(
    postgres_database: PostgresDatabase,
) -> None:
    """Functions in a schema ahead of pg_catalog, with the signatures of
    current_setting and set_config, that raise if called: the digest is
    the pinned one and the caller's settings come back."""
    with psycopg.connect(
        postgres_database.conninfo().reveal(), autocommit=True
    ) as admin:
        admin.execute("CREATE SCHEMA shadow")
        for signature, result in (
            ("current_setting(text)", "text"),
            ("set_config(text, text, boolean)", "text"),
        ):
            admin.execute(
                f"CREATE FUNCTION shadow.{signature} RETURNS {result} "
                "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'shadowed'; END $$"
            )
    with psycopg.connect(postgres_database.conninfo().reveal()) as connection:
        connection.execute("SET LOCAL search_path = shadow, pg_catalog")
        connection.execute("SET LOCAL quote_all_identifiers = on")
        # The case can fail: an unqualified call reaches the trap.
        with connection.transaction():
            with pytest.raises(psycopg.errors.RaiseException):
                with connection.transaction():
                    connection.execute("SELECT current_setting('search_path')")
        assert (
            definition_digest(connection)
            == pg_catalogue.manifest()["definition_digest"]
        )
        assert _one(connection, "SHOW search_path") == "shadow, pg_catalog"
        assert _one(connection, "SHOW quote_all_identifiers") == "on"


# --- Extension references ---------------------------------------------------------

# Every object of the two schemas, as (classid, objid) in pg_depend's terms.
_CAIRN_OBJECTS = """
SELECT 'pg_class'::regclass, c.oid FROM pg_class c
 WHERE c.relnamespace::regnamespace::text = ANY(%(schemas)s)
UNION ALL SELECT 'pg_proc'::regclass, p.oid FROM pg_proc p
 WHERE p.pronamespace::regnamespace::text = ANY(%(schemas)s)
UNION ALL SELECT 'pg_type'::regclass, t.oid FROM pg_type t
 WHERE t.typnamespace::regnamespace::text = ANY(%(schemas)s)
UNION ALL SELECT 'pg_constraint'::regclass, k.oid FROM pg_constraint k
 WHERE k.connamespace::regnamespace::text = ANY(%(schemas)s)
UNION ALL SELECT 'pg_trigger'::regclass, g.oid FROM pg_trigger g
 JOIN pg_class c ON c.oid = g.tgrelid
 WHERE c.relnamespace::regnamespace::text = ANY(%(schemas)s)
UNION ALL SELECT 'pg_attrdef'::regclass, d.oid FROM pg_attrdef d
 JOIN pg_class c ON c.oid = d.adrelid
 WHERE c.relnamespace::regnamespace::text = ANY(%(schemas)s)
UNION ALL SELECT 'pg_rewrite'::regclass, r.oid FROM pg_rewrite r
 JOIN pg_class c ON c.oid = r.ev_class
 WHERE c.relnamespace::regnamespace::text = ANY(%(schemas)s)
UNION ALL SELECT 'pg_namespace'::regclass, n.oid FROM pg_namespace n
 WHERE n.nspname = ANY(%(schemas)s)
"""

_EXTENSION_REFERENCES = f"""
WITH cairn_objects(classid, objid) AS ({_CAIRN_OBJECTS}),
members(classid, objid, extension) AS (
    SELECT d.classid, d.objid, x.extname::text FROM pg_depend d
    JOIN pg_extension x ON x.oid = d.refobjid
    WHERE d.deptype = 'e' AND d.refclassid = 'pg_extension'::regclass
    UNION SELECT 'pg_extension'::regclass, x.oid, x.extname::text
    FROM pg_extension x
)
SELECT DISTINCT m.extension,
       pg_describe_object(d.classid, d.objid, d.objsubid),
       pg_describe_object(d.refclassid, d.refobjid, d.refobjsubid)
FROM pg_depend d
JOIN cairn_objects o ON o.classid = d.classid AND o.objid = d.objid
JOIN members m ON m.classid = d.refclassid AND m.objid = d.refobjid
ORDER BY 1, 2, 3
"""


def _extension_references(pg: Connection) -> list[tuple[str, str, str]]:
    return [
        (row[0], row[1], row[2])
        for row in pg.execute(_EXTENSION_REFERENCES, {"schemas": list(SCHEMAS)})
    ]


def _plpgsql_functions(pg: Connection) -> list[tuple[str, str, str]]:
    return [
        ("plpgsql", f"function {row[0]}", "language plpgsql")
        for row in pg.execute(
            "SELECT p.oid::regprocedure::text FROM pg_proc p "
            "JOIN pg_language l ON l.oid = p.prolang "
            "WHERE p.pronamespace::regnamespace::text = ANY(%s) "
            "AND l.lanname = 'plpgsql' ORDER BY 1",
            (list(SCHEMAS),),
        )
    ]


def test_the_only_extension_references_are_plpgsql_and_the_vector_columns(
    pg: Connection,
) -> None:
    # PL/pgSQL is itself an extension, so each PL/pgSQL function depends on
    # the language it owns; a language has no schema, and the document
    # records it by name alone. The three vector columns (design note 1,
    # decision 6; recall v2's question vectors) depend on pgvector's type,
    # which the document records by its extension's name, its own and its
    # modifier.
    assert _one(pg, "SELECT count(*) FROM pg_extension WHERE extname = 'vector'") == 1
    expected = _plpgsql_functions(pg)
    assert expected
    expected += [
        ("vector", f"column {column} of table cairn_index.{table}", "type vector")
        for table, column in (
            ("fact_chunk", "embedding"),
            ("fact_question", "embedding"),
            ("fact_state", "pooled"),
        )
    ]
    assert _extension_references(pg) == sorted(expected)
    # The two cairn.octets overloads are SQL-language and depend on no
    # extension.
    languages = {f["language"] for f in definition_document(pg)["functions"]}
    assert languages == {"plpgsql", "sql"}


def test_the_extension_check_finds_a_reference(pg: Connection) -> None:
    before = _extension_references(pg)
    pg.execute("CREATE TABLE cairn.probe (embedding public.vector(3))")
    added = sorted(set(_extension_references(pg)) - set(before))
    assert added == [("vector", "column embedding of table cairn.probe", "type vector")]
