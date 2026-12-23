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
import threading
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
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


def head_sql() -> str:
    """The baseline and every packaged step, in order, as one script."""
    entries = manifest()
    return "\n".join(
        files("cairn.catalogue.pg")
        .joinpath(entry["resource"])
        .read_text(encoding="utf-8")
        for entry in entries["baseline"] + entries.get("steps", [])
    )


def manifest() -> dict[str, Any]:
    """The packaged ``manifest.json``: each resource and its digest, the
    roles, the head's definition digest, every trigger,
    ``utf8_bytes_columns`` and the privileges."""
    loaded: dict[str, Any] = json.loads(
        files("cairn.catalogue.pg").joinpath(MANIFEST).read_text(encoding="utf-8")
    )
    return loaded


# What version 1 granted on the two tables step 2 drops; the packaged
# privileges describe the head alone.
_VERSION_1_GRANTS: dict[str, dict[str, dict[str, Any]]] = {
    "cairn_app": {
        "cairn.projection_embedding_cache": {
            "privileges": ["INSERT", "SELECT"],
            "columns": {"UPDATE": ["created_at", "payload"]},
        },
        "cairn.projection_extraction_cache": {"privileges": ["INSERT", "SELECT"]},
    },
    "cairn_backup": {
        "cairn.projection_embedding_cache": {"privileges": ["SELECT"]},
        "cairn.projection_extraction_cache": {"privileges": ["SELECT"]},
    },
}


def version_3_manifest() -> dict[str, Any]:
    """The manifest of a release whose head is version 3: without step 4 and
    its trigger."""
    release = manifest()
    release["steps"] = release["steps"][:2]
    release["definition_digest"] = release["steps"][-1]["definition_digest"]
    release["triggers"] = [
        entry
        for entry in release["triggers"]
        if entry["name"] != "trg_store_activation_ownership"
    ]
    return release


def version_2_manifest() -> dict[str, Any]:
    """The manifest of a release whose head is version 2, as v3.2.0 packages
    it: without step 3, its table's grants and its triggers."""
    release = version_3_manifest()
    release["steps"] = release["steps"][:1]
    release["definition_digest"] = release["steps"][-1]["definition_digest"]
    release["triggers"] = [
        entry for entry in release["triggers"] if entry["table"] != "text_hashes"
    ]
    for role in ("cairn_app", "cairn_backup"):
        del release["privileges"]["roles"][role]["tables"]["cairn.text_hashes"]
    return release


def version_1_manifest() -> dict[str, Any]:
    """The manifest of a release whose head is version 1: the baseline, no
    step, and version 1's grants."""
    release = version_2_manifest()
    del release["steps"]
    release["definition_digest"] = release["baseline"][-1]["definition_digest"]
    for role, tables in _VERSION_1_GRANTS.items():
        release["privileges"]["roles"][role]["tables"].update(tables)
    return release


def _write_release(root: Path, release: dict[str, Any]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    packaged = files("cairn.catalogue.pg")
    for entry in release["baseline"] + release.get("steps", []):
        resource = entry["resource"]
        (root / resource).write_bytes(packaged.joinpath(resource).read_bytes())
    (root / MANIFEST).write_text(json.dumps(release), encoding="utf-8")
    return root


def write_version_1(root: Path) -> Path:
    """``version_1_manifest`` and the baseline, as a migration set in
    ``root``."""
    return _write_release(root, version_1_manifest())


def write_version_2(root: Path) -> Path:
    """``version_2_manifest``, the baseline and step 2, as a migration set in
    ``root``."""
    return _write_release(root, version_2_manifest())


def write_version_3(root: Path) -> Path:
    """``version_3_manifest``, the baseline and steps 2 and 3, as a migration
    set in ``root``."""
    return _write_release(root, version_3_manifest())


# The manifest names the columns that store UTF-8 text as bytea to admit U+0000.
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
    ``schema_migrations``, so a clone's tables all start empty. As the
    bootstrap superuser, with immutability triggers held off for this transaction."""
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
    for it takes a new one, with a later epoch. Threads may ask together:
    the first takes the lease and the others wait for it."""

    def __init__(self) -> None:
        self._held: dict[tuple[str, int, str], PostgresLease] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(login: PgLogin) -> tuple[str, int, str]:
        return (login.host, login.port, login.dbname)

    def lease(self, login: PgLogin) -> PostgresLease:
        key = self._key(login)
        with self._lock:
            held = self._held.get(key)
            if held is None:
                held = PostgresLease(login, run_id=uuid4())
                held.acquire()
                held.publish()
                self._held[key] = held
            return held

    def release(self, login: PgLogin) -> None:
        with self._lock:
            held = self._held.pop(self._key(login), None)
            if held is not None:
                held.release()

    def close(self) -> None:
        with self._lock:
            for held in self._held.values():
                held.release()
            self._held.clear()


# --- The template ------------------------------------------------------------------


@template_step
def load_head(template: PostgresDatabase) -> None:
    """The baseline and every step through the runner, as ``cairn_owner``,
    which opens, commits and closes its own connection."""
    apply_baseline(template.owner.login(), lambda: datetime.now(UTC))


@template_step
def grant_object_privileges(template: PostgresDatabase) -> None:
    """The manifest's object privileges, after the baseline, as
    ``cairn_owner`` in a transaction of their own that commits. A clone
    copies them with the objects; its database privileges are its own."""
    apply_privileges(template.owner.login())
