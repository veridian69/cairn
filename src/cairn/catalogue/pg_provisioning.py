"""PostgreSQL provisioning for owned and team databases.

The first migration of an empty, unbound team database binds it to the config's instance.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import struct
import sys
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from traceback import clear_frames
from typing import Any, Final
from uuid import UUID

import psycopg
from psycopg import sql
from pydantic import ValidationError

from cairn.catalogue import pg_secrets
from cairn.catalogue.migration_common import Created, Current, Migrated
from cairn.catalogue.pg_definition import SCHEMAS
from cairn.catalogue.pg_migration import (
    _OTHERS_CHANGE,
    _RUN_AGAIN,
    EXTENSION_STATE,
    EXTENSION_VERSION,
    LEASE_KEY,
    MIGRATION_SESSION_PINS,
    PgLogin,
    PgMigrationError,
    Roles,
    Secret,
    connect,
    migrate_catalogue,
    pin_migration_transaction,
    sound_extension,
    valid_extension_schema,
)
from cairn.catalogue.pg_privileges import (
    DATABASE_PRIVILEGES,
    PUBLIC,
    ROLE_COLUMNS,
    PgPrivilegeError,
    _with_options,
    apply_privileges,
    check_memberships,
    create_manifest_roles,
    database_privilege_statements,
    load_privilege_manifest,
)
from cairn.catalogue.pg_secrets import ProvisionError
from cairn.catalogue.pg_startup import (
    _PRESENT,
    conflicting_role_defaults,
    default_privileges_present,
)
from cairn.runtime.config import ConfigError, StoreConfig
from cairn.runtime.lease import LeaseError
from cairn.runtime.ownership import build_login, password_text

MAINTENANCE_DB: Final = "postgres"
EXTENSION: Final = "vector"
EXTENSION_SCHEMA: Final = "public"
_SCHEMA_NAME_HINT: Final = (
    "--vector-schema takes a lower-case name of up to 63 letters, digits and "
    "underscores that does not start with a digit or pg_ and is not cairn, "
    "cairn_index or information_schema."
)
_SCHEMA_ELSEWHERE_HINT: Final = (
    "This database already has the vector extension in another schema than "
    "--vector-schema names (public by default)."
)


class PgProvisionError(ProvisionError):
    """A closed code with optional, validated grant identifiers for the CLI."""

    def __init__(
        self,
        code: str,
        exit_code: int = 4,
        *,
        missing_usage: tuple[str, str] | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(code, exit_code)
        self.missing_usage = missing_usage
        # Remedy text, ours or the runner's: fixed, or for catalogue_schema_ahead
        # built from two version numbers. Never a server message.
        self.hint = hint


def _closed_errors[**P, T](operation: Callable[P, T]) -> Callable[P, T]:
    @wraps(operation)
    def run(*args: P.args, **kwargs: P.kwargs) -> T:
        ambient = sys.exception()
        try:
            return operation(*args, **kwargs)
        except (Exception, KeyboardInterrupt, SystemExit, GeneratorExit) as error:
            failure = _provisioning_failure(error)
            # The driver can retain a traceback after the operation unwinds.
            pending: list[BaseException] = [error]
            seen = {id(ambient)}
            while pending:
                original = pending.pop()
                if id(original) in seen:
                    continue
                seen.add(id(original))
                if original.__traceback__ is not None:
                    clear_frames(original.__traceback__)
                pending.extend(
                    e
                    for e in (original.__cause__, original.__context__)
                    if e is not None
                )
                if isinstance(original, BaseExceptionGroup):
                    pending.extend(original.exceptions)
            del original
        finally:
            del args, kwargs, ambient
        try:
            raise failure
        except BaseException:
            # A caller can invoke provisioning from its own error handler.
            failure.__context__ = None
            raise

    return run


def _provisioning_failure(error: BaseException) -> BaseException:
    if isinstance(error, PgProvisionError):
        return PgProvisionError(
            error.code,
            error.exit_code,
            missing_usage=error.missing_usage,
            hint=error.hint,
        )
    if isinstance(error, ProvisionError):
        return PgProvisionError(error.code, error.exit_code)
    if isinstance(error, (PgMigrationError, PgPrivilegeError)):
        status = (
            3 if error.code.endswith(("_connection_failed", "_outcome_unknown")) else 4
        )
        hint = None
        if isinstance(error, PgMigrationError):
            if error.code == "catalogue_schema_ahead":
                hint = error.detail
            elif (
                error.code == "migration_leaves_schemas"
                and error.detail in _OTHERS_CHANGE
            ):
                hint = _RUN_AGAIN
        return PgProvisionError(error.code, status, hint=hint)
    if isinstance(error, (ConfigError, LeaseError)):
        return PgProvisionError(error.code, 3)
    if isinstance(error, ValidationError):
        return PgProvisionError("invalid_arguments", 2)
    if isinstance(error, OSError):
        return PgProvisionError("filesystem_error", 3)
    if isinstance(error, KeyboardInterrupt):
        return PgProvisionError("provisioning_interrupted", 3)
    if isinstance(error, SystemExit):
        code = error.code
        return SystemExit(code if code is None or type(code) is int else 1)
    if isinstance(error, GeneratorExit):
        return GeneratorExit()
    return PgProvisionError("provisioning_failed", 3)


def _one(connection: Any, query: Any, parameters: Any = None) -> tuple[Any, ...]:
    row = connection.execute(query, parameters).fetchone()
    if row is None:
        raise ProvisionError("server_answer_invalid", 3)
    return tuple(row)


# --- The checks --------------------------------------------------------------------

_SERVER_SETTINGS: Final = (
    "SELECT pg_catalog.current_setting('fsync'), "
    "pg_catalog.current_setting('full_page_writes'), "
    "pg_catalog.current_setting('synchronous_commit'), "
    "pg_catalog.current_setting('password_encryption')"
)
_SERVER_POSTURE: Final = (
    "SELECT pg_catalog.current_setting('ssl'), "
    "pg_catalog.current_setting('ssl_min_protocol_version'), "
    "pg_catalog.current_setting('hba_file'), "
    "pg_catalog.current_setting('shared_preload_libraries'), "
    "pg_catalog.current_setting('session_preload_libraries'), "
    "pg_catalog.current_setting('local_preload_libraries')"
)
# The HBA file as the server reads it now, rule by rule: it must be exactly
# the repository's two rules. PostgreSQL 17 does not expose the rules it
# LOADED: ``_HBA_LOADED`` shows that they are the file's.
_HBA_RULES: Final = (
    "SELECT type, database::text, user_name::text, address, netmask, "
    "auth_method, options::text, error "
    "FROM pg_catalog.pg_hba_file_rules ORDER BY rule_number"
)
HBA_RULES: Final = (
    ("local", "{all}", "{all}", None, None, "scram-sha-256", None, None),
    ("hostssl", "{all}", "{all}", "all", None, "scram-sha-256", None, None),
)
# Whether the file's text, without comments, is the two rules and nothing
# else: an include or an "@" list could take a rule from another file, which
# could change without a trace in this one's time.
_HBA_WHOLE: Final = (
    "SELECT pg_catalog.regexp_replace("
    "pg_catalog.pg_read_file(pg_catalog.current_setting('hba_file')), "
    "'#[^\\n]*', '', 'g') ~ "
    "'^\\s*local[ \\t]+all[ \\t]+all[ \\t]+scram-sha-256[ \\t]*\\n"
    "\\s*hostssl[ \\t]+all[ \\t]+all[ \\t]+all[ \\t]+scram-sha-256\\s*$'"
)
# Whether the file is unchanged since before the last load the server
# records, so that every load since then read what is in the file now. Any
# write sets the inode's change time, which pg_stat_file cuts to the second,
# hence the added one. Asked after ``_HBA_RULES``: the other way round, a file
# corrected between the two would pass.
_HBA_LOADED: Final = (
    "SELECT change + interval '1 second' <= pg_catalog.pg_conf_load_time() "
    "FROM pg_catalog.pg_stat_file(pg_catalog.current_setting('hba_file'))"
)
_SYSTEM_IDENTIFIER: Final = (
    "SELECT system_identifier::text FROM pg_catalog.pg_control_system()"
)
_ROLE_STATE: Final = (
    "SELECT rolname::text, "
    + ", ".join(ROLE_COLUMNS)
    + " FROM pg_catalog.pg_roles WHERE rolname = ANY(%s) ORDER BY 1"
)
_ROLE_DEFAULTS: Final = (
    "SELECT pg_catalog.count(*) FROM pg_catalog.pg_db_role_setting s "
    "WHERE s.setrole = 0 OR s.setrole IN "
    "(SELECT oid FROM pg_catalog.pg_roles WHERE rolname = ANY(%s))"
)
_DATABASE_OID: Final = (
    "SELECT oid::bigint FROM pg_catalog.pg_database WHERE datname = %s"
)
_DATABASE_STATE: Final = (
    "SELECT pg_catalog.pg_encoding_to_char(d.encoding)::text, d.datcollate::text, "
    "d.datctype::text, d.datlocprovider::text, "
    "pg_catalog.pg_get_userbyid(d.datdba)::text, "
    "(SELECT pg_catalog.count(*) FROM pg_catalog.pg_db_role_setting s "
    " WHERE s.setdatabase = d.oid) "
    "FROM pg_catalog.pg_database d WHERE d.datname = %s"
)
_CURRENT_OID: Final = (
    "SELECT oid::bigint FROM pg_catalog.pg_database "
    "WHERE datname = pg_catalog.current_database()"
)
_DEFAULT_DATABASE_ACL: Final = (
    "SELECT datacl IS NULL FROM pg_catalog.pg_database "
    "WHERE datname = pg_catalog.current_database()"
)
_CATALOGUE_INSTANCE: Final = "SELECT instance_id::text FROM cairn.catalogue_metadata"
_HAS_CATALOGUE: Final = (
    "SELECT pg_catalog.to_regclass('cairn.catalogue_metadata') IS NOT NULL"
)
_DEFAULT_ACL: Final = "SELECT pg_catalog.count(*) FROM pg_catalog.pg_default_acl"
_INSTALLER_DEFAULT_ACL: Final = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_default_acl "
    "WHERE defaclrole = (SELECT oid FROM pg_catalog.pg_roles "
    "WHERE rolname = current_user) AND defaclobjtype IN ('f', 'T') "
    "AND (defaclnamespace = 0 OR "
    "defaclnamespace = (SELECT oid FROM pg_catalog.pg_namespace WHERE nspname = %s)))"
)
_EXTENSION_MEMBER_ACL: Final = """
SELECT EXISTS (
    SELECT 1
    FROM pg_catalog.pg_extension e
    JOIN pg_catalog.pg_depend d
      ON d.refclassid = 'pg_catalog.pg_extension'::regclass
     AND d.refobjid = e.oid AND d.deptype = 'e'
    LEFT JOIN pg_catalog.pg_proc p
      ON d.classid = 'pg_catalog.pg_proc'::regclass AND p.oid = d.objid
    LEFT JOIN pg_catalog.pg_type t
      ON d.classid = 'pg_catalog.pg_type'::regclass AND t.oid = d.objid
    WHERE e.extname = %s
      AND (p.proacl <> pg_catalog.acldefault('f', p.proowner)
        OR t.typacl <> pg_catalog.acldefault('T', t.typowner))
)
"""
_PUBLIC_CREATE: Final = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace n, "
    "pg_catalog.unnest(%s::text[]) AS r WHERE n.nspname = 'public' "
    "AND pg_catalog.has_schema_privilege(r, n.oid, 'CREATE'))"
)
_EXTENSION_STATE: Final = (
    "SELECT e.extversion::text, n.nspname::text, "
    "pg_catalog.pg_get_userbyid(e.extowner)::text "
    "FROM pg_catalog.pg_extension e "
    "JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace "
    "WHERE e.extname = %s"
)
_SCHEMA_EXISTS: Final = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = %s)"
)
# Whether only its owner can create in a schema, and that owner is the
# installer or, as ``public`` has it, pg_database_owner.
_SCHEMA_IS_OURS: Final = (
    "SELECT pg_catalog.pg_get_userbyid(n.nspowner) "
    "IN (current_user, 'pg_database_owner') AND NOT EXISTS (SELECT 1 FROM pg_catalog.aclexplode("
    "coalesce(n.nspacl, pg_catalog.acldefault('n', n.nspowner))) a "
    "WHERE a.privilege_type = 'CREATE' AND a.grantee <> n.nspowner) "
    "FROM pg_catalog.pg_namespace n WHERE n.nspname = %s"
)
# Objects attached to a schema member need no separate namespace dependency.
_SCHEMA_HAS_OBJECTS: Final = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d "
    "JOIN pg_catalog.pg_namespace n ON n.oid = d.refobjid "
    "WHERE d.refclassid = 'pg_catalog.pg_namespace'::pg_catalog.regclass "
    "AND n.nspname = %s)"
)
# The same without default privileges, which ``_INSTALLER_DEFAULT_ACL`` judges.
_SCHEMA_HAS_OTHERS: Final = (
    _SCHEMA_HAS_OBJECTS.removesuffix(")")
    + " AND d.classid <> 'pg_catalog.pg_default_acl'::pg_catalog.regclass)"
)


def check_posture(
    connection: Any, *, hba_file: str | None = None, writing: bool = True
) -> None:
    """The server posture provisioning relies on, each a closed refusal: the
    durability settings and SCRAM; TLS on, at least TLS 1.2; the
    rig's two HBA rules, in the file and loaded, when it supplies its file path;
    no preloaded library, which could see a CREATE ROLE's text whatever the log
    settings say.

    Without ``writing``, for a connection that will create nothing, only
    ``fsync`` and ``full_page_writes``, which start-up refuses too and no
    role or database setting can change. The rest protects the writes, and
    start-up tolerates it or judges it for the application role."""
    settings = _one(connection, _SERVER_SETTINGS)
    if settings[:2] != ("on", "on"):
        raise ProvisionError("server_settings_invalid")
    if not writing:
        return
    if settings[2:] != ("on", "scram-sha-256"):
        raise ProvisionError("server_settings_invalid")
    ssl, minimum, hba, shared, session, local = _one(connection, _SERVER_POSTURE)
    if ssl != "on":
        raise ProvisionError("server_ssl_off")
    if minimum not in {"TLSv1.2", "TLSv1.3"}:
        raise ProvisionError("server_tls_minimum_invalid")
    if hba_file is not None:
        if hba != hba_file:
            raise ProvisionError("server_hba_file_invalid")
        rules = tuple(tuple(row) for row in connection.execute(_HBA_RULES).fetchall())
        if rules != HBA_RULES or _one(connection, _HBA_WHOLE) != (True,):
            raise ProvisionError("server_hba_rule_invalid")
        if _one(connection, _HBA_LOADED) != (True,):
            raise ProvisionError("server_hba_rules_stale")
    if (shared, session, local) != ("", "", ""):
        raise ProvisionError("server_preload_libraries")


def system_identifier(connection: Any) -> str:
    identifier: str = _one(connection, _SYSTEM_IDENTIFIER)[0]
    return identifier


def probe_plain_tcp(login: PgLogin) -> None:
    """Require the server to reject a plaintext PostgreSQL startup by SQLSTATE.

    libpq exposes only human-readable diagnostics for a failed startup.
    Read the first protocol response directly, without sending a password.
    """
    parameters = dict(login.parameters)
    startup = f"user\0{login.user}\0database\0{login.dbname}\0\0".encode()
    try:
        with (
            socket.create_connection(
                (parameters.get("hostaddr") or login.host, login.port),
                timeout=int(parameters.get("connect_timeout", "5")),
            ) as client,
            client.makefile("rb") as response,
        ):
            client.sendall(struct.pack("!II", 8 + len(startup), 196608) + startup)
            header = response.read(5)
            if len(header) == 5:
                kind, size = struct.unpack("!cI", header)
                if kind == b"R" and size >= 8:
                    raise ProvisionError("server_accepts_plain_tcp")
                if kind == b"E" and 4 < size <= 65536:
                    body = response.read(size - 4)
                    if len(body) == size - 4 and b"C28000" in body.split(b"\0"):
                        return
    except OSError:
        raise ProvisionError("server_probe_failed", 3) from None
    raise ProvisionError("server_probe_failed", 3)


def check_role_state(
    connection: Any, roles: Roles, *, strict_defaults: bool = True
) -> list[str]:
    """Return existing manifest roles after checking attributes, memberships
    and, in strict mode, defaults for the manifest roles or all roles."""
    names = sorted((roles.owner, roles.app, roles.backup))
    rows = connection.execute(_ROLE_STATE, (names,)).fetchall()
    expected = tuple(ROLE_COLUMNS.values())
    for row in rows:
        if tuple(row[1:]) != expected:
            raise ProvisionError("role_attributes_invalid")
    try:
        check_memberships(connection, names)
    except PgPrivilegeError:
        raise ProvisionError("role_membership_invalid") from None
    if strict_defaults and _one(connection, _ROLE_DEFAULTS, (names,))[0] != 0:
        raise ProvisionError("role_defaults_present")
    return [row[0] for row in rows]


def check_logins(login: Callable[[str], PgLogin], existing: list[str]) -> None:
    for role in existing:
        with connect(
            login(role),
            lambda code, detail: ProvisionError(code),
            "credential_mismatch",
        ) as probe:
            if _one(probe, "SELECT session_user::text") != (role,):
                raise ProvisionError("credential_mismatch")


def check_database(
    connection: Any, database: str, *, strict_defaults: bool = True
) -> None:
    encoding, collate, ctype, provider, owner, defaults = _one(
        connection, _DATABASE_STATE, (database,)
    )
    if encoding != "UTF8":
        raise ProvisionError("database_encoding_invalid")
    if (collate, ctype, provider) != ("C", "C", "c"):
        raise ProvisionError("database_locale_invalid")
    if owner != pg_secrets.SUPERUSER:
        raise ProvisionError("database_owner_invalid")
    if strict_defaults and defaults != 0:
        raise ProvisionError("database_defaults_present")


def database_oid(connection: Any, database: str) -> int | None:
    row = connection.execute(_DATABASE_OID, (database,)).fetchone()
    return None if row is None else int(row[0])


def check_public_create(connection: Any, roles: list[str]) -> None:
    if _one(connection, _PUBLIC_CREATE, (["public", *roles],))[0] is not False:
        raise ProvisionError("public_create_granted")


def _check_defaults(
    connection: Any, roles: Roles, *, strict_defaults: bool = False
) -> None:
    if strict_defaults:
        if _one(connection, _DEFAULT_ACL)[0] != 0:
            raise ProvisionError("default_privileges_present")
    elif default_privileges_present(connection, roles):
        raise ProvisionError("default_privileges_present")
    elif conflicting_role_defaults(connection, roles.app):
        raise ProvisionError("role_defaults_present")


def check_catalogue_instance(connection: Any, instance_id: UUID) -> None:
    """On a database holding the catalogue: its instance is ``instance_id``."""
    if _one(connection, _HAS_CATALOGUE)[0] is not True:
        return
    rows = connection.execute(_CATALOGUE_INSTANCE).fetchall()
    if rows and [row[0] for row in rows] != [str(instance_id)]:
        raise ProvisionError("instance_mismatch")


def check_no_catalogue(connection: Any) -> None:
    """Neither of Cairn's schemas exists: the test a restore target must pass."""
    if _one(connection, _PRESENT, {"schemas": list(SCHEMAS)}) != (0,):
        raise ProvisionError("target_not_empty")


def check_write_target(
    connection: Any,
    marker: dict[str, Any],
    instance_id: UUID,
    hba_file: str | None,
    *,
    empty: bool = False,
    writing: bool = True,
) -> None:
    """Called in the write transaction, on its own connection, under
    the lease key and before any mutable statement: everything the writes
    rely on, read again where they happen (``writing`` false: there will be
    none, ``check_posture``). The checks made earlier, on other
    connections, are fast refusals only."""
    check_posture(connection, hba_file=hba_file, writing=writing)
    if system_identifier(connection) != marker["system_identifier"]:
        raise ProvisionError("marker_server_mismatch")
    if _one(connection, _CURRENT_OID)[0] != marker["oid"]:
        raise ProvisionError("database_identity_mismatch")
    if empty:
        check_no_catalogue(connection)
    check_catalogue_instance(connection, instance_id)


# --- The phases --------------------------------------------------------------------


def create_database(connection: Any, database: str, oid: int) -> None:
    try:
        connection.execute(
            sql.SQL(
                "CREATE DATABASE {} OID {} TEMPLATE template0 ENCODING 'UTF8' "
                "LOCALE_PROVIDER libc LC_COLLATE 'C' LC_CTYPE 'C'"
            ).format(sql.Identifier(database), sql.Literal(oid))
        )
    except psycopg.errors.DuplicateObject:
        raise ProvisionError("database_oid_in_use") from None


def provision_database(
    connection: Any,
    roles: Roles,
    database: str,
    marker: dict[str, Any],
    instance_id: UUID,
    password: Callable[[str], bytes],
    *,
    hba_file: str | None = None,
    empty: bool = False,
    extension_schema: str = EXTENSION_SCHEMA,
) -> list[str]:
    """Phase 3, on a connection to ``database``, in one transaction that
    takes the lease key first and then, before any mutable statement,
    re-checks everything the writes rely on (``check_write_target``), with
    ``empty`` also that neither Cairn schema exists. pgvector goes into
    ``extension_schema``, made here with the roles' USAGE if it is missing.
    What it created."""
    created: list[str] = []
    with connection.transaction():
        # Read Committed whatever the role's default, as the migration
        # runner does: the re-checks made after the lease key is taken
        # must see what a holder before us committed.
        connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        connection.execute("SET LOCAL search_path = pg_catalog, pg_temp")
        connection.execute("SET LOCAL jit = off")
        if not _one(
            connection, "SELECT pg_catalog.pg_try_advisory_xact_lock(%s, %s)", LEASE_KEY
        )[0]:
            raise ProvisionError("catalogue_in_use")
        found = [
            tuple(row) for row in connection.execute(_EXTENSION_STATE, (EXTENSION,))
        ]
        # CREATE DATABASE commits alone. Its pending setup has no vector,
        # an untouched database ACL and an empty public schema.
        rig = hba_file is not None
        initialise_acl = rig or (
            not found and _one(connection, _DEFAULT_DATABASE_ACL)[0]
        )
        # The extension commits with the roles and the grants. Where it is
        # present, nothing is created below: a missing role or grant is
        # refused. The rig completes what is missing.
        writing = rig or not found
        check_write_target(
            connection,
            marker,
            instance_id,
            hba_file,
            empty=empty,
            writing=writing,
        )
        existing = check_role_state(connection, roles, strict_defaults=initialise_acl)
        check_database(connection, database, strict_defaults=initialise_acl)
        _check_defaults(connection, roles, strict_defaults=initialise_acl)
        check_public_create(connection, existing)
        expected = [(EXTENSION_VERSION, extension_schema, pg_secrets.SUPERUSER)]
        if found and found != expected:
            elsewhere = found[0][1] != extension_schema
            raise PgProvisionError(
                "extension_invalid", hint=_SCHEMA_ELSEWHERE_HINT if elsewhere else None
            )
        schema_exists = _one(connection, _SCHEMA_EXISTS, (extension_schema,))[0]
        names = [roles.owner, roles.app, roles.backup]
        if not rig:
            if initialise_acl:
                if _one(connection, _SCHEMA_HAS_OBJECTS, (EXTENSION_SCHEMA,))[0]:
                    raise ProvisionError("extension_invalid")
            else:
                if len(existing) != len(names):
                    raise ProvisionError("role_attributes_invalid")
                _check_database_access(connection)
            if schema_exists:
                _check_extension_access(connection, extension_schema, names, existing)
        # Extension objects take the installer's defaults, including on a
        # database whose grants were already set up.
        if (
            not found
            and _one(connection, _INSTALLER_DEFAULT_ACL, (extension_schema,))[0]
        ):
            raise ProvisionError("default_privileges_present")
        # It reads the roles again: a role gone since the check above must
        # not be created under a posture that was not judged for it.
        if writing:
            created += create_manifest_roles(connection, password)
        present = check_role_state(connection, roles, strict_defaults=initialise_acl)
        if len(present) != len(names):
            raise ProvisionError("role_attributes_invalid")
        check_public_create(connection, names)
        if not schema_exists:
            schema_name = sql.Identifier(extension_schema)
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(schema_name))
            connection.execute(
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    schema_name, sql.SQL(", ").join(map(sql.Identifier, names))
                )
            )
            # The installer's default privileges can add to the grants above.
            _check_extension_access(connection, extension_schema, names, names)
        # Nobody else may have put anything beside pgvector, or be able to
        # between this check and the installation.
        if not found and not rig:
            if not _one(connection, _SCHEMA_IS_OURS, (extension_schema,))[0]:
                raise ProvisionError("extension_schema_privileges_mismatch")
            if _one(connection, _SCHEMA_HAS_OTHERS, (extension_schema,))[0]:
                raise ProvisionError("extension_invalid")
        if not found:
            connection.execute(
                sql.SQL("CREATE EXTENSION {} WITH SCHEMA {} VERSION {}").format(
                    sql.Identifier(EXTENSION),
                    sql.Identifier(extension_schema),
                    sql.Literal(EXTENSION_VERSION),
                )
            )
            # The installer's defaults may have changed since the early check.
            if _one(connection, _EXTENSION_MEMBER_ACL, (EXTENSION,))[0]:
                raise ProvisionError("default_privileges_present")
            created.append("extension")
            found = connection.execute(_EXTENSION_STATE, (EXTENSION,)).fetchall()
            if [tuple(row) for row in found] != expected:
                raise ProvisionError("extension_invalid")
        if initialise_acl:
            connection.execute(database_privilege_statements(database))
    return created


def _unavailable(code: str, detail: str) -> ProvisionError:
    return ProvisionError(code, 3)


def _database_created() -> None:
    """Test seam after CREATE DATABASE commits and before the role transaction."""


def _owned_marker(
    path: Path, *, projected: bool, database: str, instance_id: UUID, system: str
) -> dict[str, Any]:
    try:
        raw = path.read_bytes() if projected else pg_secrets.read_checked(path)
    except FileNotFoundError:
        raise ProvisionError("marker_invalid") from None
    marker = pg_secrets.parse_database_marker(raw, database, instance_id)
    if marker.get("system_identifier", system) != system:
        raise ProvisionError("marker_server_mismatch")
    return marker


@_closed_errors
def bootstrap_store(
    directory: Path,
    *,
    host: str,
    port: int,
    database: str,
    instance_id: UUID,
    marker_file: Path | None = None,
    vector_schema: str = EXTENSION_SCHEMA,
) -> str:
    """Bootstrap an owned database from local files or read-only projections,
    with pgvector in ``vector_schema``: for a restore, the bundle's."""
    if not directory.is_absolute() or not pg_secrets.valid_database_name(database):
        raise ProvisionError("invalid_arguments", 2)
    if marker_file is not None and not marker_file.is_absolute():
        raise ProvisionError("invalid_arguments", 2)
    if not valid_extension_schema(vector_schema):
        raise PgProvisionError("invalid_arguments", 2, hint=_SCHEMA_NAME_HINT)
    if marker_file is None:
        pg_secrets.check_directory(directory)
    lock = (
        pg_secrets.provision_lock(directory) if marker_file is None else nullcontext()
    )
    with lock:
        if os.path.lexists(directory / pg_secrets.RIG_ID_NAME):
            raise ProvisionError("marker_invalid")
        if marker_file is None:
            pg_secrets.check_directory(directory)
            pg_secrets.recover_staged(directory, (pg_secrets.MARKER_NAME,))
        return _bootstrap(
            directory, host, port, database, instance_id, marker_file, vector_schema
        )


def _bootstrap(
    directory: Path,
    host: str,
    port: int,
    database: str,
    instance_id: UUID,
    marker_file: Path | None,
    vector_schema: str,
) -> str:
    roles = pg_secrets.manifest_roles()
    admin_password = directory / pg_secrets.SUPERUSER
    settings = StoreConfig(
        host=host,
        port=port,
        database=MAINTENANCE_DB,
        user=pg_secrets.SUPERUSER,
        password_file=admin_password,
        sslrootcert=directory / pg_secrets.CA_CERT,
    )
    if marker_file is None:
        pg_secrets.check_password(admin_password)
    superuser = build_login(settings)
    logins = {}
    for role in (roles.owner, roles.app, roles.backup):
        path = directory / role
        raw = (
            pg_secrets.read_checked(path) if marker_file is None else path.read_bytes()
        )
        value = password_text(raw)
        if value is None:
            raise ProvisionError("secret_file_invalid")
        logins[role] = replace(superuser, user=role, password=Secret(value))
    probe_plain_tcp(superuser)
    marker_path = directory / pg_secrets.MARKER_NAME
    with connect(superuser, _unavailable, "superuser_connection_failed") as admin:
        if _one(
            admin,
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles "
            "WHERE rolname = session_user AND rolname = current_user AND rolsuper)",
        ) != (True,):
            raise ProvisionError("maintenance_login_not_superuser")
        oid = database_oid(admin, database)
        # This connection creates the database and nothing else; the write
        # transaction judges the posture again for what it creates.
        check_posture(admin, writing=oid is None)
        system = system_identifier(admin)
        marker = (
            _owned_marker(
                marker_path,
                projected=marker_file is not None,
                database=database,
                instance_id=instance_id,
                system=system,
            )
            if os.path.lexists(marker_path)
            else None
        )
        if marker_file is not None:
            projected = _owned_marker(
                marker_file,
                projected=True,
                database=database,
                instance_id=instance_id,
                system=system,
            )
            if marker is not None and marker["oid"] != projected["oid"]:
                raise ProvisionError("marker_conflict")
            marker = projected
        if oid is not None and marker is None:
            raise ProvisionError("database_not_ours")
        if oid is not None and marker is not None and oid != marker["oid"]:
            raise ProvisionError("database_identity_mismatch")
        existing = check_role_state(admin, roles, strict_defaults=oid is None)
        check_logins(logins.__getitem__, existing)
        if marker is None:
            marker = {
                "database": database,
                "instance_id": str(instance_id),
                "oid": pg_secrets.new_database_oid(),
                "system_identifier": system,
            }
            pg_secrets.publish_new(
                directory,
                pg_secrets.MARKER_NAME,
                json.dumps(marker, sort_keys=True).encode("ascii"),
            )
        elif marker_file is None and "system_identifier" not in marker:
            marker["system_identifier"] = system
            staged = directory / f".{pg_secrets.MARKER_NAME}.{secrets.token_hex(8)}.tmp"
            os.close(
                pg_secrets._write_new(
                    staged, json.dumps(marker, sort_keys=True).encode("ascii")
                )
            )
            os.replace(staged, marker_path)
            pg_secrets.fsync_directory(directory)
        created_database = oid is None
        if created_database:
            create_database(admin, database, marker["oid"])
            _database_created()
    with connect(
        replace(superuser, dbname=database), _unavailable, "superuser_connection_failed"
    ) as target:
        made = provision_database(
            target,
            roles,
            database,
            {**marker, "system_identifier": system},
            instance_id,
            lambda role: logins[role].password.reveal().encode(),
            extension_schema=vector_schema,
        )
    return "created" if created_database or made else "current"


_DATABASE_ACCESS: Final = (
    "SELECT p FROM pg_catalog.unnest(%s::text[]) AS p "
    "WHERE pg_catalog.has_database_privilege(%s::text, pg_catalog.current_database(), p)"
)
_SCHEMA_ACCESS: Final = (
    "SELECT pg_catalog.has_schema_privilege(r, %(schema)s::text, 'USAGE'), "
    "pg_catalog.has_schema_privilege(r, %(schema)s::text, 'CREATE, USAGE WITH GRANT OPTION') "
    "FROM pg_catalog.unnest(%(roles)s::text[]) WITH ORDINALITY AS roles(r, ord) ORDER BY ord"
)


def _check_database_access(connection: Any) -> None:
    privileges = _with_options(DATABASE_PRIVILEGES)
    for role, expected in load_privilege_manifest().roles.items():
        rows = connection.execute(
            _DATABASE_ACCESS, (privileges, "public" if role == PUBLIC else role)
        ).fetchall()
        actual = {row[0] for row in rows}
        missing = expected.database - actual
        if "CONNECT" in missing:
            raise ProvisionError("database_connect_missing")
        if "CREATE" in missing:
            raise ProvisionError("database_create_missing")
        if actual != expected.database:
            raise ProvisionError("database_privileges_mismatch")


def _check_extension_access(
    connection: Any, schema: str, names: list[str], existing: list[str]
) -> None:
    # An as-yet uncreated role will only have what PUBLIC has on this schema.
    rows = connection.execute(
        _SCHEMA_ACCESS,
        {"schema": schema, "roles": [r if r in existing else "public" for r in names]},
    ).fetchall()
    for role, (usage, excess) in zip(names, rows, strict=True):
        if not usage:
            raise PgProvisionError(
                "extension_schema_usage_missing", missing_usage=(role, schema)
            )
        if excess:
            raise ProvisionError("extension_schema_privileges_mismatch")


def _check_migration_target(login: PgLogin, roles: Roles) -> None:
    with connect(login, _unavailable, "migration_connection_failed") as connection:
        with connection.transaction():
            pin_migration_transaction(connection, MIGRATION_SESSION_PINS)
            if _one(connection, "SELECT session_user::text, current_user::text") != (
                roles.owner,
                roles.owner,
            ):
                raise ProvisionError("migration_role_mismatch")
            if len(check_role_state(connection, roles, strict_defaults=False)) != 3:
                raise ProvisionError("role_attributes_invalid")
            names = [roles.owner, roles.app, roles.backup]
            _check_database_access(connection)
            _check_defaults(connection, roles)
            check_public_create(connection, names)
            extension = sound_extension(
                connection.execute(EXTENSION_STATE, {"app": roles.app}).fetchall()
            )
            if extension is None:
                raise ProvisionError("extension_invalid")
            _check_extension_access(connection, extension.schema, names, names)


@_closed_errors
def migrate_store(
    store: StoreConfig, instance_id: UUID, owner_password_file: Path
) -> Created | Current | Migrated:
    """Preflight the team or owned database, then initialise and grant as owner."""
    if not owner_password_file.is_absolute():
        raise ProvisionError("invalid_arguments", 2)
    roles = pg_secrets.manifest_roles()
    owner = build_login(
        store.model_copy(
            update={"user": roles.owner, "password_file": owner_password_file}
        )
    )
    _check_migration_target(owner, roles)
    migrated = migrate_catalogue(owner, instance_id, lambda: datetime.now(UTC))
    apply_privileges(owner, instance_id=instance_id)
    return migrated
