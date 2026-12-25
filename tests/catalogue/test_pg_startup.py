"""The store's pre-publication preflight (plan slice 4, PR D, Step 4;
``cairn.catalogue.pg_startup``).

Every preflight here runs as ``cairn_app`` through its real login, with
the grants the privilege manifest gives it and no other; that a healthy
catalogue passes is itself the evidence, since the preflight refuses an
application role with an elevated attribute or any membership. Each
refusal is provisioned as the bootstrap superuser on the test's own clone:
a database-local fault, or, for the roles, scratch roles made and dropped
here and named in the ``Roles`` the preflight is given, so that no shared
role changes under another test. The one exception is durability, below.
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import re
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from psycopg import sql
from support import pg_catalogue
from support.postgres import PostgresDatabase
from support.served import lease_free
from support.tamper import connect as pg_connect

from cairn.catalogue import (
    pg_migration,
    pg_provisioning,
    pg_startup,
    postgres_verifier,
)
from cairn.catalogue.migration_common import Current, Migrated
from cairn.catalogue.pg_lease import PostgresLease
from cairn.catalogue.pg_migration import (
    Roles,
    Secret,
    initialise_instance,
    load_pg_migration_set,
)
from cairn.catalogue.pg_privileges import apply_privileges
from cairn.catalogue.pg_startup import PgStartupError, preflight
from cairn.catalogue.pg_statements import load_document as packaged_registry_document
from cairn.runtime import ownership
from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig, StoreConfig
from cairn.runtime.lease import LeaseError
from cairn.runtime.ownership import open_owner

pytestmark = pytest.mark.postgres

INSTANCE = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
ROLES = load_pg_migration_set().roles

Connection = psycopg.Connection[Any]


@pytest.fixture
def at_version_1() -> None:
    """Requested by a test whose ``database`` is at schema version 1."""


@pytest.fixture
def at_version_2() -> None:
    """Requested by a test whose ``database`` is at schema version 2."""


@pytest.fixture
def database(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> PostgresDatabase:
    root = tmp_path_factory.mktemp("release")
    if "at_version_1" in request.fixturenames:
        fixture, release = "version_1", pg_catalogue.write_version_1(root)
    elif "at_version_2" in request.fixturenames:
        fixture, release = "version_2", pg_catalogue.write_version_2(root)
    else:
        head: PostgresDatabase = request.getfixturevalue("postgres_database")
        initialise_instance(head.owner.login(), INSTANCE, NOW)
        return head
    older: PostgresDatabase = request.getfixturevalue(f"postgres_{fixture}_database")
    initialise_instance(older.owner.login(), INSTANCE, NOW, root=release)
    return older


@pytest.fixture
def admin(database: PostgresDatabase) -> Iterator[Connection]:
    with pg_connect(database.conninfo(), autocommit=True) as connection:
        yield connection


def _refused(database: PostgresDatabase, roles: Roles = ROLES) -> str:
    with pytest.raises(PgStartupError) as caught:
        preflight(database.app.login(), roles)
    error = caught.value
    assert error.__cause__ is None and error.__context__ is None
    assert str(error) == f"store start-up refusal: {error.code}"
    assert error.code in pg_startup.CODES
    return error.code


@pytest.fixture
def scratch_roles(admin: Connection) -> Iterator[Callable[[str], str]]:
    """Makes NOLOGIN scratch roles with the attributes given; drops them."""
    made: list[str] = []

    def make(attributes: str = "") -> str:
        role = f"cairn_test_startup_{uuid.uuid4().hex[:12]}"
        admin.execute(
            sql.SQL("CREATE ROLE {} NOLOGIN {}").format(
                sql.Identifier(role), sql.SQL(attributes)
            )
        )
        made.append(role)
        return role

    try:
        yield make
    finally:
        for role in reversed(made):
            # Anything given to it goes back to the owner role first: the
            # clone is dropped after the test anyway.
            admin.execute(
                sql.SQL("REASSIGN OWNED BY {} TO cairn_owner").format(
                    sql.Identifier(role)
                )
            )
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


# --- A healthy catalogue -----------------------------------------------------------


def test_a_provisioned_catalogue_passes_as_cairn_app(
    database: PostgresDatabase,
) -> None:
    assert database.app.user == ROLES.app
    # The identity the catalogue is bound to, for the owner to compare
    # before it publishes.
    assert preflight(database.app.login(), ROLES) == str(INSTANCE)


def test_the_preflight_opens_one_read_only_session_and_leaves_none(
    database: PostgresDatabase, admin: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One connection, READ ONLY, jit off, closed when the preflight returns; its
    search path pg_catalog alone until the proof, the last step, sets the
    store's own (design note 1, decision 7)."""
    seen: list[tuple[Any, ...]] = []
    real = pg_startup._judge

    def observe(raw: Connection, roles: Roles, pinned: Any) -> Any:
        verdict = real(raw, roles, pinned)
        row = raw.execute(
            "SELECT current_setting('transaction_read_only'), "
            "current_schemas(true)::text, pg_backend_pid(), current_setting('jit')"
        ).fetchone()
        assert row is not None
        seen.append(tuple(row))
        return verdict

    monkeypatch.setattr(pg_startup, "_judge", observe)
    preflight(database.app.login(), ROLES)
    ((read_only, schemas, pid, jit),) = seen
    assert (read_only, schemas) == ("on", "{pg_catalog,cairn,cairn_index,public}")
    assert jit == "off"
    deadline = time.monotonic() + 5
    while admin.execute(
        "SELECT count(*) FROM pg_stat_activity WHERE pid = %s", (pid,)
    ).fetchone() != (0,):
        assert time.monotonic() < deadline
        time.sleep(0.02)


# --- Each refusal, in the order of the note -----------------------------------------


def test_another_session_role_is_store_role_mismatch(
    database: PostgresDatabase,
) -> None:
    with pytest.raises(PgStartupError) as caught:
        preflight(database.owner.login(), ROLES)
    assert caught.value.code == "store_role_mismatch"


@pytest.mark.parametrize(
    "attribute", ["SUPERUSER", "CREATEROLE", "CREATEDB", "REPLICATION", "BYPASSRLS"]
)
def test_a_role_with_an_elevated_attribute_is_store_role_invalid(
    database: PostgresDatabase,
    scratch_roles: Callable[[str], str],
    attribute: str,
) -> None:
    backup = scratch_roles(attribute)
    assert _refused(database, dataclasses.replace(ROLES, backup=backup)) == (
        "store_role_invalid"
    )


def test_a_missing_role_is_store_role_invalid(database: PostgresDatabase) -> None:
    roles = dataclasses.replace(ROLES, backup=f"cairn_test_absent_{uuid.uuid4().hex}")
    assert _refused(database, roles) == "store_role_invalid"


@pytest.mark.parametrize("direction", ["member", "group"])
def test_a_membership_of_a_role_is_store_role_invalid(
    database: PostgresDatabase,
    admin: Connection,
    scratch_roles: Callable[[str], str],
    direction: str,
) -> None:
    backup, other = scratch_roles(""), scratch_roles("")
    group, member = (other, backup) if direction == "member" else (backup, other)
    admin.execute(
        sql.SQL("GRANT {} TO {} WITH INHERIT FALSE, SET TRUE").format(
            sql.Identifier(group), sql.Identifier(member)
        )
    )
    assert _refused(database, dataclasses.replace(ROLES, backup=backup)) == (
        "store_role_invalid"
    )


def test_a_cairn_relation_another_role_owns_is_refused_before_the_digest(
    database: PostgresDatabase,
    admin: Connection,
    scratch_roles: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The digest leaves ownership out: the runner's own check, given
    roles.owner, refuses, and the digest is never read."""
    other = scratch_roles("")
    admin.execute(
        sql.SQL("ALTER TABLE cairn.realms OWNER TO {}").format(sql.Identifier(other))
    )

    def never(*arguments: object) -> Any:
        raise AssertionError("the digest was read")

    monkeypatch.setattr(pg_startup, "pinned_definition", never)
    assert _refused(database) == "catalogue_definition_mismatch"


def test_a_relation_with_a_foreign_access_method_is_refused_before_the_digest(
    database: PostgresDatabase, admin: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin.execute("CREATE INDEX probe_hash ON cairn.realms USING hash (realm_id)")

    def never(*arguments: object) -> Any:
        raise AssertionError("the digest was read")

    monkeypatch.setattr(pg_startup, "pinned_definition", never)
    assert _refused(database) == "catalogue_definition_mismatch"


def test_an_empty_database_is_catalogue_not_migrated(
    postgres_empty_database: PostgresDatabase,
) -> None:
    assert _refused(postgres_empty_database) == "catalogue_not_migrated"


def test_a_definition_read_that_times_out_is_no_drift(
    database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The database cannot be asked, as for any other read of the preflight."""

    def slow(raw: Connection) -> str:
        raw.execute("SET LOCAL statement_timeout = 1")
        raw.execute("SELECT pg_sleep(5)")
        raise AssertionError("the read did not time out")

    monkeypatch.setattr(postgres_verifier, "definition_digest", slow)
    with pytest.raises(LeaseError, match="data_unavailable"):
        preflight(database.app.login(), ROLES)


def test_a_connection_lost_after_the_definition_was_read_is_data_unavailable(
    database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The definition differs, and the history that would tell a newer
    catalogue from drift can no longer be read."""

    def lost(raw: Connection) -> str:
        raw.close()
        return "another"

    monkeypatch.setattr(postgres_verifier, "definition_digest", lost)
    with pytest.raises(LeaseError, match="data_unavailable"):
        preflight(database.app.login(), ROLES)


@pytest.mark.parametrize(
    "drift",
    [
        "ALTER TABLE cairn.realms ADD COLUMN probe integer",
        "ALTER TABLE cairn.realms DISABLE TRIGGER ALL",
    ],
)
def test_a_drifted_definition_is_catalogue_definition_mismatch(
    database: PostgresDatabase, admin: Connection, drift: str
) -> None:
    admin.execute(drift)
    assert _refused(database) == "catalogue_definition_mismatch"


def _move_extension(admin: Connection, schema: str) -> None:
    """pgvector, columns and all, into a new schema each role may use, as
    an operator moves it offline (design note 1, decision 7)."""
    place = sql.Identifier(schema)
    admin.execute(sql.SQL("CREATE SCHEMA {}").format(place))
    admin.execute(sql.SQL("ALTER EXTENSION vector SET SCHEMA {}").format(place))
    admin.execute(
        sql.SQL(
            "GRANT USAGE ON SCHEMA {} TO cairn_owner, cairn_app, cairn_backup"
        ).format(place)
    )


@pytest.mark.parametrize("grantee", ["PUBLIC", ROLES.app])
def test_create_on_public_is_store_public_create(
    database: PostgresDatabase, admin: Connection, grantee: str
) -> None:
    """With pgvector elsewhere; in public, CREATE there is the extension's
    refusal first (below)."""
    _move_extension(admin, "probe_ext")
    grant = sql.SQL("GRANT CREATE ON SCHEMA public TO {}")
    admin.execute(
        grant.format(
            sql.SQL(grantee) if grantee == "PUBLIC" else sql.Identifier(grantee)
        )
    )
    assert _refused(database) == "store_public_create"


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER DEFAULT PRIVILEGES FOR ROLE cairn_owner IN SCHEMA cairn "
        "GRANT SELECT ON TABLES TO cairn_nobody",
        "ALTER DEFAULT PRIVILEGES FOR ROLE postgres GRANT SELECT ON TABLES TO cairn_app",
        "ALTER DEFAULT PRIVILEGES FOR ROLE postgres GRANT SELECT ON TABLES TO PUBLIC",
    ],
    ids=["for-the-owner", "to-the-app", "to-public"],
)
def test_default_privileges_are_store_default_privileges(
    database: PostgresDatabase, admin: Connection, statement: str
) -> None:
    admin.execute(statement)
    assert _refused(database) == "store_default_privileges"


def _in_database(
    database: PostgresDatabase, setting: str, *, role: bool
) -> sql.Composed:
    target = (
        sql.SQL("ROLE {} IN DATABASE {}").format(
            sql.Identifier(ROLES.app), sql.Identifier(database.dbname)
        )
        if role
        else sql.SQL("DATABASE {}").format(sql.Identifier(database.dbname))
    )
    return sql.SQL("ALTER {} SET {}").format(target, sql.SQL(setting))


@pytest.mark.parametrize(
    ("setting", "role"),
    [
        ("search_path = public", True),
        # The store's own path: since slice 6 it ends with pgvector's
        # schema, wherever that is, so any default differs (decision 5).
        ("search_path = pg_catalog, cairn, cairn_index, public, pg_temp", True),
        ("default_transaction_read_only = on", True),
        ("default_transaction_read_only = on", False),
        ("synchronous_commit = off", False),
        ("lock_timeout = '1s'", True),
        ("session_replication_role = replica", True),
        ("default_transaction_isolation = 'serializable'", False),
    ],
)
def test_a_default_against_a_pin_is_store_role_defaults(
    database: PostgresDatabase, admin: Connection, setting: str, role: bool
) -> None:
    admin.execute(_in_database(database, setting, role=role))
    assert _refused(database) == "store_role_defaults"


@pytest.mark.parametrize(
    "setting",
    [
        "synchronous_commit = on",
        "work_mem = '8MB'",
    ],
)
def test_a_default_equal_to_its_pin_or_unpinned_passes(
    database: PostgresDatabase, admin: Connection, setting: str
) -> None:
    admin.execute(_in_database(database, setting, role=True))
    preflight(database.app.login(), ROLES)


def test_a_dropped_extension_is_store_extension_invalid_before_the_digest(
    database: PostgresDatabase, admin: Connection
) -> None:
    """The vector columns depend on the type, so dropping pgvector takes
    them too; the metadata check comes before the digest, which would
    otherwise name the drift (design note 1, decision 7)."""
    with pytest.raises(psycopg.errors.DependentObjectsStillExist):
        admin.execute("DROP EXTENSION vector")
    admin.execute("DROP EXTENSION vector CASCADE")
    assert _refused(database) == "store_extension_invalid"


_PLANTED = "CREATE FUNCTION {}.probe() RETURNS int LANGUAGE sql RETURN 1"


@pytest.mark.parametrize(
    "fault",
    [
        "GRANT CREATE ON SCHEMA public TO PUBLIC",
        f"GRANT CREATE ON SCHEMA public TO {ROLES.app}",
        _PLANTED.format("public"),
        "REVOKE EXECUTE ON FUNCTION cosine_distance(vector, vector) FROM PUBLIC",
        "REVOKE EXECUTE ON FUNCTION vector_in(cstring, oid, integer) FROM PUBLIC",
        "REVOKE EXECUTE ON FUNCTION vector_dims(vector) FROM PUBLIC",
        "version",
        "mixed-case",
    ],
    ids=[
        "create-public",
        "create-app",
        "a-foreign-function",
        "execute-cosine-distance",
        "execute-input",
        "execute-vector-dims",
        "version",
        "mixed-case",
    ],
)
def test_each_extension_rule_is_store_extension_invalid(
    database: PostgresDatabase,
    admin: Connection,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    """Design note 1, decisions 4 and 7: one vector at 0.8.7, in a schema
    of the name rule holding pgvector alone, no CREATE there for cairn_app
    or PUBLIC, and the proof's privileges."""
    preflight(database.app.login(), ROLES)
    if fault == "version":
        monkeypatch.setattr(pg_migration, "EXTENSION_VERSION", "0.8.6")
    elif fault == "mixed-case":
        _move_extension(admin, "Probe_Ext")
    else:
        admin.execute(fault)
    assert _refused(database) == "store_extension_invalid"


_RUNBOOK = Path(__file__).resolve().parents[2] / "docs/operations/postgres-store.md"


def test_the_runbook_lists_the_settings_the_store_pins() -> None:
    """The guide's list is kept by hand; the DBA document's is generated
    from the same table of pins."""
    (item,) = re.findall(
        r"^- Leave no role or database setting (.*?)`store_role_defaults`\.$",
        _RUNBOOK.read_text(),
        re.MULTILINE | re.DOTALL,
    )
    own_value, never = item.split("; and none at")
    pins = pg_startup.PINNED_ROLE_DEFAULTS
    listed = [set(re.findall(r"`([a-z_]+)`", part)) for part in (own_value, never)]
    assert listed == [
        # The first part names the application role as well.
        {name for name, value in pins.items() if value is not None} | {ROLES.app},
        {name for name, value in pins.items() if value is None},
    ]


def test_the_runbooks_grants_restore_the_proofs_privileges(
    database: PostgresDatabase, admin: Connection
) -> None:
    """The operations guide's repair for cairn_owner's USAGE on the type and
    cairn_app's routine EXECUTE: its own four commands, with
    ``<schema>`` filled, run by a session whose search path does not hold
    pgvector's schema, restore start-up."""
    _move_extension(admin, "probe_ext")
    admin.execute("SET search_path = pg_catalog")
    grants = [
        text.replace("<schema>", "probe_ext")
        for text in re.findall(r"`(GRANT [^`]*<schema>\.[^`]*)`", _RUNBOOK.read_text())
    ]
    on = "GRANT {} ON {} TO {}"
    vector_in = (
        "FUNCTION probe_ext.vector_in(pg_catalog.cstring, pg_catalog.oid, integer)"
    )
    signatures = (
        "TYPE probe_ext.vector",
        "FUNCTION probe_ext.cosine_distance(probe_ext.vector, probe_ext.vector)",
        "FUNCTION probe_ext.vector_dims(probe_ext.vector)",
        vector_in,
    )
    assert sorted(grants) == sorted(
        [on.format("USAGE", signatures[0], "cairn_owner")]
        + [on.format("EXECUTE", signature, "cairn_app") for signature in signatures[1:]]
    )
    for signature in signatures:
        verb = "USAGE" if signature.startswith("TYPE") else "EXECUTE"
        admin.execute(f"REVOKE {verb} ON {signature} FROM PUBLIC")
    assert _refused(database) == "store_extension_invalid"
    for grant in grants:
        admin.execute(grant)
    preflight(database.app.login(), ROLES)


def test_an_old_definition_is_reported_before_the_proofs_privileges(
    database: PostgresDatabase, admin: Connection
) -> None:
    """The operations guide's preview paragraph: the proof runs after the
    definition, so a database whose definition differs, with cairn_app's
    EXECUTE on cosine_distance revoked as well, is
    catalogue_definition_mismatch, not store_extension_invalid."""
    admin.execute(
        "REVOKE EXECUTE ON FUNCTION cosine_distance(vector, vector) FROM PUBLIC"
    )
    assert _refused(database) == "store_extension_invalid"
    admin.execute("ALTER TABLE cairn.realms ADD COLUMN probe integer")
    assert _refused(database) == "catalogue_definition_mismatch"


def test_pgvector_in_a_schema_named_user_passes(
    database: PostgresDatabase, admin: Connection
) -> None:
    """ "user" passes the name rule and is a reserved word: the proof's path
    quotes it as the store's does."""
    _move_extension(admin, "user")
    preflight(database.app.login(), ROLES)


def test_a_planted_cosine_distance_is_definition_drift_first(
    database: PostgresDatabase, admin: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In cairn_index it comes before the extension's on the store's path:
    the digest names it; past the digest, the proof's membership check
    refuses it."""
    admin.execute(
        "CREATE FUNCTION cairn_index.cosine_distance(vector, vector) "
        "RETURNS double precision LANGUAGE sql IMMUTABLE RETURN 0"
    )
    assert _refused(database) == "catalogue_definition_mismatch"
    monkeypatch.setattr(pg_startup, "pinned_definition", lambda *_: (None, True))
    assert _refused(database) == "store_extension_invalid"


def test_revoking_the_unused_fixed_width_cast_does_not_refuse_the_start(
    database: PostgresDatabase, admin: Connection
) -> None:
    """No statement of the store calls vector(vector,integer,boolean) any
    more, so the proof does not require it."""
    admin.execute(
        "REVOKE EXECUTE ON FUNCTION vector(vector, integer, boolean) FROM PUBLIC"
    )
    preflight(database.app.login(), ROLES)


def test_a_planted_vector_dims_is_definition_drift_first(
    database: PostgresDatabase, admin: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As cosine_distance above: a vector_dims in cairn_index returning the
    proof's width comes before the extension's on the store's path, and
    past the digest the proof's membership check refuses it."""
    admin.execute(
        "CREATE FUNCTION cairn_index.vector_dims(vector) "
        "RETURNS integer LANGUAGE sql IMMUTABLE RETURN 1024"
    )
    assert _refused(database) == "catalogue_definition_mismatch"
    monkeypatch.setattr(pg_startup, "pinned_definition", lambda *_: (None, True))
    assert _refused(database) == "store_extension_invalid"


def test_a_sql_error_in_the_proof_is_store_extension_invalid(
    database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty vector (22000): the proof runs the real cast."""
    monkeypatch.setattr(pg_startup, "_PROOF_VECTOR", "[]")
    assert _refused(database) == "store_extension_invalid"


def test_a_vector_of_another_width_in_the_proof_is_store_extension_invalid(
    database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three components cast cleanly and score 1, but vector_dims reports 3
    where the proof expects 1024."""
    monkeypatch.setattr(pg_startup, "_PROOF_VECTOR", "[1,1,1]")
    assert _refused(database) == "store_extension_invalid"


def test_the_proof_applies_the_checks_the_registry_needs() -> None:
    """The registry's ``vector:`` entries, called or support, are the
    routines the start-up statement checks: the named ones, each counted as
    a member of the extension and tested for EXECUTE, and the type's input.
    A routine the store's statements start to use must be added to the
    proof, and one they drop removed."""
    named = {
        function
        for entry in packaged_registry_document()["statements"]
        for key in ("functions", "support")
        for function in entry[key]
        if function.startswith("vector:")
    }
    routines = pg_startup.NAMED_VECTOR_ROUTINES
    assert named == {
        "vector:" + n for n in (*routines, pg_startup.VECTOR_INPUT_ROUTINE)
    }
    text = pg_startup._VECTOR_NAMES
    assert len(re.findall(r"to_regprocedure\(", text)) == len(routines)
    for n, routine in enumerate(routines):
        assert f"to_regprocedure('{routine}'::pg_catalog.text) AS f{n}" in text
        assert f"r.f{n}::pg_catalog.oid, 'EXECUTE'" in text
    members = ", ".join(f"r.f{n}::pg_catalog.oid" for n in range(len(routines)))
    assert f"ARRAY[{members}]" in text
    assert f"OPERATOR(pg_catalog.=) {len(routines) + 1}, " in text


def test_a_connection_lost_in_the_proof_is_data_unavailable(
    database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        pg_startup,
        "_PROOF",
        "SELECT pg_terminate_backend(pg_backend_pid(), 0), %(a)b, %(b)b",
    )
    with pytest.raises(LeaseError) as caught:
        preflight(database.app.login(), ROLES)
    assert caught.value.code == "data_unavailable"


def test_an_extension_schema_a_role_cannot_use_is_store_extension_invalid(
    database: PostgresDatabase, admin: Connection
) -> None:
    admin.execute("CREATE SCHEMA probe_ext")
    admin.execute("ALTER EXTENSION vector SET SCHEMA probe_ext")
    admin.execute("GRANT USAGE ON SCHEMA probe_ext TO cairn_owner, cairn_app")
    assert _refused(database) == "store_extension_invalid"
    admin.execute("GRANT USAGE ON SCHEMA probe_ext TO cairn_backup")
    preflight(database.app.login(), ROLES)


def test_durability_off_in_the_session_is_store_durability_invalid(
    database: PostgresDatabase,
) -> None:
    """fsync and full_page_writes are the server's, and synchronous_commit
    off in postgresql.conf too: none can be changed on the shared test
    server without changing it under every other test, and a role or
    database default is store_role_defaults before this check is reached.
    So the checks run here on a cairn_app session whose synchronous_commit
    was set off, as a server's own setting would leave it."""
    login = database.app.login()
    pinned = load_pg_migration_set()
    with psycopg.connect(**login.keywords(), autocommit=True) as raw:
        raw.execute("SET synchronous_commit = off")
        assert pg_startup._judge(raw, ROLES, pinned) == "store_durability_invalid"
    with psycopg.connect(**login.keywords(), autocommit=True) as raw:
        assert pg_startup._judge(raw, ROLES, pinned) is None


# --- Failure to ask -------------------------------------------------------------------


def test_a_failed_connection_is_data_unavailable_and_shows_nothing(
    database: PostgresDatabase,
) -> None:
    login = dataclasses.replace(
        database.app.login(), password=Secret("not-the-password-7e1c")
    )
    with pytest.raises(LeaseError) as caught:
        preflight(login, ROLES)
    error = caught.value
    assert (error.code, error.detail) == ("data_unavailable", None)
    assert error.__cause__ is None and error.__context__ is None
    assert "not-the-password-7e1c" not in repr(error) + str(error)


def test_a_failed_statement_is_data_unavailable(
    database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg_startup, "_DURABILITY", "SELECT pg_catalog.no_such()")
    with pytest.raises(LeaseError) as caught:
        preflight(database.app.login(), ROLES)
    assert caught.value.code == "data_unavailable"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_a_code_outside_the_list_cannot_be_raised() -> None:
    with pytest.raises(ValueError):
        PgStartupError("something_else")  # type: ignore[arg-type]


def test_the_closed_codes_are_the_factorys() -> None:
    """runtime.ownership names every start-up refusal without importing the
    driver: the preflight's codes and the lease session's three."""
    lease_codes = {
        "store_role_mismatch",
        "server_encoding_not_utf8",
        "client_encoding_not_utf8",
    }
    assert ownership.STORE_REFUSALS == pg_startup.CODES | lease_codes


# --- Through the factory: nothing published ------------------------------------------


def _store_config(tmp_path: Path, database: PostgresDatabase) -> CairnConfig:
    tmp_path.mkdir(parents=True, exist_ok=True)
    password = tmp_path / "store-password"
    password.write_text(database.app.password + "\n", encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir(parents=True)
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=INSTANCE,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=data, credentials=tmp_path / "credentials"),
        store=StoreConfig(
            host=database.app.host,
            port=database.app.port,
            database=database.app.dbname,
            user=database.app.user,
            password_file=password,
            sslmode="disable",
        ),
    )


def _epoch(admin: Connection) -> int:
    row = admin.execute("SELECT epoch FROM cairn.instance_gate").fetchone()
    assert row is not None
    return int(row[0])


def test_a_drifted_definition_is_refused_with_the_epoch_unchanged(
    tmp_path: Path, database: PostgresDatabase, admin: Connection
) -> None:
    """The lease is taken, the preflight refuses, nothing is published and
    the lease is free again at once."""
    before = _epoch(admin)
    admin.execute("ALTER TABLE cairn.realms ADD COLUMN probe integer")
    owner = open_owner(_store_config(tmp_path, database))
    with pytest.raises(LeaseError) as caught:
        owner.acquire()
    assert (caught.value.code, caught.value.detail) == (
        "data_unavailable",
        "catalogue_definition_mismatch",
    )
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert _epoch(admin) == before
    rival = PostgresLease(database.app.login(), run_id=uuid.uuid4())
    try:
        rival.acquire()
    finally:
        rival.release()
    lease_free(database)
    admin.execute("ALTER TABLE cairn.realms DROP COLUMN probe")
    healthy = open_owner(_store_config(tmp_path / "again", database))
    healthy.acquire()
    healthy.release()
    assert _epoch(admin) == before + 1


# --- The statements ------------------------------------------------------------------

_SQL_START = ("BEGIN", "SET", "SELECT", "WITH")


def test_the_preflight_sends_only_its_listed_statements() -> None:
    """Every SQL text the module defines is one of STARTUP_STATEMENTS, each
    a distinct constant; every ``execute`` and every ``_row`` is given one
    of them by name, or the opening's loop variable over them; and every
    listed one is sent. Besides these it sends the runner's three reused
    statements, EXTENSION_STATE by name and the other two through their
    own functions, and the digest's."""
    values = {
        name: value
        for name, value in vars(pg_startup).items()
        if isinstance(value, str) and value.split(" ", 1)[0] in _SQL_START
    }
    assert sorted(values.values()) == sorted(pg_startup.STARTUP_STATEMENTS)
    assert len(set(values.values())) == len(values)
    tree = ast.parse(inspect.getsource(pg_startup))
    sent: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        if isinstance(function, ast.Attribute) and function.attr == "execute":
            argument = node.args[0]
        elif isinstance(function, ast.Name) and function.id == "_row":
            argument = node.args[1]
        else:
            continue
        assert isinstance(argument, ast.Name), ast.dump(argument)
        sent.add(argument.id)
    assert sent - {"text", "EXTENSION_STATE"} <= set(values)
    opening = {name for name in values if values[name] in pg_startup._OPENING}
    assert (sent - {"text", "EXTENSION_STATE"}) | opening == set(values)
    source = inspect.getsource(pg_startup)
    assert source.count("psycopg.connect(") == 1
    assert "FROM pg_catalog.pg_authid" not in source


# --- Schema versions ------------------------------------------------------------------


def _two_steps(
    tmp_path: Path, database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> Path:
    import test_pg_migration as steps

    return steps._pin_steps(tmp_path / "set", steps.TWO_STEPS, database, monkeypatch)


def _release(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """This process plays the release that packages ``root``'s set."""
    real = load_pg_migration_set
    monkeypatch.setattr(pg_startup, "load_pg_migration_set", lambda: real(root))


def _verify_prints(
    tmp_path: Path,
    database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, str]:
    import importlib
    from unittest.mock import Mock

    cli = importlib.import_module("cairn.runtime.cli")
    config = _store_config(tmp_path / "verify", database)
    monkeypatch.setattr(cli, "load_config", Mock(return_value=config))
    capsys.readouterr()
    status = cli.main(["verify", "--config", str(tmp_path / "config.yaml")])
    return status, capsys.readouterr().err.strip().splitlines()[-1]


@pytest.mark.usefixtures("at_version_1")
def test_a_catalogue_behind_the_release_is_catalogue_schema_behind(
    tmp_path: Path,
    database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Start-up never migrates: version 1 under a release whose head is 3
    is refused, by the preflight, the factory and ``verify`` alike."""
    root = _two_steps(tmp_path, database, monkeypatch)
    _release(monkeypatch, root)
    assert _refused(database) == "catalogue_schema_behind"
    owner = open_owner(_store_config(tmp_path / "owner", database))
    with pytest.raises(LeaseError) as caught:
        owner.acquire()
    assert (caught.value.code, caught.value.detail) == (
        "data_unavailable",
        "catalogue_schema_behind",
    )
    assert _verify_prints(tmp_path, database, monkeypatch, capsys) == (
        3,
        '{"code": "catalogue_unavailable", "detail": "catalogue_schema_behind", '
        '"status": "error"}',
    )


@pytest.mark.usefixtures("at_version_1")
def test_the_packaged_release_refuses_version_1_until_it_is_migrated(
    database: PostgresDatabase,
) -> None:
    """An installation upgraded to this release without ``cairn store
    migrate``: refused as behind, then served once migrated."""
    assert _refused(database) == "catalogue_schema_behind"
    login = database.owner.login()
    assert pg_migration.migrate_catalogue(login, INSTANCE, lambda: NOW) == Migrated(
        1, 4, ("drop_projection_caches", "text_hashes", "activation_guard")
    )
    apply_privileges(login, instance_id=INSTANCE)
    assert preflight(database.app.login(), ROLES) == str(INSTANCE)


@pytest.mark.usefixtures("at_version_2")
def test_a_migration_interrupted_before_its_grants_is_refused_until_run_again(
    tmp_path: Path,
    database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``cairn store migrate`` commits the steps, then the grants. Between the
    two the application role holds nothing on ``cairn.text_hashes``, so every
    write would fail: no start gets that far, and the command mends it."""
    config = _store_config(tmp_path / "owner", database)
    password = tmp_path / "owner-password"
    password.write_text(database.owner.password + "\n", encoding="utf-8")
    password.chmod(0o600)

    def interrupted(*args: object, **options: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(pg_provisioning, "apply_privileges", interrupted)
        with pytest.raises(pg_provisioning.PgProvisionError) as stopped:
            pg_provisioning.migrate_store(config.store, INSTANCE, password)
    assert stopped.value.code == "provisioning_interrupted"
    assert _refused(database) == "catalogue_schema_behind"
    owner = open_owner(config)
    with pytest.raises(LeaseError) as caught:
        owner.acquire()
    assert caught.value.detail == "catalogue_schema_behind"
    assert _verify_prints(tmp_path, database, monkeypatch, capsys) == (
        3,
        '{"code": "catalogue_unavailable", "detail": "catalogue_schema_behind", '
        '"status": "error"}',
    )
    assert pg_provisioning.migrate_store(config.store, INSTANCE, password) == Current(4)
    assert preflight(database.app.login(), ROLES) == str(INSTANCE)


@pytest.mark.parametrize("privilege", ["INSERT", "SELECT"])
def test_a_grant_missing_on_a_steps_table_is_catalogue_schema_behind(
    database: PostgresDatabase, admin: Connection, privilege: str
) -> None:
    assert preflight(database.app.login(), ROLES) == str(INSTANCE)
    admin.execute(
        sql.SQL("REVOKE {} ON cairn.text_hashes FROM cairn_app").format(
            sql.SQL(privilege)
        )
    )
    assert _refused(database) == "catalogue_schema_behind"


@pytest.mark.usefixtures("at_version_2")
def test_the_packaged_release_and_v3_2_0_each_refuse_the_others_catalogue(
    tmp_path: Path,
    database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """This release refuses v3.2.0's catalogue as behind until it is
    migrated, and v3.2.0, played by its own packaged set, then refuses it as
    ahead. ``verify`` prints each refusal."""

    def printed(name: str) -> tuple[int, str]:
        return _verify_prints(tmp_path / name, database, monkeypatch, capsys)

    def refusal(detail: str) -> tuple[int, str]:
        return 3, (
            f'{{"code": "catalogue_unavailable", "detail": "{detail}", '
            '"status": "error"}'
        )

    assert _refused(database) == "catalogue_schema_behind"
    assert printed("behind") == refusal("catalogue_schema_behind")
    login = database.owner.login()
    assert pg_migration.migrate_catalogue(login, INSTANCE, lambda: NOW) == Migrated(
        2, 4, ("text_hashes", "activation_guard")
    )
    apply_privileges(login, instance_id=INSTANCE)
    assert preflight(database.app.login(), ROLES) == str(INSTANCE)
    older = pg_catalogue.write_version_2(tmp_path / "v3.2.0")
    _release(monkeypatch, older)
    assert _refused(database) == "catalogue_schema_ahead"
    assert printed("ahead") == refusal("catalogue_schema_ahead")
    with pytest.raises(pg_migration.PgMigrationError) as caught:
        pg_migration.migrate_catalogue(login, INSTANCE, lambda: NOW, root=older)
    assert caught.value.code == "catalogue_schema_ahead"


@pytest.mark.usefixtures("at_version_1")
def test_a_catalogue_ahead_of_the_release_is_catalogue_schema_ahead(
    tmp_path: Path,
    database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Migrated to version 3 by a 'later release', then started by one
    whose head is version 1."""
    root = _two_steps(tmp_path, database, monkeypatch)
    pg_migration.apply_baseline(database.owner.login(), lambda: NOW, root=root)
    _release(monkeypatch, pg_catalogue.write_version_1(tmp_path / "release-1"))
    assert _refused(database) == "catalogue_schema_ahead"
    assert _verify_prints(tmp_path, database, monkeypatch, capsys) == (
        3,
        '{"code": "catalogue_unavailable", "detail": "catalogue_schema_ahead", '
        '"status": "error"}',
    )


@pytest.mark.usefixtures("at_version_1")
def test_a_catalogue_at_the_head_of_a_stepped_release_passes(
    tmp_path: Path, database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _two_steps(tmp_path, database, monkeypatch)
    pg_migration.apply_baseline(database.owner.login(), lambda: NOW, root=root)
    _release(monkeypatch, root)
    assert preflight(database.app.login(), ROLES) == str(INSTANCE)


@pytest.mark.parametrize("at", ["version-1", "head"])
@pytest.mark.usefixtures("at_version_1")
def test_drift_at_any_version_is_catalogue_definition_mismatch(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: Connection,
    monkeypatch: pytest.MonkeyPatch,
    at: str,
) -> None:
    """Drift is drift even where the guarded history claims a version past
    the head: a claim is read only from the plain history table."""
    root = _two_steps(tmp_path, database, monkeypatch)
    if at == "head":
        pg_migration.apply_baseline(database.owner.login(), lambda: NOW, root=root)
        _release(monkeypatch, root)
    admin.execute("ALTER TABLE cairn.realms ADD COLUMN drifted text")
    assert _refused(database) == "catalogue_definition_mismatch"


@pytest.mark.usefixtures("at_version_1")
def test_an_unguarded_history_claim_is_not_ahead(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At version 3 of a later release, a rule on the history table fails
    the guard: drift, not ahead."""
    root = _two_steps(tmp_path, database, monkeypatch)
    pg_migration.apply_baseline(database.owner.login(), lambda: NOW, root=root)
    _release(monkeypatch, pg_catalogue.write_version_1(tmp_path / "release-1"))
    admin.execute(
        "CREATE RULE probe AS ON INSERT TO cairn.schema_migrations DO ALSO NOTHING"
    )
    assert _refused(database) == "catalogue_definition_mismatch"


@pytest.mark.parametrize("code", ["catalogue_schema_behind", "catalogue_schema_ahead"])
def test_the_new_refusals_are_shown_as_closed_details(code: str) -> None:
    from cairn.runtime.lease import shown_detail

    assert code in pg_startup.CODES
    assert shown_detail(code) == code


def test_a_history_one_row_short_at_the_head_passes_start_up_and_fails_verify(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: Connection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Start-up judges the definition, not the history: the head's
    definition with its last history row gone passes the preflight, and
    the verifier, which compares the history, refuses it."""
    admin.execute("SET session_replication_role = replica")
    admin.execute("DELETE FROM cairn.schema_migrations WHERE version = 4")
    admin.execute("SET session_replication_role = origin")
    assert preflight(database.app.login(), ROLES) == str(INSTANCE)
    status, printed = _verify_prints(tmp_path, database, monkeypatch, capsys)
    assert (status, printed) == (
        4,
        '{"code": "schema_version_mismatch", "status": "error"}',
    )


@pytest.mark.usefixtures("at_version_1")
def test_a_later_history_that_differs_within_the_head_is_drift_at_start_up(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read as cairn_app: version 3 claimed, but row 1 is not that
    of the release started, so the catalogue is not ahead of it."""
    root = _two_steps(tmp_path, database, monkeypatch)
    pg_migration.apply_baseline(database.owner.login(), lambda: NOW, root=root)
    _release(monkeypatch, pg_catalogue.write_version_1(tmp_path / "release-1"))
    admin.execute("SET session_replication_role = replica")
    admin.execute("UPDATE cairn.schema_migrations SET name = 'other' WHERE version = 1")
    admin.execute("SET session_replication_role = origin")
    assert _refused(database) == "catalogue_definition_mismatch"
