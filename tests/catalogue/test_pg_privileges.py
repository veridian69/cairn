"""The privilege manifest of the PostgreSQL catalogue (plan slice 3, Task B3).

``pg/manifest.json`` says, under ``privileges``, what ``cairn_owner``,
``cairn_app``, ``cairn_backup`` and ``PUBLIC`` may do;
``cairn.catalogue.pg_privileges`` applies it and reads it back. Every test
runs on a clone as tests receive it unless it says otherwise:

* each role's effective privileges, as ``has_*_privilege`` answers for
  every object of the two schemas and every privilege type, equal the
  manifest, with ``cairn_nobody`` standing for ``PUBLIC``; and on a
  database ``cairn_owner`` owns, with the one difference that ownership
  brings;
* ownership, memberships, row security, rules and policies are what the
  manifest assumes;
* the comparison can fail: scratch roles, made and dropped inside a
  rolled-back transaction, show an inherited grant and a ``PUBLIC`` grant
  reported as extra, and a non-inherited membership caught by the
  membership check instead;
* every forbidden privilege is refused as a real statement, and the
  refusal is shown to be that privilege's: each probe runs twice in one
  rolled-back transaction, first as provisioned (42501), then with exactly
  the privilege under test granted (it passes the privilege check);
* the insert guards and an identity allocation work as ``cairn_app``
  through a real login;
* the static check: the manifest's ``cairn_app`` tables are the output of
  ``support.pg_app_privileges``, and every grant beyond SELECT is used by a
  statement or carries a reason;
* ``apply_privileges`` is idempotent and removes grants the manifest does
  not hold.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
import test_pg_checks as checks
import test_pg_triggers as triggers
from psycopg import sql
from support import pg_app_privileges, pg_catalogue
from support.postgres import PostgresDatabase
from support.served import lease_free
from support.tamper import connect as pg_connect

from cairn.catalogue import pg_migration, pg_privileges, pg_startup
from cairn.catalogue.migration_common import Migrated
from cairn.catalogue.pg_definition import SCHEMAS
from cairn.catalogue.pg_lease import PostgresLease
from cairn.catalogue.pg_migration import apply_baseline
from cairn.catalogue.pg_privileges import (
    PUBLIC,
    PgPrivilegeError,
    Privilege,
    PrivilegeManifest,
    apply_privileges,
    check_memberships,
    effective_privileges,
    expected_privileges,
    load_privilege_manifest,
)

type Connection = psycopg.Connection[Any]

INSTANCE = UUID("11111111-1111-4111-8111-111111111111")

OWNER, APP, BACKUP, NOBODY = (
    pg_catalogue.OWNER,
    pg_catalogue.APP,
    pg_catalogue.BACKUP,
    pg_catalogue.NOBODY,
)
FOUR = (OWNER, APP, BACKUP, NOBODY)
MANIFEST = load_privilege_manifest()
# Every table of both schemas, unqualified, with its schema (slice 5 adds
# the first of cairn_index).
SCHEMA_OF = pg_app_privileges.head_tables()
TABLES = sorted(SCHEMA_OF)
PACKAGED = Path(pg_catalogue.__file__).resolve().parents[2] / "src/cairn/catalogue/pg"


def _one(connection: Connection, query: Any, parameters: Any = None) -> Any:
    row = connection.execute(query, parameters).fetchone()
    assert row is not None, query
    return row[0]


@pytest.fixture
def admin(postgres_database: PostgresDatabase) -> Iterator[Connection]:
    """The bootstrap superuser on the test's clone, in a transaction the
    test rolls back or commits itself."""
    with pg_connect(postgres_database.conninfo()) as connection:
        yield connection


def _differences(
    connection: Connection, role: str
) -> tuple[set[Privilege], set[Privilege]]:
    """What ``role`` holds beyond the manifest, and what it lacks."""
    effective = effective_privileges(connection, role)
    expected = expected_privileges(connection, MANIFEST, role)
    return set(effective - expected), set(expected - effective)


def _assert_equal(connection: Connection, role: str) -> None:
    extra, missing = _differences(connection, role)
    assert (sorted(extra), sorted(missing)) == ([], []), role


# --- Effective privileges ---------------------------------------------------------


@pytest.mark.parametrize("role", [*FOUR, PUBLIC])
def test_effective_privileges_equal_the_manifest(admin: Connection, role: str) -> None:
    _assert_equal(admin, role)
    effective = effective_privileges(admin, role)
    # The comparison is not vacuous: column privileges are compared per
    # column, and the column-level grants are among them.
    if role == APP:
        assert ("column", "cairn.audit_heads(last_hash)", "UPDATE") in effective
        assert ("table", "cairn.audit_heads", "UPDATE") not in effective
        assert ("column", "cairn.audit_heads(chain_kind)", "UPDATE") not in effective
        assert ("column", "cairn.instance_gate(epoch)", "UPDATE") in effective
        assert ("column", "cairn.instance_gate(singleton)", "UPDATE") not in effective
    if role in (NOBODY, PUBLIC):
        assert effective == frozenset()


@pytest.mark.parametrize(
    ("table", "app", "columns"),
    [
        ("attic_search", {"SELECT", "INSERT"}, ("payload_id", "vector")),
        (
            "fact_state",
            {"SELECT", "INSERT", "DELETE"},
            ("fact_id", "identity", "space", "fingerprint", "slot_count", "pooled"),
        ),
        (
            "fact_chunk",
            {"SELECT", "INSERT", "DELETE"},
            ("fact_id", "ordinal", "embedding"),
        ),
        (
            "fact_question",
            {"SELECT", "INSERT", "DELETE"},
            (
                "fact_id",
                "source",
                "ordinal",
                "space",
                "identity",
                "fingerprint",
                "embedding",
            ),
        ),
        (
            "embedding_reference",
            {"SELECT", "INSERT", "DELETE"},
            ("space", "side", "canary", "canary_sha256", "vector", "taken_at"),
        ),
        (
            "embedding_drift",
            {"SELECT", "INSERT", "DELETE"},
            ("space", "state", "detected_at", "similarity", "canary"),
        ),
    ],
)
def test_the_index_tables_grants_are_exactly_their_decisions(
    admin: Connection, table: str, app: set[str], columns: tuple[str, ...]
) -> None:
    """Held independently of the manifest: design note 3, decision 18, on
    the search vectors; slice 6's design note 1, decision 3, on the
    semantic index's, which recall v2's question vectors and the embedding
    drift check's references and record follow (replaced and cleared by
    delete and insert, never updated). cairn_backup holds SELECT; every other table
    privilege (MAINTAIN included) is withheld, and no additional effective
    column privilege: each column holds only what its table's grant gives
    it. Neither role can UPDATE a row in place, so neither can move a
    vector to another row that way; cairn_app can still replace a fact's
    vector rows by deleting and inserting them, which is decision 3's
    replacement. (A direct column grant that merely repeats the table's
    would not show here.)"""
    table = f"cairn_index.{table}"
    for role, granted in ((APP, app), (BACKUP, {"SELECT"})):
        effective = effective_privileges(admin, role)
        assert {p for kind, name, p in effective if name == table} == granted, role
        assert {
            (name, p)
            for kind, name, p in effective
            if kind == "column" and name.startswith(f"{table}(")
        } == {
            (f"{table}({column})", p)
            for column in columns
            for p in granted - {"DELETE"}
        }, role


def test_the_manifests_database_privileges_reach_a_clone(admin: Connection) -> None:
    assert {
        role: sorted(
            p for kind, _, p in effective_privileges(admin, role) if kind == "database"
        )
        for role in (*FOUR, PUBLIC)
    } == {
        OWNER: ["CONNECT", "CREATE"],
        APP: ["CONNECT"],
        BACKUP: ["CONNECT"],
        NOBODY: [],
        PUBLIC: [],
    }


@pytest.mark.parametrize("postgres_empty_database", ["owner"], indirect=True)
def test_on_a_database_the_owner_role_owns_only_the_owners_part_differs(
    postgres_empty_database: PostgresDatabase,
) -> None:
    """Built from the manifest alone, as an installer on an owned database
    would: the baseline and then the object grants, both as cairn_owner."""
    database = postgres_empty_database
    apply_baseline(database.owner.login(), lambda: datetime.now(UTC))
    apply_privileges(database.owner.login())
    with pg_connect(database.conninfo()) as connection:
        assert (
            _one(
                connection,
                "SELECT pg_get_userbyid(datdba)::text FROM pg_database "
                "WHERE datname = current_database()",
            )
            == OWNER
        )
        for role in (APP, BACKUP, NOBODY, PUBLIC):
            _assert_equal(connection, role)
        extra, missing = _differences(connection, OWNER)
    # The database's owner has every database privilege, each with its
    # grant option; the manifest grants it CONNECT and CREATE only.
    assert missing == set()
    assert extra == {
        ("database", "database", "TEMPORARY"),
        ("database", "database", "CONNECT WITH GRANT OPTION"),
        ("database", "database", "CREATE WITH GRANT OPTION"),
        ("database", "database", "TEMPORARY WITH GRANT OPTION"),
    }


# --- Ownership, membership, row security --------------------------------------------

# Every object that has a namespace and an owner, in the two schemas.
_OWNED_IN_SCHEMAS = """
SELECT 'pg_namespace', nspname::text, pg_get_userbyid(nspowner)::text
FROM pg_namespace WHERE nspname = ANY(%(schemas)s)
UNION ALL SELECT 'pg_class', relname::text, pg_get_userbyid(relowner)::text
FROM pg_class WHERE relnamespace::regnamespace::text = ANY(%(schemas)s)
UNION ALL SELECT 'pg_proc', proname::text, pg_get_userbyid(proowner)::text
FROM pg_proc WHERE pronamespace::regnamespace::text = ANY(%(schemas)s)
UNION ALL SELECT 'pg_type', typname::text, pg_get_userbyid(typowner)::text
FROM pg_type WHERE typnamespace::regnamespace::text = ANY(%(schemas)s)
UNION ALL SELECT 'pg_collation', collname::text, pg_get_userbyid(collowner)::text
FROM pg_collation WHERE collnamespace::regnamespace::text = ANY(%(schemas)s)
UNION ALL SELECT 'pg_operator', oprname::text, pg_get_userbyid(oprowner)::text
FROM pg_operator WHERE oprnamespace::regnamespace::text = ANY(%(schemas)s)
UNION ALL SELECT 'pg_statistic_ext', stxname::text, pg_get_userbyid(stxowner)::text
FROM pg_statistic_ext WHERE stxnamespace::regnamespace::text = ANY(%(schemas)s)
"""

# What a role owns in this database, and whether it owns the database:
# pg_shdepend records the owner of every object a role other than the
# bootstrap superuser owns.
_OWNED_BY = """
SELECT count(*) FROM pg_shdepend d
WHERE d.deptype = 'o' AND d.refobjid = %(role)s::regrole
  AND (d.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
       OR (d.classid = 'pg_database'::regclass
           AND d.objid = (SELECT oid FROM pg_database
                          WHERE datname = current_database())))
"""


def test_the_owner_role_owns_both_schemas_and_everything_in_them(
    admin: Connection,
) -> None:
    rows = admin.execute(_OWNED_IN_SCHEMAS, {"schemas": list(SCHEMAS)}).fetchall()
    assert {row[0] for row in rows} >= {"pg_namespace", "pg_class", "pg_proc"}
    assert {owner for _, _, owner in rows} == {OWNER}, [
        row for row in rows if row[2] != OWNER
    ]


def test_the_app_and_backup_roles_own_nothing_in_the_database(
    admin: Connection,
) -> None:
    # The query can see ownership: the owner role's objects are recorded.
    assert _one(admin, _OWNED_BY, {"role": OWNER}) > 0
    for role in (APP, BACKUP):
        assert _one(admin, _OWNED_BY, {"role": role}) == 0, role
    assert _one(
        admin,
        "SELECT pg_get_userbyid(datdba)::text FROM pg_database "
        "WHERE datname = current_database()",
    ) not in (APP, BACKUP)


def _memberships(connection: Connection, roles: Sequence[str]) -> list[tuple[Any, ...]]:
    """Every membership in which one of ``roles`` is the member."""
    return connection.execute(
        "SELECT member::regrole::text, roleid::regrole::text, inherit_option "
        "FROM pg_auth_members WHERE member::regrole::text = ANY(%s)",
        (list(roles),),
    ).fetchall()


def test_no_role_of_the_four_is_a_member_of_any_role(admin: Connection) -> None:
    assert _memberships(admin, FOUR) == []


def test_no_cairn_table_has_row_security_a_rule_or_a_policy(
    admin: Connection,
) -> None:
    parameters = {"schemas": list(SCHEMAS)}
    secured = admin.execute(
        "SELECT relname::text FROM pg_class "
        "WHERE relnamespace::regnamespace::text = ANY(%(schemas)s) "
        "AND (relrowsecurity OR relforcerowsecurity)",
        parameters,
    ).fetchall()
    rules = admin.execute(
        "SELECT r.rulename::text FROM pg_rewrite r JOIN pg_class c "
        "ON c.oid = r.ev_class "
        "WHERE c.relnamespace::regnamespace::text = ANY(%(schemas)s) "
        "AND NOT (r.rulename = '_RETURN' AND c.relkind IN ('v', 'm'))",
        parameters,
    ).fetchall()
    policies = admin.execute(
        "SELECT p.polname::text FROM pg_policy p JOIN pg_class c "
        "ON c.oid = p.polrelid "
        "WHERE c.relnamespace::regnamespace::text = ANY(%(schemas)s)",
        parameters,
    ).fetchall()
    assert (secured, rules, policies) == ([], [], [])


# --- The comparison can fail ----------------------------------------------------------


@pytest.fixture
def scratch(admin: Connection) -> Iterator[Connection]:
    """The admin connection, rolled back afterwards: the scratch roles and
    grants a test makes in it never commit, and no shared role changes."""
    try:
        yield admin
    finally:
        admin.rollback()


def _scratch_name(label: str) -> str:
    """A role name for one test invocation alone: roles are cluster-wide,
    and every xdist worker shares the server."""
    return f"cairn_test_{label}_{uuid.uuid4().hex[:12]}"


def _scratch_pair(connection: Connection, *, inherit: bool) -> tuple[str, str]:
    """A role and a holder with one extra table privilege, the role a
    member of the holder, each named for this test: the role's name and
    the holder's. Made in the ``scratch`` fixture's transaction, which is
    rolled back, so neither is ever committed."""
    member, holder = _scratch_name("member"), _scratch_name("holder")
    connection.execute(
        sql.SQL("CREATE ROLE {} NOLOGIN NOINHERIT").format(sql.Identifier(member))
    )
    connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(holder)))
    connection.execute(
        sql.SQL("GRANT DELETE ON cairn.realms TO {}").format(sql.Identifier(holder))
    )
    connection.execute(
        sql.SQL("GRANT {} TO {} WITH INHERIT {}").format(
            sql.Identifier(holder),
            sql.Identifier(member),
            sql.SQL("TRUE" if inherit else "FALSE"),
        )
    )
    return member, holder


def test_a_grant_inherited_through_membership_is_reported_as_extra(
    scratch: Connection,
) -> None:
    role, _ = _scratch_pair(scratch, inherit=True)
    extra, missing = _differences(scratch, role)
    assert extra == {("table", "cairn.realms", "DELETE")}
    assert missing == set()


def test_a_membership_without_inherit_is_caught_by_the_membership_check(
    scratch: Connection,
) -> None:
    role, holder = _scratch_pair(scratch, inherit=False)
    # Not effective, so the privilege comparison sees nothing...
    assert _differences(scratch, role) == (set(), set())
    # ...and the membership check reports the membership.
    assert _memberships(scratch, [*FOUR, role]) == [(role, holder, False)]
    with pytest.raises(PgPrivilegeError) as caught:
        check_memberships(scratch, [role])
    assert caught.value.code == "privilege_drift"


def test_an_extra_public_grant_is_reported_as_extra_for_all_four(
    scratch: Connection, postgres_database: PostgresDatabase
) -> None:
    scratch.execute("GRANT DELETE ON cairn.realms TO PUBLIC")
    scratch.execute(
        sql.SQL("GRANT TEMPORARY ON DATABASE {} TO PUBLIC").format(
            sql.Identifier(postgres_database.dbname)
        )
    )
    temporary = ("database", "database", "TEMPORARY")
    delete = ("table", "cairn.realms", "DELETE")
    for role in FOUR:
        extra, missing = _differences(scratch, role)
        # The owner holds DELETE as owner already.
        assert extra == ({temporary} if role == OWNER else {temporary, delete}), role
        assert missing == set(), role


# --- Refusals, each proved by its own privilege ----------------------------------------


@dataclass(frozen=True)
class Probe:
    label: str
    statement: str
    # Granted in the second arm only: exactly the privilege under test.
    grant: str
    # What the first arm's 42501 must name.
    refusal: str
    prerequisites: tuple[str, ...] = ()
    # What the second arm may end in besides success: a refusal that comes
    # after the privilege check (a trigger, a referenced table).
    after_the_check: frozenset[str] = field(default_factory=frozenset)


_USAGE = "GRANT USAGE ON SCHEMA cairn TO {role}"
_INDEX_USAGE = "GRANT USAGE ON SCHEMA cairn_index TO {role}"
# TRUNCATE passes the privilege check and is then refused by the table's
# own trigger (23Q01) or, for a referenced table, by the engine (0A000).
_TRUNCATED = frozenset({"23Q01", "0A000"})


def _forbidden_probes() -> list[Probe]:
    probes = [
        Probe(
            f"truncate-{table}",
            f"TRUNCATE {SCHEMA_OF[table]}.{table}",
            f"GRANT TRUNCATE ON {SCHEMA_OF[table]}.{table} TO {{role}}",
            f"permission denied for table {table}",
            (_USAGE if SCHEMA_OF[table] == "cairn" else _INDEX_USAGE,),
            _TRUNCATED,
        )
        for table in TABLES
    ]
    probes += [
        Probe(
            f"create-in-{schema}",
            f"CREATE TABLE {schema}.probe (a bigint)",
            f"GRANT CREATE ON SCHEMA {schema} TO {{role}}",
            f"permission denied for schema {schema}",
        )
        for schema in SCHEMAS
    ]
    probes += [
        Probe(
            "trigger",
            "CREATE TRIGGER probe_trigger BEFORE INSERT ON cairn.realms "
            "FOR EACH ROW EXECUTE FUNCTION cairn.refuse()",
            "GRANT TRIGGER ON cairn.realms TO {role}",
            "permission denied for table realms",
            (_USAGE, "GRANT EXECUTE ON FUNCTION cairn.refuse() TO {role}"),
        ),
        Probe(
            "references",
            "CREATE TABLE probe_scratch.child "
            '(realm_id text COLLATE "C" REFERENCES cairn.realms (realm_id))',
            "GRANT REFERENCES ON cairn.realms TO {role}",
            "permission denied for table realms",
            (
                _USAGE,
                "CREATE SCHEMA probe_scratch",
                "GRANT USAGE, CREATE ON SCHEMA probe_scratch TO {role}",
            ),
        ),
        Probe(
            "session-replication-role",
            "SET LOCAL session_replication_role = replica",
            "GRANT SET ON PARAMETER session_replication_role TO {role}",
            'permission denied to set parameter "session_replication_role"',
        ),
        Probe(
            "temporary",
            "CREATE TEMPORARY TABLE probe_temporary (a bigint)",
            "GRANT TEMPORARY ON DATABASE {database} TO {role}",
            "permission denied to create temporary tables in database",
        ),
    ]
    return probes


FORBIDDEN_PROBES = _forbidden_probes()
# Each entry of the manifest's forbidden list and the probes that exercise it.
COVERED = {
    ("tables", "TRUNCATE"): [p for p in FORBIDDEN_PROBES if p.label[:9] == "truncate-"],
    ("tables", "TRIGGER"): [p for p in FORBIDDEN_PROBES if p.label == "trigger"],
    ("tables", "REFERENCES"): [p for p in FORBIDDEN_PROBES if p.label == "references"],
    ("schemas", "CREATE"): [p for p in FORBIDDEN_PROBES if p.label[:7] == "create-"],
    ("database", "TEMPORARY"): [p for p in FORBIDDEN_PROBES if p.label == "temporary"],
    ("parameters", "SET"): [
        p for p in FORBIDDEN_PROBES if p.label == "session-replication-role"
    ],
}
APP_ONLY_PROBES = [
    Probe(
        f"{verb.lower()}-append-only",
        statement,
        f"GRANT {verb} ON cairn.facts TO {{role}}",
        "permission denied for table facts",
        (_USAGE, "GRANT SELECT ON cairn.facts TO {role}"),
    )
    for verb, statement in (
        ("UPDATE", "UPDATE cairn.facts SET body = body"),
        ("DELETE", "DELETE FROM cairn.facts"),
    )
]
# The search vectors (slice 5, design note 3, decision 18): cairn_app may
# read and insert, never rewrite or remove one; TRUNCATE is the forbidden
# list's, probed with every table above. The first arm runs on a table with
# no row, so the second arm passes with nothing to change.
_SEARCH = "cairn_index.attic_search"
_SEARCH_READ = (_INDEX_USAGE, f"GRANT SELECT ON {_SEARCH} TO {{role}}")
APP_ONLY_PROBES += [
    Probe(
        f"{verb.lower()}-search",
        statement,
        f"GRANT {verb} ON {_SEARCH} TO {{role}}",
        "permission denied for table attic_search",
        _SEARCH_READ,
    )
    for verb, statement in (
        ("UPDATE", f"UPDATE {_SEARCH} SET vector = vector"),
        ("DELETE", f"DELETE FROM {_SEARCH}"),
    )
]
# The semantic index's vectors (slice 6, design note 1, decision 3):
# cairn_app reads, inserts and deletes, and never rewrites a row in place;
# TRUNCATE is the forbidden list's, as above.
APP_ONLY_PROBES += [
    Probe(
        f"update-{table}",
        f"UPDATE cairn_index.{table} SET fact_id = fact_id",
        f"GRANT UPDATE ON cairn_index.{table} TO {{role}}",
        f"permission denied for table {table}",
        (_INDEX_USAGE, f"GRANT SELECT ON cairn_index.{table} TO {{role}}"),
    )
    for table in ("fact_state", "fact_chunk", "fact_question")
]
BACKUP_PROBES = [
    Probe(
        "insert",
        "INSERT INTO cairn.realms (realm_id, created_at) "
        "VALUES ('alpha', '2026-11-27T00:00:00.000000Z')",
        "GRANT INSERT ON cairn.realms TO {role}",
        "permission denied for table realms",
    ),
    # Every write of the search vectors. The INSERT names a payload that
    # does not exist: past the privilege check the key refuses it.
    Probe(
        "insert-search",
        f"INSERT INTO {_SEARCH} (payload_id) VALUES (1)",
        f"GRANT INSERT ON {_SEARCH} TO {{role}}",
        "permission denied for table attic_search",
        _SEARCH_READ,
        frozenset({"23503"}),
    ),
    *(
        Probe(
            f"{verb.lower()}-search",
            statement,
            f"GRANT {verb} ON {_SEARCH} TO {{role}}",
            "permission denied for table attic_search",
            _SEARCH_READ,
        )
        for verb, statement in (
            ("UPDATE", f"UPDATE {_SEARCH} SET vector = vector"),
            ("DELETE", f"DELETE FROM {_SEARCH}"),
            ("TRUNCATE", f"TRUNCATE {_SEARCH}"),
        )
    ),
]


def test_the_probes_cover_the_manifests_forbidden_list() -> None:
    forbidden = MANIFEST.forbidden
    listed = (
        {("tables", p) for p in forbidden.tables}
        | {("schemas", p) for p in forbidden.schemas}
        | {("database", p) for p in forbidden.database}
        | {
            ("parameters", p)
            for name in forbidden.parameters
            for p in forbidden.parameters[name]
        }
    )
    assert set(COVERED) == listed
    assert all(COVERED.values())
    assert forbidden.roles == {APP, PUBLIC}
    assert len(COVERED["tables", "TRUNCATE"]) == len(TABLES)
    # cairn_app's grants are clear of the list: the loader refuses
    # otherwise, and the effective comparison holds the server to it.
    app = MANIFEST.roles[APP]
    assert not any(t.privileges & forbidden.tables for t in app.tables.values())


def _format(text: str, role: str, database: str) -> sql.Composed:
    return sql.SQL(text).format(
        role=sql.Identifier(role), database=sql.Identifier(database)
    )


def _arm(connection: Connection, role: str, statement: str) -> tuple[Any, str]:
    """``statement`` as ``role`` inside a savepoint that is rolled back,
    which also restores the bootstrap identity: its SQLSTATE and message,
    or (None, "") when it succeeds."""
    bootstrap = _one(connection, "SELECT current_user::text")
    connection.execute("SAVEPOINT arm")
    try:
        connection.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
        assert _one(connection, "SELECT current_user::text") == role
        try:
            connection.execute(statement)
        except psycopg.Error as error:
            return error.sqlstate, error.diag.message_primary or ""
        return None, ""
    finally:
        connection.execute("ROLLBACK TO SAVEPOINT arm")
        assert _one(connection, "SELECT current_user::text") == bootstrap


def _probe(connection: Connection, database: str, role: str, probe: Probe) -> None:
    try:
        for prerequisite in probe.prerequisites:
            connection.execute(_format(prerequisite, role, database))
        state, message = _arm(connection, role, probe.statement)
        assert (state, probe.refusal in message) == ("42501", True), message
        connection.execute(_format(probe.grant, role, database))
        state, message = _arm(connection, role, probe.statement)
        assert state is None or state in probe.after_the_check, (state, message)
    finally:
        connection.rollback()


def _cases(roles: Sequence[str], probes: Sequence[Probe]) -> pytest.MarkDecorator:
    return pytest.mark.parametrize(
        ("role", "probe"),
        [(role, probe) for role in roles for probe in probes],
        ids=[f"{role}-{probe.label}" for role in roles for probe in probes],
    )


@_cases((APP, NOBODY), FORBIDDEN_PROBES)
def test_a_forbidden_privilege_is_refused_and_the_refusal_is_its_own(
    admin: Connection, postgres_database: PostgresDatabase, role: str, probe: Probe
) -> None:
    _probe(admin, postgres_database.dbname, role, probe)


@_cases((APP,), APP_ONLY_PROBES)
def test_the_app_role_cannot_rewrite_an_append_only_table(
    admin: Connection, postgres_database: PostgresDatabase, role: str, probe: Probe
) -> None:
    _probe(admin, postgres_database.dbname, role, probe)


@pytest.mark.parametrize("role", ["app", "backup"])
def test_only_the_owner_can_insert_an_activation_receipt(
    postgres_database: PostgresDatabase, role: str
) -> None:
    login = postgres_database.app if role == "app" else postgres_database.backup
    with pg_connect(login.conninfo()) as reader:
        assert reader.execute("SELECT * FROM cairn.store_activation").fetchall() == []
        with pytest.raises(psycopg.errors.InsufficientPrivilege) as refused:
            reader.execute(
                "INSERT INTO cairn.store_activation VALUES (1, %s, %s, %s)",
                (str(INSTANCE), bytes(32), "2026-11-27T00:00:00.000000Z"),
            )
        assert refused.value.sqlstate == "42501"
        assert refused.value.diag.message_primary == (
            "permission denied for table store_activation"
        )
        reader.rollback()


RECEIPT = "INSERT INTO cairn.store_activation VALUES (1, %s, NULL, %s)"
RECEIPT_ROW = (1, str(INSTANCE), None, "2026-11-27T00:00:00.000000Z")
RECEIPT_VALUES = (RECEIPT_ROW[1], RECEIPT_ROW[3])
RECEIPT_REFUSED = ("23Q01", triggers.RECEIPT_MESSAGE)


@contextmanager
def _member_login(database: PostgresDatabase, granted: str) -> Iterator[Connection]:
    """A session of a login outside the manifest that may connect to
    ``database`` and is a member of ``granted``, and nothing else."""
    role, password = _scratch_name("member"), uuid.uuid4().hex
    name = sql.Identifier(role)
    with pg_connect(database.conninfo(), autocommit=True) as admin:
        verifier = admin.pgconn.encrypt_password(
            password.encode(), role.encode(), b"scram-sha-256"
        )
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER PASSWORD {}").format(
                name, sql.Literal(verifier.decode())
            )
        )
        try:
            admin.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(database.dbname), name
                )
            )
            admin.execute(
                sql.SQL("GRANT {} TO {}").format(sql.Identifier(granted), name)
            )
            login = dataclasses.replace(database.nobody, user=role, password=password)
            with pg_connect(login.conninfo(), autocommit=True) as member:
                assert _one(member, "SELECT session_user::text") == role
                yield member
        finally:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(name))
            admin.execute(sql.SQL("DROP ROLE {}").format(name))


def _receipts(database: PostgresDatabase) -> list[tuple[Any, ...]]:
    with pg_connect(database.conninfo()) as admin:
        return admin.execute("SELECT * FROM cairn.store_activation").fetchall()


def _guard_refusal(run: Callable[[], object]) -> tuple[str | None, str | None]:
    with pytest.raises(psycopg.Error) as refused:
        run()
    assert refused.value.diag.schema_name == "cairn"
    assert refused.value.diag.table_name == "store_activation"
    return refused.value.sqlstate, refused.value.diag.message_primary


def _start_up_code(database: PostgresDatabase) -> str:
    with pytest.raises(pg_startup.PgStartupError) as refused:
        pg_startup.preflight(
            database.app.login(), pg_migration.load_pg_migration_set().roles
        )
    return refused.value.code


def test_a_member_of_pg_write_all_data_cannot_insert_a_receipt(
    postgres_database: PostgresDatabase,
) -> None:
    """The predefined role may insert into every table with no grant on it,
    so only the guard keeps such a login from activating a catalogue that
    holds no receipt. INSERT, MERGE and COPY are refused alike, and start-up
    refuses the catalogue before and after."""

    def copy(member: Connection) -> None:
        with (
            member.cursor() as cursor,
            cursor.copy("COPY cairn.store_activation FROM STDIN") as rows,
        ):
            rows.write_row(RECEIPT_ROW)

    merge = (
        "MERGE INTO cairn.store_activation USING (SELECT 1) AS one ON false "
        "WHEN NOT MATCHED THEN INSERT VALUES (1, %s, NULL, %s)"
    )
    assert _start_up_code(postgres_database) == "store_not_activated"
    with _member_login(postgres_database, "pg_write_all_data") as member:
        for attempt in (
            lambda: member.execute(RECEIPT, RECEIPT_VALUES),
            lambda: member.execute(merge, RECEIPT_VALUES),
            lambda: copy(member),
        ):
            assert _guard_refusal(attempt) == RECEIPT_REFUSED
    assert _receipts(postgres_database) == []
    assert _start_up_code(postgres_database) == "store_not_activated"


def test_version_3_let_a_member_of_pg_write_all_data_insert_a_receipt(
    postgres_version_3_database: PostgresDatabase,
) -> None:
    """The fault step 4 closes. It closes it for later inserts only: a
    receipt already present is kept, and start-up accepts it."""
    database = postgres_version_3_database
    with _member_login(database, "pg_write_all_data") as member:
        member.execute(RECEIPT, RECEIPT_VALUES)
    assert _receipts(database) == [RECEIPT_ROW]
    owner = database.owner.login()
    assert apply_baseline(owner, lambda: datetime.now(UTC)) == Migrated(
        3, 4, ("activation_guard",)
    )
    apply_privileges(owner)
    assert _receipts(database) == [RECEIPT_ROW]
    pg_startup.preflight(
        database.app.login(), pg_migration.load_pg_migration_set().roles
    )


def test_a_receipt_needs_the_owner_as_the_current_role(
    postgres_database: PostgresDatabase,
) -> None:
    """A superuser and a member of the owner role are refused until they act
    as the owner, and the owner's own login is accepted. The membership is
    never committed: roles belong to the server all workers share, where a
    migration or a start-up refuses while the owner role has a member."""
    with pg_connect(postgres_database.conninfo(), autocommit=True) as admin:
        assert (
            _guard_refusal(lambda: admin.execute(RECEIPT, RECEIPT_VALUES))
            == RECEIPT_REFUSED
        )
        admin.execute(f"SET ROLE {OWNER}")
        with admin.transaction(force_rollback=True):
            admin.execute(RECEIPT, RECEIPT_VALUES)
        admin.execute("RESET ROLE")

        def insert() -> None:
            with admin.transaction():
                admin.execute(RECEIPT, RECEIPT_VALUES)

        with admin.transaction(force_rollback=True):
            member = f"cairn_test_member_{uuid.uuid4().hex}"
            admin.execute(f"CREATE ROLE {member} IN ROLE {OWNER}")
            admin.execute(f"SET SESSION AUTHORIZATION {member}")
            assert _guard_refusal(insert) == RECEIPT_REFUSED
            admin.execute(f"SET ROLE {OWNER}")
            admin.execute(RECEIPT, RECEIPT_VALUES)
    assert _receipts(postgres_database) == []
    with pg_connect(postgres_database.owner.conninfo(), autocommit=True) as owner:
        owner.execute(RECEIPT, RECEIPT_VALUES)
    assert _receipts(postgres_database) == [RECEIPT_ROW]


def test_the_receipt_guard_reads_the_owner_and_names_no_role(
    postgres_database: PostgresDatabase,
) -> None:
    """With the table given to another role, that role inserts and the
    manifest's owner does not."""
    created: list[str] = []
    with pg_connect(postgres_database.conninfo(), autocommit=True) as admin:
        try:
            other = _role(admin, created, "owner")
            admin.execute(f"ALTER TABLE cairn.store_activation OWNER TO {other}")
            admin.execute(f"GRANT INSERT ON cairn.store_activation TO {OWNER}")
            admin.execute(f"SET ROLE {OWNER}")
            assert (
                _guard_refusal(lambda: admin.execute(RECEIPT, RECEIPT_VALUES))
                == RECEIPT_REFUSED
            )
            admin.execute(f"SET ROLE {other}")
            admin.execute(RECEIPT, RECEIPT_VALUES)
            admin.execute("RESET ROLE")
            assert _receipts(postgres_database) == [RECEIPT_ROW]
        finally:
            admin.execute("RESET ROLE")
            for role in created:
                admin.execute(
                    sql.SQL("REASSIGN OWNED BY {} TO {}").format(
                        sql.Identifier(role), sql.Identifier(OWNER)
                    )
                )
                admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@_cases((BACKUP,), BACKUP_PROBES)
def test_the_backup_role_cannot_write(
    admin: Connection, postgres_database: PostgresDatabase, role: str, probe: Probe
) -> None:
    _probe(admin, postgres_database.dbname, role, probe)


def test_the_nobody_role_cannot_connect_until_granted_connect(
    postgres_database: PostgresDatabase,
) -> None:
    """A login cannot see an uncommitted grant, so this one is committed,
    on the test's own clone, which is dropped with it."""
    with pytest.raises(ConnectionError, match="permission denied for database"):
        pg_connect(postgres_database.nobody.conninfo()).close()
    with pg_connect(postgres_database.conninfo(), autocommit=True) as admin:
        admin.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(postgres_database.dbname), sql.Identifier(NOBODY)
            )
        )
    with pg_connect(postgres_database.nobody.conninfo()) as login:
        assert _one(login, "SELECT session_user::text") == NOBODY


# --- Working as cairn_app through a real login --------------------------------------

GUARD_CASES = [
    (name, case) for name, cases in triggers.GUARD_CASES.items() for case in cases
]


def _app_insert(app: Connection, table: str, row: dict[str, Any]) -> None:
    text, parameters = triggers._insert(table, row)
    app.execute(text, parameters)


@pytest.mark.parametrize(
    ("name", "case"),
    GUARD_CASES,
    ids=[f"{name}-{case.label}" for name, case in GUARD_CASES],
)
def test_each_insert_guard_works_as_the_app_role(
    postgres_database: PostgresDatabase, name: str, case: triggers.GuardCase
) -> None:
    """The guards read as the inserting role (SECURITY INVOKER), so this
    holds the manifest's SELECT grants to what they read."""
    with pg_connect(postgres_database.conninfo()) as admin:
        checks.PostgresSide(admin).write([*checks._world(), *case.prepare])
    with pg_connect(postgres_database.app.conninfo()) as app:
        assert _one(app, "SELECT session_user::text") == APP
        try:
            _app_insert(app, case.table, case.row)
            app.commit()
        except psycopg.Error as error:
            outcome = (error.sqlstate, error.diag.message_primary)
        else:
            outcome = (None, None)
    expected = {
        "refused": ("23Q01", triggers._message(name)),
        "accepted": (None, None),
    }
    if case.expect == "foreign_key":
        assert outcome[0] == "23503", outcome
    else:
        assert outcome == expected[case.expect]


def test_the_app_role_inserts_into_the_outbox_without_naming_the_identity(
    postgres_database: PostgresDatabase,
) -> None:
    """No USAGE on the identity sequence is granted, and none is needed:
    an identity column's own allocation is not checked against the role."""
    (outbox,) = [row for table, row in triggers.FULL if table == "projection_outbox"]
    assert "sequence" not in outbox
    with pg_connect(postgres_database.conninfo()) as admin:
        # FULL holds a schema_migrations row of its own.
        pg_catalogue.without_recorded_baseline(admin)
        checks.PostgresSide(admin).write(
            [
                (table, row)
                for table, row in triggers.FULL
                if table != "projection_outbox"
            ]
        )
        sequence = _one(
            admin,
            "SELECT pg_get_serial_sequence('cairn.projection_outbox', 'sequence')",
        )
        assert (
            _one(
                admin, "SELECT has_sequence_privilege(%s, %s, 'USAGE')", (APP, sequence)
            )
            is False
        )
        admin.rollback()
    with pg_connect(postgres_database.app.conninfo()) as app:
        _app_insert(app, "projection_outbox", outbox)
        app.commit()
        assert _one(app, "SELECT count(*) FROM cairn.projection_outbox") == 1


def test_the_app_role_locks_the_gate_row(postgres_database: PostgresDatabase) -> None:
    """FOR UPDATE needs UPDATE on at least one column: the column grant on
    epoch and run_id is enough."""
    with pg_connect(postgres_database.app.conninfo()) as app:
        assert app.execute(
            "SELECT singleton FROM cairn.instance_gate FOR UPDATE"
        ).fetchall() == [(1,)]
        assert _one(app, "SELECT marker FROM cairn.store_marker") == (
            pg_catalogue.STORE_MARKER
        )


# --- The static check -------------------------------------------------------------------


def _manifest_tables(manifest: PrivilegeManifest) -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    for name, grant in manifest.roles[APP].tables.items():
        entry: dict[str, object] = {"privileges": sorted(grant.privileges)}
        if grant.columns:
            entry["columns"] = {k: sorted(v) for k, v in grant.columns.items()}
        out[name] = entry
    return out


def test_the_app_tables_are_the_derivations_output() -> None:
    """The manifest carries the script's output; tables reached only by
    engine adapters carry a reason for each of their grants.
    ``attic_search``'s grant is derived since the repair batch's statements
    (PR 5.5r)."""
    derived = pg_app_privileges.derived_table_privileges(pg_app_privileges.derive())
    listed = _manifest_tables(MANIFEST)
    reasoned = {
        name
        for name, grant in MANIFEST.roles[APP].tables.items()
        if set(grant.reasons) == grant.privileges | set(grant.columns)
    }
    unused = reasoned - set(derived)
    assert {k: v for k, v in listed.items() if k not in unused} == derived
    assert set(listed) - set(derived) == {
        "cairn.instance_gate",
        "cairn.store_activation",
        "cairn.store_marker",
    }
    assert set(listed) == {f"{SCHEMA_OF[table]}.{table}" for table in TABLES}


def test_every_write_is_granted_and_every_grant_beyond_select_is_used() -> None:
    derived = pg_app_privileges.derive()
    app = MANIFEST.roles[APP]
    for table, use in derived.tables.items():
        grant = app.tables[f"{SCHEMA_OF[table]}.{table}"]
        for verb in use.verbs - {"UPDATE"}:
            assert verb in grant.privileges, (table, verb, sorted(use.sites))
        if "UPDATE" in use.verbs:
            granted = grant.columns.get("UPDATE", frozenset())
            assert "UPDATE" in grant.privileges or use.update_columns <= granted, table
        if use.read:
            assert "SELECT" in grant.privileges, table
    for name, grant in app.tables.items():
        use = derived.tables[name.partition(".")[2]]
        for privilege in grant.privileges - {"SELECT"}:
            assert privilege in use.verbs or privilege in grant.reasons, (
                name,
                privilege,
            )
        for privilege, columns in grant.columns.items():
            assert privilege in grant.reasons or (
                privilege == "UPDATE" and columns <= use.update_columns
            ), (name, privilege)
    for kind in (app.sequences, app.functions):
        for name, grant in kind.items():
            assert set(grant.reasons) == grant.privileges, name


def test_the_derivation_resolves_every_dynamic_statement() -> None:
    derived = pg_app_privileges.derive()
    assert set(derived.dynamic) == set(pg_app_privileges.DYNAMIC_TABLES)
    tables = set(TABLES)
    for resolved in derived.dynamic.values():
        assert set(resolved) <= tables
    # What it ignores names no Cairn table at all.
    for statement in derived.ignored:
        words = set(statement.text.replace(",", " ").replace("(", " ").split())
        assert not words & tables, statement


def test_the_statically_derived_writes_are_these() -> None:
    """Pin the statement registry's static write inventory by table."""
    derived = pg_app_privileges.derive()
    verbs = {
        verb: {t for t, use in derived.tables.items() if verb in use.verbs}
        for verb in ("INSERT", "UPDATE", "DELETE")
    }
    assert verbs["INSERT"] == {
        "assertions",
        "attic_payloads",
        "attic_search",
        "audit_events",
        "audit_heads",
        "audit_scope_index",
        "credential_revocations",
        "credentials",
        "embedding_drift",
        "embedding_reference",
        "evidence_outbox",
        "evidence_records",
        "fact_chunk",
        "fact_derived_descriptors",
        "fact_descriptors",
        "fact_invalidations",
        "fact_question",
        "fact_state",
        "facts",
        "grant_revocations",
        "grants",
        "idempotency_records",
        "memory_disagreements",
        "memory_proposal_decisions",
        "memory_proposals",
        "memory_resolutions",
        "memory_session_abandonments",
        "memory_session_acknowledgements",
        "memory_session_commit_claims",
        "memory_session_operations",
        "memory_session_preparations",
        "memory_session_terminals",
        "memory_session_turns",
        "memory_session_visits",
        "memory_sessions",
        "principals",
        "projection_outbox",
        "realms",
        "text_hashes",
    }
    assert verbs["UPDATE"] == {
        "audit_heads",
        "evidence_outbox",
        "projection_outbox",
    }
    assert verbs["DELETE"] == {
        "audit_scope_index",
        "embedding_drift",
        "embedding_reference",
        "evidence_outbox",
        "fact_chunk",
        "fact_question",
        "fact_state",
        "projection_outbox",
    }


# --- Applying -----------------------------------------------------------------------------

_ACLS = """
SELECT 'schema', nspname::text, nspacl::text[] FROM pg_namespace
WHERE nspname = ANY(%(schemas)s)
UNION ALL SELECT 'relation', relname::text, relacl::text[] FROM pg_class
WHERE relnamespace::regnamespace::text = ANY(%(schemas)s)
UNION ALL SELECT 'column', attrelid::regclass::text || '.' || attname,
       attacl::text[] FROM pg_attribute
WHERE attrelid IN (SELECT oid FROM pg_class
                   WHERE relnamespace::regnamespace::text = ANY(%(schemas)s))
  AND attnum > 0
UNION ALL SELECT 'function', oid::regprocedure::text, proacl::text[] FROM pg_proc
WHERE pronamespace::regnamespace::text = ANY(%(schemas)s)
ORDER BY 1, 2
"""


def _acls(database: PostgresDatabase) -> list[tuple[Any, ...]]:
    with pg_connect(database.conninfo()) as connection:
        return connection.execute(_ACLS, {"schemas": list(SCHEMAS)}).fetchall()


def _effective(database: PostgresDatabase) -> dict[str, frozenset[Privilege]]:
    with pg_connect(database.conninfo()) as connection:
        return {
            role: effective_privileges(connection, role) for role in (*FOUR, PUBLIC)
        }


def test_applying_again_changes_nothing(postgres_database: PostgresDatabase) -> None:
    acls, effective = _acls(postgres_database), _effective(postgres_database)
    for _ in range(2):
        apply_privileges(postgres_database.owner.login())
        assert _acls(postgres_database) == acls
        assert _effective(postgres_database) == effective


EXTRA_GRANTS = (
    f"GRANT DELETE, TRIGGER ON cairn.realms TO {APP}",
    f"GRANT UPDATE (realm_id) ON cairn.realms TO {APP}",
    f"GRANT CREATE ON SCHEMA cairn_index TO {APP}",
    f"GRANT EXECUTE ON FUNCTION cairn.refuse() TO {APP}",
    f"GRANT USAGE ON SEQUENCE cairn.projection_outbox_sequence_seq TO {APP}",
    f"REVOKE INSERT ON cairn.facts FROM {APP}",
    f"GRANT INSERT ON cairn.realms TO {BACKUP}",
    "GRANT SELECT ON cairn.realms TO PUBLIC",
    "GRANT UPDATE (created_at) ON cairn.realms TO PUBLIC",
    "GRANT USAGE ON SCHEMA cairn TO PUBLIC",
    "GRANT EXECUTE ON FUNCTION cairn.refuse() TO PUBLIC",
)


def test_applying_removes_extra_grants_and_restores_missing_ones(
    postgres_database: PostgresDatabase,
) -> None:
    with pg_connect(postgres_database.conninfo(), autocommit=True) as admin:
        for statement in EXTRA_GRANTS:
            admin.execute(statement)
        changed = {role: _differences(admin, role) for role in (APP, BACKUP, NOBODY)}
    assert changed[APP][1] == {("table", "cairn.facts", "INSERT")} | {
        ("column", f"cairn.facts({column})", "INSERT")
        for column in _columns(postgres_database, "facts")
    }
    for role in (APP, BACKUP, NOBODY):
        assert changed[role][0], role
    apply_privileges(postgres_database.owner.login())
    with pg_connect(postgres_database.conninfo()) as admin:
        for role in (*FOUR, PUBLIC):
            _assert_equal(admin, role)


def _columns(database: PostgresDatabase, table: str) -> list[str]:
    with pg_connect(database.conninfo()) as connection:
        return [
            row[0]
            for row in connection.execute(
                "SELECT attname::text FROM pg_attribute WHERE attrelid = %s::regclass "
                "AND attnum > 0 AND NOT attisdropped",
                (f"cairn.{table}",),
            )
        ]


@pytest.mark.parametrize(
    ("login", "code"),
    [
        ("superuser", "privilege_role_is_superuser"),
        ("app", "privilege_role_mismatch"),
    ],
)
def test_applying_runs_only_as_the_owner_role(
    postgres_database: PostgresDatabase, login: str, code: str
) -> None:
    acls = _acls(postgres_database)
    chosen = (
        postgres_database.login()
        if login == "superuser"
        else postgres_database.app.login()
    )
    with pytest.raises(PgPrivilegeError) as caught:
        apply_privileges(chosen)
    assert caught.value.code == code
    assert _acls(postgres_database) == acls


def test_applying_needs_the_baseline(
    postgres_empty_database: PostgresDatabase,
) -> None:
    with pytest.raises(PgPrivilegeError) as caught:
        apply_privileges(postgres_empty_database.owner.login())
    assert caught.value.code == "catalogue_not_migrated"


# --- The manifest's own checks ------------------------------------------------------


def _edited(tmp_path: Path, edit: Any) -> Path:
    root = tmp_path / "pg"
    root.mkdir()
    for resource in PACKAGED.glob("0*.sql"):
        shutil.copyfile(resource, root / resource.name)
    document = json.loads((PACKAGED / "manifest.json").read_text(encoding="utf-8"))
    edit(document["privileges"])
    (root / "manifest.json").write_text(json.dumps(document), encoding="utf-8")
    return root


def _add_truncate(privileges: dict[str, Any]) -> None:
    privileges["roles"][APP]["tables"]["cairn.realms"]["privileges"].append("TRUNCATE")


def _add_public_create(privileges: dict[str, Any]) -> None:
    privileges["roles"][PUBLIC]["schemas"]["cairn"] = ["CREATE"]


def _add_column_trigger(privileges: dict[str, Any]) -> None:
    privileges["roles"][APP]["tables"]["cairn.realms"]["columns"] = {
        "REFERENCES": ["realm_id"]
    }


def _unknown_role(privileges: dict[str, Any]) -> None:
    privileges["roles"]["cairn_other"] = privileges["roles"].pop(BACKUP)


def _unknown_privilege(privileges: dict[str, Any]) -> None:
    privileges["roles"][BACKUP]["tables"]["cairn.realms"]["privileges"] = ["ALL"]


def _empty_reason(privileges: dict[str, Any]) -> None:
    privileges["roles"][APP]["tables"]["cairn.instance_gate"]["reasons"]["UPDATE"] = ""


@pytest.mark.parametrize(
    ("edit", "code"),
    [
        (_add_truncate, "forbidden_privilege_granted"),
        (_add_public_create, "forbidden_privilege_granted"),
        (_add_column_trigger, "forbidden_privilege_granted"),
        (_unknown_role, "invalid_privilege_manifest"),
        (_unknown_privilege, "invalid_privilege_manifest"),
        (_empty_reason, "invalid_privilege_manifest"),
    ],
    ids=[
        "app-truncate",
        "public-create",
        "app-column-references",
        "unknown-role",
        "unknown-privilege",
        "empty-reason",
    ],
)
def test_the_loader_refuses_a_bad_privilege_manifest(
    tmp_path: Path, edit: Any, code: str
) -> None:
    with pytest.raises(PgPrivilegeError) as caught:
        load_privilege_manifest(_edited(tmp_path, edit))
    assert caught.value.code == code


def test_a_manifest_naming_a_missing_object_is_refused(
    tmp_path: Path, admin: Connection
) -> None:
    def rename(privileges: dict[str, Any]) -> None:
        tables = privileges["roles"][BACKUP]["tables"]
        tables["cairn.no_such_table"] = tables.pop("cairn.realms")

    manifest = load_privilege_manifest(_edited(tmp_path, rename))
    with pytest.raises(PgPrivilegeError) as caught:
        expected_privileges(admin, manifest, BACKUP)
    assert caught.value.code == "privilege_object_missing"


# --- Grant options, other grantors, drift (review findings S3, V7, V8) ------------


def _grant_option_only(admin: Connection, created: list[str]) -> None:
    # cairn_app already holds SELECT on realms; only the option is new.
    assert (
        _one(admin, "SELECT has_table_privilege(%s, 'cairn.realms', 'SELECT')", (APP,))
        is True
    )
    admin.execute(f"GRANT SELECT ON cairn.realms TO {APP} WITH GRANT OPTION")


def _column_option_and_public(admin: Connection, created: list[str]) -> None:
    # Owner-issued, so the owner's revokes remove them: a column grant with
    # its option, a column grant to PUBLIC, a table privilege.
    admin.execute(
        f"GRANT UPDATE (created_at) ON cairn.realms TO {APP} WITH GRANT OPTION"
    )
    admin.execute("GRANT SELECT (realm_id) ON cairn.realms TO PUBLIC")
    admin.execute(f"GRANT MAINTAIN ON cairn.realms TO {APP}")


RECONCILED = {
    "grant-option-only": _grant_option_only,
    "column-option-and-public": _column_option_and_public,
}


@pytest.mark.parametrize("change", RECONCILED.values(), ids=RECONCILED.keys())
def test_applying_removes_an_owner_issued_option_and_column_grant(
    postgres_database: PostgresDatabase, change: Any
) -> None:
    with pg_connect(postgres_database.conninfo(), autocommit=True) as admin:
        change(admin, [])
        before = {role: _differences(admin, role) for role in (*FOUR, PUBLIC)}
    assert any(extra for extra, _ in before.values())
    apply_privileges(postgres_database.owner.login())
    with pg_connect(postgres_database.conninfo()) as admin:
        for role in (*FOUR, PUBLIC):
            _assert_equal(admin, role)


def _role(admin: Connection, created: list[str], label: str) -> str:
    """A scratch role, recorded in ``created`` before anything is granted to
    it, with USAGE on cairn so that it can name a table in a GRANT."""
    role = _scratch_name(label)
    admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
    created.append(role)
    admin.execute(
        sql.SQL("GRANT USAGE ON SCHEMA cairn TO {}").format(sql.Identifier(role))
    )
    return role


def _as(admin: Connection, role: str, *statements: str) -> None:
    admin.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
    for statement in statements:
        admin.execute(statement)
    admin.execute("RESET ROLE")


# Each case makes a grant only another role could revoke, and returns the
# detail apply must give and the (role, column or None, privilege) grants
# that must survive the refusal.
type Survivors = list[tuple[str, str | None, str]]


def _third_party_grantor(
    admin: Connection, created: list[str]
) -> tuple[str, Survivors]:
    holder = _role(admin, created, "holder")
    admin.execute(f"GRANT DELETE ON cairn.realms TO {holder} WITH GRANT OPTION")
    _as(admin, holder, f"GRANT DELETE ON cairn.realms TO {APP}")
    return f"{APP} holds DELETE on table cairn.realms from {holder}", [
        (APP, None, "DELETE"),
        (holder, None, "DELETE"),
    ]


def _two_columns(admin: Connection, created: list[str]) -> tuple[str, Survivors]:
    holder, monitor = _role(admin, created, "holder"), _role(admin, created, "monitor")
    admin.execute(
        f"GRANT UPDATE (realm_id, created_at) ON cairn.realms TO {holder} "
        "WITH GRANT OPTION"
    )
    _as(
        admin,
        holder,
        f"GRANT UPDATE (created_at) ON cairn.realms TO {APP}",
        f"GRANT UPDATE (realm_id) ON cairn.realms TO {monitor}",
    )
    return (
        f"{APP} holds UPDATE on column cairn.realms(created_at) from {holder}",
        [(monitor, "realm_id", "UPDATE"), (APP, "created_at", "UPDATE")],
    )


def _two_recipients(admin: Connection, created: list[str]) -> tuple[str, Survivors]:
    holder, monitor = _role(admin, created, "holder"), _role(admin, created, "monitor")
    admin.execute(f"GRANT DELETE ON cairn.realms TO {holder} WITH GRANT OPTION")
    _as(
        admin,
        holder,
        f"GRANT DELETE ON cairn.realms TO {APP}",
        f"GRANT DELETE ON cairn.realms TO {monitor}",
    )
    return f"{APP} holds DELETE on table cairn.realms from {holder}", [
        (monitor, None, "DELETE")
    ]


def _a_chain(admin: Connection, created: list[str]) -> tuple[str, Survivors]:
    # The review's case: the owner grants z1 DELETE with its option, z1
    # passes it to z2 with its option and to a monitor, z2 to cairn_app.
    first, second = _role(admin, created, "z1"), _role(admin, created, "z2")
    monitor = _role(admin, created, "monitor")
    admin.execute(f"GRANT DELETE ON cairn.realms TO {first} WITH GRANT OPTION")
    _as(
        admin,
        first,
        f"GRANT DELETE ON cairn.realms TO {second} WITH GRANT OPTION",
        f"GRANT DELETE ON cairn.realms TO {monitor}",
    )
    _as(admin, second, f"GRANT DELETE ON cairn.realms TO {APP}")
    return f"{APP} holds DELETE on table cairn.realms from {second}", [
        (monitor, None, "DELETE"),
        (second, None, "DELETE"),
        (first, None, "DELETE"),
    ]


def _backup_passes_an_option_on(
    admin: Connection, created: list[str]
) -> tuple[str, Survivors]:
    # A RESTRICT revoke from cairn_backup would raise
    # DependentObjectsStillExist; the refusal comes first.
    admin.execute(f"GRANT DELETE ON cairn.realms TO {BACKUP} WITH GRANT OPTION")
    _as(admin, BACKUP, f"GRANT DELETE ON cairn.realms TO {APP}")
    return f"{APP} holds DELETE on table cairn.realms from {BACKUP}", [
        (APP, None, "DELETE")
    ]


def _app_passes_a_column_on(
    admin: Connection, created: list[str]
) -> tuple[str, Survivors]:
    admin.execute(
        f"GRANT UPDATE (created_at) ON cairn.realms TO {APP} WITH GRANT OPTION"
    )
    _as(admin, APP, f"GRANT UPDATE (created_at) ON cairn.realms TO {NOBODY}")
    return (
        f"{NOBODY} holds UPDATE on column cairn.realms(created_at) from {APP}",
        [(NOBODY, "created_at", "UPDATE")],
    )


REFUSED = {
    "third-party-grantor": _third_party_grantor,
    "two-columns": _two_columns,
    "two-recipients": _two_recipients,
    "a-chain": _a_chain,
    "backup-passes-an-option-on": _backup_passes_an_option_on,
    "app-passes-a-column-on": _app_passes_a_column_on,
}


@pytest.mark.parametrize("change", REFUSED.values(), ids=REFUSED.keys())
def test_a_grant_only_another_role_could_revoke_is_refused_and_kept(
    postgres_database: PostgresDatabase, change: Any
) -> None:
    """Apply repairs nothing on a role it does not own: it refuses with
    ``privilege_drift`` naming grantee and grantor, and every ACL is as it
    was. Every scratch role is created inside this try and dropped by this
    case alone."""
    created: list[str] = []
    try:
        with pg_connect(postgres_database.conninfo(), autocommit=True) as admin:
            detail, survivors = change(admin, created)
        acls = _acls(postgres_database)
        with pytest.raises(PgPrivilegeError) as caught:
            apply_privileges(postgres_database.owner.login())
        assert caught.value.code == "privilege_drift"
        assert detail in caught.value.detail, caught.value.detail
        assert _acls(postgres_database) == acls
        with pg_connect(postgres_database.conninfo()) as admin:
            for role, column, privilege in survivors:
                held = (
                    _one(
                        admin,
                        "SELECT has_table_privilege(%s, 'cairn.realms', %s)",
                        (role, privilege),
                    )
                    if column is None
                    else _one(
                        admin,
                        "SELECT has_column_privilege(%s, 'cairn.realms', %s, %s)",
                        (role, column, privilege),
                    )
                )
                assert held is True, (role, column, privilege)
    finally:
        with pg_connect(postgres_database.conninfo(), autocommit=True) as admin:
            for role in created:
                admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def test_a_grant_committed_after_the_first_provenance_check_is_refused(
    postgres_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A holder with SELECT WITH GRANT OPTION on cairn.realms grants SELECT
    to cairn_app from a second session after apply's first provenance check
    and before its revokes. RESTRICT leaves the grant and the manifest gives
    cairn_app SELECT, so only the second check sees it: apply refuses and
    its transaction changes nothing."""
    created: list[str] = []
    after: list[list[tuple[Any, ...]]] = []
    try:
        with pg_connect(postgres_database.conninfo(), autocommit=True) as admin:
            holder = _role(admin, created, "holder")
            admin.execute(f"GRANT SELECT ON cairn.realms TO {holder} WITH GRANT OPTION")

        def interleave(connection: Connection) -> None:
            with pg_connect(postgres_database.conninfo(), autocommit=True) as other:
                _as(other, holder, f"GRANT SELECT ON cairn.realms TO {APP}")
            after.append(_acls(postgres_database))

        monkeypatch.setattr(pg_privileges, "_after_grantor_check", interleave)
        with pytest.raises(PgPrivilegeError) as caught:
            apply_privileges(postgres_database.owner.login())
        assert caught.value.code == "privilege_drift"
        detail = f"{APP} holds SELECT on table cairn.realms from {holder}"
        assert detail in caught.value.detail, caught.value.detail
        assert len(after) == 1
        assert _acls(postgres_database) == after[0]
    finally:
        with pg_connect(postgres_database.conninfo(), autocommit=True) as admin:
            for role in created:
                admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def test_a_grant_option_alone_is_reported_as_extra(admin: Connection) -> None:
    _grant_option_only(admin, [])
    extra, missing = _differences(admin, APP)
    assert missing == set()
    assert ("table", "cairn.realms", "SELECT WITH GRANT OPTION") in extra
    assert all(privilege.endswith(" WITH GRANT OPTION") for _, _, privilege in extra)


def test_drift_a_revoke_cannot_repair_is_refused_and_changes_nothing(
    postgres_database: PostgresDatabase,
) -> None:
    """cairn_backup made the owner of a table: the owner role's revokes and
    grants on it do nothing, and the check before commit refuses."""
    with pg_connect(postgres_database.conninfo(), autocommit=True) as admin:
        admin.execute(f"ALTER TABLE cairn.realms OWNER TO {BACKUP}")
        admin.execute(f"GRANT DELETE ON cairn.facts TO {APP}")
    acls = _acls(postgres_database)
    with pytest.raises(PgPrivilegeError) as caught:
        apply_privileges(postgres_database.owner.login())
    assert caught.value.code == "privilege_drift"
    assert "cairn.realms" in caught.value.detail
    assert _acls(postgres_database) == acls


def test_applying_waits_on_the_runners_lock_for_a_bounded_time(
    postgres_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg_migration, "LOCK_TIMEOUT", "300ms")
    acls = _acls(postgres_database)
    with pg_connect(postgres_database.conninfo(), autocommit=True) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (pg_migration.MIGRATION_LOCK,))
        with pytest.raises(PgPrivilegeError) as caught:
            apply_privileges(postgres_database.owner.login())
    assert caught.value.code == "privilege_lock_timeout"
    assert _acls(postgres_database) == acls


def test_applying_refuses_beside_an_owner_of_the_catalogue(
    postgres_database: PostgresDatabase,
) -> None:
    """The manifest is applied under the ownership lease, taken
    after the migration lock and before the session is checked, as the
    runner takes it; a held lease is ``catalogue_in_use`` at once, and
    nothing changes. Before the session check: an app login, which that
    check refuses, meets the held lease first."""
    acls = _acls(postgres_database)
    lease = PostgresLease(postgres_database.app.login(), run_id=uuid.uuid4())
    lease.acquire()
    try:
        for login in (postgres_database.owner.login(), postgres_database.app.login()):
            with pytest.raises(PgPrivilegeError) as caught:
                apply_privileges(login)
            assert caught.value.code == "catalogue_in_use"
        assert _acls(postgres_database) == acls
    finally:
        lease.release()
    lease_free(postgres_database)
    apply_privileges(postgres_database.owner.login())
    assert _acls(postgres_database) == acls


def _unhashable_element(privileges: dict[str, Any]) -> None:
    privileges["roles"][BACKUP]["tables"]["cairn.realms"]["privileges"] = [[]]


def _unhashable_column(privileges: dict[str, Any]) -> None:
    privileges["roles"][APP]["tables"]["cairn.realms"]["columns"] = {
        "UPDATE": [{"name": "created_at"}]
    }


def _unhashable_forbidden(privileges: dict[str, Any]) -> None:
    privileges["forbidden"]["tables"] = [["TRUNCATE"]]


@pytest.mark.parametrize(
    "edit",
    [_unhashable_element, _unhashable_column, _unhashable_forbidden],
    ids=["privileges", "columns", "forbidden"],
)
def test_a_malformed_list_is_a_closed_refusal(tmp_path: Path, edit: Any) -> None:
    with pytest.raises(PgPrivilegeError) as caught:
        load_privilege_manifest(_edited(tmp_path, edit))
    assert caught.value.code == "invalid_privilege_manifest"


def test_a_misspelt_column_is_refused_and_applying_grants_nothing(
    tmp_path: Path, postgres_database: PostgresDatabase
) -> None:
    def misspell(privileges: dict[str, Any]) -> None:
        privileges["roles"][APP]["tables"]["cairn.realms"]["columns"] = {
            "UPDATE": ["created_att"]
        }

    root = _edited(tmp_path, misspell)
    manifest = load_privilege_manifest(root)
    with pg_connect(postgres_database.conninfo()) as admin:
        with pytest.raises(PgPrivilegeError) as caught:
            expected_privileges(admin, manifest, APP)
    assert caught.value.code == "privilege_object_missing"
    assert caught.value.detail == "cairn.realms(created_att)"
    acls = _acls(postgres_database)
    with pytest.raises(PgPrivilegeError) as applied:
        apply_privileges(postgres_database.owner.login(), root=root)
    assert applied.value.code == "privilege_object_missing"
    assert _acls(postgres_database) == acls


# --- Second security review: memberships, isolation, procedures, third roles ------


def test_a_membership_of_a_manifest_role_is_refused_scratch_roles(
    scratch: Connection,
) -> None:
    """With scratch roles standing for the manifest's owner and app, made in
    a transaction that is rolled back: a membership with INHERIT FALSE and
    SET TRUE, which the privilege comparison cannot see, through which the
    app could SET ROLE to the owner, is refused, and so is the owner as the
    group of any other non-superuser role. This proves the check, not the
    state of the real roles, which the next test reads."""
    owner, app, other = (_scratch_name(label) for label in ("owner", "app", "other"))
    for role in (owner, app, other):
        scratch.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
    check_memberships(scratch, (owner, app))
    scratch.execute(
        sql.SQL("GRANT {} TO {} WITH INHERIT FALSE, SET TRUE").format(
            sql.Identifier(owner), sql.Identifier(app)
        )
    )
    assert _differences(scratch, app) == (set(), set())
    with pytest.raises(PgPrivilegeError) as caught:
        check_memberships(scratch, (owner, app))
    assert caught.value.code == "privilege_drift"
    assert caught.value.detail == (
        f"{app} is a member of {owner} (admin False, inherit False, set True)"
    )
    scratch.execute(
        sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(owner), sql.Identifier(app))
    )
    scratch.execute(
        sql.SQL("GRANT {} TO {} WITH INHERIT FALSE, SET TRUE").format(
            sql.Identifier(owner), sql.Identifier(other)
        )
    )
    with pytest.raises(PgPrivilegeError) as caught:
        check_memberships(scratch, (owner, app))
    assert caught.value.detail.startswith(f"{other} is a member of {owner} ")


def test_the_real_roles_take_part_in_no_membership(admin: Connection) -> None:
    """Read-only, on the real roles: pg_auth_members holds no row with one
    of the manifest's roles as member or as group, and the check passes."""
    roles = [OWNER, APP, BACKUP]
    assert (
        _one(
            admin,
            "SELECT count(*) FROM pg_auth_members m "
            "WHERE pg_get_userbyid(m.member) = ANY(%s) "
            "OR pg_get_userbyid(m.roleid) = ANY(%s)",
            (roles, roles),
        )
        == 0
    )
    check_memberships(admin, roles)


def test_applying_after_a_runner_under_repeatable_read_sees_the_baseline(
    postgres_empty_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner role's default isolation is repeatable read here. Apply
    waits on the advisory lock while a runner creates the baseline; its
    transaction is READ COMMITTED from the first statement, so once the
    runner commits it reads the baseline instead of an older snapshot."""
    database = postgres_empty_database
    with pg_connect(database.conninfo(), autocommit=True) as admin:
        admin.execute(
            sql.SQL(
                "ALTER ROLE {} IN DATABASE {} "
                "SET default_transaction_isolation = 'repeatable read'"
            ).format(sql.Identifier(OWNER), sql.Identifier(database.dbname))
        )
    inside, release = threading.Event(), threading.Event()

    def hold(connection: Connection) -> None:
        inside.set()
        assert release.wait(60)

    monkeypatch.setattr(pg_migration, "_before_commit", hold)
    results: dict[str, Any] = {}

    def run(name: str, work: Any) -> None:
        try:
            results[name] = work()
        except Exception as error:  # noqa: BLE001 - reported below
            results[name] = error

    runner = threading.Thread(
        target=run,
        args=(
            "runner",
            lambda: pg_migration.migrate_catalogue(
                database.owner.login(), INSTANCE, lambda: datetime.now(UTC)
            ),
        ),
    )
    applier = threading.Thread(
        target=run, args=("apply", lambda: apply_privileges(database.owner.login()))
    )
    runner.start()
    try:
        assert inside.wait(60)
        applier.start()
        with pg_connect(database.conninfo(), autocommit=True) as admin:
            deadline = time.monotonic() + 30
            waiting = 0
            while time.monotonic() < deadline and not waiting:
                waiting = _one(
                    admin,
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND usename = %s "
                    "AND wait_event_type = 'Lock' AND wait_event = 'advisory'",
                    (OWNER,),
                )
                time.sleep(0.05)
        assert waiting == 1
    finally:
        release.set()
        runner.join(60)
        applier.join(60)
    assert not isinstance(results["runner"], Exception), results
    assert results["apply"] is None, results


def test_an_extra_procedure_loses_publics_execute(
    postgres_database: PostgresDatabase,
) -> None:
    """A procedure the owner created after the migration has PUBLIC's
    default EXECUTE; the reconcile's revoke on ALL ROUTINES removes it and
    the comparison passes. The definition digest
    differs on this clone, which apply does not read."""
    with pg_connect(postgres_database.conninfo(), autocommit=True) as admin:
        admin.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(OWNER)))
        admin.execute(
            "CREATE PROCEDURE cairn.probe_procedure() LANGUAGE sql AS $$ SELECT 1 $$"
        )
        admin.execute("RESET ROLE")
        held = "SELECT has_function_privilege('public', %s::regprocedure, 'EXECUTE')"
        assert _one(admin, held, ("cairn.probe_procedure()",)) is True
        apply_privileges(postgres_database.owner.login())
        assert _one(admin, held, ("cairn.probe_procedure()",)) is False
        for role in (*FOUR, PUBLIC):
            _assert_equal(admin, role)


def test_a_role_outside_the_manifest_keeps_its_grant_from_the_owner(
    postgres_database: PostgresDatabase,
) -> None:
    """A DBA's monitoring role, granted SELECT by the owner, keeps it: the
    reconcile removes grants for the manifest's roles and PUBLIC only."""
    monitor = _scratch_name("monitor")
    name = sql.Identifier(monitor)
    with pg_connect(postgres_database.conninfo(), autocommit=True) as admin:
        created = False
        try:
            admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(name))
            created = True
            admin.execute(sql.SQL("GRANT USAGE ON SCHEMA cairn TO {}").format(name))
            admin.execute(sql.SQL("GRANT SELECT ON cairn.realms TO {}").format(name))
            admin.execute(f"GRANT DELETE ON cairn.realms TO {APP}")
            apply_privileges(postgres_database.owner.login())
            held = "SELECT has_table_privilege(%s, 'cairn.realms', %s)"
            assert _one(admin, held, (monitor, "SELECT")) is True
            assert _one(admin, held, (APP, "DELETE")) is False
            for role in (*FOUR, PUBLIC):
                _assert_equal(admin, role)
        finally:
            if created:
                admin.execute(sql.SQL("DROP OWNED BY {}").format(name))
                admin.execute(sql.SQL("DROP ROLE {}").format(name))
