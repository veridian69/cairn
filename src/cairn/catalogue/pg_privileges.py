"""The privilege manifest of the PostgreSQL catalogue (plan slice 3, Task B3).

``pg/manifest.json`` holds, under ``privileges``, what each Cairn role and
``PUBLIC`` may do: per role the database, schema, table, column, sequence
and function privileges (design, "One database, two schemas, three roles").
``cairn_owner`` owns every object in the two schemas and is listed only for
its database privileges. ``cairn_app``'s table entries are derived from the
code above the seam (``tests/support/pg_app_privileges.py``); a grant
beyond SELECT that no statement uses carries a reason. The ``forbidden``
section names what ``cairn_app`` and ``PUBLIC`` must never hold, and the
loader refuses a manifest that grants any of it.

There are two halves, because a template's database ACL is not copied to
a database cloned from it:

* ``database_privilege_statements`` is the text that provisions one
  database: ``PUBLIC`` loses every database privilege and each role is
  granted its own. Provisioning sends it in one round trip.
* ``apply_privileges`` sets the object privileges, as ``cairn_owner``, on a
  database that holds the baseline, in one transaction it commits. It
  revokes, with RESTRICT, only the grants the owner made to the manifest's
  other roles and ``PUBLIC`` on an object of the two schemas, then grants
  the manifest's. It repairs nothing on any other role: a grant one of
  those roles holds from another grantor, or one it passed on, is a
  ``privilege_drift`` refusal naming object, privilege, grantee and
  grantor, for a DBA to remove; so is any difference, before commit,
  between what each of them can then do and the manifest, and any
  membership one of them takes part in. A role outside the manifest keeps
  every grant it holds. Running it twice leaves the same privileges.
  Roles that write ACLs out of band must coordinate with provisioning:
  apply refuses, rather than repairs, what they leave.
  PostgreSQL gives ``PUBLIC`` EXECUTE on every new function, and this
  removes it.

``effective_privileges`` reads what a role can do, from
``has_*_privilege`` for every object in the two schemas and every privilege
type, which answer for defaults, ownership and membership as an ACL column
does not, and each WITH GRANT OPTION, which the manifest never grants.
``expected_privileges`` is the same structure from the manifest.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, cast
from uuid import UUID

import psycopg
from psycopg import sql

from cairn.catalogue import pg_migration
from cairn.catalogue.migration_common import read_manifest_document
from cairn.catalogue.pg_definition import SCHEMAS
from cairn.catalogue.pg_lease import LeaseHolder, require_holder
from cairn.catalogue.pg_migration import (
    LEASE_KEY,
    MIGRATION_LOCK,
    MIGRATION_WRITE_PINS,
    PgLogin,
    connect,
    load_pg_migration_set,
    pin_migration_transaction,
)

_PACKAGED = Path(__file__).with_name("pg")
PUBLIC = "PUBLIC"
DATABASE = "database"

# Every privilege type PostgreSQL 17 knows for each kind of object.
DATABASE_PRIVILEGES = ("CREATE", "CONNECT", "TEMPORARY")
SCHEMA_PRIVILEGES = ("CREATE", "USAGE")
TABLE_PRIVILEGES = (
    "SELECT",
    "INSERT",
    "UPDATE",
    "DELETE",
    "TRUNCATE",
    "REFERENCES",
    "TRIGGER",
    "MAINTAIN",
)
COLUMN_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "REFERENCES")
SEQUENCE_PRIVILEGES = ("USAGE", "SELECT", "UPDATE")
FUNCTION_PRIVILEGES = ("EXECUTE",)
PARAMETER_PRIVILEGES = ("SET", "ALTER SYSTEM")
# The parameters the privilege check asks about: the forbidden one.
PARAMETERS = ("session_replication_role",)

_KINDS = ("schemas", "tables", "sequences", "functions")
_ROLE_KEYS = frozenset({"database", *_KINDS})
_OWNER_KEYS = _ROLE_KEYS | {"owns_objects"}
_ENTRY_KEYS = frozenset({"privileges", "columns", "reasons"})
_FORBIDDEN_KEYS = frozenset({"roles", "database", "schemas", "tables", "parameters"})
_RELATION = re.compile(r"(cairn|cairn_index)\.([a-z_][a-z0-9_]*)\Z")
_FUNCTION = re.compile(
    r"(cairn|cairn_index)\.([a-z_][a-z0-9_]*)\(((?:[a-z]+(?:, [a-z]+)*)?)\)\Z"
)
_COLUMN = re.compile(r"[a-z_][a-z0-9_]*\Z")

type Connection = psycopg.Connection[Any]
# (kind, object, privilege): kind is database, schema, table, column,
# sequence, function or parameter; a column is written "schema.table(column)".
type Privilege = tuple[str, str, str]


class PgPrivilegeError(Exception):
    """A closed refusal of the privilege manifest or of applying it."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(
            f"privilege error: {code}: {detail}"
            if detail
            else f"privilege error: {code}"
        )


# --- The manifest ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ObjectGrant:
    """One object's grant to one role: object privileges, column
    privileges by type, and the reason for any grant beyond what a
    statement uses."""

    privileges: frozenset[str]
    columns: Mapping[str, frozenset[str]]
    reasons: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class RoleGrants:
    owns_objects: bool
    database: frozenset[str]
    schemas: Mapping[str, ObjectGrant]
    tables: Mapping[str, ObjectGrant]
    sequences: Mapping[str, ObjectGrant]
    functions: Mapping[str, ObjectGrant]


@dataclass(frozen=True, slots=True)
class Forbidden:
    roles: frozenset[str]
    database: frozenset[str]
    schemas: frozenset[str]
    tables: frozenset[str]
    parameters: Mapping[str, frozenset[str]]


@dataclass(frozen=True, slots=True)
class PrivilegeManifest:
    owner: str
    app: str
    backup: str
    roles: Mapping[str, RoleGrants]
    forbidden: Forbidden


def load_privilege_manifest(root: Path = _PACKAGED) -> PrivilegeManifest:
    """The manifest's ``privileges``, every name and privilege checked, and
    refused if it grants ``cairn_app`` or ``PUBLIC`` anything forbidden."""
    roles = load_pg_migration_set(root).roles
    document = read_manifest_document(root, PgPrivilegeError)
    if not isinstance(document, dict):
        raise PgPrivilegeError("invalid_privilege_manifest")
    section = cast(dict[str, object], document).get("privileges")
    if not isinstance(section, dict) or set(section) != {"roles", "forbidden"}:
        raise PgPrivilegeError("invalid_privilege_manifest")
    raw_roles = section["roles"]
    names = {roles.owner, roles.app, roles.backup, PUBLIC}
    if not isinstance(raw_roles, dict) or set(raw_roles) != names:
        raise PgPrivilegeError("invalid_privilege_manifest")
    grants = {
        name: _role(raw, owner=name == roles.owner)
        for name, raw in cast(dict[str, object], raw_roles).items()
    }
    forbidden = _forbidden(section["forbidden"], names - {roles.owner, roles.backup})
    for name in forbidden.roles:
        _refuse_forbidden(grants[name], forbidden)
    return PrivilegeManifest(roles.owner, roles.app, roles.backup, grants, forbidden)


def _strings(raw: object, allowed: Iterable[str]) -> frozenset[str]:
    """A list of distinct strings from ``allowed``. Each element is checked
    before the list is deduplicated, so an element that cannot be hashed is
    a refusal, not a TypeError."""
    if not isinstance(raw, list):
        raise PgPrivilegeError("invalid_privilege_manifest")
    allowed = frozenset(allowed)
    items = cast(list[object], raw)
    if not all(isinstance(item, str) and item in allowed for item in items):
        raise PgPrivilegeError("invalid_privilege_manifest")
    if len(set(cast(list[str], items))) != len(items):
        raise PgPrivilegeError("invalid_privilege_manifest")
    return frozenset(cast(list[str], items))


def _role(raw: object, *, owner: bool) -> RoleGrants:
    if not isinstance(raw, dict) or set(raw) != (_OWNER_KEYS if owner else _ROLE_KEYS):
        raise PgPrivilegeError("invalid_privilege_manifest")
    entries = cast(dict[str, object], raw)
    if owner and entries["owns_objects"] is not True:
        raise PgPrivilegeError("invalid_privilege_manifest")
    return RoleGrants(
        owns_objects=owner,
        database=_strings(entries["database"], DATABASE_PRIVILEGES),
        schemas=_objects(entries["schemas"], "schemas"),
        tables=_objects(entries["tables"], "tables"),
        sequences=_objects(entries["sequences"], "sequences"),
        functions=_objects(entries["functions"], "functions"),
    )


_PRIVILEGES_OF = {
    "schemas": SCHEMA_PRIVILEGES,
    "tables": TABLE_PRIVILEGES,
    "sequences": SEQUENCE_PRIVILEGES,
    "functions": FUNCTION_PRIVILEGES,
}


def _objects(raw: object, kind: str) -> dict[str, ObjectGrant]:
    if not isinstance(raw, dict):
        raise PgPrivilegeError("invalid_privilege_manifest")
    out: dict[str, ObjectGrant] = {}
    for name, value in cast(dict[str, object], raw).items():
        if kind == "schemas":
            if name not in SCHEMAS:
                raise PgPrivilegeError("invalid_privilege_manifest")
            out[name] = ObjectGrant(_strings(value, SCHEMA_PRIVILEGES), {}, {})
            continue
        pattern = _FUNCTION if kind == "functions" else _RELATION
        if not pattern.fullmatch(name) or not isinstance(value, dict):
            raise PgPrivilegeError("invalid_privilege_manifest")
        entry = cast(dict[str, object], value)
        if not {"privileges"} <= set(entry) <= _ENTRY_KEYS:
            raise PgPrivilegeError("invalid_privilege_manifest")
        privileges = _strings(entry["privileges"], _PRIVILEGES_OF[kind])
        columns: dict[str, frozenset[str]] = {}
        raw_columns = entry.get("columns", {})
        if not isinstance(raw_columns, dict) or (raw_columns and kind != "tables"):
            raise PgPrivilegeError("invalid_privilege_manifest")
        for privilege, listed in cast(dict[str, object], raw_columns).items():
            if privilege not in COLUMN_PRIVILEGES or privilege in privileges:
                raise PgPrivilegeError("invalid_privilege_manifest")
            names = _strings(listed, _column_names(listed))
            if not names:
                raise PgPrivilegeError("invalid_privilege_manifest")
            columns[privilege] = names
        reasons = entry.get("reasons", {})
        if not isinstance(reasons, dict) or not all(
            key in privileges | set(columns) and isinstance(text, str) and text
            for key, text in cast(dict[str, object], reasons).items()
        ):
            raise PgPrivilegeError("invalid_privilege_manifest")
        if not privileges and not columns:
            raise PgPrivilegeError("invalid_privilege_manifest")
        out[name] = ObjectGrant(privileges, columns, cast(dict[str, str], reasons))
    return out


def _column_names(listed: object) -> list[str]:
    if not isinstance(listed, list):
        return []
    return [
        item for item in listed if isinstance(item, str) and _COLUMN.fullmatch(item)
    ]


def _forbidden(raw: object, roles: set[str]) -> Forbidden:
    if not isinstance(raw, dict) or set(raw) != _FORBIDDEN_KEYS:
        raise PgPrivilegeError("invalid_privilege_manifest")
    entries = cast(dict[str, object], raw)
    parameters = entries["parameters"]
    if not isinstance(parameters, dict) or set(parameters) != set(PARAMETERS):
        raise PgPrivilegeError("invalid_privilege_manifest")
    return Forbidden(
        roles=_strings(entries["roles"], roles),
        database=_strings(entries["database"], DATABASE_PRIVILEGES),
        schemas=_strings(entries["schemas"], SCHEMA_PRIVILEGES),
        tables=_strings(entries["tables"], TABLE_PRIVILEGES),
        parameters={
            name: _strings(value, PARAMETER_PRIVILEGES)
            for name, value in cast(dict[str, object], parameters).items()
        },
    )


def _refuse_forbidden(grants: RoleGrants, forbidden: Forbidden) -> None:
    held = grants.database & forbidden.database
    for schema in grants.schemas.values():
        held |= schema.privileges & forbidden.schemas
    for table in grants.tables.values():
        held |= table.privileges & forbidden.tables
        held |= set(table.columns) & forbidden.tables
    if held:
        raise PgPrivilegeError("forbidden_privilege_granted")


# --- Provisioning a database --------------------------------------------------------


def database_privilege_statements(
    database: str, grants: Mapping[str, Iterable[str]] | None = None
) -> sql.Composed:
    """The statements, joined into one text, that set ``database``'s ACL:
    ``PUBLIC`` loses every database privilege, and each role in ``grants``
    (by default the manifest's) gets its own. A role with nothing to grant
    gets no statement."""
    if grants is None:
        manifest = load_privilege_manifest()
        grants = {
            role: sorted(entry.database)
            for role, entry in manifest.roles.items()
            if role != PUBLIC
        }
    target = sql.Identifier(database)
    statements = [sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(target)]
    for role, privileges in grants.items():
        listed = sorted(privileges)
        if not set(listed) <= set(DATABASE_PRIVILEGES):
            raise PgPrivilegeError("invalid_privilege_manifest")
        if listed:
            statements.append(
                sql.SQL("GRANT {} ON DATABASE {} TO {}").format(
                    sql.SQL(", ").join(map(sql.SQL, listed)),
                    target,
                    sql.Identifier(role),
                )
            )
    return sql.SQL("; ").join(statements)


# --- Provisioning the roles ---------------------------------------------------------

# Each manifest role's attributes. The manifest names the roles only, so
# these are constants reviewed here: what the store's start-up preflight
# (``pg_startup``, ``store_role_invalid``) and the runner's owner check
# (``migration_owner_invalid``) require, no SUPERUSER, CREATEDB, CREATEROLE,
# REPLICATION or BYPASSRLS, with LOGIN and NOINHERIT besides.
ROLE_ATTRIBUTES: Final = sql.SQL(
    "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT"
)
# The same attributes as ``pg_roles`` shows them, with the defaults a CREATE
# ROLE that names none of them leaves: no connection limit, no expiry. A
# provisioner refuses a role that exists with any other value.
ROLE_COLUMNS: Final[Mapping[str, object]] = {
    "rolcanlogin": True,
    "rolsuper": False,
    "rolcreatedb": False,
    "rolcreaterole": False,
    "rolreplication": False,
    "rolbypassrls": False,
    "rolinherit": False,
    "rolconnlimit": -1,
    "rolvaliduntil": None,
}
# For the role-creating transaction only, before its first CREATE ROLE: the
# statement carries a SCRAM verifier, which must not reach the server log as
# a logged statement, a duration line with its text, a sampled statement, a
# parse tree, or the STATEMENT line of an error. Each is a superuser's
# setting.
_QUIET_LOG: Final = (
    "SET LOCAL log_statement = 'none'; "
    "SET LOCAL log_duration = off; "
    "SET LOCAL log_min_duration_statement = -1; "
    "SET LOCAL log_min_duration_sample = -1; "
    "SET LOCAL log_statement_sample_rate = 0; "
    "SET LOCAL log_transaction_sample_rate = 0; "
    "SET LOCAL log_min_error_statement = 'panic'; "
    "SET LOCAL debug_print_parse = off; "
    "SET LOCAL debug_print_rewritten = off; "
    "SET LOCAL debug_print_plan = off"
)
_EXISTING_ROLES: Final = (
    "SELECT rolname::text FROM pg_catalog.pg_roles WHERE rolname = ANY(%s)"
)


def role_statement(role: str, verifier: str) -> sql.Composed:
    """``CREATE ROLE`` for ``role`` with ``ROLE_ATTRIBUTES`` and a SCRAM
    verifier that ``pgconn.encrypt_password`` computed, never a password."""
    return sql.SQL("CREATE ROLE {} {} PASSWORD {}").format(
        sql.Identifier(role), ROLE_ATTRIBUTES, sql.Literal(verifier)
    )


def _before_create_role(connection: Connection, role: str) -> None:
    """Runs inside the role-creating transaction, after the log settings and
    before ``role``'s CREATE ROLE. A test seam."""


def create_manifest_roles(
    connection: Connection, password: Callable[[str], bytes]
) -> tuple[str, ...]:
    """Creates each of the manifest's three roles that ``pg_roles`` lacks,
    on ``connection`` (a superuser's, autocommit), in one transaction that
    first turns off every statement log (``_QUIET_LOG``), each from a
    SCRAM-SHA-256 verifier computed client-side from ``password(role)``, so
    that no password appears in a statement and no verifier in the server
    log. Returns the roles it created, in the manifest's order; a role that
    exists is left exactly as it is (the caller judges it). The test
    fixture (``tests/support/pg_catalogue.py``) and the development rig's
    provisioner, which is not distributed, both create the roles here.

    A server error is ``role_create_failed`` with the error's class name and
    nothing else: neither the server's message nor psycopg's exception, whose
    frames hold the statement, is kept."""
    roles = load_pg_migration_set().roles
    names = (roles.owner, roles.app, roles.backup)
    created: list[str] = []
    failed = ""
    try:
        with connection.transaction():
            connection.execute(_QUIET_LOG)
            existing = {
                row[0] for row in connection.execute(_EXISTING_ROLES, (list(names),))
            }
            for role in names:
                if role not in existing:
                    _before_create_role(connection, role)
                    _create_role(connection, role, password(role))
                    created.append(role)
    except psycopg.Error as error:
        failed = type(error).__name__
    if failed:
        raise PgPrivilegeError("role_create_failed", failed)
    return tuple(created)


def _create_role(connection: Connection, role: str, password: bytes) -> None:
    verifier = connection.pgconn.encrypt_password(
        password, role.encode(), b"scram-sha-256"
    )
    try:
        connection.execute(role_statement(role, verifier.decode("ascii")))
    finally:
        del verifier


# --- Object privileges ---------------------------------------------------------------


def apply_privileges(
    login: PgLogin, *, root: Path = _PACKAGED, instance_id: UUID | None = None
) -> None:
    """The manifest's object privileges, as ``cairn_owner``, on a database
    that holds the baseline: one transaction, under the runner's advisory
    lock so that no migration runs between its reads and its grants, and
    under the ownership lease, taken next, so that it runs beside no owner
    (``catalogue_in_use`` if one holds it), and committed only if what every manifest role and ``PUBLIC`` can then do
    equals the manifest.

    When given an instance, it must already hold that identity under the locks.

    It revokes only what the owner can revoke without touching another
    role: every grant whose grantor is the owner, held by the manifest's
    roles but the owner and by PUBLIC, on the tables (their columns with
    them), sequences, routines and the two schemas, with RESTRICT, never
    CASCADE. Then the manifest's grants are made. Anything else is
    ``privilege_drift`` and nothing is repaired: before the revokes, a
    grant to one of those roles from another grantor, or a grant one of
    them passed on, named with object, privilege, grantee and grantor, and
    the same check again after the grants; after the grants, any difference between what they can do and the
    manifest, grant options included, and any membership among them. A
    role outside the manifest keeps every grant it holds. A server error
    is ``privilege_apply_failed``, its cause kept. The transaction is READ COMMITTED READ WRITE from its first
    statement, as the runner's is, so that after waiting on the lock it
    reads what the runner committed, whatever the role's default."""
    manifest = load_privilege_manifest(root)
    statements = object_privilege_statements(manifest)
    try:
        with connect(login, PgPrivilegeError, "privilege_connection_failed") as (
            connection
        ):
            connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            connection.read_only = False
            with connection.transaction():
                pin_migration_transaction(connection, MIGRATION_WRITE_PINS)
                _lock_migrations(connection)
                _take_lease(connection)
                _apply_grants(connection, manifest, statements, instance_id)
    except PgPrivilegeError:
        raise
    except psycopg.Error as error:
        raise PgPrivilegeError("privilege_apply_failed", type(error).__name__) from (
            error
        )


def apply_privileges_held(connection: Connection, holder: LeaseHolder) -> None:
    """Apply the packaged grants in the caller's pinned owner transaction.

    The caller already holds the lease and must prove it again after its
    last write before committing the transaction.
    """
    manifest = load_privilege_manifest()
    _lock_migrations(connection)
    require_holder(connection, holder)
    _apply_grants(connection, manifest, object_privilege_statements(manifest), None)


def _lock_migrations(connection: Connection) -> None:
    connection.execute(
        "SELECT pg_catalog.set_config('lock_timeout', %s, true)",
        # Read at call time: the runner's test seam.
        (pg_migration.LOCK_TIMEOUT,),
    )
    try:
        connection.execute(
            "SELECT pg_catalog.pg_advisory_xact_lock(%s)",
            (MIGRATION_LOCK,),
        )
    except psycopg.errors.LockNotAvailable as error:
        raise PgPrivilegeError("privilege_lock_timeout") from error


def _apply_grants(
    connection: Connection,
    manifest: PrivilegeManifest,
    statements: sql.Composed,
    instance_id: UUID | None,
) -> None:
    _check_session(connection, manifest)
    if instance_id is not None and connection.execute(
        "SELECT instance_id FROM cairn.catalogue_metadata"
    ).fetchall() != [(str(instance_id),)]:
        raise PgPrivilegeError("instance_mismatch")
    expected = _expected_object_grants(connection, manifest)
    _refuse_other_grantors(connection, manifest)
    _after_grantor_check(connection)
    try:
        connection.execute(statements)
    except psycopg.errors.DependentObjectsStillExist as error:
        # A grant passed on after the read above.
        raise PgPrivilegeError(
            "privilege_drift", "a manifest role passed a privilege on"
        ) from error
    _check_applied(connection, expected)
    # A grant another role committed after the first read: the RESTRICT
    # revokes leave it, and an equal manifest grant hides it in the comparison.
    _refuse_other_grantors(connection, manifest)
    check_memberships(connection, (manifest.owner, manifest.app, manifest.backup))


def check_object_privileges(
    connection: Connection, manifest: PrivilegeManifest
) -> None:
    """Compare the effective object grants with the manifest, without writing."""
    _check_applied(connection, _expected_object_grants(connection, manifest))


def _expected_object_grants(
    connection: Connection, manifest: PrivilegeManifest
) -> dict[str, frozenset[Privilege]]:
    # Every object and column the manifest names must exist.
    return {
        role: expected_privileges(connection, manifest, role)
        for role in sorted(manifest.roles)
    }


def _take_lease(connection: Connection) -> None:
    """The ownership lease, for this transaction, after the migration lock,
    as the runner takes it (``pg_migration._take_lease``): applying the
    manifest changes the catalogue's grants, so it runs beside no owner, a
    server, a verifier or another command. Held, it is
    ``catalogue_in_use`` at once."""
    if not _one(
        connection,
        "SELECT pg_catalog.pg_try_advisory_xact_lock(%s, %s)",
        LEASE_KEY,
    )[0]:
        raise PgPrivilegeError(
            "catalogue_in_use",
            "another Cairn process owns this database: stop the server, or "
            "wait for the command that holds it",
        )


def _after_grantor_check(connection: Connection) -> None:
    """Runs inside the transaction, after the first provenance check and
    before the revokes. A test seam."""


def _check_session(connection: Connection, manifest: PrivilegeManifest) -> None:
    session, current, superuser, present = _one(
        connection,
        "SELECT session_user::text, current_user::text, "
        "(SELECT r.rolsuper FROM pg_catalog.pg_roles r "
        " WHERE r.rolname = current_user), "
        "(SELECT count(*) FROM pg_catalog.pg_namespace "
        " WHERE nspname = ANY(%s))",
        (list(SCHEMAS),),
    )
    if superuser is not False:
        raise PgPrivilegeError("privilege_role_is_superuser")
    if session != manifest.owner or current != manifest.owner:
        raise PgPrivilegeError("privilege_role_mismatch")
    if present != len(SCHEMAS):
        raise PgPrivilegeError("catalogue_not_migrated")
    # An object another role owns is drift no revoke repairs: the owner
    # role's GRANT and REVOKE on it would fail or do nothing.
    foreign = connection.execute(_NOT_OWNED, {"schemas": list(SCHEMAS)}).fetchall()
    if foreign:
        raise PgPrivilegeError(
            "privilege_drift",
            "; ".join(f"{name} is owned by {owner}" for name, owner in foreign[:5]),
        )


_NOT_OWNED = """
SELECT n.nspname || '.' || c.relname, pg_catalog.pg_get_userbyid(c.relowner)::text
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(%(schemas)s) AND c.relowner <> (
    SELECT oid FROM pg_catalog.pg_roles WHERE rolname = current_user)
UNION ALL
SELECT n.nspname || '.' || p.proname, pg_catalog.pg_get_userbyid(p.proowner)::text
FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = ANY(%(schemas)s) AND p.proowner <> (
    SELECT oid FROM pg_catalog.pg_roles WHERE rolname = current_user)
UNION ALL
SELECT n.nspname::text, pg_catalog.pg_get_userbyid(n.nspowner)::text
FROM pg_catalog.pg_namespace n
WHERE n.nspname = ANY(%(schemas)s) AND n.nspowner <> (
    SELECT oid FROM pg_catalog.pg_roles WHERE rolname = current_user)
ORDER BY 1
"""


# Every ACL entry on an object of the two schemas, as (object, grantor,
# grantee, privilege, grantable), the grantee NULL for PUBLIC: relations,
# sequences, each column under its own name, routines and the schemas. A
# NULL ACL stands for the owner's defaults, whose grantor is the owner, and
# is left out.
_ACL_ENTRIES = """
WITH acls AS (
    SELECT CASE WHEN c.relkind = 'S' THEN 'sequence ' ELSE 'table ' END
           || n.nspname || '.' || c.relname AS object,
           pg_catalog.aclexplode(c.relacl) AS item
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = ANY(%(schemas)s)
    UNION ALL
    SELECT 'column ' || n.nspname || '.' || c.relname || '(' || a.attname || ')',
           pg_catalog.aclexplode(a.attacl)
    FROM pg_catalog.pg_attribute a
    JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = ANY(%(schemas)s)
    UNION ALL
    SELECT 'routine ' || n.nspname || '.' || p.proname || '('
           || pg_catalog.pg_get_function_identity_arguments(p.oid) || ')',
           pg_catalog.aclexplode(p.proacl)
    FROM pg_catalog.pg_proc p
    JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = ANY(%(schemas)s)
    UNION ALL
    SELECT 'schema ' || n.nspname, pg_catalog.aclexplode(n.nspacl)
    FROM pg_catalog.pg_namespace n
    WHERE n.nspname = ANY(%(schemas)s)
)
SELECT object, pg_catalog.pg_get_userbyid((item).grantor)::text,
       CASE WHEN (item).grantee = 0 THEN NULL
            ELSE pg_catalog.pg_get_userbyid((item).grantee)::text END,
       (item).privilege_type, (item).is_grantable
FROM acls
ORDER BY 1, 2, 3, 4
"""


def _refuse_other_grantors(connection: Connection, manifest: PrivilegeManifest) -> None:
    """``privilege_drift`` for each ACL entry the owner's revokes cannot
    remove without touching another role: a grant to a manifest role or
    PUBLIC whose grantor is not the owner, and a grant a manifest role made
    (it passed a privilege on, so a RESTRICT revoke from it fails). The
    detail names object, privilege, grantee and grantor, for a DBA to
    remove; nothing is revoked from the grantor here."""
    restricted = {
        None if role == PUBLIC else role
        for role in manifest.roles
        if role != manifest.owner
    }
    found = [
        f"{grantee or PUBLIC} holds {privilege}{GRANT_OPTION if option else ''} "
        f"on {target} from {grantor}"
        for target, grantor, grantee, privilege, option in connection.execute(
            _ACL_ENTRIES, {"schemas": list(SCHEMAS)}
        ).fetchall()
        if grantor != manifest.owner
        and (grantee in restricted or grantor in restricted)
    ]
    if found:
        raise PgPrivilegeError("privilege_drift", "; ".join(found[:5]))


# Each membership that lets a role act as another: one whose member is a
# manifest role, or whose group is one and whose member is not a superuser
# (a superuser can become any role regardless).
_MEMBERSHIPS = """
SELECT pg_catalog.pg_get_userbyid(m.member)::text,
       pg_catalog.pg_get_userbyid(m.roleid)::text,
       m.admin_option, m.inherit_option, m.set_option
FROM pg_catalog.pg_auth_members m
JOIN pg_catalog.pg_roles member ON member.oid = m.member
JOIN pg_catalog.pg_roles grp ON grp.oid = m.roleid
WHERE member.rolname = ANY(%(roles)s)
   OR (grp.rolname = ANY(%(roles)s) AND NOT member.rolsuper)
ORDER BY 1, 2
"""


def check_memberships(connection: Connection, roles: Iterable[str]) -> None:
    """Refuses, with ``privilege_drift``, any membership ``_MEMBERSHIPS``
    finds for ``roles`` (in ``apply_privileges``, the manifest's three),
    naming member, group and the membership's options. The privilege
    comparison cannot see a membership with INHERIT FALSE, whose SET option
    still lets the member ``SET ROLE`` to the group."""
    rows = connection.execute(_MEMBERSHIPS, {"roles": sorted(roles)}).fetchall()
    if rows:
        raise PgPrivilegeError(
            "privilege_drift",
            "; ".join(
                f"{member} is a member of {group} (admin {admin}, inherit "
                f"{inherit}, set {set_option})"
                for member, group, admin, inherit, set_option in rows[:5]
            ),
        )


def _check_applied(
    connection: Connection, expected: Mapping[str, frozenset[Privilege]]
) -> None:
    """What each manifest role and PUBLIC can do on the objects, after the
    grants, equals the manifest. Database privileges are provisioning's,
    not this function's, and are left out."""
    differences: list[str] = []
    for role, wanted in sorted(expected.items()):
        held = {p for p in effective_privileges(connection, role) if p[0] != DATABASE}
        wanted = frozenset(p for p in wanted if p[0] != DATABASE)
        differences += [f"{role} holds {p}" for p in sorted(held - wanted)]
        differences += [f"{role} lacks {p}" for p in sorted(wanted - held)]
    if differences:
        raise PgPrivilegeError("privilege_drift", "; ".join(differences[:5]))


def object_privilege_statements(manifest: PrivilegeManifest) -> sql.Composed:
    """Everything ``apply_privileges`` sends, as one text: every grant the
    owner made on an object of the two schemas to a role the manifest
    restricts is revoked, RESTRICT (a table's column grants go with its
    table's), the owner's own are restored, and the manifest's are
    granted."""
    schemas = sql.SQL(", ").join(map(sql.Identifier, SCHEMAS))
    restricted = sql.SQL(", ").join(
        sql.SQL(PUBLIC) if role == PUBLIC else sql.Identifier(role)
        for role in sorted(manifest.roles)
        if role != manifest.owner
    )
    owner = sql.Identifier(manifest.owner)
    statements: list[sql.Composable] = []
    for on in ("ALL TABLES", "ALL SEQUENCES", "ALL ROUTINES"):
        statements.append(
            sql.SQL("REVOKE ALL ON {} IN SCHEMA {} FROM {}").format(
                sql.SQL(on), schemas, restricted
            )
        )
        statements.append(
            sql.SQL("GRANT ALL ON {} IN SCHEMA {} TO {}").format(
                sql.SQL(on), schemas, owner
            )
        )
    statements.append(
        sql.SQL("REVOKE ALL ON SCHEMA {} FROM {}").format(schemas, restricted)
    )
    statements.append(sql.SQL("GRANT ALL ON SCHEMA {} TO {}").format(schemas, owner))
    for role, grants in sorted(manifest.roles.items()):
        if role == manifest.owner:
            continue
        grantee = sql.SQL(PUBLIC) if role == PUBLIC else sql.Identifier(role)
        for kind, keyword in (
            ("schemas", "SCHEMA"),
            ("tables", "TABLE"),
            ("sequences", "SEQUENCE"),
            ("functions", "FUNCTION"),
        ):
            for name, grant in sorted(getattr(grants, kind).items()):
                target = _target(kind, name)
                if grant.privileges:
                    statements.append(
                        sql.SQL("GRANT {} ON {} {} TO {}").format(
                            sql.SQL(", ").join(map(sql.SQL, sorted(grant.privileges))),
                            sql.SQL(keyword),
                            target,
                            grantee,
                        )
                    )
                for privilege, columns in sorted(grant.columns.items()):
                    statements.append(
                        sql.SQL("GRANT {} ({}) ON TABLE {} TO {}").format(
                            sql.SQL(privilege),
                            sql.SQL(", ").join(map(sql.Identifier, sorted(columns))),
                            target,
                            grantee,
                        )
                    )
    return sql.SQL("; ").join(statements)


def _target(kind: str, name: str) -> sql.Composable:
    if kind == "schemas":
        return sql.Identifier(name)
    if kind == "functions":
        match = _FUNCTION.fullmatch(name)
        assert match is not None
        arguments = [a for a in match[3].split(", ") if a]
        return sql.SQL("{}.{}({})").format(
            sql.Identifier(match[1]),
            sql.Identifier(match[2]),
            sql.SQL(", ").join(map(sql.SQL, arguments)),
        )
    match = _RELATION.fullmatch(name)
    assert match is not None
    return sql.Identifier(match[1], match[2])


def _one(connection: Connection, query: str, parameters: Any) -> Any:
    row = connection.execute(query, parameters).fetchone()
    assert row is not None
    return row


# --- Reading privileges back ---------------------------------------------------------

_OBJECTS = """
SELECT 'schema', n.nspname::text, NULL::text
FROM pg_catalog.pg_namespace n WHERE n.nspname = ANY(%(schemas)s)
UNION ALL
SELECT CASE WHEN c.relkind = 'S' THEN 'sequence' ELSE 'table' END,
       n.nspname || '.' || c.relname, NULL
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(%(schemas)s) AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
UNION ALL
SELECT 'column', n.nspname || '.' || c.relname, a.attname::text
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(%(schemas)s) AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND a.attnum > 0 AND NOT a.attisdropped
UNION ALL
SELECT 'function', n.nspname || '.' || p.proname || '('
       || pg_catalog.oidvectortypes(p.proargtypes) || ')', NULL
FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = ANY(%(schemas)s)
"""

# Each object is named by OID to the has_* function: a name would be parsed
# through the search path.
_EFFECTIVE = """
SELECT 'database', 'database', p
FROM unnest(%(database)s::text[]) p
WHERE pg_catalog.has_database_privilege(
    %(role)s, pg_catalog.current_database(), p)
UNION ALL
SELECT 'schema', n.nspname::text, p
FROM pg_catalog.pg_namespace n, unnest(%(schema)s::text[]) p
WHERE n.nspname = ANY(%(schemas)s)
  AND pg_catalog.has_schema_privilege(%(role)s, n.oid, p)
UNION ALL
SELECT 'table', n.nspname || '.' || c.relname, p
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace,
     unnest(%(table)s::text[]) p
WHERE n.nspname = ANY(%(schemas)s) AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND pg_catalog.has_table_privilege(%(role)s, c.oid, p)
UNION ALL
SELECT 'column', n.nspname || '.' || c.relname || '(' || a.attname || ')', p
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace,
     unnest(%(column)s::text[]) p
WHERE n.nspname = ANY(%(schemas)s) AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND a.attnum > 0 AND NOT a.attisdropped
  AND pg_catalog.has_column_privilege(%(role)s, c.oid, a.attnum, p)
UNION ALL
SELECT 'sequence', n.nspname || '.' || c.relname, p
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace,
     unnest(%(sequence)s::text[]) p
WHERE n.nspname = ANY(%(schemas)s) AND c.relkind = 'S'
  AND pg_catalog.has_sequence_privilege(%(role)s, c.oid, p)
UNION ALL
SELECT 'function', n.nspname || '.' || f.proname || '('
       || pg_catalog.oidvectortypes(f.proargtypes) || ')', p
FROM pg_catalog.pg_proc f
JOIN pg_catalog.pg_namespace n ON n.oid = f.pronamespace,
     unnest(%(function)s::text[]) p
WHERE n.nspname = ANY(%(schemas)s)
  AND pg_catalog.has_function_privilege(%(role)s, f.oid, p)
UNION ALL
SELECT 'parameter', s, p
FROM unnest(%(parameters)s::text[]) s, unnest(%(parameter)s::text[]) p
WHERE pg_catalog.has_parameter_privilege(%(role)s, s, p)
"""


GRANT_OPTION = " WITH GRANT OPTION"


def _with_options(privileges: Iterable[str]) -> list[str]:
    listed = list(privileges)
    return [*listed, *(p + GRANT_OPTION for p in listed)]


def session_may_insert(login: PgLogin, table: str) -> bool:
    """Whether ``login``'s role may INSERT into ``table`` (schema-qualified),
    asked on a connection of its own with the path pinned: the probe an
    offline command makes before it spends anything on a write the role
    may not make (``cairn derive-descriptors``, whose grant reaches an
    existing database only through ``cairn store migrate``). A failure to
    connect or ask is ``privilege_check_failed``."""
    if not re.fullmatch(r"(?:cairn|cairn_index)\.[a-z_][a-z0-9_]{0,62}", table):
        raise ValueError("a Cairn table, schema-qualified")
    with pg_migration.connect(
        login, PgPrivilegeError, "privilege_check_failed"
    ) as connection:
        try:
            connection.execute("SET search_path = pg_catalog, pg_temp")
            row = connection.execute(
                "SELECT pg_catalog.has_table_privilege(current_user, "
                "%s::pg_catalog.text, 'INSERT')",
                (table,),
            ).fetchone()
        except psycopg.Error as error:
            raise PgPrivilegeError(
                "privilege_check_failed", type(error).__name__
            ) from None
    return row is not None and row[0] is True


def effective_privileges(connection: Connection, role: str) -> frozenset[Privilege]:
    """Everything ``role`` (or ``PUBLIC``) can do on this database and on
    every object of the two schemas, for every privilege type, as the
    server answers it, and every one it holds WITH GRANT OPTION, written
    ``"<privilege> WITH GRANT OPTION"``: the manifest grants no option, so
    any the server reports is extra."""
    rows = connection.execute(
        _EFFECTIVE,
        {
            "role": "public" if role == PUBLIC else role,
            "schemas": list(SCHEMAS),
            "database": _with_options(DATABASE_PRIVILEGES),
            "schema": _with_options(SCHEMA_PRIVILEGES),
            "table": _with_options(TABLE_PRIVILEGES),
            "column": _with_options(COLUMN_PRIVILEGES),
            "sequence": _with_options(SEQUENCE_PRIVILEGES),
            "function": _with_options(FUNCTION_PRIVILEGES),
            "parameters": list(PARAMETERS),
            "parameter": _with_options(PARAMETER_PRIVILEGES),
        },
    ).fetchall()
    return frozenset((row[0], row[1], row[2]) for row in rows)


def expected_privileges(
    connection: Connection, manifest: PrivilegeManifest, role: str
) -> frozenset[Privilege]:
    """What ``effective_privileges`` must answer for ``role`` by the
    manifest, over the objects this database holds. A role the manifest
    does not name holds only what ``PUBLIC`` holds. A column holds its
    table's privileges of the column kinds as well as its own grants, as
    ``has_column_privilege`` answers; the owner holds every privilege on
    every object."""
    objects = [
        (kind, name, column)
        for kind, name, column in connection.execute(
            _OBJECTS, {"schemas": list(SCHEMAS)}
        ).fetchall()
    ]
    present = {(kind, name) for kind, name, _ in objects}
    columns = {(name, column) for kind, name, column in objects if kind == "column"}
    for grants in manifest.roles.values():
        for kind, listed in (
            ("schema", grants.schemas),
            ("table", grants.tables),
            ("sequence", grants.sequences),
            ("function", grants.functions),
        ):
            missing = {(kind, name) for name in listed} - present
            if missing:
                raise PgPrivilegeError("privilege_object_missing", min(missing)[1])
        for table, grant in grants.tables.items():
            for named in grant.columns.values():
                absent = {(table, column) for column in named} - columns
                if absent:
                    table_name, column = min(absent)
                    raise PgPrivilegeError(
                        "privilege_object_missing", f"{table_name}({column})"
                    )
    held = _held(manifest.roles[PUBLIC], objects)
    if role in manifest.roles and role != PUBLIC:
        held |= _held(manifest.roles[role], objects)
    return frozenset(held)


_EVERY = {
    "schema": SCHEMA_PRIVILEGES,
    "table": TABLE_PRIVILEGES,
    "column": COLUMN_PRIVILEGES,
    "sequence": SEQUENCE_PRIVILEGES,
    "function": FUNCTION_PRIVILEGES,
}


def _held(
    grants: RoleGrants, objects: list[tuple[str, str, str | None]]
) -> set[Privilege]:
    held: set[Privilege] = {(DATABASE, DATABASE, p) for p in grants.database}
    by_kind = {
        "schema": grants.schemas,
        "table": grants.tables,
        "sequence": grants.sequences,
        "function": grants.functions,
    }
    for kind, name, column in objects:
        target = name if column is None else f"{name}({column})"
        if grants.owns_objects:
            # An owner holds every privilege with its grant option.
            held |= {(kind, target, p) for p in _with_options(_EVERY[kind])}
            continue
        if column is not None:
            table = grants.tables.get(name)
            if table is None:
                continue
            for privilege in COLUMN_PRIVILEGES:
                if privilege in table.privileges or column in table.columns.get(
                    privilege, frozenset()
                ):
                    held.add((kind, target, privilege))
            continue
        grant = by_kind[kind].get(name)
        if grant is not None:
            held |= {(kind, target, p) for p in grant.privileges}
    return held
