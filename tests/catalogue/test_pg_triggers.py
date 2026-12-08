"""SQLite schema 13's triggers against their PostgreSQL translation (plan
slice 3, Task A4).

Every trigger's table, event, condition and message is read from SQLite's
final schema at test time (``sqlite_ddl``), never typed here. On
PostgreSQL each refused operation runs as a plain role created for the
test, with DML granted and no other privilege, so no refusal rests on a
privilege; TRUNCATE also runs as the table's owner. A refusal is SQLSTATE
23Q01 with exactly SQLite's message, and the table reads the same after
it. The same statements run on SQLite, where the refusal is
``SQLITE_CONSTRAINT_TRIGGER`` with the same message.

``manifest.json`` is held to ``pg_trigger`` in both directions and to
SQLite's triggers, and ``utf8_bytes_columns`` to the column types.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
import test_pg_checks as checks
from support import pg_catalogue, sqlite_ddl
from support.postgres import PostgresDatabase

from cairn.catalogue.sqlite import CATALOGUE_FILENAME, _open_write_connection

SCHEMA = pg_catalogue.SCHEMA
Row = dict[str, Any]
Outcome = tuple[str, ...]
ACCEPTED: Outcome = ("accepted",)
GATE_MESSAGE = "immutable_instance_gate"
MARKER_MESSAGE = "immutable_store_marker"
ACTIVATION_MESSAGE = "immutable_store_activation"
# TRUNCATE refusals for PostgreSQL-only singleton tables seeded by the baseline.
POSTGRES_ONLY_TRUNCATE = {
    "instance_gate": GATE_MESSAGE,
    "store_marker": MARKER_MESSAGE,
}
# attic_payloads (slice 5) refuses TRUNCATE too; it holds no row in the
# worlds here, so its refusals are tested with its payloads, in
# tests/evidence/test_pg_attic.py.
ATTIC_MESSAGE = "immutable_attic_payload"
# Recall v2's descriptor tables refuse UPDATE, DELETE and TRUNCATE; their
# refusals on a real row are tested in tests/authority/
# test_remember_descriptors.py.
DESCRIPTOR_MESSAGE = "immutable_fact_descriptor"
DERIVED_MESSAGE = "immutable_fact_derived_descriptor"
OWNERSHIP_MESSAGE = "instance_gate_ownership"
OWNERSHIP_FUNCTION = "instance_gate_ownership"
# The last is PostgreSQL's alone: the gate row's one trigger on UPDATE.
CLASSES = ("immutability", "identity_freeze", "insert_guard", "ownership_guard")
# pg_trigger.tgtype bits (src/include/catalog/pg_trigger.h).
_ROW, _BEFORE, _INSERT, _DELETE, _UPDATE, _TRUNCATE = 1, 2, 4, 8, 16, 32
_FREEZE = re.compile(r"NEW\.(\w+) IS NOT OLD\.\1")
_CLAIM_MATCH = re.compile(r"c\.(\w+)=NEW\.\1")
# Guards PostgreSQL fires AFTER INSERT, at the end of the statement, where
# SQLite's fires BEFORE: a BEFORE guard that passes on a missing row passed
# one a writable CTE inserted later in the same statement.
END_OF_STATEMENT = frozenset({"trg_grants_workload_expiry"})


def _sqlite() -> sqlite_ddl.Schema:
    return sqlite_ddl.final_schema()


def _triggers(event: str | None = None) -> list[sqlite_ddl.Trigger]:
    return [t for t in _sqlite().triggers if event is None or t.event == event]


def _immutable(event: str) -> list[sqlite_ddl.Trigger]:
    return [t for t in _triggers(event) if t.when is None]


def _freezes() -> list[sqlite_ddl.Trigger]:
    return [t for t in _triggers("UPDATE") if t.when is not None]


def _frozen_columns(trigger: sqlite_ddl.Trigger) -> list[str]:
    """The columns an identity freeze's WHEN names: it must be exactly
    ``NEW.a IS NOT OLD.a OR …``."""
    assert trigger.when is not None
    terms = trigger.when.split(" OR ")
    found = [_FREEZE.fullmatch(term) for term in terms]
    assert all(found), f"{trigger.name}: WHEN is not a freeze: {trigger.when}"
    return [match[1] for match in found if match]


def _class(trigger: sqlite_ddl.Trigger) -> str:
    if trigger.event == "INSERT":
        return "insert_guard"
    if trigger.when is not None:
        _frozen_columns(trigger)
        return "identity_freeze"
    return "immutability"


def _delete_message() -> dict[str, str]:
    return {t.table: t.message for t in _triggers("DELETE")}


def _manifest() -> dict[str, Any]:
    return pg_catalogue.manifest()


def _ids(trigger: sqlite_ddl.Trigger) -> str:
    return trigger.name


# --- Both backends, one way of asking ---------------------------------------------


def _table_of(sql: str) -> str:
    match = re.search(r'(?:UPDATE|FROM|INTO|TRUNCATE)\s+(?:"\w+"\.)?"(\w+)"', sql)
    assert match, sql
    return match[1]


class SqliteSide:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.inner = checks.SqliteSide(connection, _sqlite())

    def snapshot(self, table: str) -> list[tuple[Any, ...]]:
        return sorted(
            self.connection.execute(f'SELECT * FROM "{table}"').fetchall(), key=repr
        )

    def run(self, sql: str, params: Sequence[Any]) -> Outcome:
        try:
            self.connection.execute(sql, list(params))
        except sqlite3.IntegrityError as error:
            if error.sqlite_errorname == "SQLITE_CONSTRAINT_TRIGGER":
                return ("refused", str(error))
            if error.sqlite_errorname == "SQLITE_CONSTRAINT_FOREIGNKEY":
                return ("foreign_key",)
            return ("other", f"{error.sqlite_errorname}: {error}")
        return ACCEPTED

    def attempt(
        self,
        sql: str,
        params: Sequence[Any] = (),
        prepare: Sequence[tuple[str, Row]] = (),
    ) -> tuple[Outcome, list[tuple[Any, ...]], list[tuple[Any, ...]]]:
        table = _table_of(sql)
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            for name, row in prepare:
                held = self.inner.insert(name, row)
                assert held == checks.ACCEPTED, f"prerequisite {name}: {held}"
            before = self.snapshot(table)
            outcome = _committable(self.run(sql, params), self.inner)
            return outcome, before, self.snapshot(table)
        finally:
            self.connection.execute("ROLLBACK")


class PostgresSide:
    def __init__(self, connection: psycopg.Connection[Any], role: str) -> None:
        self.connection = connection
        self.role = role
        self.inner = checks.PostgresSide(connection)
        self.refused_table: str | None = None

    def snapshot(self, table: str) -> list[tuple[Any, ...]]:
        return sorted(
            self.connection.execute(f'SELECT * FROM "{SCHEMA}"."{table}"').fetchall(),
            key=repr,
        )

    def as_role(self, role: str) -> None:
        self.connection.execute(f'SET ROLE "{role}"')
        held = self.connection.execute(
            "SELECT current_user::text, rolsuper FROM pg_roles "
            "WHERE rolname = current_user"
        ).fetchone()
        assert held == (role, False), held

    def run(self, sql: str, params: Sequence[Any], role: str | None = None) -> Outcome:
        """Runs ``sql`` in a savepoint as ``role`` (the plain role unless
        named) and leaves the transaction as it was before it."""
        self.connection.execute("SAVEPOINT attempt")
        try:
            if role != "":
                self.as_role(role or self.role)
            self.connection.execute(sql.replace("?", "%s"), list(params))
        except psycopg.errors.ForeignKeyViolation:
            self.connection.execute("ROLLBACK TO SAVEPOINT attempt")
            return ("foreign_key",)
        except psycopg.Error as error:
            self.connection.execute("ROLLBACK TO SAVEPOINT attempt")
            if error.sqlstate == "23Q01":
                assert isinstance(error, psycopg.IntegrityError)
                assert error.diag.schema_name == SCHEMA
                self.refused_table = error.diag.table_name
                if not (sql.startswith("TRUNCATE") and "," in sql):
                    assert error.diag.table_name == _table_of(sql)
                return ("refused", error.diag.message_primary or "")
            return ("other", f"{error.sqlstate}: {error.diag.message_primary}")
        finally:
            self.connection.execute("RESET ROLE")
        self.connection.execute("RELEASE SAVEPOINT attempt")
        return ACCEPTED

    def attempt(
        self,
        sql: str,
        params: Sequence[Any] = (),
        prepare: Sequence[tuple[str, Row]] = (),
        role: str | None = None,
    ) -> tuple[Outcome, list[tuple[Any, ...]], list[tuple[Any, ...]]]:
        table = _table_of(sql)
        try:
            for name, row in prepare:
                held = self.inner.insert(name, row)
                assert held == checks.ACCEPTED, f"prerequisite {name}: {held}"
            before = self.snapshot(table)
            outcome = _committable(self.run(sql, params, role), self.inner)
            return outcome, before, self.snapshot(table)
        finally:
            self.connection.rollback()


def _committable(
    outcome: Outcome, inner: checks.SqliteSide | checks.PostgresSide
) -> Outcome:
    """An accepted statement is accepted only if it could also commit: the
    deferred keys are checked before the attempt rolls back, as
    ``test_pg_checks`` does (``PRAGMA foreign_key_check`` on SQLite,
    ``SET CONSTRAINTS ALL IMMEDIATE`` on PostgreSQL, where an error other
    than 23503 is raised)."""
    if outcome != ACCEPTED:
        return outcome
    unresolved = inner.unresolved()
    return ("uncommittable", "; ".join(unresolved)) if unresolved else outcome


def _bind(table: str, row: Row) -> tuple[str, list[Any]]:
    """An INSERT of ``row`` with ``?`` markers, and its values as each
    backend's side binds them (caller text as bytes on PostgreSQL)."""
    return checks._insert_sql(table, row, "?"), list(row.values())


# --- The rows -----------------------------------------------------------------------


_SERIAL = iter(range(0x9000, 0x10000))


def _fresh() -> str:
    return checks._uuid(next(_SERIAL))


def _operation(name: str) -> tuple[str, list[tuple[str, Row]]]:
    """A session operation of its own: its mutation identifier and rows."""
    key, mutation = _fresh(), _fresh()
    return mutation, [
        ("idempotency_records", checks._idempotency_row(name, key, mutation)),
        ("memory_session_operations", checks._operation_row(name, key, mutation)),
    ]


def _full() -> list[tuple[str, Row]]:
    """The world, then every table's control row, then an acknowledgement:
    a row in every table that has a trigger, valid under SQLite's
    constraints and guards."""
    defaults = checks._defaults()
    rows = checks._world() + [
        (table, defaults[table])
        for table in checks._topological(_sqlite())
        if table in defaults
    ]
    mutation, operation = _operation("session-acknowledge-visit")
    visit = defaults["memory_session_visits"]
    rows += [
        *operation,
        (
            "memory_session_acknowledgements",
            {
                "session_id": visit["session_id"],
                "visit_id": visit["visit_id"],
                "mutation_id": mutation,
            },
        ),
    ]
    return rows


FULL = _full()


@pytest.fixture(scope="session")
def empty_catalogue(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return sqlite_ddl.build_empty_catalogue(tmp_path_factory.mktemp("empty"))


def _sqlite_side(tmp_path: Path, empty: Path, rows: list[tuple[str, Row]]) -> Any:
    shutil.copyfile(empty, tmp_path / CATALOGUE_FILENAME)
    stack = ExitStack()
    connection = stack.enter_context(_open_write_connection(tmp_path, create=False))
    side = SqliteSide(connection)
    side.inner.write(rows)
    return stack, side


@pytest.fixture
def plain_role(postgres_database: PostgresDatabase) -> Iterator[str]:
    """A role created for the test: no login, no superuser, USAGE on both
    schemas, SELECT, INSERT, UPDATE, DELETE and TRUNCATE on their tables
    (cairn_index's search vectors reference attic_payloads, so a TRUNCATE
    ... CASCADE reaches them), and EXECUTE on the two json_valid functions
    the CHECKs call as the role whose statement they check (the privilege
    manifest revokes PUBLIC's EXECUTE), nothing else."""
    role = f"cairn_test_dml_{uuid4().hex[:12]}"
    with psycopg.connect(
        postgres_database.conninfo().reveal(), autocommit=True
    ) as admin:
        created = False
        try:
            admin.execute(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOINHERIT')
            created = True
            for schema in (SCHEMA, pg_catalogue.INDEX_SCHEMA):
                admin.execute(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"')
                admin.execute(
                    "GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES "
                    f'IN SCHEMA "{schema}" TO "{role}"'
                )
            admin.execute(
                f'GRANT EXECUTE ON FUNCTION "{SCHEMA}".json_valid(text), '
                f'"{SCHEMA}".json_valid(bytea) TO "{role}"'
            )
            yield role
        finally:
            if created:
                admin.execute(f'DROP OWNED BY "{role}"')
                admin.execute(f'DROP ROLE "{role}"')


def _postgres_side(
    stack: ExitStack, database: PostgresDatabase, role: str, rows: list[tuple[str, Row]]
) -> PostgresSide:
    connection = stack.enter_context(psycopg.connect(database.conninfo().reveal()))
    pg_catalogue.without_recorded_baseline(connection)
    side = PostgresSide(connection, role)
    side.inner.write(rows)
    return side


@dataclass
class Sides:
    sqlite: SqliteSide
    postgres: PostgresSide


def _sides(
    tmp_path: Path,
    empty: Path,
    database: PostgresDatabase,
    role: str,
    rows: list[tuple[str, Row]],
) -> Iterator[Sides]:
    stack, lite = _sqlite_side(tmp_path, empty, rows)
    with stack:
        yield Sides(lite, _postgres_side(stack, database, role, rows))


@pytest.fixture
def full(
    tmp_path: Path,
    empty_catalogue: Path,
    postgres_database: PostgresDatabase,
    plain_role: str,
) -> Iterator[Sides]:
    """A row in every table, on both backends."""
    yield from _sides(tmp_path, empty_catalogue, postgres_database, plain_role, FULL)


@pytest.fixture
def world(
    tmp_path: Path,
    empty_catalogue: Path,
    postgres_database: PostgresDatabase,
    plain_role: str,
) -> Iterator[Sides]:
    """The differential test's world alone, on both backends."""
    yield from _sides(
        tmp_path, empty_catalogue, postgres_database, plain_role, checks._world()
    )


def _both(
    sides: Sides, sql: str, params: Sequence[Any] = (), prepare: Sequence[Any] = ()
) -> dict[str, tuple[Outcome, Any, Any]]:
    pg_params = [
        value.encode() if isinstance(value, Utf8) else value for value in params
    ]
    lite_params = [str(value) if isinstance(value, Utf8) else value for value in params]
    pg_sql = sql.replace(' "', f' "{SCHEMA}"."', 1) if '"' in sql else sql
    return {
        "sqlite": sides.sqlite.attempt(sql, lite_params, prepare),
        "postgres": sides.postgres.attempt(pg_sql, pg_params, prepare),
    }


class Utf8(str):
    """Caller text bound to a utf8_bytes column: bytes on PostgreSQL."""


def _assert_refused(results: dict[str, tuple[Outcome, Any, Any]], message: str) -> None:
    for backend, (outcome, before, after) in results.items():
        assert outcome == ("refused", message), backend
        assert before, f"{backend}: the table is empty, so nothing was tried"
        assert after == before, f"{backend}: the refused statement changed the table"


def _insert(table: str, row: Row) -> tuple[str, list[Any]]:
    return _bind(
        table,
        {
            column: Utf8(value)
            if isinstance(value, str)
            and (table, column) in pg_catalogue.UTF8_BYTES_COLUMNS
            else value
            for column, value in row.items()
        },
    )


# --- The SQLite side, read --------------------------------------------------------


def test_the_parser_reads_every_trigger_and_its_one_message() -> None:
    """Held to a second reading of the final ``sql``: one trigger per
    ``sqlite_schema`` row, and each message the only RAISE literal."""
    with ExitStack() as stack:
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        path = sqlite_ddl.build_catalogue(Path(directory))
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        stack.callback(connection.close)
        rows = connection.execute(
            "SELECT name, tbl_name, sql FROM sqlite_schema WHERE type = 'trigger'"
        ).fetchall()
    parsed = {t.name: t for t in _triggers()}
    assert sorted(parsed) == sorted(row[0] for row in rows)
    for name, table, sql in rows:
        (message,) = re.findall(r"RAISE\s*\(\s*ABORT\s*,\s*'([^']*)'\s*\)", sql)
        assert (parsed[name].table, parsed[name].message) == (table, message)
        assert parsed[name].timing == "BEFORE"


def test_the_counts_are_the_spikes() -> None:
    """Spike section 1: 62 final triggers, 24 distinct messages, 28 tables
    refusing DELETE. Of the 66 created, 57 immutability, 4 freezes and 5
    guards; of the 62 final, 55, 2 and 5."""
    triggers = _triggers()
    assert len(triggers) == 62
    assert len({t.message for t in triggers}) == 24
    assert len(_delete_message()) == 28
    assert Counter(map(_class, triggers)) == {
        "immutability": 55,
        "identity_freeze": 2,
        "insert_guard": 5,
    }
    assert all(not t.columns for t in triggers), "an UPDATE OF trigger to translate"


# --- The manifest -------------------------------------------------------------------


def _pg_triggers(connection: psycopg.Connection[Any]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for name, table, kind, raw, attributes, function in connection.execute(
        "SELECT t.tgname::text, c.relname::text, t.tgtype::int, t.tgargs, "
        "t.tgattr::int2[], p.proname::text "
        "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_proc p ON p.oid = t.tgfoid "
        "WHERE n.nspname IN (%s, %s) AND NOT t.tgisinternal",
        (SCHEMA, pg_catalogue.INDEX_SCHEMA),
    ):
        events = [
            event
            for bit, event in (
                (_INSERT, "INSERT"),
                (_UPDATE, "UPDATE"),
                (_DELETE, "DELETE"),
                (_TRUNCATE, "TRUNCATE"),
            )
            if kind & bit
        ]
        assert len(events) == 1, f"{name}: {events}"
        args = bytes(raw).split(b"\x00")[:-1]
        assert len(args) == 1, f"{name}: {args}"
        assert bool(kind & _ROW) == (events[0] != "TRUNCATE"), name
        assert name not in found
        found[name] = {
            "table": table,
            "event": events[0],
            "timing": "BEFORE" if kind & _BEFORE else "AFTER",
            "message": args[0].decode(),
            "columns": list(attributes),
            "function": function,
        }
    return found


@pytest.fixture
def pg(postgres_database: PostgresDatabase) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(postgres_database.conninfo().reveal()) as connection:
        yield connection


def test_the_manifest_lists_exactly_pg_trigger(pg: psycopg.Connection[Any]) -> None:
    fields = ("table", "event", "timing", "message")
    listed = {
        entry["name"]: tuple(entry[field] for field in fields)
        for entry in _manifest()["triggers"]
    }
    assert len(listed) == len(_manifest()["triggers"])
    held = {
        name: tuple(found[field] for field in fields)
        for name, found in _pg_triggers(pg).items()
    }
    assert set(listed) - set(held) == set(), "listed, not in pg_trigger"
    assert set(held) - set(listed) == set(), "in pg_trigger, not listed"
    assert listed == held
    # One trigger per table and event, in the manifest and so in pg_trigger.
    per_event = Counter((table, event) for table, event, _, _ in held.values())
    assert {key: n for key, n in per_event.items() if n != 1} == {}
    assert {name for name, entry in held.items() if entry[2] == "AFTER"} == (
        END_OF_STATEMENT
    )


def test_the_pins_ignore_the_search_keys_internal_triggers(
    pg: psycopg.Connection[Any],
) -> None:
    """The search table's foreign key (slice 5, design note 3, decision 17)
    gives the engine's four referential triggers, two on each table, as
    every key does; the manifest lists none of them, the pinned list
    leaves them out, and the table has no trigger of its own."""
    internal = pg.execute(
        "SELECT c.relname::text, p.proname::text FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_proc p ON p.oid = t.tgfoid "
        "WHERE t.tgisinternal AND t.tgconstraint = (SELECT oid FROM pg_constraint "
        "WHERE conname = 'fk_attic_search_payload') ORDER BY 1, 2"
    ).fetchall()
    assert internal == [
        ("attic_payloads", "RI_FKey_noaction_del"),
        ("attic_payloads", "RI_FKey_noaction_upd"),
        ("attic_search", "RI_FKey_check_ins"),
        ("attic_search", "RI_FKey_check_upd"),
    ]
    listed = {entry["table"] for entry in _manifest()["triggers"]}
    assert "attic_search" not in listed
    assert "attic_search" not in {e["table"] for e in _pg_triggers(pg).values()}
    on_payloads = {
        name for name, e in _pg_triggers(pg).items() if e["table"] == "attic_payloads"
    }
    assert on_payloads == {
        e["name"] for e in _manifest()["triggers"] if e["table"] == "attic_payloads"
    }


def test_every_insert_trigger_is_an_insert_guard(pg: psycopg.Connection[Any]) -> None:
    classes = {e["name"]: e["class"] for e in _manifest()["triggers"]}
    assert set(classes.values()) <= set(CLASSES)
    for name, found in _pg_triggers(pg).items():
        assert (found["event"] == "INSERT") == (classes[name] == "insert_guard"), name


def test_the_manifest_holds_sqlites_triggers_and_the_postgres_additions() -> None:
    listed = {e["name"]: e for e in _manifest()["triggers"]}
    assert all(
        e["timing"] == ("AFTER" if e["name"] in END_OF_STATEMENT else "BEFORE")
        for e in listed.values()
    )
    for trigger in _triggers():
        assert trigger.timing == "BEFORE"
        assert listed.pop(trigger.name) == {
            "name": trigger.name,
            "table": trigger.table,
            "event": trigger.event,
            "timing": "AFTER" if trigger.name in END_OF_STATEMENT else "BEFORE",
            "message": trigger.message,
            "class": _class(trigger),
        }
    # What is left: a TRUNCATE refusal per table refusing DELETE, with its
    # message, and the PostgreSQL-only tables' rows.
    truncating = {
        e["table"]: e["message"] for e in listed.values() if e["event"] == "TRUNCATE"
    }
    assert truncating == _delete_message() | POSTGRES_ONLY_TRUNCATE | {
        "attic_payloads": ATTIC_MESSAGE,
        "store_activation": ACTIVATION_MESSAGE,
        "fact_descriptors": DESCRIPTOR_MESSAGE,
        "fact_derived_descriptors": DERIVED_MESSAGE,
    }
    rest = [e for e in listed.values() if e["event"] != "TRUNCATE"]
    assert [(e["table"], e["event"], e["message"], e["class"]) for e in rest] == [
        ("instance_gate", "DELETE", GATE_MESSAGE, "immutability"),
        ("instance_gate", "UPDATE", OWNERSHIP_MESSAGE, "ownership_guard"),
        ("store_marker", "UPDATE", MARKER_MESSAGE, "immutability"),
        ("store_marker", "DELETE", MARKER_MESSAGE, "immutability"),
        ("store_activation", "UPDATE", ACTIVATION_MESSAGE, "immutability"),
        ("store_activation", "DELETE", ACTIVATION_MESSAGE, "immutability"),
        ("attic_payloads", "UPDATE", ATTIC_MESSAGE, "immutability"),
        ("attic_payloads", "DELETE", ATTIC_MESSAGE, "immutability"),
        ("fact_descriptors", "UPDATE", DESCRIPTOR_MESSAGE, "immutability"),
        ("fact_descriptors", "DELETE", DESCRIPTOR_MESSAGE, "immutability"),
        ("fact_derived_descriptors", "UPDATE", DERIVED_MESSAGE, "immutability"),
        ("fact_derived_descriptors", "DELETE", DERIVED_MESSAGE, "immutability"),
    ]
    assert all(e["class"] == "immutability" for e in listed.values() if e not in rest)


def test_the_manifest_digest_is_the_baselines() -> None:
    (entry,) = _manifest()["baseline"]
    assert entry["resource"] == pg_catalogue.BASELINE
    data = files("cairn.catalogue.pg").joinpath(entry["resource"]).read_bytes()
    assert entry["sha256"] == hashlib.sha256(data).hexdigest()


def test_utf8_bytes_columns_are_text_in_sqlite_and_bytea_in_postgres(
    pg: psycopg.Connection[Any],
) -> None:
    bytea = {
        (table, column)
        for table, column in pg.execute(
            "SELECT table_name::text, column_name::text FROM information_schema.columns "
            "WHERE table_schema = %s AND data_type = 'bytea'",
            (SCHEMA,),
        )
    }
    text = {
        (table.name, column.name)
        for table in _sqlite().tables.values()
        for column in table.columns
        if column.declared_type.upper() == "TEXT"
    }
    listed = [(e["table"], e["column"]) for e in _manifest()["utf8_bytes_columns"]]
    assert len(listed) == len(set(listed))
    assert set(listed) == bytea & text
    assert pg_catalogue.UTF8_BYTES_COLUMNS == set(listed)
    # And to the columns the design rules, so the two cannot drift together.
    assert set(listed) == {
        ("facts", "body"),
        ("fact_invalidations", "reason"),
        ("memory_disagreements", "reason"),
        ("memory_resolutions", "reason"),
        ("memory_proposals", "reason"),
        ("memory_proposal_decisions", "reason"),
        ("memory_session_abandonments", "reason"),
    }


def test_no_trigger_names_update_of_columns(pg: psycopg.Connection[Any]) -> None:
    for name, found in _pg_triggers(pg).items():
        assert found["columns"] == [], name


def test_the_trigger_functions_are_invoker_with_a_fixed_search_path(
    pg: psycopg.Connection[Any],
) -> None:
    rows = pg.execute(
        "SELECT p.proname::text, p.prosecdef, p.proconfig, l.lanname::text "
        "FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang "
        "WHERE p.oid IN (SELECT tgfoid FROM pg_trigger t JOIN pg_class c "
        "ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND NOT t.tgisinternal)",
        (SCHEMA,),
    ).fetchall()
    guards = {t.name for t in _triggers("INSERT")}
    assert {row[0] for row in rows} == guards | {"refuse", OWNERSHIP_FUNCTION}
    for name, definer, config, language in rows:
        assert (definer, config[0], language) == (
            False,
            PINNED_SEARCH_PATH,
            "plpgsql",
        ), name
    # One function per insert guard and one for the gate's ownership, the
    # generic one for everything else.
    for name, found in _pg_triggers(pg).items():
        expected = name if found["event"] == "INSERT" else "refuse"
        if name == "trg_instance_gate_ownership":
            expected = OWNERSHIP_FUNCTION
        assert found["function"] == expected, name


PINNED_SEARCH_PATH = "search_path=pg_catalog, pg_temp"
# Bodies with string literals whose meaning a session could change.
LITERAL_BODIES = frozenset({"json_valid", OWNERSHIP_FUNCTION})


def test_every_function_pins_its_settings(pg: psycopg.Connection[Any]) -> None:
    """Every function in the schema, not only the trigger functions, names
    pg_temp after pg_catalog, which PostgreSQL otherwise searches first for
    relations and types; the json_valid bodies also fix how their literals
    are read. A new function that omits them fails here."""
    rows = pg.execute(
        "SELECT p.oid::regprocedure::text, p.proname::text, p.proconfig, "
        "p.prosecdef FROM pg_proc p WHERE p.pronamespace = %s::regnamespace",
        (SCHEMA,),
    ).fetchall()
    assert len(rows) == 11, rows
    assert {name for _, name, _, _ in rows} >= LITERAL_BODIES
    for signature, name, config, definer in rows:
        wanted = [PINNED_SEARCH_PATH]
        if name in LITERAL_BODIES:
            wanted.append("standard_conforming_strings=on")
        assert sorted(config or []) == sorted(wanted), signature
        assert definer is False, signature


# More than 1000 opening brackets, nested two deep, and a string holding an
# escaped backslash, an escaped quote and brackets.
_DEEP_VALID = "[" + "[]," * 1000 + r'"\\\"[[[", []]'
_TOO_DEEP = "[" * 1001 + "]" * 1001
_JSON_PROBES = [
    ("{}", True),
    (r'{"a": "b\\"}', True),
    (r'["\"]', False),
    ("[1,]", False),
    (_DEEP_VALID, True),
    (_TOO_DEEP, False),
]


def _json_valid_answers(connection: psycopg.Connection[Any]) -> list[tuple[Any, ...]]:
    return [
        connection.execute(
            f'SELECT "{SCHEMA}".json_valid(%s::pg_catalog.text), '
            f'"{SCHEMA}".json_valid(%s::pg_catalog.bytea)',
            (document, document.encode()),
        ).fetchone()
        or ()
        for document, _ in _JSON_PROBES
    ]


@pytest.mark.parametrize(
    "session",
    [
        "CREATE TEMP TABLE text (x int)",
        "CREATE TEMP TABLE bytea (x int)",
        "SET standard_conforming_strings = off",
    ],
    ids=["temp-text", "temp-bytea", "nonstandard-strings"],
)
def test_json_valid_answers_the_same_in_any_session(
    session: str, postgres_database: PostgresDatabase
) -> None:
    """Each probe is answered alike before and after the session change, by
    both overloads, in a fresh session so neither body is cached."""
    assert len(_DEEP_VALID) - len(_DEEP_VALID.replace("[", "")) > 1000
    expected = [(valid, valid) for _, valid in _JSON_PROBES]
    with psycopg.connect(postgres_database.conninfo().reveal()) as connection:
        connection.execute(session)
        assert _json_valid_answers(connection) == expected


# --- Immutability -------------------------------------------------------------------


@pytest.mark.parametrize("trigger", _immutable("UPDATE"), ids=_ids)
def test_an_immutable_update_is_refused(
    trigger: sqlite_ddl.Trigger, full: Sides
) -> None:
    """SQLite fires on any UPDATE, so the column set to itself is enough."""
    column = _sqlite().tables[trigger.table].columns[0].name
    results = _both(full, f'UPDATE "{trigger.table}" SET "{column}" = "{column}"')
    _assert_refused(results, trigger.message)


@pytest.mark.parametrize("trigger", _immutable("DELETE"), ids=_ids)
def test_a_delete_is_refused(trigger: sqlite_ddl.Trigger, full: Sides) -> None:
    results = _both(full, f'DELETE FROM "{trigger.table}"')
    _assert_refused(results, trigger.message)


def _referenced(table: str) -> bool:
    return any(
        key.parent == table and key.table != table for key in _sqlite().foreign_keys()
    )


@pytest.mark.parametrize("table", sorted(_delete_message() | POSTGRES_ONLY_TRUNCATE))
@pytest.mark.parametrize("as_owner", [False, True], ids=["plain-role", "owner"])
def test_truncate_is_refused_with_the_delete_message(
    table: str, as_owner: bool, full: Sides
) -> None:
    """A table another references is refused at TRUNCATE before its
    trigger fires, with 0A000; with CASCADE its own trigger fires first and
    refuses everything."""
    message = (_delete_message() | POSTGRES_ONLY_TRUNCATE)[table]
    side = full.postgres
    owner = side.connection.execute(
        "SELECT pg_get_userbyid(relowner)::text FROM pg_class WHERE oid = %s::regclass",
        (f"{SCHEMA}.{table}",),
    ).fetchone()
    assert owner is not None
    side.connection.rollback()
    role = pg_catalogue.OWNER if as_owner else None
    if as_owner:
        assert owner == (pg_catalogue.OWNER,)
    plain = side.attempt(f'TRUNCATE "{SCHEMA}"."{table}"', role=role)
    cascade = side.attempt(f'TRUNCATE "{SCHEMA}"."{table}" CASCADE', role=role)
    if _referenced(table):
        assert plain[0][0] == "other" and plain[0][1].startswith("0A000: "), plain[0]
    else:
        assert plain[0] == ("refused", message)
    assert cascade[0] == ("refused", message)
    for _, before, after in (plain, cascade):
        assert before and after == before


@pytest.mark.parametrize(
    "table", sorted(set(_sqlite().tables) - set(_delete_message()))
)
def test_a_table_that_accepts_delete_accepts_truncate(table: str, full: Sides) -> None:
    assert not _referenced(table)
    held = _sqlite().tables[table]
    seed: list[tuple[str, Row]] = []
    if not full.postgres.snapshot(table):
        # The cache tables have no CHECK, so the full world leaves them
        # empty: seed one row, so that TRUNCATE has something to remove.
        assert not held.checks and not held.foreign_keys, table
        assert all(c.declared_type.upper() == "TEXT" for c in held.columns), table
        seed = [(table, {c.name: f"seed-{c.name}" for c in held.columns})]
    full.postgres.connection.rollback()
    outcome, before, after = full.postgres.attempt(
        f'TRUNCATE "{SCHEMA}"."{table}"', prepare=seed
    )
    assert before, f"{table} was empty before TRUNCATE"
    assert outcome == ACCEPTED
    assert after == []


@pytest.mark.parametrize(
    ("tables", "refused_by"),
    [
        (("evidence_outbox", "realms"), "realms"),
        (("facts", "realms"), "facts"),
        (("realms", "facts"), "realms"),
        (("evidence_outbox", "evidence_records"), "evidence_records"),
    ],
)
def test_truncate_of_several_tables_is_refused_by_the_first_listed(
    tables: tuple[str, ...], refused_by: str, full: Sides
) -> None:
    """BEFORE TRUNCATE triggers fire in the order the tables are listed,
    then the cascaded ones; the first refusal leaves every table as it
    was."""
    message = _delete_message()[refused_by]
    names = ", ".join(f'"{SCHEMA}"."{t}"' for t in tables)
    side = full.postgres
    counts = {t: len(side.snapshot(t)) for t in tables}
    side.connection.rollback()
    outcome, _, _ = side.attempt(f"TRUNCATE {names} CASCADE")
    assert outcome == ("refused", message)
    assert side.refused_table == refused_by
    assert {t: len(side.snapshot(t)) for t in tables} == counts
    side.connection.rollback()


@pytest.mark.parametrize(
    ("table", "statement", "message", "row"),
    [
        ("instance_gate", "DELETE FROM", GATE_MESSAGE, (1, 0, None)),
        ("store_marker", "DELETE FROM", MARKER_MESSAGE, (1, 0x43414952)),
        ("store_marker", "UPDATE", MARKER_MESSAGE, (1, 0x43414952)),
    ],
    ids=["gate-delete", "marker-delete", "marker-update"],
)
@pytest.mark.parametrize("as_owner", [False, True], ids=["plain-role", "owner"])
def test_a_postgres_only_row_is_refused_and_left_as_it_was(
    table: str,
    statement: str,
    message: str,
    row: tuple[Any, ...],
    as_owner: bool,
    full: Sides,
) -> None:
    sql = f'{statement} "{SCHEMA}"."{table}"'
    if statement == "UPDATE":
        sql += " SET marker = marker"
    role = pg_catalogue.OWNER if as_owner else None
    outcome, before, after = full.postgres.attempt(sql, role=role)
    assert outcome == ("refused", message)
    assert before == after == [row]


_RUN = "5f0c1a52-9d3e-4b7a-8c21-0e4f6a7b8c9d"
_NEXT_RUN = "6a1d2b63-ae4f-4c8b-9d32-1f5a7b8c9d0e"


@pytest.mark.parametrize(
    ("assignment", "after"),
    [
        (f"epoch = epoch + 1, run_id = '{_RUN}'", (1, 1, _RUN)),
        # Nothing of ownership changes: the row lock of every write.
        ("epoch = epoch", (1, 0, None)),
        ("epoch = epoch, run_id = run_id", (1, 0, None)),
    ],
)
def test_the_gate_row_accepts_a_publication_and_an_unchanged_row(
    assignment: str, after: tuple[Any, ...], full: Sides
) -> None:
    outcome, before, held = full.postgres.attempt(
        f'UPDATE "{SCHEMA}"."instance_gate" SET {assignment}'
    )
    assert outcome == ACCEPTED
    assert before == [(1, 0, None)]
    assert held == [after]


@pytest.mark.parametrize(
    "assignment",
    [
        "epoch = 5",
        "epoch = epoch + 2",
        f"epoch = epoch + 2, run_id = '{_RUN}'",
        "epoch = epoch + 1",
        "epoch = epoch + 1, run_id = NULL",
        "epoch = epoch + 1, run_id = ''",
        "epoch = epoch + 1, run_id = 'not-a-run'",
        f"epoch = epoch + 1, run_id = upper('{_RUN}')",
        f"epoch = epoch + 1, run_id = '{_RUN}' || 'x'",
        f"epoch = epoch + 1, run_id = E'{_RUN}\\n'",
        f"run_id = '{_RUN}'",
    ],
)
@pytest.mark.parametrize("as_owner", [False, True])
def test_the_gate_row_refuses_any_other_change_of_ownership(
    assignment: str, as_owner: bool, full: Sides
) -> None:
    role = pg_catalogue.OWNER if as_owner else None
    outcome, before, after = full.postgres.attempt(
        f'UPDATE "{SCHEMA}"."instance_gate" SET {assignment}', role=role
    )
    assert outcome == ("refused", OWNERSHIP_MESSAGE)
    assert before == after == [(1, 0, None)]


def test_the_gate_row_refuses_a_step_back_and_a_repeated_run(
    pg: psycopg.Connection[Any],
) -> None:
    """From a published state: the epoch does not go back, and a further
    publication needs a run identifier of its own."""
    gate = f'UPDATE "{SCHEMA}"."instance_gate" SET '
    pg.execute(gate + f"epoch = epoch + 1, run_id = '{_RUN}'")
    for assignment in (
        "epoch = epoch - 1",
        "epoch = 0, run_id = NULL",
        "run_id = NULL",
        f"epoch = epoch + 1, run_id = '{_RUN}'",
    ):
        pg.execute("SAVEPOINT attempt")
        with pytest.raises(psycopg.Error) as refused:
            pg.execute(gate + assignment)
        assert refused.value.diag.message_primary == OWNERSHIP_MESSAGE
        pg.execute("ROLLBACK TO SAVEPOINT attempt")
    pg.execute(gate + f"epoch = epoch + 1, run_id = '{_NEXT_RUN}'")
    assert pg.execute(f'SELECT * FROM "{SCHEMA}"."instance_gate"').fetchall() == [
        (1, 2, _NEXT_RUN)
    ]


# --- Identity freezes ---------------------------------------------------------------

# A value each free column of a frozen table can take on both backends.
_FREE = {
    "attempts": 7,
    "last_attempt_at": "2026-11-26T12:00:09.000000Z",
    "last_failure_code": "timeout",
}


def _changed(table: str, column: str, row: Row) -> Any:
    # A column the row leaves to its default is an identity: a number.
    value = row.get(column, 0)
    if isinstance(value, bytes):
        return b'{"changed":1}'
    if isinstance(value, int):
        return value + 1000
    if value is None:
        return checks._uuid(0x8888)
    if len(value) == 36:
        return checks._uuid(0x8889)
    if len(value) == 27:
        return "2026-11-26T12:00:08.000000Z"
    return "changed"


def _freeze_cases() -> list[tuple[sqlite_ddl.Trigger, str, bool]]:
    cases = []
    for trigger in _freezes():
        frozen = _frozen_columns(trigger)
        for column in _sqlite().tables[trigger.table].columns:
            cases.append((trigger, column.name, column.name in frozen))
    return cases


def _generated_always(connection: psycopg.Connection[Any], table: str) -> set[str]:
    rows = connection.execute(
        "SELECT attname::text FROM pg_attribute WHERE attrelid = %s::regclass "
        "AND attidentity = 'a'",
        (f"{SCHEMA}.{table}",),
    ).fetchall()
    connection.rollback()
    return {row[0] for row in rows}


@pytest.mark.parametrize(
    ("trigger", "column", "frozen"),
    _freeze_cases(),
    ids=[f"{t.table}.{c}-{'frozen' if f else 'free'}" for t, c, f in _freeze_cases()],
)
def test_an_identity_freeze_refuses_frozen_columns_and_accepts_free_ones(
    trigger: sqlite_ddl.Trigger, column: str, frozen: bool, full: Sides
) -> None:
    rows = [row for table, row in FULL if table == trigger.table]
    assert rows, f"no {trigger.table} row"
    if frozen:
        value = _changed(trigger.table, column, rows[0])
    else:
        assert column in _FREE, f"{trigger.table}.{column}: no free value"
        value = _FREE[column]
    sql = f'UPDATE "{trigger.table}" SET "{column}" = ?'
    generated = _generated_always(full.postgres.connection, trigger.table)
    if column in generated:
        # PostgreSQL refuses a value for a GENERATED ALWAYS column at the
        # statement, before any trigger: 428C9, not the freeze. DEFAULT is
        # the only value it takes, and the freeze refuses that.
        assert frozen
        lite = full.sqlite.attempt(sql, [value])
        assert lite[0] == ("refused", trigger.message) and lite[1] == lite[2]
        post = full.postgres.attempt(
            f'UPDATE "{SCHEMA}"."{trigger.table}" SET "{column}" = %s', [value]
        )
        assert post[0][0] == "other" and post[0][1].startswith("428C9: "), post[0]
        default = full.postgres.attempt(
            f'UPDATE "{SCHEMA}"."{trigger.table}" SET "{column}" = DEFAULT'
        )
        _assert_refused({"postgres": default}, trigger.message)
        return
    results = _both(full, sql, [value])
    if frozen:
        _assert_refused(results, trigger.message)
        return
    for backend, (outcome, before, after) in results.items():
        assert outcome == ACCEPTED, (backend, outcome)
        assert len(after) == len(before)
        assert after != before, f"{backend}: the free column did not change"


@pytest.mark.parametrize("trigger", _freezes(), ids=_ids)
def test_a_freeze_refuses_a_frozen_and_a_free_change_together(
    trigger: sqlite_ddl.Trigger, full: Sides
) -> None:
    frozen = next(
        c
        for c in _frozen_columns(trigger)
        if c not in _generated_always(full.postgres.connection, trigger.table)
    )
    row = next(row for table, row in FULL if table == trigger.table)
    results = _both(
        full,
        f'UPDATE "{trigger.table}" SET "attempts" = ?, "{frozen}" = ?',
        [_FREE["attempts"], _changed(trigger.table, frozen, row)],
    )
    _assert_refused(results, trigger.message)


# --- Insert guards ------------------------------------------------------------------


@dataclass(frozen=True)
class GuardCase:
    label: str
    table: str
    row: Row
    prepare: tuple[tuple[str, Row], ...]
    # 'refused' by the guard, 'accepted', or 'foreign_key': not the guard.
    expect: str


def _other_session(turns: Sequence[str]) -> list[tuple[str, Row]]:
    """A second session, with the given turn identifiers begun in it."""
    defaults = checks._defaults()
    opened, rows = _operation("session-open")
    session = defaults["memory_sessions"] | {"mutation_id": opened}
    rows.append(("memory_sessions", session))
    for turn in turns:
        begun, made = _operation("session-begin")
        rows += made
        rows.append(
            (
                "memory_session_turns",
                defaults["memory_session_turns"]
                | {
                    "session_id": session["session_id"],
                    "turn_id": turn,
                    "attempt_id": _fresh(),
                    "mutation_id": begun,
                },
            )
        )
    return rows


OTHER_SESSION = checks._defaults()["memory_sessions"]["session_id"]


def _guard_cases() -> dict[str, list[GuardCase]]:
    """Per insert guard, from the condition in its SQLite DDL: the world
    holds TURN prepared, ABANDONED_TURN abandoned, and PREPARE_TURN and
    ABANDON_TURN begun only."""
    d = checks._defaults()
    refs = checks.REFS
    turn, prepared, abandoned = (
        refs["TURN"],
        refs["PREPARE_TURN"],
        refs["ABANDONED_TURN"],
    )
    bare = refs["ABANDON_TURN"]
    cases: dict[str, list[GuardCase]] = {}

    def add(
        name: str,
        label: str,
        table: str,
        row: Row,
        expect: str,
        prepare: Sequence[tuple[str, Row]] = (),
    ) -> None:
        cases.setdefault(name, []).append(
            GuardCase(label, table, row, tuple(prepare), expect)
        )

    # WHEN NEW.expires_at IS NULL, raise WHERE the principal is a workload.
    workload = d["principals"] | {"kind": "workload", "label": "worker"}
    grant = d["grants"]
    add("trg_grants_workload_expiry", "human-no-expiry", "grants", grant, "accepted")
    add(
        "trg_grants_workload_expiry",
        "workload-no-expiry",
        "grants",
        grant | {"principal_id": workload["principal_id"]},
        "refused",
        [("principals", workload)],
    )
    add(
        "trg_grants_workload_expiry",
        "workload-with-expiry",
        "grants",
        grant
        | {
            "principal_id": workload["principal_id"],
            "expires_at": "2026-11-27T12:00:00.000000Z",
        },
        "accepted",
        [("principals", workload)],
    )
    add(
        "trg_grants_workload_expiry",
        "no-principal",
        "grants",
        grant | {"principal_id": checks._uuid(0x7777)},
        "foreign_key",
    )

    # WHEN EXISTS a preparation of the same session and turn.
    def abandonment(
        session_turn: str, session: str | None = None
    ) -> tuple[Row, list[Any]]:
        mutation, rows = _operation("session-abandon")
        row = d["memory_session_abandonments"] | {
            "turn_id": session_turn,
            "mutation_id": mutation,
        }
        return row | ({"session_id": session} if session else {}), rows

    row, prep = abandonment(turn)
    add(
        "memory_session_abandon_started",
        "prepared-turn",
        "memory_session_abandonments",
        row,
        "refused",
        prep,
    )
    row, prep = abandonment(bare)
    add(
        "memory_session_abandon_started",
        "unprepared-turn",
        "memory_session_abandonments",
        row,
        "accepted",
        prep,
    )
    row, prep = abandonment(turn, OTHER_SESSION)
    add(
        "memory_session_abandon_started",
        "same-turn-other-session",
        "memory_session_abandonments",
        row,
        "accepted",
        _other_session([turn]) + prep,
    )

    # WHEN EXISTS an abandonment of the same session and turn.
    def preparation(
        session_turn: str, session: str | None = None
    ) -> tuple[Row, list[Any]]:
        mutation, rows = _operation("session-prepare")
        row = d["memory_session_preparations"] | {
            "turn_id": session_turn,
            "mutation_id": mutation,
        }
        return row | ({"session_id": session} if session else {}), rows

    row, prep = preparation(abandoned)
    add(
        "memory_session_prepare_started",
        "abandoned-turn",
        "memory_session_preparations",
        row,
        "refused",
        prep,
    )
    row, prep = preparation(prepared)
    add(
        "memory_session_prepare_started",
        "unabandoned-turn",
        "memory_session_preparations",
        row,
        "accepted",
        prep,
    )
    row, prep = preparation(abandoned, OTHER_SESSION)
    add(
        "memory_session_prepare_started",
        "same-turn-other-session",
        "memory_session_preparations",
        row,
        "accepted",
        _other_session([abandoned]) + prep,
    )

    # WHEN NEW.replaces_turn_id IS NOT NULL AND NOT EXISTS its abandonment.
    def replacement(
        replaces: str | None, session: str | None = None
    ) -> tuple[Row, list[Any]]:
        mutation, rows = _operation("session-begin")
        row = d["memory_session_turns"] | {
            "turn_id": _fresh(),
            "attempt_id": _fresh(),
            "replaces_turn_id": replaces,
            "mutation_id": mutation,
        }
        return row | ({"session_id": session} if session else {}), rows

    row, prep = replacement(None)
    add(
        "memory_session_replace_abandoned",
        "replaces-nothing",
        "memory_session_turns",
        row,
        "accepted",
        prep,
    )
    row, prep = replacement(abandoned)
    add(
        "memory_session_replace_abandoned",
        "replaces-abandoned",
        "memory_session_turns",
        row,
        "accepted",
        prep,
    )
    row, prep = replacement(turn)
    add(
        "memory_session_replace_abandoned",
        "replaces-unabandoned",
        "memory_session_turns",
        row,
        "refused",
        prep,
    )
    row, prep = replacement(abandoned, OTHER_SESSION)
    add(
        "memory_session_replace_abandoned",
        "abandoned-only-in-other-session",
        "memory_session_turns",
        row,
        "refused",
        _other_session([abandoned]) + prep,
    )

    # WHEN NOT EXISTS a commit claim matching all of the named columns.
    terminal = d["memory_session_terminals"]
    add(
        "memory_session_terminal_claim",
        "claimed",
        "memory_session_terminals",
        terminal,
        "accepted",
    )
    other_principal = d["principals"]
    changes: dict[str, tuple[Any, list[tuple[str, Row]]]] = {
        "principal_id": (
            other_principal["principal_id"],
            [("principals", other_principal)],
        ),
        "idempotency_key": (_fresh(), []),
        "command_digest": (bytes([1]) * 32, []),
        "session_id": (OTHER_SESSION, _other_session([turn])),
        "turn_id": (prepared, []),
        "preparation_mutation_id": (_fresh(), []),
        "preparation_digest": (bytes([1]) * 32, []),
    }
    for column, (value, prep) in changes.items():
        add(
            "memory_session_terminal_claim",
            f"other-{column}",
            "memory_session_terminals",
            terminal | {column: value},
            "refused",
            prep,
        )
    return cases


GUARD_CASES = _guard_cases()


def test_every_insert_guard_has_its_cases() -> None:
    guards = {t.name: t for t in _triggers("INSERT")}
    assert set(GUARD_CASES) == set(guards)
    for name, cases in GUARD_CASES.items():
        assert {case.table for case in cases} == {guards[name].table}, name
        expects = {case.expect for case in cases}
        assert {"refused", "accepted"} <= expects, name
    # The claim's cases change each column its condition matches, one each.
    (claim,) = [t for t in guards.values() if t.table == "memory_session_terminals"]
    assert claim.when is not None
    matched = _CLAIM_MATCH.findall(claim.when.replace(" ", ""))
    assert matched and len(matched) == len(set(matched))
    labels = {case.label for case in GUARD_CASES[claim.name]}
    assert {f"other-{column}" for column in matched} | {"claimed"} == labels


@pytest.mark.parametrize(
    ("name", "case"),
    [(name, case) for name, cases in GUARD_CASES.items() for case in cases],
    ids=[
        f"{name}-{case.label}" for name, cases in GUARD_CASES.items() for case in cases
    ],
)
def test_an_insert_guard_agrees_on_both_backends(
    name: str, case: GuardCase, world: Sides
) -> None:
    (trigger,) = [t for t in _triggers("INSERT") if t.name == name]
    sql, params = _insert(case.table, case.row)
    results = _both(world, sql, params, case.prepare)
    for backend, (outcome, before, after) in results.items():
        if case.expect == "refused":
            assert outcome == ("refused", trigger.message), (backend, outcome)
            assert after == before, backend
        elif case.expect == "accepted":
            assert outcome == ACCEPTED, (backend, outcome)
            assert len(after) == len(before) + 1, backend
        else:
            assert outcome == ("foreign_key",), (backend, outcome)
            assert after == before, backend


# --- Insert guards against a writable CTE -------------------------------------------
#
# A data-modifying CTE inserts its row in the same command as the main
# INSERT, so a BEFORE ROW trigger of either cannot see the other's row. SQLite
# has no writable CTE; what is held here is that PostgreSQL stores nothing
# SQLite's guards would refuse row by row.
#
# PostgreSQL leaves the order of a statement's data-modifying parts
# unspecified. The two shapes below are probes of the pinned server: when the
# main INSERT reads the CTE, the CTE's row has come first; when it does not,
# the pinned server inserts the main row first. The invariant each test holds
# is that no order stores a forbidden row, whichever refusal is reported;
# the refusal observed is a second assertion, marked as the pinned server's
# behaviour, which another server or version may report differently.

# Probe ids: the main INSERT reads the CTE, or does not.
PROBES = ["probe-main-reads-cte", "probe-main-independent"]


def _cte(
    first: tuple[str, Row], second: tuple[str, Row], referenced: bool
) -> tuple[str, list[Any]]:
    """One statement inserting ``first`` in a CTE and ``second`` in the main
    INSERT, which reads the CTE when ``referenced`` and so consumes its row
    first, and otherwise does not, when the pinned server happens to insert
    the main row first (an unspecified order)."""
    (head_table, head_row), (table, row) = first, second
    bind = checks.PostgresSide.bind
    head = checks._insert_sql(head_table, head_row, "%s", SCHEMA)
    if referenced:
        columns = ", ".join(f'"{c}"' for c in row)
        marks = ", ".join(["%s"] * len(row))
        tail = f'INSERT INTO "{SCHEMA}"."{table}" ({columns}) SELECT {marks} FROM first'
    else:
        tail = checks._insert_sql(table, row, "%s", SCHEMA)
    sql = f"WITH first AS ({head} RETURNING 1) {tail}"
    return sql, bind(head_table, head_row) + bind(table, row)


def _cte_attempt(
    side: PostgresSide,
    sql: str,
    params: Sequence[Any],
    tables: Sequence[str],
    prepare: Sequence[tuple[str, Row]] = (),
) -> tuple[tuple[str | None, str | None, str | None], dict[str, int], dict[str, int]]:
    """Runs ``sql`` as the plain role; its SQLSTATE, message and table (all
    None when accepted) and the row counts of ``tables`` before and after."""
    connection = side.connection
    try:
        for name, row in prepare:
            held = side.inner.insert(name, row)
            assert held == checks.ACCEPTED, f"prerequisite {name}: {held}"
        before = {t: len(side.snapshot(t)) for t in tables}
        connection.execute("SAVEPOINT attempt")
        outcome: tuple[str | None, str | None, str | None] = (None, None, None)
        try:
            side.as_role(side.role)
            connection.execute(sql, list(params))
        except psycopg.Error as error:
            connection.execute("ROLLBACK TO SAVEPOINT attempt")
            outcome = (
                error.sqlstate,
                error.diag.message_primary,
                error.diag.table_name,
            )
        finally:
            connection.execute("RESET ROLE")
        if outcome == (None, None, None):
            # Accepted only if it could commit: the deferred keys now.
            unresolved = side.inner.unresolved()
            if unresolved:
                outcome = ("23503", "; ".join(unresolved), None)
        after = {t: len(side.snapshot(t)) for t in tables}
        return outcome, before, after
    finally:
        connection.rollback()


def _message(name: str) -> str:
    (trigger,) = [t for t in _triggers("INSERT") if t.name == name]
    return trigger.message


@pytest.mark.parametrize("referenced", [True, False], ids=PROBES)
def test_a_writable_cte_cannot_store_a_workload_grant_without_expiry(
    referenced: bool, world: Sides
) -> None:
    """The principal arrives in the same statement as its grant. The
    invariant, in any order: the statement is refused and neither row is
    stored."""
    d = checks._defaults()
    workload = d["principals"] | {"kind": "workload", "label": "worker"}
    grant = d["grants"] | {"principal_id": workload["principal_id"]}
    assert grant["expires_at"] is None
    sql, params = _cte(("principals", workload), ("grants", grant), referenced)
    outcome, before, after = _cte_attempt(
        world.postgres, sql, params, ("principals", "grants")
    )
    assert outcome[0] is not None, outcome
    assert after == before
    # Pinned-server behaviour: the guard's refusal, in both probes.
    assert outcome == ("23Q01", _message("trg_grants_workload_expiry"), "grants")


@pytest.mark.parametrize("referenced", [True, False], ids=PROBES)
def test_a_writable_cte_stores_a_workload_grant_with_expiry(
    referenced: bool, world: Sides
) -> None:
    """The same statement shape with an expiry: both rows stored in any
    order, so the refusal above is the guard's and not the shape's."""
    d = checks._defaults()
    workload = d["principals"] | {"kind": "workload", "label": "worker"}
    grant = d["grants"] | {
        "principal_id": workload["principal_id"],
        "expires_at": "2026-11-27T12:00:00.000000Z",
    }
    sql, params = _cte(("principals", workload), ("grants", grant), referenced)
    outcome, before, after = _cte_attempt(
        world.postgres, sql, params, ("principals", "grants")
    )
    assert outcome == (None, None, None)
    assert after == {t: n + 1 for t, n in before.items()}


def test_a_grant_without_its_principal_is_refused_by_the_key_first(
    world: Sides,
) -> None:
    """The guard fires at the end of the statement, among the AFTER ROW
    INSERT triggers on grants, which PostgreSQL fires in name order: the
    foreign key's check sorts before it, and a missing principal is 23503."""
    side = world.postgres
    order = [
        (name, internal)
        for name, internal in side.connection.execute(
            "SELECT tgname::text, tgisinternal FROM pg_trigger "
            "WHERE tgrelid = %s::regclass AND tgtype & %s = %s "
            'ORDER BY tgname COLLATE "C"',
            (f"{SCHEMA}.grants", _ROW | _BEFORE | _INSERT, _ROW | _INSERT),
        )
    ]
    side.connection.rollback()
    guard = order.index(("trg_grants_workload_expiry", False))
    assert any(internal for _, internal in order[:guard]), order
    grant = checks._defaults()["grants"] | {"principal_id": checks._uuid(0x7777)}
    sql = checks._insert_sql("grants", grant, "%s", SCHEMA)
    outcome, before, after = _cte_attempt(
        side, sql, checks.PostgresSide.bind("grants", grant), ("grants",)
    )
    assert outcome[0] == "23503", outcome
    assert after == before


def _workload_grant_breaking(other: str) -> tuple[Row, list[tuple[str, Row]]]:
    """A workload grant without expiry that also breaks ``other``: a CHECK
    (a malformed grant_id) or the primary key (the world's grant_id)."""
    d = checks._defaults()
    workload = d["principals"] | {"kind": "workload", "label": "worker"}
    grant = d["grants"] | {"principal_id": workload["principal_id"]}
    assert grant["expires_at"] is None
    if other == "check":
        grant["grant_id"] = "not-a-uuid"
    else:
        (held,) = [row for table, row in checks._world() if table == "grants"]
        grant["grant_id"] = held["grant_id"]
    return grant, [("principals", workload)]


@pytest.mark.parametrize(
    ("other", "postgres"),
    [("check", "23514"), ("primary_key", "23505")],
    ids=["check", "primary-key"],
)
def test_a_workload_grant_breaking_the_guard_and_another_rule_is_refused_on_both(
    other: str, postgres: str, world: Sides
) -> None:
    """An intentional difference in which refusal is reported, not in
    whether the row is refused. SQLite's guard is BEFORE INSERT and fires
    before the CHECKs and the primary key; PostgreSQL's fires AFTER INSERT at
    the end of the statement (END_OF_STATEMENT), after the CHECKs and the
    primary key have refused the row. Each backend reports its own refusal,
    and neither stores the row."""
    grant, prepare = _workload_grant_breaking(other)
    sql, params = _insert("grants", grant)
    results = _both(world, sql, params, prepare)
    outcome, before, after = results["sqlite"]
    assert outcome == ("refused", _message("trg_grants_workload_expiry")), outcome
    assert after == before
    outcome, before, after = results["postgres"]
    assert outcome[0] == "other" and outcome[1].startswith(f"{postgres}: "), outcome
    assert after == before


def _session_pair_cases() -> list[tuple[str, tuple[str, Row], tuple[str, Row], Any]]:
    """Per remaining insert guard, a CTE that brings the row the guard reads
    in the same statement as the guarded row, and the prerequisites."""
    d = checks._defaults()
    bare = checks.REFS["ABANDON_TURN"]
    cases = []
    prepared_by, prepared_rows = _operation("session-prepare")
    abandoned_by, abandoned_rows = _operation("session-abandon")
    preparation = d["memory_session_preparations"] | {
        "turn_id": bare,
        "mutation_id": prepared_by,
    }
    abandonment = d["memory_session_abandonments"] | {
        "turn_id": bare,
        "mutation_id": abandoned_by,
    }
    both = prepared_rows + abandoned_rows
    cases.append(
        (
            "memory_session_abandon_started",
            ("memory_session_preparations", preparation),
            ("memory_session_abandonments", abandonment),
            both,
        )
    )
    cases.append(
        (
            "memory_session_prepare_started",
            ("memory_session_abandonments", abandonment),
            ("memory_session_preparations", preparation),
            both,
        )
    )
    begun, begun_rows = _operation("session-begin")
    replacement = d["memory_session_turns"] | {
        "turn_id": _fresh(),
        "attempt_id": _fresh(),
        "replaces_turn_id": bare,
        "mutation_id": begun,
    }
    cases.append(
        (
            "memory_session_replace_abandoned",
            ("memory_session_abandonments", abandonment),
            ("memory_session_turns", replacement),
            abandoned_rows + begun_rows,
        )
    )
    key, claimed_by, committed_by = _fresh(), _fresh(), _fresh()
    claim = checks._claim_row(key, claimed_by)
    # The terminal's own deferred key needs its session-commit record.
    terminal = d["memory_session_terminals"] | {
        "idempotency_key": key,
        "mutation_id": committed_by,
    }
    cases.append(
        (
            "memory_session_terminal_claim",
            ("memory_session_commit_claims", claim),
            ("memory_session_terminals", terminal),
            [
                (
                    "idempotency_records",
                    checks._idempotency_row("session-commit-claim", key, claimed_by),
                ),
                (
                    "idempotency_records",
                    checks._idempotency_row("session-commit", key, committed_by),
                ),
            ],
        )
    )
    return cases


@pytest.mark.parametrize("referenced", [True, False], ids=PROBES)
@pytest.mark.parametrize(
    ("name", "first", "second", "prepare"),
    _session_pair_cases(),
    ids=[case[0] for case in _session_pair_cases()],
)
def test_a_writable_cte_stores_only_what_the_session_guards_allow(
    name: str,
    first: tuple[str, Row],
    second: tuple[str, Row],
    prepare: list[tuple[str, Row]],
    referenced: bool,
    world: Sides,
) -> None:
    """These guards stay BEFORE ROW. A plpgsql query sees the rows its
    statement has inserted so far, so each row's guard sees the rows
    inserted before it, as SQLite's row-by-row guards would. The
    abandon/prepare pair guards both rows, so whichever is inserted second
    is refused with the shared message. The other two refuse an absent row,
    so they accept only when the row they require was inserted first."""
    sql, params = _cte(first, second, referenced)
    tables = (first[0], second[0])
    outcome, before, after = _cte_attempt(world.postgres, sql, params, tables, prepare)
    stored = {t: after[t] - before[t] for t in tables}
    pair = ("memory_session_abandon_started", "memory_session_prepare_started")
    # The invariant, in any order: a refusal is a guard's and stores
    # nothing; the pair is never both stored; the guarded row is stored only
    # with the row it requires.
    if outcome != (None, None, None):
        assert outcome[0] == "23Q01" and outcome[2] in tables, outcome
        assert outcome[1] in {_message(t.name) for t in _triggers("INSERT")}, outcome
        assert after == before
    if name in pair:
        assert outcome[0] is not None and not all(stored.values()), (outcome, stored)
    else:
        assert stored[second[0]] <= stored[first[0]], stored
    # Pinned-server behaviour: which refusal, given the order observed.
    # Inserted second: the main INSERT's row when it reads the CTE.
    later = second if referenced else first
    if name in pair:
        assert _message(name) == "session_not_started"
        assert outcome == ("23Q01", _message(name), later[0])
        assert after == before
    elif referenced:
        assert outcome == (None, None, None)
        assert after == {t: n + 1 for t, n in before.items()}
    else:
        assert outcome == ("23Q01", _message(name), second[0])
        assert after == before


# --- Privileges -----------------------------------------------------------------------


def test_firing_needs_no_execute_on_the_trigger_function(world: Sides) -> None:
    """With EXECUTE revoked from PUBLIC on every trigger function, the plain
    role's refused UPDATE is still refused by its trigger, a legal guarded
    insert still passes its guard and an illegal one is still refused: PostgreSQL checks EXECUTE when a
    trigger is created, not when it fires."""
    side = world.postgres
    functions = [
        row[0]
        for row in side.connection.execute(
            "SELECT DISTINCT tgfoid::regprocedure::text FROM pg_trigger t "
            "JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n "
            "ON n.oid = c.relnamespace WHERE n.nspname = %s AND NOT t.tgisinternal",
            (SCHEMA,),
        )
    ]
    for function in functions:
        side.connection.execute(f"REVOKE EXECUTE ON FUNCTION {function} FROM PUBLIC")
    for function in functions:
        held = side.connection.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (side.role, function)
        ).fetchone()
        assert held == (False,), function
    side.connection.commit()
    (update,) = [t for t in _immutable("UPDATE") if t.table == "realms"]
    outcome, before, after = side.attempt(
        f'UPDATE "{SCHEMA}"."realms" SET "realm_id" = "realm_id"'
    )
    assert outcome == ("refused", update.message)
    assert after == before
    sql, params = _insert(
        "memory_session_terminals", checks._defaults()["memory_session_terminals"]
    )
    outcome, before, after = side.attempt(
        sql.replace(' "', f' "{SCHEMA}"."', 1), params
    )
    assert outcome == ACCEPTED
    assert len(after) == len(before) + 1
    # And an illegal guarded insert is still refused by its guard.
    illegal = next(
        case
        for case in GUARD_CASES["memory_session_terminal_claim"]
        if case.label == "other-idempotency_key"
    )
    sql, params = _insert(illegal.table, illegal.row)
    outcome, before, after = side.attempt(
        sql.replace(' "', f' "{SCHEMA}"."', 1), params, illegal.prepare
    )
    assert outcome == ("refused", _message("memory_session_terminal_claim"))
    assert after == before


def test_an_insert_guard_reads_as_the_role_doing_the_insert(world: Sides) -> None:
    """SECURITY INVOKER: without SELECT on the claims, the plain role's
    terminal insert fails on the guard's own read, 42501."""
    side = world.postgres
    side.connection.execute(
        f'REVOKE SELECT ON "{SCHEMA}"."memory_session_commit_claims" FROM "{side.role}"'
    )
    side.connection.commit()
    sql, params = _insert(
        "memory_session_terminals", checks._defaults()["memory_session_terminals"]
    )
    outcome, before, after = side.attempt(
        sql.replace(' "', f' "{SCHEMA}"."', 1), params
    )
    assert outcome[0] == "other" and outcome[1].startswith("42501: "), outcome
    assert after == before
