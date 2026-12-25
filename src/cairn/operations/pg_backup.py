"""Create a PostgreSQL v2 bundle from one exported snapshot.

The backup reserves the bundle directory exclusively and assumes other
processes leave its contents alone during the dump. One clean-up scope removes
every file this invocation created, from the member through publication. An
interrupt between an exclusive open and recording its ownership can leave that
one file in a directory with no ``manifest.json``, which is not a bundle, and
signals are deliberately not masked to close that window.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from asyncio import CancelledError as AsyncCancelledError
from collections.abc import Callable
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import partial
from io import FileIO
from pathlib import Path
from traceback import clear_frames
from typing import Any, BinaryIO, Literal
from uuid import UUID

import psycopg

from cairn.catalogue.pg_definition import definition_digest
from cairn.catalogue.pg_migration import (
    EXTENSION_VERSION,
    PgLogin,
    PgMigrationError,
    PgMigrationSet,
    load_pg_migration_set,
)
from cairn.catalogue.postgres_verifier import STORE_MARKER
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.operations import pg_tables, pg_tools
from cairn.operations.backup_common import (
    MANIFEST_FILENAME,
    AuditChainHead,
    BackupError,
    BundleMember,
    _create_bundle_directory,
    _fsync_directory,
)
from cairn.operations.pg_tables import TargetTable
from cairn.runtime.config import CairnConfig, ConfigError
from cairn.runtime.ownership import build_login

PG_BACKUP_SCHEMA_VERSION = "cairn.backup/v2"
ARCHIVE_NAME = "catalogue.pgdump"
_TEMP_MANIFEST = ".manifest.json.tmp"
_CHUNK_SIZE = 1 << 20
# The pinned baseline's TOC and schema script each fit comfortably here.
_INSPECTION_LIMIT = 4 << 20
_SCHEMAS = frozenset({b"cairn", b"cairn_index"})
_LOCAL_TABLES = frozenset({b"instance_gate", b"store_activation"})

_EXTENSION_MEMBER = """
SELECT EXISTS (
    SELECT 1
    FROM pg_catalog.pg_depend d
    CROSS JOIN LATERAL pg_catalog.pg_identify_object(
        d.classid, d.objid, d.objsubid
    ) AS member
    WHERE d.refclassid = 'pg_catalog.pg_extension'::pg_catalog.regclass
      AND d.deptype = 'e'
      AND (member.schema IN ('cairn', 'cairn_index')
           OR (member.type = 'schema' AND member.name IN ('cairn', 'cairn_index')))
)
"""
_SNAPSHOT_SETTINGS = """
SELECT pg_catalog.current_setting('transaction_isolation'),
       pg_catalog.current_setting('transaction_read_only'),
       pg_catalog.current_setting('idle_in_transaction_session_timeout'),
       pg_catalog.current_setting('statement_timeout'),
       pg_catalog.current_setting('transaction_timeout'),
       pg_catalog.current_setting('server_encoding'),
       pg_catalog.current_setting('client_encoding'),
       session_user::text, current_user::text
"""

type BackupCode = (
    pg_tools.ToolCode
    | Literal[
        "archive_invalid",
        "audit_boundary_invalid",
        "bundle_exists",
        "catalogue_definition_mismatch",
        "catalogue_history_mismatch",
        "catalogue_identity_mismatch",
        "catalogue_schema_behind",
        "client_encoding_not_utf8",
        "credentials_unavailable",
        "data_unavailable",
        "extension_member",
        "instance_mismatch",
        "manifest_write_failed",
        "member_copy_failed",
        "output_unavailable",
        "packaged_migrations_invalid",
        "server_encoding_not_utf8",
        "snapshot_invalid",
        "store_environment_override",
        "store_extension_invalid",
        "store_role_mismatch",
        "store_value_invalid",
    ]
)
type MigrationHistory = tuple[tuple[int, str, bytes], ...]


class PgBackupError(Exception):
    """A closed refusal code, with version numbers for a version refusal."""

    def __init__(self, code: BackupCode, detail: str = "") -> None:
        self.code = code
        self.detail = detail if code == "postgres_version_unsupported" else ""
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


@dataclass(frozen=True, slots=True)
class PgBackupResult:
    instance_id: UUID
    bundle_path: Path
    created_at: datetime
    audit_boundary: tuple[AuditChainHead, ...]
    members: tuple[BundleMember, ...]


@dataclass(frozen=True, slots=True)
class _Snapshot:
    identifier: str
    server_version_num: int
    pgvector_version: str
    pgvector_schema: str
    definition_digest: str
    migration_history: MigrationHistory
    audit_boundary: tuple[AuditChainHead, ...]


def create_pg_backup(
    config: CairnConfig,
    output_path: Path,
    *,
    backup_password_file: Path,
    clock: Callable[[], datetime],
) -> PgBackupResult:
    """Back up the configured instance using the backup role's password file.

    The control connection and pg_dump share the one login and resolved
    address. Refusals and cancellations leave through fresh exceptions after
    the worker and all data-bearing frames have unwound.
    """
    ambient = sys.exception()
    try:
        return _create_backup(config, output_path, backup_password_file, clock)
    except BaseException as error:
        _clear_error_frames(error, ambient)
        refusal = _refusal(error)
    finally:
        del config, output_path, backup_password_file, clock, ambient
    try:
        raise refusal
    except BaseException:
        # The caller may already be handling an unrelated exception.
        refusal.__context__ = None
        raise


def _refusal(error: BaseException) -> BaseException:
    if isinstance(error, (PgBackupError, pg_tools.ToolError)):
        return PgBackupError(error.code, error.detail)
    if isinstance(error, PgMigrationError):
        return PgBackupError("packaged_migrations_invalid")
    if isinstance(error, ConfigError):
        if error.code == "credentials_unavailable":
            return PgBackupError("credentials_unavailable")
        if error.code == "store_environment_override":
            return PgBackupError("store_environment_override")
        return PgBackupError("store_value_invalid")
    if isinstance(error, AsyncCancelledError):
        return AsyncCancelledError()
    if isinstance(error, CancelledError):
        return CancelledError()
    if isinstance(error, KeyboardInterrupt):
        return KeyboardInterrupt()
    if isinstance(error, SystemExit):
        # A status passes; a message or an exception given to sys.exit() could
        # carry what this boundary withholds, and exits with status 1 anyway.
        code = error.code
        return SystemExit(code if code is None or type(code) is int else 1)
    if isinstance(error, GeneratorExit):
        return GeneratorExit()
    return PgBackupError("data_unavailable")


def _clear_error_frames(error: BaseException, ambient: BaseException | None) -> None:
    # The driver and the future can retain unwound frames after a refusal.
    pending = [error]
    seen = {id(ambient)}
    while pending:
        error = pending.pop()
        if id(error) in seen:
            continue
        seen.add(id(error))
        if error.__traceback__ is not None:
            clear_frames(error.__traceback__)
        pending.extend(e for e in (error.__cause__, error.__context__) if e is not None)
        if isinstance(error, BaseExceptionGroup):
            pending.extend(error.exceptions)


def _create_backup(
    config: CairnConfig,
    output_path: Path,
    password_file: Path,
    clock: Callable[[], datetime],
) -> PgBackupResult:
    baseline = load_pg_migration_set()
    login = build_login(
        config.store.model_copy(
            update={"user": baseline.roles.backup, "password_file": password_file}
        )
    )
    pg_tools.check_password(login)
    instance_id = config.instance_id
    created_at = clock()
    bundle = None
    # Files this invocation created, each recorded once its exclusive open
    # succeeds. Only these are removed on any failure or interrupt.
    created: list[Path] = []
    try:
        with ExitStack() as files:
            with closing(
                psycopg.connect(**login.keywords(), autocommit=True)
            ) as control:
                pg_tools.check_versions(control.info.server_version)
                snapshot = _read_snapshot(control, baseline, instance_id)
                bundle = _reserve_bundle(output_path, instance_id, created_at)
                try:
                    archive = files.enter_context(_new_file(bundle / ARCHIVE_NAME))
                    created.append(bundle / ARCHIVE_NAME)
                    member = _dump(login, snapshot.identifier, archive)
                except OSError:
                    raise PgBackupError("member_copy_failed") from None
                if (
                    control.execute("SELECT 1").fetchone() != (1,)
                    or control.info.transaction_status
                    != psycopg.pq.TransactionStatus.INTRANS
                ):
                    raise PgBackupError("snapshot_invalid")
            try:
                _check_archive(archive)
                _verify_member(archive, member)
                os.fsync(archive.fileno())
                archive.close()
            except OSError:
                raise PgBackupError("member_copy_failed") from None

        result = PgBackupResult(
            instance_id, bundle, created_at, snapshot.audit_boundary, (member,)
        )
        _publish(result, snapshot, created)
    except BaseException:
        if bundle is not None:
            _discard(bundle, created)
        raise
    return result


def _read_snapshot(
    control: psycopg.Connection[Any], baseline: PgMigrationSet, instance_id: UUID
) -> _Snapshot:
    control.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
    control.execute("SET LOCAL statement_timeout = 0")
    control.execute("SET LOCAL idle_in_transaction_session_timeout = 0")
    control.execute("SET LOCAL transaction_timeout = 0")
    control.execute("SET LOCAL search_path = pg_catalog, pg_temp")
    control.execute("SET LOCAL jit = off")
    settings = control.execute(_SNAPSHOT_SETTINGS).fetchone()
    if settings is None:
        raise PgBackupError("snapshot_invalid")
    if settings[5] != "UTF8":
        raise PgBackupError("server_encoding_not_utf8")
    if settings[6] != "UTF8":
        raise PgBackupError("client_encoding_not_utf8")
    if settings[:5] != ("repeatable read", "on", "0", "0", "0"):
        raise PgBackupError("snapshot_invalid")
    if settings[7:] != (baseline.roles.backup, baseline.roles.backup):
        raise PgBackupError("store_role_mismatch")

    exported = control.execute("SELECT pg_catalog.pg_export_snapshot()").fetchone()
    if exported is None or not isinstance(exported[0], str) or not exported[0]:
        raise PgBackupError("snapshot_invalid")

    if control.execute(_EXTENSION_MEMBER).fetchone() != (False,):
        raise PgBackupError("extension_member")
    extension = control.execute(
        "SELECT e.extversion, n.nspname::text FROM pg_catalog.pg_extension e "
        "JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace "
        "WHERE e.extname = 'vector'"
    ).fetchone()
    if extension is None or extension[0] != EXTENSION_VERSION:
        raise PgBackupError("store_extension_invalid")

    digest = definition_digest(control)
    if digest != baseline.definition_digest:
        # Backup is head-only: a catalogue at an earlier packaged version is
        # backed up with the release that serves it, before it is migrated.
        if digest in baseline.digests[:-1]:
            raise PgBackupError("catalogue_schema_behind")
        raise PgBackupError("catalogue_definition_mismatch")
    history = tuple(
        control.execute(
            "SELECT version, name, sql_sha256 FROM cairn.schema_migrations ORDER BY version"
        ).fetchall()
    )
    expected = tuple((m.version, m.name, m.sha256) for m in baseline.migrations)
    if history != expected:
        raise PgBackupError("catalogue_history_mismatch")
    if control.execute("SELECT marker FROM cairn.store_marker").fetchall() != [
        (STORE_MARKER,)
    ]:
        raise PgBackupError("catalogue_identity_mismatch")
    if control.execute(
        "SELECT instance_id FROM cairn.catalogue_metadata"
    ).fetchall() != [(str(instance_id),)]:
        raise PgBackupError("instance_mismatch")
    return _Snapshot(
        exported[0],
        control.info.server_version,
        extension[0],
        extension[1],
        digest,
        history,
        _audit_boundary(control),
    )


def _audit_boundary(control: psycopg.Connection[Any]) -> tuple[AuditChainHead, ...]:
    rows = control.execute(
        "SELECT chain_kind, chain_identity, last_sequence, last_hash "
        "FROM cairn.audit_heads ORDER BY chain_kind, chain_identity"
    ).fetchall()
    return _audit_heads(rows)


def _audit_heads(rows: list[Any]) -> tuple[AuditChainHead, ...]:
    boundary = []
    for kind, identity, sequence, digest in rows:
        if (
            type(kind) is not str
            or type(identity) is not str
            or type(sequence) is not int
            or type(digest) is not bytes
            or len(digest) != 32
        ):
            raise PgBackupError("audit_boundary_invalid")
        boundary.append(AuditChainHead(kind, identity, sequence, digest.hex()))
    return tuple(boundary)


def _reserve_bundle(output: Path, instance_id: UUID, created_at: datetime) -> Path:
    try:
        output.mkdir(parents=True, exist_ok=True)
        return _create_bundle_directory(output, instance_id, created_at)
    except BackupError as error:
        if error.code == "bundle_exists":
            raise PgBackupError("bundle_exists") from None
        raise PgBackupError("output_unavailable") from None
    except OSError:
        raise PgBackupError("output_unavailable") from None


def _new_file(path: Path) -> FileIO:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    return FileIO(fd, "r+")


def _dump(login: PgLogin, snapshot: str, archive: BinaryIO) -> BundleMember:
    options = (
        "--format=custom",
        "--snapshot",
        snapshot,
        "-n",
        "cairn",
        "-n",
        "cairn_index",
        "--exclude-table-data=cairn_index.*",
        "--exclude-table-data=cairn.instance_gate",
        "--exclude-table-data=cairn.store_activation",
    )
    return _stream_output(
        lambda writer: pg_tools.dump(login, writer, options=options),
        lambda reader: _copy_archive(reader, archive),
    )


def _copy_archive(reader: BinaryIO, archive: BinaryIO) -> BundleMember:
    digest = hashlib.sha256()
    size = 0
    while chunk := reader.read(_CHUNK_SIZE):
        _write_all(archive, chunk)
        digest.update(chunk)
        size += len(chunk)
    return BundleMember(ARCHIVE_NAME, size, digest.hexdigest())


def _verify_member(archive: FileIO, member: BundleMember) -> None:
    archive.seek(0)
    digest = hashlib.file_digest(archive, "sha256")
    if (
        os.fstat(archive.fileno()).st_size != member.byte_count
        or digest.hexdigest() != member.sha256
    ):
        raise PgBackupError("member_copy_failed")


def _write_all(file: BinaryIO, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        count = os.write(file.fileno(), remaining)
        if count == 0:
            raise OSError("short write")
        remaining = remaining[count:]


type _Scrub = Callable[[BaseException], None]


def _stream_output[T](
    run: Callable[[BinaryIO], object],
    consume: Callable[[BinaryIO], T],
    *,
    scrub: _Scrub | None = None,
) -> T:
    """Drain the child's stdout while the runner owns its lifetime.

    A failed or interrupted runner closes the writer and joins the reader.
    A failed reader closes its end so a child still writing gets SIGPIPE.
    """
    if scrub is None:
        scrub = partial(_clear_error_frames, ambient=sys.exception())
    read_fd, write_fd = os.pipe()
    pending = None
    try:
        with (
            ThreadPoolExecutor(max_workers=1) as worker,
            os.fdopen(read_fd, "rb") as reader,
            os.fdopen(write_fd, "wb", buffering=0) as writer,
        ):

            def drain() -> T:
                with reader:
                    return consume(reader)

            pending = worker.submit(drain)
            refusal = None
            try:
                run(writer)
            except pg_tools.ToolError as error:
                scrub(error)
                refusal = _refusal(error)
            finally:
                writer.close()
            result = pending.result()
            if refusal is not None:
                raise refusal
            return result
    finally:
        # Also clear a reader error when the runner was interrupted before
        # it could collect the future. The worker has finished unwinding.
        if pending is not None and not pending.cancelled():
            if (worker_error := pending.exception()) is not None:
                scrub(worker_error)


_TOC_LINE = re.compile(
    rb"[0-9]+; [0-9]+ [0-9]+ "
    rb"(TABLE DATA|SEQUENCE SET|FK CONSTRAINT|ACL|SCHEMA|FUNCTION|TABLE|"
    rb"SEQUENCE|CONSTRAINT|INDEX|TRIGGER) ([^ ]+) (.+) [^ ]+"
)
_NAME = rb"[a-z_][a-z0-9_]*"
_FUNCTION = _NAME + rb"\(.*\)"
_ENCODING = re.compile(rb"^SET client_encoding = '([^'\r\n]+)';$", re.MULTILINE)


def _check_archive(
    archive: BinaryIO,
    *,
    scrub: _Scrub | None = None,
    tables: frozenset[TargetTable] | None = None,
) -> None:
    """The archive's table of contents holds exactly ``tables`` (the head's,
    ``pg_tables.TARGET_TABLES``, when None) and the sequences they own, and
    its schema script is UTF-8."""
    if tables is None:
        tables = frozenset(pg_tables.TARGET_TABLES)
    _check_toc(_inspection(archive, "-l", scrub=scrub), tables)
    first = _ENCODING.search(_inspection(archive, "-s", scrub=scrub))
    if first is None or first[1] != b"UTF8":
        raise PgBackupError("archive_invalid")


def _inspection(
    archive: BinaryIO, option: Literal["-l", "-s"], *, scrub: _Scrub | None = None
) -> bytes:
    archive.seek(0)
    return _stream_output(
        lambda writer: pg_tools.restore(archive, stdout=writer, options=(option,)),
        _read_inspection,
        scrub=scrub,
    )


def _read_inspection(reader: BinaryIO) -> bytes:
    content = reader.read(_INSPECTION_LIMIT + 1)
    if len(content) > _INSPECTION_LIMIT:
        raise PgBackupError("archive_invalid")
    return content


def _check_toc(listing: bytes, tables: frozenset[TargetTable]) -> None:
    encoded = {(schema.encode(), name.encode()) for schema, name in tables}
    sequences = {
        (schema.encode(), name.encode())
        for schema, name in pg_tables.sequences_of(tables)
    }
    required = {
        b"SCHEMA": {(b"-", schema) for schema in _SCHEMAS},
        b"TABLE": encoded,
        b"TABLE DATA": {
            (schema, name)
            for schema, name in encoded
            if schema == b"cairn" and name not in _LOCAL_TABLES
        },
        b"SEQUENCE": sequences,
        # The dump leaves out cairn_index's data, sequence values included.
        b"SEQUENCE SET": {key for key in sequences if key[0] == b"cairn"},
    }
    ids = set()
    for line in listing.split(b"\n"):
        if not line or line.startswith(b";"):
            continue
        match = _TOC_LINE.fullmatch(line)
        if match is None:
            raise PgBackupError("archive_invalid")
        dump_id = line.partition(b";")[0]
        kind, schema, tag = match.groups()
        if dump_id in ids or not _toc_tag_allowed(kind, schema, tag):
            raise PgBackupError("archive_invalid")
        ids.add(dump_id)
        if kind in required:
            key = (schema, tag)
            if key not in required[kind]:
                raise PgBackupError("archive_invalid")
            required[kind].remove(key)
    if any(required.values()):
        raise PgBackupError("archive_invalid")


def _toc_tag_allowed(kind: bytes, schema: bytes, tag: bytes) -> bool:
    if kind == b"SCHEMA":
        return schema == b"-" and tag in _SCHEMAS
    if kind == b"ACL" and schema == b"-":
        return tag.removeprefix(b"SCHEMA ") in _SCHEMAS and tag.startswith(b"SCHEMA ")
    if schema not in _SCHEMAS:
        return False
    if kind == b"ACL":
        pattern = (
            rb"(?:(?:TABLE|SEQUENCE) "
            + _NAME
            + rb"|FUNCTION "
            + _FUNCTION
            + rb"|COLUMN "
            + _NAME
            + rb"\."
            + _NAME
            + rb")"
        )
    elif kind == b"FUNCTION":
        pattern = _FUNCTION
    elif kind in {b"CONSTRAINT", b"FK CONSTRAINT", b"TRIGGER"}:
        pattern = _NAME + b" " + _NAME
    else:
        pattern = _NAME
    return re.fullmatch(pattern, tag) is not None


def _publish(result: PgBackupResult, snapshot: _Snapshot, created: list[Path]) -> None:
    bundle = result.bundle_path
    temp = bundle / _TEMP_MANIFEST
    try:
        with _new_file(temp) as file:
            created.append(temp)
            _write_all(file, _manifest_bytes(result, snapshot))
            os.fsync(file.fileno())
        _fsync_directory(bundle)
        temp.rename(bundle / MANIFEST_FILENAME)
        _fsync_directory(bundle)
        _fsync_directory(bundle.parent)
    except OSError:
        raise PgBackupError("manifest_write_failed") from None


def _manifest_bytes(result: PgBackupResult, snapshot: _Snapshot) -> bytes:
    manifest = {
        "schema_version": PG_BACKUP_SCHEMA_VERSION,
        "store": "postgres",
        "instance_id": str(result.instance_id),
        "created_at": canonical_timestamp(result.created_at),
        "server_version_num": snapshot.server_version_num,
        "pgvector_version": snapshot.pgvector_version,
        "pgvector_schema": snapshot.pgvector_schema,
        "definition_digest": snapshot.definition_digest,
        "migration_history": [
            {"version": version, "name": name, "sql_sha256": sha256.hex()}
            for version, name, sha256 in snapshot.migration_history
        ],
        "audit_boundary": [asdict(head) for head in result.audit_boundary],
        "members": [
            {"name": member.name, "bytes": member.byte_count, "sha256": member.sha256}
            for member in result.members
        ],
    }
    return (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()


def _discard(bundle: Path, created: list[Path]) -> None:
    temp = bundle / _TEMP_MANIFEST
    if temp in created:
        try:
            temp.unlink()
        except FileNotFoundError:
            # The rename completed. Keep the member until the withdrawal
            # is durable so a recovered manifest will still have its member.
            try:
                (bundle / MANIFEST_FILENAME).unlink(missing_ok=True)
                _fsync_directory(bundle)
            except OSError:
                return
    member = bundle / ARCHIVE_NAME
    if member in created:
        member.unlink(missing_ok=True)
