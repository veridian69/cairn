"""The PostgreSQL catalogue in the test server: its roles, each database's
privileges, and the baseline in the template.

``tests/support/postgres.py`` imports this module, so its steps register
wherever the plugin loads:

* a server step creates the manifest's three roles and ``cairn_nobody``,
  the login with no grant and no membership that stands for ``PUBLIC``,
  once per server and before any database exists;
* ``database_privilege_statements``, the privilege manifest's database
  privileges in an arrangement, is what the plugin's
  ``provision_database`` applies to the template, every clone and every
  empty database;
* the template steps apply the baseline through the migration runner as
  ``cairn_owner`` (``apply_baseline`` only, so each test can initialise its
  own clone with its own identity and clock), then the privilege
  manifest's object grants, also as ``cairn_owner``.

Existing tests still reach the tables as the bootstrap superuser.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime
from importlib.resources import files
from typing import Any
from uuid import uuid4

from psycopg import sql

from cairn.catalogue.pg_lease import PostgresLease
from cairn.catalogue.pg_migration import PgLogin, apply_baseline
from cairn.catalogue.pg_privileges import (
    PUBLIC,
    apply_privileges,
    create_manifest_roles,
    load_privilege_manifest,
    role_statement,
)
from cairn.catalogue.pg_privileges import (
    database_privilege_statements as database_statements,
)
from support.postgres import (
    Arrangement,
    PostgresDatabase,
    PostgresServer,
    server_step,
    template_step,
)

BASELINE = "0001_baseline.sql"
MANIFEST = "manifest.json"
SCHEMA = "cairn"
INDEX_SCHEMA = "cairn_index"
STORE_MARKER = 0x43414952


def baseline_sql() -> str:
    return files("cairn.catalogue.pg").joinpath(BASELINE).read_text(encoding="utf-8")


def manifest() -> dict[str, Any]:
    """The baseline's ``manifest.json``: the file and its digest, the roles,
    the definition digest, every trigger, ``utf8_bytes_columns`` and the
    privileges."""
    loaded: dict[str, Any] = json.loads(
        files("cairn.catalogue.pg").joinpath(MANIFEST).read_text(encoding="utf-8")
    )
    return loaded


# The columns that are TEXT in SQLite and bytea in PostgreSQL, because a raw
# U+0000 can pass today's validation into them: design, "Caller text is
# stored as bytes (D8)", revision 6. The manifest holds them.
UTF8_BYTES_COLUMNS = frozenset(
    (entry["table"], entry["column"]) for entry in manifest()["utf8_bytes_columns"]
)

# --- Roles ------------------------------------------------------------------

_ROLES: dict[str, str] = manifest()["roles"]
OWNER = _ROLES["owner"]
APP = _ROLES["app"]
BACKUP = _ROLES["backup"]
# Not in the manifest: it stands for PUBLIC in the privilege tests and is
# never granted anything.
NOBODY = "cairn_nobody"
# PostgresDatabase's login attributes and the role each one logs in as.
LOGINS = {"owner": OWNER, "app": APP, "backup": BACKUP, "nobody": NOBODY}


def role_password(server_password: str, role: str) -> str:
    """Each role's password, derived from the run's server password, so
    every worker computes the same one and nothing new crosses
    ``workerinput``."""
    return hmac.new(server_password.encode(), role.encode(), hashlib.sha256).hexdigest()


@server_step
def create_roles(maintenance: Any, server: PostgresServer) -> None:
    """Creates each role ``pg_roles`` lacks, from a SCRAM verifier computed
    here, so no password appears in a statement: the manifest's three
    through ``pg_privileges.create_manifest_roles``, the one function the
    rig's provisioner calls too, and ``cairn_nobody``, test support's own,
    with the same attributes."""
    create_manifest_roles(
        maintenance, lambda role: role_password(server.password, role).encode()
    )
    present = maintenance.execute(
        "SELECT 1 FROM pg_roles WHERE rolname = %s", (NOBODY,)
    ).fetchone()
    if present is None:
        verifier = maintenance.pgconn.encrypt_password(
            role_password(server.password, NOBODY).encode(),
            NOBODY.encode(),
            b"scram-sha-256",
        )
        maintenance.execute(role_statement(NOBODY, verifier.decode("ascii")))


# --- Database privileges ---------------------------------------------------------

# The manifest's database privileges, which provisioning applies through
# pg_privileges.database_privilege_statements: PUBLIC loses everything and
# each role gets its own. The arrangements vary only the owner's part:
# "granted" (the default) leaves the database to the bootstrap superuser
# and grants the owner role its CONNECT and CREATE; "owner" makes the owner
# role the database's owner, with no explicit grant to it; "no_create"
# grants the owner role CONNECT alone.
PRIVILEGES = load_privilege_manifest()
DATABASE_PRIVILEGES: dict[str, tuple[str, ...]] = {
    role: tuple(sorted(grants.database))
    for role, grants in PRIVILEGES.roles.items()
    if role != PUBLIC
}
ARRANGEMENTS: tuple[Arrangement, ...] = ("granted", "owner", "no_create")


def database_privilege_statements(name: str, arrangement: Arrangement) -> sql.Composed:
    """The statements, joined into one text, that provision ``name``."""
    if arrangement not in ARRANGEMENTS:
        raise ValueError(f"unknown arrangement: {arrangement!r}")
    grants = dict(DATABASE_PRIVILEGES)
    if arrangement == "owner":
        del grants[OWNER]
    elif arrangement == "no_create":
        grants[OWNER] = tuple(p for p in grants[OWNER] if p != "CREATE")
    statements = database_statements(name, grants)
    if arrangement == "owner":
        statements = (
            sql.SQL("ALTER DATABASE {} OWNER TO {}; ").format(
                sql.Identifier(name), sql.Identifier(OWNER)
            )
            + statements
        )
    return statements


def without_recorded_baseline(connection: Any) -> None:
    """Removes the row the runner recorded in the template's
    ``schema_migrations``, and commits, so a clone's tables all start empty,
    as ``sqlite_ddl.build_empty_catalogue`` builds SQLite's side of the
    differential tests. As the bootstrap superuser, with the immutability
    triggers held off for this one transaction."""
    connection.execute("SET LOCAL session_replication_role = replica")
    connection.execute(
        sql.SQL("DELETE FROM {}.schema_migrations").format(sql.Identifier(SCHEMA))
    )
    connection.commit()


# --- Ownership ------------------------------------------------------------------


class Leases:
    """The ownership leases a test holds, one per database, taken and
    published when first asked for: every ``PostgresStore`` a test builds
    on a database shares that database's lease, as a process's stores do.
    ``release`` gives one up, which a test must do before it copies or
    drops the database or hands it to another owner; the next ``lease``
    for it takes a new one, with a later epoch."""

    def __init__(self) -> None:
        self._held: dict[tuple[str, int, str], PostgresLease] = {}

    @staticmethod
    def _key(login: PgLogin) -> tuple[str, int, str]:
        return (login.host, login.port, login.dbname)

    def lease(self, login: PgLogin) -> PostgresLease:
        key = self._key(login)
        held = self._held.get(key)
        if held is None:
            held = PostgresLease(login, run_id=uuid4())
            held.acquire()
            held.publish()
            self._held[key] = held
        return held

    def release(self, login: PgLogin) -> None:
        held = self._held.pop(self._key(login), None)
        if held is not None:
            held.release()

    def close(self) -> None:
        for held in self._held.values():
            held.release()
        self._held.clear()


# --- The template ------------------------------------------------------------------


@template_step
def load_baseline(template: PostgresDatabase) -> None:
    """The baseline through the runner, as ``cairn_owner``, which opens,
    commits and closes its own connection."""
    apply_baseline(template.owner.login(), lambda: datetime.now(UTC))


@template_step
def grant_object_privileges(template: PostgresDatabase) -> None:
    """The manifest's object privileges, after the baseline, as
    ``cairn_owner`` in a transaction of their own that commits. A clone
    copies them with the objects; its database privileges are its own."""
    apply_privileges(template.owner.login())
