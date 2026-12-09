"""The SQLite-specific half of catalogue verification.

``verification`` checks what any store must hold: the audit chains, the
idempotency records, the authority rows and custody. What it needs to know
about the engine underneath is here: the engine's own integrity checks,
the schema identity kept in the file header, and the schema the packaged
migrations produce. ``postgres_verifier`` offers the same names; the
verifier chooses between them by the store's dialect.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from cairn.catalogue.migration import (
    _PACKAGED_MIGRATIONS,
    Migration,
    execute_migration_statements,
    load_migration_set,
)
from cairn.catalogue.sqlite import (
    APPLICATION_ID,
    CURRENT_SCHEMA_VERSION,
    CatalogueStorageError,
    _open_verification_connection,
)
from cairn.catalogue.sqlite_store import SqliteStore, as_connection, translated
from cairn.catalogue.store import StoreConnection, StoreError

type SchemaObjects = tuple[tuple[str, str, str, str], ...]
type SchemaIdentity = tuple[object, object]
type HistoryRows = list[tuple[object, ...]]

# SQLite's engine checks run first: a damaged file makes every later
# reading meaningless.
ENGINE_CHECKS_FIRST = True
# The Attic is a file of its own beside the catalogue, which this verifier
# does not read: the custody phase checks the outbox alone, by its one
# statement, as before slice 5.
ATTIC_IN_CATALOGUE = False
# Recall v2's descriptor tables exist only in the PostgreSQL baseline.
DESCRIPTORS_IN_CATALOGUE = False
# What failing to open the catalogue raises: catalogue_unavailable.
UNAVAILABLE: tuple[type[Exception], ...] = (CatalogueStorageError,)


class EngineCheckFailed(Exception):
    """An engine check refused the catalogue. ``code`` is the closed
    verification code the caller reports."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"engine check failed: {code}")


@contextmanager
def open_verification_connection(
    target: SqliteStore, *, write: bool = False
) -> Iterator[StoreConnection]:
    """A read-only connection that does not insist on the catalogue's
    identity, because establishing it is the verifier's job; with
    ``write``, the store's own write transaction, for the scope-index
    rebuild."""
    if write:
        with target.write() as connection:
            yield connection
        return
    with _open_verification_connection(_data_path(target)) as raw:
        if target.verification_temp_store_memory:
            raw.execute("PRAGMA temp_store = MEMORY")
        yield as_connection(raw)


def _data_path(target: SqliteStore) -> Path:
    if not isinstance(target, SqliteStore):
        raise TypeError("the SQLite verifier takes a SqliteStore")
    return target.data_path


def expected_history() -> tuple[HistoryRows, SchemaObjects]:
    """The ``schema_migrations`` rows and the schema the packaged migrations
    produce. A malformed packaged migration raises ``MigrationError``; a
    store failure while the schema is built raises ``StoreError``."""
    migrations = load_migration_set(_PACKAGED_MIGRATIONS)
    rows: HistoryRows = [
        (migration.version, migration.name, migration.sha256)
        for migration in migrations
    ]
    return rows, expected_schema(migrations)


def current_schema_version() -> int:
    """The newest packaged migration's version, which a report names."""
    return CURRENT_SCHEMA_VERSION


def confirm_unchanged(connection: StoreConnection) -> None:
    """Nothing to confirm: SQLite's engine checks and logical reads share
    one connection and one transaction."""
    del connection


def confirm_owned(target: SqliteStore) -> None:
    """Nothing to confirm: the caller holds the data directory's lease,
    which no process can lose while it lives."""
    del target


def confirm_owned_write(connection: StoreConnection) -> None:
    """Nothing to confirm, as for ``confirm_owned``."""
    del connection


def check_engine(connection: StoreConnection) -> None:
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchall()
    except StoreError as error:
        raise EngineCheckFailed("sqlite_integrity_failed") from error
    if integrity != [("ok",)]:
        raise EngineCheckFailed("sqlite_integrity_failed")
    try:
        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
    except StoreError as error:
        raise EngineCheckFailed("foreign_key_failed") from error
    if foreign_keys:
        raise EngineCheckFailed("foreign_key_failed")


def read_schema_identity(connection: StoreConnection) -> SchemaIdentity:
    return (
        connection.execute("PRAGMA application_id").fetchone(),
        connection.execute("PRAGMA user_version").fetchone(),
    )


def schema_identity_failure(identity: SchemaIdentity) -> str | None:
    application_id, user_version = identity
    if application_id != (APPLICATION_ID,):
        return "application_id_mismatch"
    if user_version != (CURRENT_SCHEMA_VERSION,):
        return "schema_version_mismatch"
    return None


def read_schema(connection: StoreConnection) -> SchemaObjects:
    return tuple(
        cast(
            list[tuple[str, str, str, str]],
            connection.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_schema "
                "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
            ).fetchall(),
        )
    )


def expected_schema(migrations: tuple[Migration, ...]) -> SchemaObjects:
    """The schema the packaged migrations produce, built in memory.

    A driver failure here, opening the reference database included, is a
    ``StoreError`` like any other the verifier meets.
    """
    try:
        connection = sqlite3.connect(":memory:")
        try:
            connection.execute("BEGIN IMMEDIATE")
            for migration in migrations:
                execute_migration_statements(connection, migration.statements)
            return read_schema(as_connection(connection))
        finally:
            connection.close()
    except sqlite3.Error as error:
        raise translated(error) from error
