"""Read the catalogue of a stopped v0.11 installation at SQLite schema 13.

The reader's connection and its scratch verifier keep temporary data in memory,
while reference-schema builds use fixed-size in-memory databases with SQLite's
default temp_store setting.

The reader also gives the Attic's payloads and the values a move restarts
each identity column at (``next_identity``), from ``sqlite_sequence``.
"""

import hashlib
import os
import sqlite3
import stat
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import cast
from uuid import UUID

from cairn.catalogue.migration import Migration, MigrationError
from cairn.catalogue.store import StoreError
from cairn.catalogue.verification import (
    VerificationError,
    VerificationReport,
    _canonical_timestamp,
)
from cairn.legacy_sqlite import _retained_sqlite
from cairn.legacy_sqlite._retained_sqlite import (
    ATTIC_FILENAME,
    CATALOGUE_FILENAME,
    CatalogueStorageError,
)

SCHEMA_VERSION = 13
# v0.11.6's manifest pins all thirteen SQL resources, including their order.
_MANIFEST_SHA256 = "b5796a5a90d44d08a86342cb0e67ed5cf79514ee7d4a317474ec1fe540b87b8c"
_COPY_CHUNK_SIZE = 64 * 1024
UTF8_BYTES_COLUMNS = frozenset(
    {
        ("fact_invalidations", "reason"),
        ("facts", "body"),
        ("memory_disagreements", "reason"),
        ("memory_proposal_decisions", "reason"),
        ("memory_proposals", "reason"),
        ("memory_resolutions", "reason"),
        ("memory_session_abandonments", "reason"),
    }
)

type SourceRow = tuple[int | str | bytes | None, ...]
type MigrationHistoryRow = tuple[int, str, bytes, str]


class SourceError(Exception):
    """A closed source refusal. The message contains no row values."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class Column:
    name: str
    declared_type: str


@dataclass(frozen=True, slots=True)
class Table:
    columns: tuple[Column, ...]
    primary_key: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Schema13:
    _connection: sqlite3.Connection
    _verification_store: _retained_sqlite.SqliteStore
    tables: Mapping[str, Table]
    history: tuple[MigrationHistoryRow, ...]
    _has_attic: bool

    def verify(self, instance_id: UUID) -> VerificationReport:
        """Verify the scratch catalogue. Refusals use closed SourceError codes."""
        try:
            return _retained_sqlite.verify_store(self._verification_store, instance_id)
        except VerificationError as error:
            code = error.code
        except MigrationError:
            code = "packaged_migrations_invalid"
        except (CatalogueStorageError, StoreError, sqlite3.Error, OSError):
            code = "catalogue_unavailable"
        except UnicodeError:
            code = "source_text_invalid"
        finally:
            del self
        raise SourceError(code)

    def rows(self, name: str) -> Iterator[SourceRow]:
        """Read rows in primary-key order and values in schema column order."""
        try:
            table = self.tables.get(name)
            if table is None:
                raise SourceError("source_table_unknown")
            columns = ", ".join(_identifier(column.name) for column in table.columns)
            order = ", ".join(_identifier(column) for column in table.primary_key)
            as_bytes = tuple(
                (name, column.name) in UTF8_BYTES_COLUMNS for column in table.columns
            )
            query = f"SELECT {columns} FROM {_identifier(name)} ORDER BY {order}"
            for row in cast("Iterator[SourceRow]", self._connection.execute(query)):
                try:
                    yield tuple(
                        [
                            value.encode("utf-8")
                            if encode and isinstance(value, str)
                            else value
                            for value, encode in zip(row, as_bytes, strict=True)
                        ]
                    )
                finally:
                    del row
        except UnicodeError:
            code = "source_text_invalid"
        except sqlite3.Error:
            code = "source_read_failed"
        else:
            return
        finally:
            del self
        raise SourceError(code)

    @property
    def has_attic(self) -> bool:
        return self._has_attic

    def attic_rows(self) -> Iterator[SourceRow]:
        """The Attic's payloads in id order, as id, evidence_id, payload and
        digest; none without an Attic file."""
        if not self._has_attic:
            return
        try:
            for row in cast(
                "Iterator[SourceRow]",
                self._connection.execute(
                    "SELECT id, evidence_id, payload, digest "
                    "FROM move_attic.payloads ORDER BY id"
                ),
            ):
                try:
                    yield row
                finally:
                    del row
        except UnicodeError:
            code = "source_text_invalid"
        except sqlite3.Error:
            code = "source_read_failed"
        else:
            return
        finally:
            del self
        raise SourceError(code)

    def next_identity(self, name: str, column: str) -> int:
        """The next SQLite identity. The Attic advances its maximum rowid
        even when negative. AUTOINCREMENT also honours ``sqlite_sequence``.
        A maximum of 2**63 - 1 yields an unrepresentable restart value."""
        try:
            attic = name == "payloads"
            used: object = 0
            if attic:
                if not self._has_attic:
                    return 1
                query = "SELECT max(id) FROM move_attic.payloads"
            else:
                table = self.tables.get(name)
                if table is None or table.primary_key != (column,):
                    raise SourceError("source_table_unknown")
                query = f"SELECT max({_identifier(column)}) FROM {_identifier(name)}"
                row = self._connection.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name = ?", (name,)
                ).fetchone()
                used = 0 if row is None else row[0]
            highest = self._connection.execute(query).fetchone()[0]
            highest = 0 if highest is None else highest
            if type(used) is not int or type(highest) is not int:
                raise SourceError("source_schema_invalid")
            return (highest if attic else max(used, highest)) + 1
        except sqlite3.Error:
            code = "source_read_failed"
        finally:
            del self
        raise SourceError(code)


def schema13_migrations() -> tuple[Migration, ...]:
    try:
        root = _retained_sqlite.MIGRATIONS_ROOT
        manifest = root / "manifest.json"
        if hashlib.sha256(manifest.read_bytes()).hexdigest() == _MANIFEST_SHA256:
            return _retained_sqlite.load_migration_set(root)
    except (OSError, MigrationError):
        pass
    raise SourceError("packaged_migrations_invalid")


@contextmanager
def open_schema13(
    data_path: Path, *, scratch_parent: Path | None = None
) -> Iterator[Schema13]:
    """Read a stopped catalogue. The caller holds the data-directory lease.

    SQLite can write WAL sidecars even on a mode=ro connection. Copy the
    catalogue, optional Attic and their WALs using read-only file descriptors,
    then open the copies in a private temporary directory. The reader's
    verify() checks the catalogue copy. The context removes the directory
    on exit. The owning command must convert SIGTERM into an unwind so that
    cleanup runs.
    Reader refusals raise SourceError. Pass scratch_parent to choose an
    explicit scratch location.
    """
    caller_error: BaseException | None = None
    try:
        with ExitStack() as stack:
            reader = _open_reader(stack, data_path, scratch_parent)
            try:
                yield reader
            except BaseException as error:
                caller_error = error
                try:
                    stack.close()
                except BaseException:
                    BaseException.add_note(error, "schema-13 scratch cleanup failed")
                raise
            finally:
                del reader
    except (
        SourceError,
        CatalogueStorageError,
        UnicodeError,
        sqlite3.Error,
        OSError,
    ) as error:
        if error is caller_error:
            raise
        if isinstance(error, (SourceError, CatalogueStorageError)):
            code = error.code
        elif isinstance(error, UnicodeError):
            code = "source_text_invalid"
        elif isinstance(error, sqlite3.Error):
            code = "source_read_failed"
        else:
            code = "source_scratch_unavailable"
    else:
        return
    finally:
        del caller_error
    raise SourceError(code)


def _open_reader(
    stack: ExitStack, data_path: Path, scratch_parent: Path | None
) -> Schema13:
    source = _retained_sqlite.sqlite._prepare_catalogue_path(
        data_path, create=False, writable=False
    )
    scratch = Path(stack.enter_context(_scratch_directory(data_path, scratch_parent)))
    _copy_member(source, scratch / CATALOGUE_FILENAME)
    wal = f"{CATALOGUE_FILENAME}-wal"
    _copy_member(source.with_name(wal), scratch / wal, optional=True)
    connection = stack.enter_context(
        _retained_sqlite.sqlite._open_read_only_connection(
            scratch, verify_identity=False
        )
    )
    # Custody sorts must stay off disk even when TMPDIR points into the source.
    connection.execute("PRAGMA temp_store = MEMORY")
    has_attic = _copy_and_attach_attic(connection, data_path, scratch)
    store = _retained_sqlite.SqliteStore(scratch, verification_temp_store_memory=True)
    return _inspect(connection, store, has_attic)


def _copy_and_attach_attic(
    connection: sqlite3.Connection, data_path: Path, scratch: Path
) -> bool:
    code: str | None = None
    stage = "attic_file_unavailable"
    try:
        copy = scratch / ATTIC_FILENAME
        wal = f"{ATTIC_FILENAME}-wal"
        source_wal = data_path / wal
        if not _copy_member(data_path / ATTIC_FILENAME, copy, optional=True):
            try:
                status = source_wal.lstat()
            except FileNotFoundError:
                return False
            if stat.S_ISREG(status.st_mode) and status.st_size == 0:
                return False
            raise SourceError("attic_file_invalid")
        _copy_member(source_wal, scratch / wal, optional=True)
        stage = "attic_integrity_failed"
        connection.execute(
            "ATTACH DATABASE ? AS move_attic", (f"{copy.as_uri()}?mode=ro&nofollow=1",)
        )
        return True
    except SourceError as error:
        code = error.code
    except CatalogueStorageError as error:
        if error.code == "catalogue_file_invalid":
            code = "attic_file_invalid"
        else:
            code = "attic_file_unavailable"
    except sqlite3.Error as error:
        code = _attic_sqlite_error_code(error)
    except Exception:
        code = stage
    except KeyboardInterrupt as error:
        if (
            stage == "attic_file_unavailable"
            and type(error) is KeyboardInterrupt
            and not (error.args or vars(error) or error.__cause__ or error.__context__)
        ):
            raise
    finally:
        del connection, data_path, scratch
    # The copy and the driver may have raw diagnostics or bytes in their frames.
    if code is None:
        raise KeyboardInterrupt
    raise SourceError(code)


def _attic_sqlite_error_code(error: sqlite3.Error) -> str:
    if getattr(error, "sqlite_errorcode", None) in (
        sqlite3.SQLITE_FULL,
        sqlite3.SQLITE_IOERR_SHMSIZE,
    ):
        return "source_scratch_write_failed"
    return "attic_integrity_failed"


def _scratch_directory(
    data_path: Path, scratch_parent: Path | None
) -> tempfile.TemporaryDirectory[str]:
    if scratch_parent is not None:
        candidates = [scratch_parent]
    elif tempfile.tempdir is not None:
        candidates = [Path(tempfile.gettempdir())]
    else:
        # An uncached gettempdir() probes candidates by writing to them.
        candidates = [
            Path(candidate)
            for candidate in tempfile._candidate_tempdir_list()  # type: ignore[attr-defined]
        ]
    unsafe = False
    for candidate in candidates:
        try:
            root = Path(os.path.realpath(candidate, strict=True))
            _check_scratch_ancestry(data_path, root)
            return tempfile.TemporaryDirectory(prefix="cairn-schema13-", dir=root)
        except SourceError:
            unsafe = True
        except OSError:
            continue
    raise SourceError(
        "source_scratch_invalid" if unsafe else "source_scratch_unavailable"
    )


def _check_scratch_ancestry(data_path: Path, root: Path) -> None:
    """Compare the scratch path and its ancestors with the source directory,
    so a second mount of a source subdirectory can pass.
    """
    # A second mount of the source can have a different path and the same inode.
    if any(data_path.samefile(parent) for parent in (root, *root.parents)):
        raise SourceError("source_scratch_invalid")


def _copy_member(source: Path, target: Path, *, optional: bool = False) -> bool:
    try:
        descriptor = os.open(
            source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        )
    except FileNotFoundError:
        if optional:
            return False
        raise CatalogueStorageError("catalogue_file_unavailable") from None
    except OSError:
        raise CatalogueStorageError("catalogue_file_unavailable") from None
    reader = writer = None
    try:
        with os.fdopen(descriptor, "rb") as reader:
            if not stat.S_ISREG(os.fstat(reader.fileno()).st_mode):
                raise CatalogueStorageError("catalogue_file_invalid")
            try:
                with target.open("wb") as writer:
                    while True:
                        try:
                            chunk = reader.read(_COPY_CHUNK_SIZE)
                        except OSError as error:
                            raise CatalogueStorageError(
                                "catalogue_file_unavailable"
                            ) from error
                        try:
                            if not chunk:
                                break
                            writer.write(chunk)
                        finally:
                            del chunk
                target.chmod(0o660)
            except OSError as error:
                raise SourceError("source_scratch_write_failed") from error
    except OSError:
        raise CatalogueStorageError("catalogue_file_unavailable") from None
    finally:
        del reader, writer
    return True


def _inspect(
    connection: sqlite3.Connection,
    store: _retained_sqlite.SqliteStore,
    has_attic: bool,
) -> Schema13:
    migrations = schema13_migrations()
    try:
        expected_schema = _retained_sqlite.sqlite_verifier.expected_schema(migrations)
    except (MigrationError, StoreError) as error:
        raise SourceError("packaged_migrations_invalid") from error
    expected_tables = {name for kind, name, _, _ in expected_schema if kind == "table"}
    connection.text_factory = bytes.decode
    if (
        connection.execute("PRAGMA application_id").fetchone(),
        connection.execute("PRAGMA user_version").fetchone(),
    ) != ((_retained_sqlite.sqlite.APPLICATION_ID,), (SCHEMA_VERSION,)):
        raise SourceError("catalogue_identity_mismatch")
    if connection.execute("PRAGMA encoding").fetchone() != ("UTF-8",):
        raise SourceError("source_schema_invalid")
    schema = tuple(
        connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_schema "
            "WHERE name NOT GLOB 'sqlite_*' ORDER BY type, name"
        )
    )
    try:
        if {name for kind, name, _, _ in schema if kind == "table"} - expected_tables:
            raise SourceError("source_table_unknown")
        if schema != expected_schema:
            raise SourceError("source_schema_invalid")
    finally:
        del schema
    history = tuple(
        connection.execute(
            "SELECT version, name, sql_sha256, applied_at "
            "FROM schema_migrations ORDER BY version"
        )
    )
    try:
        if len(history) != len(migrations):
            raise SourceError("migration_history_invalid")
        for row, migration in zip(history, migrations, strict=True):
            try:
                if row[:3] != (
                    migration.version,
                    migration.name,
                    migration.sha256,
                ) or not _canonical_timestamp(row[3]):
                    raise SourceError("migration_history_invalid")
            finally:
                del row
        tables = {
            name: _read_table(connection, name) for name in sorted(expected_tables)
        }
        return Schema13(connection, store, MappingProxyType(tables), history, has_attic)
    finally:
        del history


def _read_table(connection: sqlite3.Connection, name: str) -> Table:
    rows = connection.execute(f"PRAGMA table_info({_identifier(name)})").fetchall()
    try:
        columns = tuple([Column(column, kind) for _, column, kind, _, _, _ in rows])
        key = sorted(
            [(position, column) for _, column, _, _, _, position in rows if position]
        )
    finally:
        del rows
    return Table(columns, tuple(column for _, column in key))


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'
