"""Private SQLite dependencies that must remain importable after slice 12."""

from cairn.catalogue import migrations, sqlite, sqlite_store, sqlite_verifier
from cairn.catalogue.migration import (
    _PACKAGED_MIGRATIONS as MIGRATIONS_ROOT,
)
from cairn.catalogue.migration import (
    execute_migration_statements,
    load_migration_set,
)
from cairn.catalogue.sqlite import (
    CATALOGUE_FILENAME,
    CatalogueStorageError,
    canonical_timestamp,
    parse_timestamp,
    read_connection,
)
from cairn.catalogue.sqlite_store import SqliteStore, as_connection
from cairn.catalogue.verification import verify_store
from cairn.evidence.attic import _CREATE_TABLE_SQL as ATTIC_PAYLOADS_DDL
from cairn.evidence.attic import ATTIC_FILENAME
from cairn.operations.restore import restore_bundle
from cairn.runtime.lease import DataDirectoryLease, LeaseError
from cairn.runtime.ownership import open_owner

__all__ = [
    "ATTIC_FILENAME",
    "ATTIC_PAYLOADS_DDL",
    "CATALOGUE_FILENAME",
    "CatalogueStorageError",
    "DataDirectoryLease",
    "LeaseError",
    "MIGRATIONS_ROOT",
    "SqliteStore",
    "as_connection",
    "canonical_timestamp",
    "execute_migration_statements",
    "load_migration_set",
    "migrations",
    "open_owner",
    "parse_timestamp",
    "read_connection",
    "restore_bundle",
    "sqlite",
    "sqlite_store",
    "sqlite_verifier",
    "verify_store",
]
