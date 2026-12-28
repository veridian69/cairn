"""The PostgreSQL backup and restore engines, CLI and live round trips.

Module-local fixtures for the reason the transport test modules record:
``tests`` has no package markers, so no ``conftest.py`` can be shared.
"""

import errno
import hashlib
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from asyncio import CancelledError as AsyncCancelledError
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from io import FileIO, UnsupportedOperation
from logging.handlers import BufferingHandler
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile, mkdtemp
from traceback import clear_frames
from types import ModuleType, SimpleNamespace, TracebackType
from typing import Any, BinaryIO, Literal, NoReturn, TextIO, cast
from uuid import UUID, uuid4

import anyio
import psycopg
import pytest
import yaml
from asgi_lifespan import LifespanManager
from mcp.server.auth.provider import TokenError
from psycopg import sql as pg_sql
from psycopg.abc import PQGen
from psycopg.waiting import WAIT_R
from support import pg_catalogue
from support.pg_relay import Relay
from support.pg_tools import postgres_tools, use_container_runner
from support.postgres import EmptyDatabase, PostgresDatabase, PostgresLogin
from support.served import lease_free
from support.stored_texts import (
    STORED_TEXTS,
    require_bound,
    write_every_text,
    write_other_reasons,
)
from support.tamper import connect as pg_connect
from test_serving import (
    _BEST,
    FACT,
    MEMORY_SCOPE,
    _call,
    _client,
    _indexed,
    _ingest_evidence,
    _read_evidence,
    _remember,
    _until,
)

from cairn.authority import session_types as session_api
from cairn.authority.custody import FactDraft, SourceType
from cairn.authority.gate import Actor, instance_denial_draft
from cairn.authority.mutations import CairnAuthority, IngestAssertion
from cairn.authority.proposal_types import AcceptProposal, ProposeMemory, RejectProposal
from cairn.authority.proposals import CairnProposals
from cairn.authority.sessions import CairnSessions
from cairn.bootstrap.procedures import BootstrapResult, bootstrap_realm
from cairn.catalogue import (
    pg_lease,
    pg_migration,
    pg_privileges,
    pg_startup,
    postgres_store,
    postgres_verifier,
    transactions,
    verification,
)
from cairn.catalogue.audit import (
    ActionKind,
    AuditDraft,
    ChainKind,
    Classification,
    Outcome,
    Scope,
    ScopeSegment,
    commits_custody,
)
from cairn.catalogue.pg_definition import definition_digest
from cairn.catalogue.pg_lease import READ_GATE, LeaseHolder, PostgresLease
from cairn.catalogue.pg_migration import (
    EXTENSION_STATE,
    EXTENSION_VERSION,
    LEASE_KEY,
    PgLogin,
    initialise_instance,
    load_pg_migration_set,
)
from cairn.catalogue.pg_privileges import ROLE_COLUMNS
from cairn.catalogue.pg_startup import _DEFAULT_PRIVILEGES, _EXTENSION, _PRESENT
from cairn.catalogue.postgres_verifier import STORE_MARKER
from cairn.catalogue.store import StoreError
from cairn.catalogue.timestamps import canonical_timestamp, parse_timestamp
from cairn.catalogue.transactions import (
    CatalogueTransactions,
    Committed,
    MutationReceipt,
    Replayed,
)
from cairn.catalogue.verification import (
    UnreadableTexts,
    VerificationError,
    verify_catalogue,
    verify_store,
)
from cairn.evidence.pg_attic import PostgresAttic
from cairn.operations import pg_backup, pg_restore, pg_tables, pg_tools
from cairn.operations.backup_common import (
    MANIFEST_FILENAME,
    AuditChainHead,
    BundleMember,
)
from cairn.operations.pg_backup import PgBackupError, PgBackupResult, create_pg_backup
from cairn.operations.pg_tables import TARGET_TABLES
from cairn.projection.embedding import EmbeddingError
from cairn.projection.pg_index import (
    DeterministicEmbedding,
    build_deterministic_embedding,
)
from cairn.runtime import cli, composition, delivery, ownership
from cairn.runtime.composition import build_application
from cairn.runtime.config import (
    AtticConfig,
    CairnConfig,
    HttpConfig,
    PathConfig,
    SemanticConfig,
    StoreConfig,
)
from cairn.runtime.lease import LeaseError
from cairn.runtime.logging import quiet_postgres_driver
from cairn.runtime.ownership import build_login
from cairn.screening import SecretScreen

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
OTHER_INSTANCE_ID = UUID("99999999-9999-4999-8999-999999999999")
PRINCIPAL_ID = UUID("22222222-2222-4222-8222-222222222222")
CREDENTIAL_ID = UUID("33333333-3333-4333-8333-333333333333")
GRANT_ID = UUID("66666666-6666-4666-8666-666666666666")
NOW = datetime(2026, 8, 12, 12, 0, 0, tzinfo=UTC)
TS = canonical_timestamp(NOW)
FUTURE_TS = canonical_timestamp(datetime(2099, 1, 1, tzinfo=UTC))
REALM = "acme"
REPO = {"kind": "repository", "identifier": "acme-repo"}

MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json"}


def make_config(
    tmp_path: Path,
    store: StoreConfig,
    *,
    attic: bool = True,
    instance_id: UUID = INSTANCE_ID,
) -> CairnConfig:
    data = tmp_path / "data"
    credentials = tmp_path / "credentials"
    data.mkdir(exist_ok=True)
    credentials.mkdir(exist_ok=True)
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=instance_id,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=data, credentials=credentials),
        attic=AtticConfig(enabled=attic),
        store=store,
    )


def read_manifest(bundle_path: Path) -> dict[str, Any]:
    manifest: dict[str, Any] = json.loads(
        (bundle_path / MANIFEST_FILENAME).read_text(encoding="utf-8")
    )
    return manifest


def member_digests_verify(bundle_path: Path, manifest: dict[str, Any]) -> bool:
    for member in manifest["members"]:
        raw = (bundle_path / member["name"]).read_bytes()
        if len(raw) != member["bytes"]:
            return False
        if hashlib.sha256(raw).hexdigest() != member["sha256"]:
            return False
    return True


# --- PostgreSQL backup internals (slice 8, PR 8.3) ----------------------------------


_REAL_PG_RESTORE = pg_tools.restore
_PG_ARCHIVE = b"PGDMP" + bytes(range(256))
_PG_SCHEMA = b"-- PostgreSQL database dump\nSET client_encoding = 'UTF8';\n"
_PG_CANARY = b"sensitive-file-and-connection-canary"
_PG_CHUNK_CANARY = b"sensitive-archive-chunk-canary"


def _pg_backup_config(
    tmp_path: Path, database: PostgresDatabase | None = None
) -> tuple[CairnConfig, Path]:
    directory = tmp_path / "store-secrets"
    directory.mkdir(mode=0o700, exist_ok=True)
    app_file = directory / "cairn_app"
    backup_file = directory / "cairn_backup"
    app_file.write_text(
        "unused\n" if database is None else database.app.password + "\n"
    )
    backup_file.write_text(
        _PG_CANARY.decode() + "\n"
        if database is None
        else database.backup.password + "\n"
    )
    app_file.chmod(0o600)
    backup_file.chmod(0o600)
    store = StoreConfig(
        host="127.0.0.1" if database is None else database.host,
        port=5432 if database is None else database.port,
        database="cairn" if database is None else database.dbname,
        user="cairn_app",
        password_file=app_file,
        sslmode="disable",
    )
    return make_config(tmp_path, store), backup_file


def _pg_toc() -> bytes:
    entries = [
        b"SCHEMA - cairn",
        b"SCHEMA - cairn_index",
        b"ACL - SCHEMA cairn",
        b"ACL cairn TABLE audit_heads",
        b"ACL cairn COLUMN audit_heads.last_hash",
        b"ACL cairn FUNCTION octets(bytea, text)",
        b"FUNCTION cairn octets(bytea, text)",
        b"FK CONSTRAINT cairn attic_payloads fk_attic_payloads_evidence",
        b"SEQUENCE cairn attic_payloads_id_seq",
        b"SEQUENCE cairn projection_outbox_sequence_seq",
        b"SEQUENCE SET cairn attic_payloads_id_seq",
        b"SEQUENCE SET cairn projection_outbox_sequence_seq",
    ]
    for schema, name in sorted(TARGET_TABLES):
        entries.append(f"TABLE {schema} {name}".encode())
        if schema == "cairn" and name not in {"store_activation", "instance_gate"}:
            entries.append(f"TABLE DATA {schema} {name}".encode())
    return b"; Archive created at test\n; Selected TOC Entries:\n\n" + b"".join(
        b"%d; 0 0 %s cairn_owner\n" % (number, entry)
        for number, entry in enumerate(entries, 1)
    )


def _stub_pg_backup(
    monkeypatch: pytest.MonkeyPatch,
    *,
    version: int = 170012,
    server_encoding: str = "UTF8",
    client_encoding: str = "UTF8",
    settings_overrides: dict[int, str] | None = None,
    marker: int = STORE_MARKER,
    vector_version: str = EXTENSION_VERSION,
    audit_sequence: object = 0,
    probe: Callable[[], None] | None = None,
    transaction_status: psycopg.pq.TransactionStatus = psycopg.pq.TransactionStatus.INTRANS,
) -> list[str]:
    baseline = load_pg_migration_set()
    settings = [
        "repeatable read",
        "on",
        "0",
        "0",
        "0",
        server_encoding,
        client_encoding,
        "cairn_backup",
        "cairn_backup",
    ]
    for index, value in (settings_overrides or {}).items():
        settings[index] = value
    responses: dict[str, list[tuple[Any, ...]]] = {
        pg_backup._SNAPSHOT_SETTINGS: [tuple(settings)],
        pg_backup._EXTENSION_MEMBER: [(False,)],
        "SELECT pg_catalog.pg_export_snapshot()": [("SNAPSHOT",)],
        "SELECT 1": [(1,)],
        "SELECT e.extversion, n.nspname::text FROM pg_catalog.pg_extension e "
        "JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace "
        "WHERE e.extname = 'vector'": [(vector_version, "public")],
        "SELECT version, name, sql_sha256 FROM cairn.schema_migrations ORDER BY version": [
            (migration.version, migration.name, migration.sha256)
            for migration in baseline.migrations
        ],
        "SELECT marker FROM cairn.store_marker": [(marker,)],
        "SELECT instance_id FROM cairn.catalogue_metadata": [(str(INSTANCE_ID),)],
        "SELECT chain_kind, chain_identity, last_sequence, last_hash "
        "FROM cairn.audit_heads ORDER BY chain_kind, chain_identity": [
            ("instance", str(INSTANCE_ID), audit_sequence, bytes(32))
        ],
    }
    commands: list[str] = []

    def execute(statement: str) -> SimpleNamespace:
        commands.append(statement)
        if statement == "SELECT 1" and probe is not None:
            probe()
        rows = responses.get(statement, [])
        return SimpleNamespace(
            fetchall=lambda: rows, fetchone=lambda: next(iter(rows), None)
        )

    def connect(**keywords: Any) -> SimpleNamespace:
        assert keywords["autocommit"] is True
        assert keywords["user"] == "cairn_backup"
        assert keywords["password"] == _PG_CANARY.decode()
        assert keywords["hostaddr"] == "127.0.0.1"
        return SimpleNamespace(
            info=SimpleNamespace(
                server_version=version, transaction_status=transaction_status
            ),
            execute=execute,
            close=lambda: None,
        )

    def dump(login: PgLogin, writer: BinaryIO, *, options: tuple[str, ...]) -> None:
        commands.append("pg_dump")
        assert login.user == "cairn_backup"
        assert login.password.reveal() == _PG_CANARY.decode()
        assert options == (
            "--format=custom",
            "--snapshot",
            "SNAPSHOT",
            "-n",
            "cairn",
            "-n",
            "cairn_index",
            "--exclude-table-data=cairn_index.*",
            "--exclude-table-data=cairn.instance_gate",
            "--exclude-table-data=cairn.store_activation",
        )
        assert writer.write(_PG_ARCHIVE) == len(_PG_ARCHIVE)

    def restore(
        archive: BinaryIO, *, stdout: BinaryIO, options: tuple[str, ...]
    ) -> None:
        assert archive.read() == _PG_ARCHIVE
        assert options in {("-l",), ("-s",)}
        output = _pg_toc() if options == ("-l",) else _PG_SCHEMA
        assert stdout.write(output) == len(output)

    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(
        pg_backup, "definition_digest", lambda _: baseline.definition_digest
    )
    monkeypatch.setattr(pg_tools, "_tool_major", lambda _: 17)
    monkeypatch.setattr(pg_tools, "dump", dump)
    monkeypatch.setattr(pg_tools, "restore", restore)
    return commands


def _run_pg_backup(tmp_path: Path, output: Path | None = None) -> PgBackupResult:
    config, password = _pg_backup_config(tmp_path)
    return create_pg_backup(
        config,
        tmp_path / "backups" if output is None else output,
        backup_password_file=password,
        clock=lambda: NOW,
    )


def _assert_pg_frames_clean(
    error: BaseException, boundary: str, *, ambient: BaseException | None = None
) -> None:
    frame = error.__traceback__
    # The calling test's own frames may hold the injected canaries.
    while frame is not None and frame.tb_frame.f_code.co_name != boundary:
        frame = frame.tb_next
    assert frame is not None
    pending: list[tuple[BaseException, TracebackType | None]] = [(error, frame)]
    seen = {id(ambient)}
    while pending:
        failure, frame = pending.pop()
        if id(failure) in seen:
            continue
        seen.add(id(failure))
        while frame is not None:
            local_values = repr(frame.tb_frame.f_locals)
            assert _PG_CANARY.decode() not in local_values
            assert _PG_CHUNK_CANARY.decode() not in local_values
            assert not any(
                isinstance(value, PgLogin) for value in frame.tb_frame.f_locals.values()
            )
            frame = frame.tb_next
        pending.extend(
            (linked, linked.__traceback__)
            for linked in (failure.__cause__, failure.__context__)
            if linked is not None
        )


def _assert_no_restore_state_in_tracebacks(*errors: BaseException) -> None:
    pending = list(errors)
    seen: set[int] = set()
    while pending:
        error = pending.pop()
        if id(error) in seen:
            continue
        seen.add(id(error))
        frame = error.__traceback__
        while frame is not None:
            assert not any(
                isinstance(value, (pg_restore._RestoreCall, PgLogin))
                for value in frame.tb_frame.f_locals.values()
            ), frame.tb_frame.f_code.co_name
            frame = frame.tb_next
        pending.extend(
            linked
            for linked in (error.__cause__, error.__context__)
            if linked is not None
        )
        if isinstance(error, BaseExceptionGroup):
            pending.extend(error.exceptions)


def _assert_closed_pg_error(
    error: BaseException, code: str, *, detail: str = ""
) -> None:
    assert str(error) == (f"{code}: {detail}" if detail else code)
    if isinstance(error, PgBackupError):
        assert error.code == code
        assert error.detail == detail
    _assert_pg_frames_clean(error, "create_pg_backup")
    assert error.__context__ is error.__cause__ is None


def test_pg_backup_writes_and_syncs_the_v2_bundle_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = _stub_pg_backup(monkeypatch)
    syncs = []
    fsync = os.fsync
    rename = Path.rename

    def sync(fd: int) -> None:
        syncs.append(Path(os.readlink(f"/proc/self/fd/{fd}")).name)
        fsync(fd)

    def publish(path: Path, target: Path) -> Path:
        syncs.append("rename")
        return rename(path, target)

    monkeypatch.setattr(os, "fsync", sync)
    monkeypatch.setattr(Path, "rename", publish)
    result = _run_pg_backup(tmp_path, tmp_path / "new" / "backups")
    assert commands[:6] == [
        "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY",
        "SET LOCAL statement_timeout = 0",
        "SET LOCAL idle_in_transaction_session_timeout = 0",
        "SET LOCAL transaction_timeout = 0",
        "SET LOCAL search_path = pg_catalog, pg_temp",
        "SET LOCAL jit = off",
    ]
    exported = commands.index("SELECT pg_catalog.pg_export_snapshot()")
    assert commands.index(pg_backup._SNAPSHOT_SETTINGS) < exported < len(commands) - 1
    assert commands[-2:] == ["pg_dump", "SELECT 1"]
    assert syncs == [
        pg_backup.ARCHIVE_NAME,
        pg_backup._TEMP_MANIFEST,
        result.bundle_path.name,
        "rename",
        result.bundle_path.name,
        "backups",
    ]
    bundle = result.bundle_path
    assert {path.name for path in bundle.iterdir()} == {
        "manifest.json",
        "catalogue.pgdump",
    }
    assert (bundle / "catalogue.pgdump").stat().st_mode & 0o777 == 0o600
    assert (bundle / "manifest.json").stat().st_mode & 0o777 == 0o600
    baseline = load_pg_migration_set()
    manifest = read_manifest(bundle)
    assert manifest == {
        "schema_version": "cairn.backup/v2",
        "store": "postgres",
        "instance_id": str(INSTANCE_ID),
        "created_at": TS,
        "server_version_num": 170012,
        "pgvector_version": EXTENSION_VERSION,
        "pgvector_schema": "public",
        "definition_digest": baseline.definition_digest,
        "migration_history": [
            {"version": m.version, "name": m.name, "sql_sha256": m.sha256.hex()}
            for m in baseline.migrations
        ],
        "audit_boundary": [
            {
                "chain_kind": "instance",
                "chain_identity": str(INSTANCE_ID),
                "sequence": 0,
                "head_digest": "00" * 32,
            }
        ],
        "members": [
            {
                "name": "catalogue.pgdump",
                "bytes": len(_PG_ARCHIVE),
                "sha256": hashlib.sha256(_PG_ARCHIVE).hexdigest(),
            }
        ],
    }
    assert member_digests_verify(bundle, manifest)
    config, password = _pg_backup_config(tmp_path)
    with pytest.raises(PgBackupError, match="^bundle_exists$"):
        create_pg_backup(
            config, bundle.parent, backup_password_file=password, clock=lambda: NOW
        )
    assert read_manifest(bundle) == manifest
    assert member_digests_verify(bundle, manifest)


@pytest.mark.parametrize(
    ("version", "server", "client", "code"),
    [
        (160012, "UTF8", "UTF8", "postgres_version_unsupported"),
        (170012, "LATIN1", "UTF8", "server_encoding_not_utf8"),
        (170012, "UTF8", "LATIN1", "client_encoding_not_utf8"),
    ],
)
def test_pg_backup_refuses_versions_and_encodings_before_creating_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    server: str,
    client: str,
    code: str,
) -> None:
    _stub_pg_backup(
        monkeypatch, version=version, server_encoding=server, client_encoding=client
    )
    with pytest.raises(PgBackupError) as caught:
        _run_pg_backup(tmp_path)
    detail = (
        "server_version_num=160012, pg_dump=17, pg_restore=17"
        if code == "postgres_version_unsupported"
        else ""
    )
    _assert_closed_pg_error(caught.value, code, detail=detail)
    assert not (tmp_path / "backups").exists()


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        pytest.param(
            {"settings_overrides": {0: "read committed"}},
            "snapshot_invalid",
            id="isolation",
        ),
        pytest.param(
            {"settings_overrides": {1: "off"}}, "snapshot_invalid", id="read-only"
        ),
        pytest.param(
            {"settings_overrides": {2: "1s"}}, "snapshot_invalid", id="idle-timeout"
        ),
        pytest.param(
            {"settings_overrides": {3: "1s"}},
            "snapshot_invalid",
            id="statement-timeout",
        ),
        pytest.param(
            {"settings_overrides": {4: "1s"}},
            "snapshot_invalid",
            id="transaction-timeout",
        ),
        pytest.param(
            {"settings_overrides": {7: "cairn_app"}},
            "store_role_mismatch",
            id="session-role",
        ),
        pytest.param(
            {"settings_overrides": {8: "cairn_app"}},
            "store_role_mismatch",
            id="current-role",
        ),
        pytest.param({"marker": 0}, "catalogue_identity_mismatch", id="marker"),
        pytest.param(
            {"vector_version": "0.0.0"}, "store_extension_invalid", id="pgvector"
        ),
        pytest.param(
            {"audit_sequence": "0"}, "audit_boundary_invalid", id="audit-head-type"
        ),
    ],
)
def test_pg_backup_refuses_invalid_snapshot_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, Any],
    code: str,
) -> None:
    _stub_pg_backup(monkeypatch, **overrides)
    with pytest.raises(PgBackupError) as caught:
        _run_pg_backup(tmp_path)
    _assert_closed_pg_error(caught.value, code)
    assert not (tmp_path / "backups").exists()


def test_pg_backup_drops_driver_connection_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    originals = []

    def refused(cls: type, conninfo: str) -> None:
        try:
            raise ValueError(conninfo)
        except ValueError as cause:
            error = psycopg.OperationalError("connection refused")
            originals.append(error)
            raise error from cause

    monkeypatch.setattr(psycopg.Connection, "_connect_gen", classmethod(refused))
    with pytest.raises(PgBackupError) as caught:
        _run_pg_backup(tmp_path)
    _assert_closed_pg_error(caught.value, "data_unavailable")
    [original] = originals
    _assert_pg_frames_clean(original, "connect")
    assert not (tmp_path / "backups").exists()


@pytest.mark.parametrize(
    "password_bytes", [_PG_CANARY + b"\r\n", _PG_CANARY + b"\nrest\n"]
)
def test_pg_backup_refuses_invalid_passfile_password_before_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, password_bytes: bytes
) -> None:
    config, password = _pg_backup_config(tmp_path)
    password.write_bytes(password_bytes)
    connections = []

    def connect(**kwargs: Any) -> None:
        connections.append(True)

    monkeypatch.setattr(psycopg, "connect", connect)
    with pytest.raises(PgBackupError) as caught:
        create_pg_backup(
            config,
            tmp_path / "backups",
            backup_password_file=password,
            clock=lambda: NOW,
        )
    _assert_closed_pg_error(caught.value, "tool_password_invalid")
    assert not connections
    assert not (tmp_path / "backups").exists()


@pytest.mark.parametrize("lost", ["before-import", "after-import", "transaction-ended"])
def test_pg_backup_refuses_when_the_exporter_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    def probe() -> None:
        if lost == "after-import":
            raise psycopg.OperationalError("exporter disconnected")

    status = psycopg.pq.TransactionStatus
    commands = _stub_pg_backup(
        monkeypatch,
        probe=probe,
        transaction_status=status.IDLE
        if lost == "transaction-ended"
        else status.INTRANS,
    )
    if lost == "before-import":

        def dump(login: PgLogin, writer: BinaryIO, *, options: tuple[str, ...]) -> None:
            raise pg_tools.ToolError("tool_failed")

        monkeypatch.setattr(pg_tools, "dump", dump)
    with pytest.raises(PgBackupError) as caught:
        _run_pg_backup(tmp_path)
    code = {
        "before-import": "tool_failed",
        "after-import": "data_unavailable",
        "transaction-ended": "snapshot_invalid",
    }[lost]
    _assert_closed_pg_error(caught.value, code)
    assert ("SELECT 1" in commands) == (lost != "before-import")
    assert not any(next((tmp_path / "backups").iterdir()).iterdir())


@pytest.mark.parametrize("failure", ["fsync", "truncated", "same-size-corruption"])
def test_pg_backup_verifies_and_syncs_through_the_writer_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _stub_pg_backup(monkeypatch)
    archives = []
    new_file, dump, check_archive, fsync = (
        pg_backup._new_file,
        pg_backup._dump,
        pg_backup._check_archive,
        os.fsync,
    )

    def open_file(path: Path) -> BinaryIO:
        file = new_file(path)
        if path.name == pg_backup.ARCHIVE_NAME:
            archives.append(file)
        return file

    def inspect(archive: BinaryIO) -> None:
        assert archives == [archive]
        check_archive(archive)
        if failure == "truncated":
            archive.truncate(len(_PG_ARCHIVE) - 1)
        elif failure == "same-size-corruption":
            archive.seek(len(_PG_ARCHIVE) - 1)
            archive.write(b"\x00")

    def sync(fd: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path.name == pg_backup.ARCHIVE_NAME:
            assert archives[0].fileno() == fd
            if failure == "fsync":
                raise OSError(errno.EIO, "delayed writeback error")
        fsync(fd)

    def stream(login: PgLogin, snapshot: str, archive: BinaryIO) -> BundleMember:
        assert archives == [archive]
        return dump(login, snapshot, archive)

    monkeypatch.setattr(pg_backup, "_new_file", open_file)
    monkeypatch.setattr(pg_backup, "_dump", stream)
    monkeypatch.setattr(pg_backup, "_check_archive", inspect)
    monkeypatch.setattr(os, "fsync", sync)
    with pytest.raises(PgBackupError) as caught:
        _run_pg_backup(tmp_path)
    _assert_closed_pg_error(caught.value, "member_copy_failed")
    assert len(archives) == 1 and archives[0].closed
    assert not any(next((tmp_path / "backups").iterdir()).iterdir())


@pytest.mark.parametrize("name", [pg_backup.ARCHIVE_NAME, pg_backup._TEMP_MANIFEST])
def test_pg_backup_preserves_entries_it_did_not_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _stub_pg_backup(monkeypatch)
    new_file = pg_backup._new_file

    def collide(path: Path) -> BinaryIO:
        if path.name == name:
            path.write_bytes(b"original")
        return new_file(path)

    monkeypatch.setattr(pg_backup, "_new_file", collide)
    with pytest.raises(PgBackupError) as caught:
        _run_pg_backup(tmp_path)
    code = (
        "member_copy_failed"
        if name == pg_backup.ARCHIVE_NAME
        else "manifest_write_failed"
    )
    _assert_closed_pg_error(caught.value, code)
    bundle = next((tmp_path / "backups").iterdir())
    [entry] = bundle.iterdir()
    assert entry.name == name and entry.read_bytes() == b"original"


@pytest.mark.parametrize(
    "damage",
    [
        "unparsed",
        "unknown-kind",
        "foreign-schema",
        "missing-schema",
        "missing-table",
        "missing-data",
        "missing-attic-sequence-definition",
        "missing-outbox-sequence-definition",
        "missing-attic-sequence",
        "missing-outbox-sequence",
        "gate-data",
        "activation-data",
        "index-data",
        "first-encoding",
        "missing-encoding",
    ],
)
def test_pg_backup_refuses_archive_drift_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    _stub_pg_backup(monkeypatch)
    listing = _pg_toc()
    schema = _PG_SCHEMA
    extra = {
        "unparsed": b"not a TOC entry",
        "unknown-kind": b"999; 0 0 MATERIALIZED VIEW cairn view cairn_owner",
        "foreign-schema": b"999; 0 0 TABLE public other cairn_owner",
        "gate-data": b"999; 0 0 TABLE DATA cairn instance_gate cairn_owner",
        "activation-data": b"999; 0 0 TABLE DATA cairn store_activation cairn_owner",
        "index-data": b"999; 0 0 TABLE DATA cairn_index attic_search cairn_owner",
    }.get(damage)
    absent = {
        "missing-schema": b" SCHEMA - cairn_index ",
        "missing-table": b" TABLE cairn store_marker ",
        "missing-data": b" TABLE DATA cairn realms ",
        "missing-attic-sequence-definition": b" SEQUENCE cairn attic_payloads_id_seq ",
        "missing-outbox-sequence-definition": b" SEQUENCE cairn projection_outbox_sequence_seq ",
        "missing-attic-sequence": b" SEQUENCE SET cairn attic_payloads_id_seq ",
        "missing-outbox-sequence": b" SEQUENCE SET cairn projection_outbox_sequence_seq ",
    }.get(damage)
    if extra is not None:
        listing += extra + b"\n"
    if absent is not None:
        listing = b"\n".join(
            line for line in listing.split(b"\n") if absent not in line
        )
    if damage == "first-encoding":
        schema = b"SET client_encoding = 'LATIN1';\n" + schema
    if damage == "missing-encoding":
        schema = b"-- Nothing here"

    def restore(
        archive: BinaryIO, *, stdout: BinaryIO, options: tuple[str, ...]
    ) -> None:
        stdout.write(listing if options == ("-l",) else schema)

    monkeypatch.setattr(pg_tools, "restore", restore)
    with pytest.raises(PgBackupError) as caught:
        _run_pg_backup(tmp_path)
    _assert_closed_pg_error(caught.value, "archive_invalid")
    assert not any(next((tmp_path / "backups").iterdir()).iterdir())


@pytest.mark.parametrize(
    "failure", ["dump-failed", "dump-interrupt", "before-rename", "after-rename"]
)
def test_pg_backup_unpublishes_on_failure_or_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _stub_pg_backup(monkeypatch)
    observed_manifest = []
    dump_errors = []
    if failure.startswith("dump"):

        def dump(login: PgLogin, stdout: BinaryIO, *, options: tuple[str, ...]) -> None:
            stdout.write(_PG_CHUNK_CANARY)
            if failure == "dump-interrupt":
                error: BaseException = KeyboardInterrupt(_PG_CANARY.decode())
            else:
                error = pg_tools.ToolError("tool_failed", _PG_CANARY.decode())
            dump_errors.append(error)
            raise error

        monkeypatch.setattr(pg_tools, "dump", dump)
    else:
        rename = Path.rename

        def interrupt(path: Path, target: Path) -> Path:
            if failure == "after-rename":
                rename(path, target)
                manifest = read_manifest(target.parent)
                assert member_digests_verify(target.parent, manifest)
                observed_manifest.append(manifest)
            else:
                assert not target.exists()
                assert path.exists()
            raise KeyboardInterrupt(_PG_CANARY.decode())

        monkeypatch.setattr(Path, "rename", interrupt)

    if failure == "dump-failed":
        with pytest.raises(PgBackupError) as coded:
            _run_pg_backup(tmp_path)
        _assert_closed_pg_error(coded.value, "tool_failed")
    else:
        with pytest.raises(KeyboardInterrupt) as interrupted:
            _run_pg_backup(tmp_path)
        _assert_closed_pg_error(interrupted.value, "")
    for error in dump_errors:
        _assert_pg_frames_clean(error, "dump")
    assert bool(observed_manifest) == (failure == "after-rename")
    assert not any(next((tmp_path / "backups").iterdir()).iterdir())


@pytest.mark.parametrize("sync_withdrawal", [True, False])
def test_pg_backup_syncs_manifest_withdrawal_before_removing_the_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sync_withdrawal: bool
) -> None:
    _stub_pg_backup(monkeypatch)
    events = []
    fsync, rename, unlink = os.fsync, Path.rename, Path.unlink

    def sync(fd: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        events.append(("sync", path.name))
        if ("unlink", MANIFEST_FILENAME) in events:
            assert (path / pg_backup.ARCHIVE_NAME).is_file()
            assert not (path / MANIFEST_FILENAME).exists()
            if not sync_withdrawal:
                raise OSError(errno.EIO, "withdrawal sync failed")
        fsync(fd)

    def publish(path: Path, target: Path) -> Path:
        events.append(("rename", target.name))
        rename(path, target)
        raise KeyboardInterrupt

    def remove(path: Path, *, missing_ok: bool = False) -> None:
        unlink(path, missing_ok=missing_ok)
        events.append(("unlink", path.name))

    monkeypatch.setattr(os, "fsync", sync)
    monkeypatch.setattr(Path, "rename", publish)
    monkeypatch.setattr(Path, "unlink", remove)
    with pytest.raises(KeyboardInterrupt) as caught:
        _run_pg_backup(tmp_path)
    _assert_closed_pg_error(caught.value, "")
    bundle = next((tmp_path / "backups").iterdir())
    expected = [
        ("sync", pg_backup.ARCHIVE_NAME),
        ("sync", pg_backup._TEMP_MANIFEST),
        ("sync", bundle.name),
        ("rename", MANIFEST_FILENAME),
        ("unlink", MANIFEST_FILENAME),
        ("sync", bundle.name),
    ]
    if sync_withdrawal:
        expected.append(("unlink", pg_backup.ARCHIVE_NAME))
    assert events == expected
    assert {path.name for path in bundle.iterdir()} == (
        set() if sync_withdrawal else {pg_backup.ARCHIVE_NAME}
    )


@pytest.mark.parametrize("point", ["publication-handoff", "temporary-manifest"])
def test_pg_backup_interrupt_before_publication_leaves_none_of_its_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    _stub_pg_backup(monkeypatch)
    present = []
    if point == "publication-handoff":

        def handoff(
            result: PgBackupResult, snapshot: object, created: list[Path]
        ) -> None:
            present.append({path.name for path in result.bundle_path.iterdir()})
            raise KeyboardInterrupt(_PG_CANARY.decode())

        monkeypatch.setattr(pg_backup, "_publish", handoff)
    else:

        def manifest_bytes(result: PgBackupResult, snapshot: object) -> bytes:
            present.append({path.name for path in result.bundle_path.iterdir()})
            raise KeyboardInterrupt(_PG_CANARY.decode())

        monkeypatch.setattr(pg_backup, "_manifest_bytes", manifest_bytes)
    with pytest.raises(KeyboardInterrupt) as caught:
        _run_pg_backup(tmp_path)
    _assert_closed_pg_error(caught.value, "")
    assert present == [
        {pg_backup.ARCHIVE_NAME}
        if point == "publication-handoff"
        else {pg_backup.ARCHIVE_NAME, pg_backup._TEMP_MANIFEST}
    ]
    assert not any(next((tmp_path / "backups").iterdir()).iterdir())


@pytest.mark.parametrize("exit_type", [SystemExit, GeneratorExit])
def test_pg_backup_propagates_an_orderly_exit_as_its_own_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_type: type[BaseException]
) -> None:
    _stub_pg_backup(monkeypatch)
    raised: list[BaseException] = []

    def terminate(signum: int, frame: object) -> None:
        error = SystemExit(143)
        raised.append(error)
        raise error

    def dump(login: PgLogin, writer: BinaryIO, *, options: tuple[str, ...]) -> None:
        writer.write(_PG_CHUNK_CANARY)
        if exit_type is SystemExit:
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)
            pytest.fail("SIGTERM's handler did not run during the dump")
        error = GeneratorExit(_PG_CANARY.decode())
        raised.append(error)
        raise error

    monkeypatch.setattr(pg_tools, "dump", dump)
    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        with pytest.raises(exit_type) as caught:
            _run_pg_backup(tmp_path)
    finally:
        signal.signal(signal.SIGTERM, previous)
    [original] = raised
    assert type(caught.value) is exit_type and caught.value is not original
    if isinstance(caught.value, SystemExit):
        assert caught.value.code == 143
    _assert_closed_pg_error(caught.value, "143" if exit_type is SystemExit else "")
    _assert_pg_frames_clean(original, "dump")
    assert not any(next((tmp_path / "backups").iterdir()).iterdir())


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        (None, None),
        (0, 0),
        (_PG_CANARY.decode(), 1),
        (OSError(errno.EIO, _PG_CANARY.decode()), 1),
    ],
    ids=["none", "zero", "message", "exception"],
)
def test_pg_backup_keeps_only_a_numeric_exit_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: object,
    status: int | None,
) -> None:
    """``sys.exit()`` given a message or an exception would carry it out
    through the fresh exit; Python exits with status 1 for either."""
    _stub_pg_backup(monkeypatch)
    raised: list[BaseException] = []

    def dump(login: PgLogin, writer: BinaryIO, *, options: tuple[str, ...]) -> None:
        error = SystemExit(payload)
        raised.append(error)
        raise error

    monkeypatch.setattr(pg_tools, "dump", dump)
    with pytest.raises(SystemExit) as caught:
        _run_pg_backup(tmp_path)
    [original] = raised
    assert caught.value is not original
    assert caught.value.code == status and type(caught.value.code) is type(status)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert _PG_CANARY.decode() not in repr(caught.value.args)
    assert not any(next((tmp_path / "backups").iterdir()).iterdir())


def test_pg_backup_refuses_a_failed_archive_close_as_a_copy_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_pg_backup(monkeypatch)
    events: list[object] = []
    new_file, fsync = pg_backup._new_file, os.fsync

    class CloseFails(FileIO):
        def close(self) -> None:
            first = not self.closed
            super().close()
            if first:
                events.append("close")
                raise OSError(errno.EIO, "close failed")

    def open_file(path: Path) -> FileIO:
        if path.name != pg_backup.ARCHIVE_NAME:
            return new_file(path)
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
        return CloseFails(os.open(path, flags, 0o600), "r+")

    def sync(fd: int) -> None:
        events.append(("sync", Path(os.readlink(f"/proc/self/fd/{fd}")).name))
        fsync(fd)

    monkeypatch.setattr(pg_backup, "_new_file", open_file)
    monkeypatch.setattr(os, "fsync", sync)
    with pytest.raises(PgBackupError) as caught:
        _run_pg_backup(tmp_path)
    _assert_closed_pg_error(caught.value, "member_copy_failed")
    assert events == [("sync", pg_backup.ARCHIVE_NAME), "close"]
    assert not any(next((tmp_path / "backups").iterdir()).iterdir())


@pytest.mark.parametrize("interrupt", [False, True])
def test_pg_backup_full_device_does_not_publish_or_retain_worker_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt: bool
) -> None:
    _stub_pg_backup(monkeypatch)
    write_all = pg_backup._write_all
    failed = threading.Event()
    errors = []

    def write(file: BinaryIO, chunk: bytes) -> None:
        try:
            write_all(file, chunk)
        except OSError as error:
            errors.append(error)
            failed.set()
            try:
                raise ValueError(_PG_CHUNK_CANARY)
            except ValueError as cause:
                raise error from cause

    def dump(login: PgLogin, writer: BinaryIO, *, options: tuple[str, ...]) -> None:
        writer.write(_PG_CHUNK_CANARY)
        if interrupt:
            writer.close()
            assert failed.wait(timeout=5)
            raise AsyncCancelledError(_PG_CANARY)

    monkeypatch.setattr(
        pg_backup, "_new_file", lambda _: open("/dev/full", "r+b", buffering=0)
    )
    monkeypatch.setattr(pg_backup, "_write_all", write)
    monkeypatch.setattr(pg_tools, "dump", dump)
    if interrupt:
        with pytest.raises(AsyncCancelledError) as cancelled:
            _run_pg_backup(tmp_path)
        _assert_closed_pg_error(cancelled.value, "")
    else:
        with pytest.raises(PgBackupError) as caught:
            _run_pg_backup(tmp_path)
        _assert_closed_pg_error(caught.value, "member_copy_failed")
    [original] = errors
    assert original.errno == errno.ENOSPC
    _assert_pg_frames_clean(original, "_copy_archive")
    assert not any(next((tmp_path / "backups").iterdir()).iterdir())


def test_pg_backup_propagates_a_fresh_worker_cancellation_without_caller_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_pg_backup(monkeypatch)
    original = CancelledError(_PG_CANARY)

    def cancel(reader: BinaryIO, archive: BinaryIO) -> BundleMember:
        chunk = reader.read()
        assert chunk == _PG_ARCHIVE
        raise original

    monkeypatch.setattr(pg_backup, "_copy_archive", cancel)
    try:
        raise ValueError(_PG_CANARY)
    except ValueError as ambient:
        with pytest.raises(CancelledError) as caught:
            _run_pg_backup(tmp_path)
        _assert_pg_frames_clean(original, "cancel", ambient=ambient)
    assert caught.value is not original
    _assert_closed_pg_error(caught.value, "")
    assert not any(next((tmp_path / "backups").iterdir()).iterdir())


@pytest.mark.parametrize("failure", ["overflow", "nonzero"])
def test_pg_backup_bounds_and_discards_real_inspection_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _stub_pg_backup(monkeypatch)
    binary = tmp_path / "pg_restore"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        f"toc = {_pg_toc()!r}\n"
        "if sys.argv[1] == '-l':\n"
        "    os.write(1, toc)\n"
        "else:\n"
        f"    payload = {_PG_CANARY!r}\n"
        f"    for _ in range({512 if failure == 'overflow' else 1}):\n"
        "        os.write(1, payload * 1024)\n"
        "    sys.exit(1)\n"
    )
    binary.chmod(0o700)
    monkeypatch.setattr(pg_tools, "_BIN", tmp_path)
    monkeypatch.setattr(pg_tools, "restore", _REAL_PG_RESTORE)
    code = "archive_invalid" if failure == "overflow" else "tool_failed"
    with pytest.raises(PgBackupError) as caught:
        _run_pg_backup(tmp_path)
    _assert_closed_pg_error(caught.value, code)
    assert not any(next((tmp_path / "backups").iterdir()).iterdir())


@pytest.mark.parametrize("tool", ["dump", "restore"])
def test_pg_tools_prelaunch_passfile_error_has_no_exception_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    config, _ = _pg_backup_config(tmp_path)
    assert config.store is not None
    login = build_login(config.store)

    def inaccessible_scratch(**kwargs: Any) -> None:
        raise PermissionError(errno.EACCES, "scratch denied", "/private/scratch")

    monkeypatch.setattr(pg_tools, "TemporaryDirectory", inaccessible_scratch)
    monkeypatch.setattr(
        pg_tools, "_run", lambda *args, **kwargs: pytest.fail("child was invoked")
    )
    with (
        TemporaryFile("w+b", buffering=0) as archive,
        pytest.raises(pg_tools.ToolError) as caught,
    ):
        if tool == "dump":
            pg_tools.dump(login, archive)
        else:
            pg_tools.restore(archive, login=login)
    error = caught.value
    assert error.code == str(error) == "tool_passfile_unavailable"
    assert error.detail == ""
    assert error.__cause__ is error.__context__ is None


# From the repository root:
# unshare -Urm sh -eu -c '
#   mount_dir=$(mktemp -d)
#   trap "umount \"$mount_dir\"; rmdir \"$mount_dir\"" EXIT
#   mount -t tmpfs -o size=64k tmpfs "$mount_dir"
#   CAIRN_BACKUP_TEST_TMPFS="$mount_dir" .venv/bin/pytest --no-cov -q -n 0 \
#     tests/runtime/test_backup_cli.py::test_pg_backup_full_tmpfs_does_not_publish
# '
def test_pg_backup_full_tmpfs_does_not_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount = os.environ.get("CAIRN_BACKUP_TEST_TMPFS")
    if mount is None:
        pytest.skip("needs a disposable 64 KiB tmpfs in CAIRN_BACKUP_TEST_TMPFS")
    target = Path(mount)
    space = os.statvfs(target)
    assert 0 < space.f_bavail * space.f_frsize <= 64 * 1024
    _stub_pg_backup(monkeypatch)

    def dump(login: PgLogin, writer: BinaryIO, *, options: tuple[str, ...]) -> None:
        # Give the consumer enough bytes to hit ENOSPC on the real filesystem.
        try:
            writer.write(bytes(128 * 1024))
        except BrokenPipeError:
            raise pg_tools.ToolError("tool_failed") from None

    with TemporaryDirectory(dir=target) as directory:
        output = Path(directory) / "backups"
        monkeypatch.setattr(pg_tools, "dump", dump)
        with pytest.raises(PgBackupError) as caught:
            _run_pg_backup(tmp_path, output)
        _assert_closed_pg_error(caught.value, "member_copy_failed")
        assert not any(next(output.iterdir()).iterdir())


# --- The PostgreSQL backup and restore commands (slice 8, PR 8.7) ------------------

# Paths opened by this process while a test records them (an audit hook
# cannot be removed, so it records only while armed).
_OPENED: list[str] = []
_RECORDING_OPENS: list[bool] = []


def _audit_opens(event: str, arguments: tuple[object, ...]) -> None:
    if _RECORDING_OPENS and event == "open" and isinstance(arguments[0], (str, Path)):
        _OPENED.append(str(arguments[0]))


sys.addaudithook(_audit_opens)


@contextmanager
def _recording_opens() -> Iterator[list[str]]:
    _OPENED.clear()
    _RECORDING_OPENS.append(True)
    try:
        yield _OPENED
    finally:
        _RECORDING_OPENS.clear()


def _engines_called(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every engine replaced by a recorder, and any connection refused."""
    called: list[str] = []

    def record(name: str) -> Callable[..., NoReturn]:
        def engine(*args: object, **kwargs: object) -> NoReturn:
            called.append(name)
            raise AssertionError(f"{name} was called")

        return engine

    monkeypatch.setattr(pg_backup, "create_pg_backup", record("create_pg_backup"))
    monkeypatch.setattr(pg_restore, "restore_pg_bundle", record("restore_pg_bundle"))
    monkeypatch.setattr(psycopg, "connect", record("psycopg.connect"))
    return called


@pytest.mark.parametrize(
    "arguments",
    [
        ["backup", "--output", "OUT"],
        ["restore", "--bundle", "BUNDLE"],
        ["restore", "--bundle", "BUNDLE", "--attest-trusted-source"],
    ],
)
def test_pg_backup_and_restore_cli_refuse_a_missing_password_file_before_any_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
) -> None:
    """Decision 3 of PR 8.7: the role's password file is required. Without
    it the refusal is ``invalid_arguments``, exit 2, before an engine runs,
    a connection is made, the bundle is opened or anything is created
    under the output. (A configuration without ``store:`` is refused at
    load, ``store_required``, by every command.)"""
    config = _pg_backup_config(tmp_path)[0]
    monkeypatch.setattr(cli, "load_config", lambda _: config)
    called = _engines_called(monkeypatch)
    output = tmp_path / "backups"
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    password = tmp_path / "password"
    password.write_text("unused\n")
    values = {"OUT": str(output), "BUNDLE": str(bundle), "PASSWORD": str(password)}
    with _recording_opens() as opened:
        result = cli.main([values.get(argument, argument) for argument in arguments])
    assert result == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == '{"code": "invalid_arguments", "status": "error"}\n'
    assert called == []
    assert not output.exists()
    assert [path for path in opened if path.startswith(str(tmp_path))] == []
    assert list(config.paths.data.iterdir()) == []


def _cli_payload(captured: tuple[str, str], stream: str) -> dict[str, Any]:
    """The one JSON line on ``stream``, after checking the other is empty
    and the line is printed with sorted keys."""
    out, err = captured
    text, other = (out, err) if stream == "out" else (err, out)
    assert other == ""
    payload: dict[str, Any] = json.loads(text)
    assert text == json.dumps(payload, sort_keys=True) + "\n"
    return payload


def test_pg_backup_cli_reports_the_published_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_pg_backup(monkeypatch)
    config, password = _pg_backup_config(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda _, **__: config)
    output = tmp_path / "backups"
    argv = ["backup", "--output", str(output), "--backup-password-file", str(password)]
    assert cli.main(argv) == 0
    payload = _cli_payload(capsys.readouterr(), "out")
    (bundle,) = output.iterdir()
    manifest = read_manifest(bundle)
    assert payload == {
        "status": "ok",
        "operation": "backup",
        "store": "postgres",
        "instance_id": str(INSTANCE_ID),
        "bundle": str(bundle),
        "members": manifest["members"],
        "audit_boundary": manifest["audit_boundary"],
    }
    assert member_digests_verify(bundle, manifest)


@pytest.mark.parametrize(
    ("failure", "exit_code", "expected"),
    [
        (PgBackupError("instance_mismatch"), 4, {"code": "instance_mismatch"}),
        (PgBackupError("bundle_exists"), 4, {"code": "bundle_exists"}),
        (PgBackupError("member_copy_failed"), 4, {"code": "member_copy_failed"}),
        (PgBackupError("tool_unavailable"), 4, {"code": "tool_unavailable"}),
        (PgBackupError("data_unavailable"), 3, {"code": "data_unavailable"}),
        (PgBackupError("tool_failed"), 3, {"code": "tool_failed"}),
        (PgBackupError("tool_timeout"), 3, {"code": "tool_timeout"}),
        (KeyboardInterrupt(), 3, {"code": "backup_interrupted"}),
        (RuntimeError(_PG_CANARY.decode()), 3, {"code": "internal_error"}),
    ],
)
def test_pg_backup_cli_reports_a_closed_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: BaseException,
    exit_code: int,
    expected: dict[str, str],
) -> None:
    config, password = _pg_backup_config(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda _, **__: config)
    seen: list[tuple[object, ...]] = []

    def refuse(
        config: CairnConfig,
        output: Path,
        *,
        backup_password_file: Path,
        clock: Callable[[], datetime],
    ) -> NoReturn:
        seen.append((output, backup_password_file))
        raise failure

    monkeypatch.setattr(pg_backup, "create_pg_backup", refuse)
    output = tmp_path / "backups"
    argv = ["backup", "--output", str(output), "--backup-password-file", str(password)]
    assert cli.main(argv) == exit_code
    assert seen == [(output, password)]
    captured = capsys.readouterr()
    assert _cli_payload(captured, "err") == {"status": "error", **expected}
    assert _PG_CANARY.decode() not in captured.err


def test_pg_backup_cli_shows_only_the_version_detail_and_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_pg_backup(monkeypatch, version=160004)
    config, password = _pg_backup_config(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda _, **__: config)
    output = tmp_path / "backups"
    argv = ["backup", "--output", str(output), "--backup-password-file", str(password)]
    assert cli.main(argv) == 4
    assert _cli_payload(capsys.readouterr(), "err") == {
        "status": "error",
        "code": "postgres_version_unsupported",
        "detail": "server_version_num=160004, pg_dump=17, pg_restore=17",
    }
    assert not output.exists()


# Every closed code of PostgreSQL restore: the exit status and the recovery
# ``cairn restore`` prints for it (docs/operations/backup-restore.md).
_RESTORE_CLI_TABLE: dict[str, tuple[int, str]] = {
    # Refused before the load: this run created nothing in the target.
    "archive_invalid": (4, "fix_and_retry"),
    "bundle_incompatible": (4, "fix_and_retry"),
    "bundle_unreadable": (4, "fix_and_retry"),
    "credentials_unavailable": (4, "fix_and_retry"),
    "digest_mismatch": (4, "fix_and_retry"),
    "load_failed": (4, "fix_and_retry"),
    "manifest_invalid": (4, "fix_and_retry"),
    "postgres_version_unsupported": (4, "fix_and_retry"),
    "provenance_unattested": (4, "fix_and_retry"),
    "restore_called_while_handling_error": (4, "fix_and_retry"),
    "stage_failed": (4, "fix_and_retry"),
    "tool_archive_stream_invalid": (4, "fix_and_retry"),
    "tool_conninfo_invalid": (4, "fix_and_retry"),
    "tool_failed": (3, "fix_and_retry"),
    "tool_options_invalid": (4, "fix_and_retry"),
    "tool_passfile_unavailable": (4, "fix_and_retry"),
    "tool_password_invalid": (4, "fix_and_retry"),
    "tool_timeout": (3, "fix_and_retry"),
    "tool_unavailable": (4, "fix_and_retry"),
    # Raised only once the load has committed.
    "activation_failed": (4, "restore_target_dirty"),
    "audit_boundary_mismatch": (4, "restore_target_dirty"),
    "catalogue_definition_mismatch": (4, "restore_target_dirty"),
    "catalogue_history_mismatch": (4, "restore_target_dirty"),
    "catalogue_identity_mismatch": (4, "restore_target_dirty"),
    "catalogue_not_migrated": (4, "restore_target_dirty"),
    "catalogue_schema_ahead": (4, "restore_target_dirty"),
    "catalogue_schema_behind": (4, "restore_target_dirty"),
    "post_load_failed": (4, "restore_target_dirty"),
    "post_load_outcome_unknown": (3, "restore_target_dirty"),
    "store_default_privileges": (4, "restore_target_dirty"),
    "store_durability_invalid": (4, "restore_target_dirty"),
    "store_not_activated": (4, "restore_target_dirty"),
    "store_public_create": (4, "restore_target_dirty"),
    "store_role_defaults": (4, "restore_target_dirty"),
    "stored_text_unreadable": (4, "restore_target_dirty"),
    "target_in_use": (4, "restore_target_dirty"),
    "verification_failed": (4, "restore_target_dirty"),
    "verification_superseded": (4, "restore_target_dirty"),
    # Another activation receipt is present.
    "activation_receipt_conflict": (4, "preserve_target"),
    # Raised before and after the load, or the outcome is unknown.
    "activation_outcome_unknown": (3, "owner_check_required"),
    "catalogue_in_use": (4, "owner_check_required"),
    "client_encoding_not_utf8": (4, "owner_check_required"),
    "data_unavailable": (3, "owner_check_required"),
    "instance_mismatch": (4, "owner_check_required"),
    "load_outcome_unknown": (3, "owner_check_required"),
    "packaged_migrations_invalid": (4, "owner_check_required"),
    "server_encoding_not_utf8": (4, "owner_check_required"),
    "store_extension_invalid": (4, "owner_check_required"),
    "store_role_invalid": (4, "owner_check_required"),
    "store_role_mismatch": (4, "owner_check_required"),
    "store_environment_override": (4, "owner_check_required"),
    "store_value_invalid": (4, "owner_check_required"),
    "target_not_empty": (4, "owner_check_required"),
    "target_privileges_invalid": (4, "owner_check_required"),
}
_EVIDENCE = "run_id=44444444-4444-4444-8444-444444444444 archive_sha256=" + "ab" * 32


def test_pg_restore_cli_table_covers_every_engine_code() -> None:
    assert set(_RESTORE_CLI_TABLE) == set(pg_restore._RESTORE_CODES)


def _stub_restore(
    monkeypatch: pytest.MonkeyPatch, outcome: BaseException | pg_restore.PgRestoreResult
) -> list[tuple[object, ...]]:
    seen: list[tuple[object, ...]] = []

    def restore(
        config: CairnConfig,
        bundle_path: Path,
        *,
        owner_password_file: Path,
        attest_trusted_source: bool,
        accept_unreadable_texts: bool,
    ) -> pg_restore.PgRestoreResult:
        seen.append(
            (
                bundle_path,
                owner_password_file,
                attest_trusted_source,
                *(["accepted"] if accept_unreadable_texts else []),
            )
        )
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(pg_restore, "restore_pg_bundle", restore)
    return seen


def _restore_argv(bundle: Path, password: Path, *, attested: bool = True) -> list[str]:
    return [
        "restore",
        "--bundle",
        str(bundle),
        "--owner-password-file",
        str(password),
        *(["--attest-trusted-source"] if attested else []),
    ]


@pytest.mark.parametrize("attested", [True, False])
def test_pg_restore_cli_reports_the_activated_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attested: bool,
) -> None:
    config, password = _restore_config(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda _, **__: config)
    run_id = uuid4()
    seen = _stub_restore(monkeypatch, pg_restore.PgRestoreResult(run_id, 2))
    bundle = tmp_path / "bundle"
    assert cli.main(_restore_argv(bundle, password, attested=attested)) == 0
    # The flag is passed on; without it the engine refuses in its own order.
    assert seen == [(bundle, password, attested)]
    assert _cli_payload(capsys.readouterr(), "out") == {
        "status": "ok",
        "operation": "restore",
        "store": "postgres",
        "instance_id": str(INSTANCE_ID),
        "bundle": str(bundle),
        "run_id": str(run_id),
        "pending_projection": 2,
    }


_UNREADABLE = UnreadableTexts(1, 1, 2, (str(UUID(int=1)), str(UUID(int=2))))
_UNREADABLE_PAYLOAD = {
    "bodies": 1,
    "reasons": 1,
    "facts": 2,
    "fact_ids": [str(UUID(int=1)), str(UUID(int=2))],
}


def test_pg_restore_cli_names_unreadable_facts_and_reports_accepted_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, password = _restore_config(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda _, **__: config)
    argv = _restore_argv(tmp_path / "bundle", password)
    refusal = pg_restore.PgRestoreError(
        "stored_text_unreadable", unreadable=_UNREADABLE
    )
    _stub_restore(monkeypatch, refusal)
    assert cli.main(argv) == 4
    assert _cli_payload(capsys.readouterr(), "err") == {
        "status": "error",
        "code": "stored_text_unreadable",
        "recovery": "restore_target_dirty",
        "unreadable_texts": _UNREADABLE_PAYLOAD,
    }
    result = pg_restore.PgRestoreResult(uuid4(), 0, _UNREADABLE)
    seen = _stub_restore(monkeypatch, result)
    assert cli.main([*argv, "--accept-unreadable-texts"]) == 0
    assert seen == [(tmp_path / "bundle", password, True, "accepted")]
    printed = _cli_payload(capsys.readouterr(), "out")
    assert printed["unreadable_texts"] == _UNREADABLE_PAYLOAD


@pytest.mark.parametrize("code", sorted(_RESTORE_CLI_TABLE))
def test_pg_restore_cli_reports_each_code_with_its_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    code: str,
) -> None:
    config, password = _restore_config(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda _, **__: config)
    detail = {
        "postgres_version_unsupported": "server_version_num=170012, pg_dump=16, "
        "pg_restore=17",
        "activation_outcome_unknown": _EVIDENCE,
    }.get(code, "")
    _stub_restore(
        monkeypatch, pg_restore.PgRestoreError(cast(Any, code), detail or "ignored")
    )
    exit_code, recovery = _RESTORE_CLI_TABLE[code]
    assert cli.main(_restore_argv(tmp_path / "bundle", password)) == exit_code
    expected = {"status": "error", "code": code, "recovery": recovery}
    if detail:
        expected["detail"] = detail
    assert _cli_payload(capsys.readouterr(), "err") == expected


def _noted(error: BaseException, *notes: str) -> BaseException:
    for note in notes:
        error.add_note(note)
    return error


@pytest.mark.parametrize(
    ("failure", "exit_code", "expected"),
    [
        # The verdict of the last commit decides over the code.
        (
            _noted(
                pg_restore.PgRestoreError("data_unavailable"), "target is activated"
            ),
            3,
            {"code": "data_unavailable", "recovery": "preserve_target"},
        ),
        (
            _noted(KeyboardInterrupt(), "target is activated"),
            3,
            {"code": "restore_interrupted", "recovery": "preserve_target"},
        ),
        (
            _noted(KeyboardInterrupt(), "activation_receipt_conflict"),
            3,
            {"code": "restore_interrupted", "recovery": "preserve_target"},
        ),
        *(
            (
                _noted(KeyboardInterrupt(), note),
                3,
                {"code": "restore_interrupted", "recovery": "restore_target_dirty"},
            )
            for note in (
                "post_load_committed",
                "post_load_failed",
                "post_load_outcome_unknown",
                "activation_failed",
            )
        ),
        (
            _noted(KeyboardInterrupt(), f"activation_outcome_unknown: {_EVIDENCE}"),
            3,
            {
                "code": "restore_interrupted",
                "recovery": "owner_check_required",
                "detail": _EVIDENCE,
            },
        ),
        # No verdict: the interrupt may have come during the load.
        (
            KeyboardInterrupt(),
            3,
            {"code": "restore_interrupted", "recovery": "owner_check_required"},
        ),
        # Only closed notes are read, and none is echoed.
        (
            _noted(KeyboardInterrupt(), _PG_CANARY.decode()),
            3,
            {"code": "restore_interrupted", "recovery": "owner_check_required"},
        ),
        (
            _noted(
                KeyboardInterrupt(),
                f"activation_outcome_unknown: {_PG_CANARY.decode()}",
            ),
            3,
            {"code": "restore_interrupted", "recovery": "owner_check_required"},
        ),
        (
            _noted(KeyboardInterrupt(), "target is activated", "activation_failed"),
            3,
            {"code": "restore_interrupted", "recovery": "owner_check_required"},
        ),
        (
            RuntimeError(_PG_CANARY.decode()),
            3,
            {"code": "internal_error", "recovery": "owner_check_required"},
        ),
    ],
)
def test_pg_restore_cli_reads_the_settlement_verdict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: BaseException,
    exit_code: int,
    expected: dict[str, str],
) -> None:
    config, password = _restore_config(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda _, **__: config)
    _stub_restore(monkeypatch, failure)
    assert cli.main(_restore_argv(tmp_path / "bundle", password)) == exit_code
    captured = capsys.readouterr()
    assert _cli_payload(captured, "err") == {"status": "error", **expected}
    assert _PG_CANARY.decode() not in captured.err


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("unattested", "provenance_unattested"),
        ("wrong_instance", "instance_mismatch"),
        ("wrong_instance_unattested", "instance_mismatch"),
        ("sqlite_bundle", "manifest_invalid"),
    ],
)
def test_pg_restore_cli_refuses_a_bundle_before_any_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    code: str,
) -> None:
    """The real engine through the command: the identity, then the
    attestation, then nothing but the manifest has been read. A SQLite v1
    bundle is refused by the PostgreSQL restore in the same way."""
    config, password = _restore_config(tmp_path)
    if case.startswith("wrong_instance"):
        config = config.model_copy(update={"instance_id": OTHER_INSTANCE_ID})
    bundle = tmp_path / "bundle"
    if case == "sqlite_bundle":
        _v1_bundle_fixture(bundle)
    else:
        _restore_bundle_fixture(bundle)
    monkeypatch.setattr(cli, "load_config", lambda _, **__: config)
    connected: list[object] = []
    monkeypatch.setattr(psycopg, "connect", lambda **_: connected.append(True))
    monkeypatch.setattr(
        pg_restore._RestoreConnection, "connect", lambda **_: connected.append(True)
    )
    staged: list[str] = []
    monkeypatch.setattr(pg_restore, "mkdtemp", lambda **_: staged.append("stage"))
    attested = case not in {"unattested", "wrong_instance_unattested"}
    with _recording_opens() as opened:
        result = cli.main(_restore_argv(bundle, password, attested=attested))
    assert result == 4
    assert _cli_payload(capsys.readouterr(), "err") == {
        "status": "error",
        "code": code,
        "recovery": _RESTORE_CLI_TABLE[code][1],
    }
    assert connected == staged == []
    # Every file of the test, the owner's and the application's password
    # files included, is under tmp_path: only the manifest was opened.
    assert config.store is not None
    assert password.is_relative_to(tmp_path)
    assert config.store.password_file.is_relative_to(tmp_path)
    assert [path for path in opened if path.startswith(str(tmp_path))] == [
        str(bundle / MANIFEST_FILENAME)
    ]


_DRIVER_LOG_SCRIPT = """
import logging
import sys

from cairn.operations import pg_backup


def interrupted(*args, **kwargs):
    # What psycopg logs when Ctrl-C's query cancellation cannot connect.
    logging.getLogger("psycopg").warning("query cancellation failed: %s", sys.argv[1])
    raise KeyboardInterrupt


pg_backup.create_pg_backup = interrupted
from cairn.runtime import cli

sys.exit(cli.main(sys.argv[2:]))
"""


def test_pg_backup_cli_withholds_the_driver_log_on_an_interrupt(tmp_path: Path) -> None:
    """In a process of its own, where an unconfigured logger's warning
    would reach stderr through logging's last-resort handler."""
    config, password = _pg_backup_config(tmp_path)
    config_file = _config_file(tmp_path / "config.yaml", config)
    canary = 'connection to server at "192.0.2.1", port 5999 failed'
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            _DRIVER_LOG_SCRIPT,
            canary,
            "backup",
            "--config",
            str(config_file),
            "--output",
            str(tmp_path / "backups"),
            "--backup-password-file",
            str(password),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (done.returncode, done.stdout) == (3, "")
    assert done.stderr == '{"code": "backup_interrupted", "status": "error"}\n'


@pytest.mark.parametrize("failure", [ImportError, KeyboardInterrupt])
@pytest.mark.parametrize("command", ["backup", "restore"])
def test_pg_cli_reports_an_engine_import_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    failure: type[BaseException],
) -> None:
    config, password = _restore_config(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda _, **__: config)

    class Broken(ModuleType):
        def __getattr__(self, name: str) -> NoReturn:
            raise failure(_PG_CANARY.decode())

    module = f"cairn.operations.pg_{command}"
    monkeypatch.setitem(sys.modules, module, Broken(module))
    if command == "backup":
        argv = [
            "backup",
            "--output",
            str(tmp_path / "backups"),
            "--backup-password-file",
            str(password),
        ]
    else:
        argv = _restore_argv(tmp_path / "bundle", password)
    assert cli.main(argv) == 3
    captured = capsys.readouterr()
    code = "internal_error" if failure is ImportError else f"{command}_interrupted"
    expected = {"status": "error", "code": code}
    if command == "restore":
        # The engine never ran.
        expected["recovery"] = "fix_and_retry"
    assert _cli_payload(captured, "err") == expected
    assert _PG_CANARY.decode() not in captured.err


class _BrokenStdout:
    def fileno(self) -> int:
        raise UnsupportedOperation

    def write(self, text: str) -> int:
        raise OSError(errno.EPIPE, _PG_CANARY.decode())


def _engine_argv(command: str, tmp_path: Path, password: Path) -> list[str]:
    if command == "restore":
        return _restore_argv(tmp_path / "bundle", password)
    output = str(tmp_path / "backups")
    return ["backup", "--output", output, "--backup-password-file", str(password)]


@pytest.mark.parametrize("broken", ["stdout", "both"])
@pytest.mark.parametrize("command", ["backup", "restore"])
def test_pg_cli_reports_a_lost_success_line_as_a_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    broken: str,
) -> None:
    """The engine succeeded; only the report on stdout failed. That is said
    on stderr, exit 3, and for restore the activated target is kept. If
    stderr fails too, the closed line stays with the exit status."""
    config, password = _restore_config(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda _, **__: config)
    bundle = tmp_path / "bundle"
    run_id = uuid4()
    if command == "backup":
        monkeypatch.setattr(
            pg_backup,
            "create_pg_backup",
            lambda *args, **kwargs: PgBackupResult(INSTANCE_ID, bundle, NOW, (), ()),
        )
        expected = {"code": "backup_report_failed", "bundle": str(bundle)}
    else:
        _stub_restore(monkeypatch, pg_restore.PgRestoreResult(run_id, 0))
        expected = {
            "code": "restore_report_failed",
            "recovery": "preserve_target",
            "run_id": str(run_id),
        }
    monkeypatch.setattr(sys, "stdout", _BrokenStdout())
    if broken == "both":
        monkeypatch.setattr(sys, "stderr", _BrokenStdout())
    status = cli.main(_engine_argv(command, tmp_path, password))
    assert status == 3
    if broken == "both":
        assert isinstance(status, cli._ReportExit)
        assert status.diagnostic == {"status": "error", **expected}
        return
    err = capsys.readouterr().err
    assert _cli_payload(("", err), "err") == {"status": "error", **expected}
    assert _PG_CANARY.decode() not in err


def _send_sigint() -> None:
    """A real Ctrl-C to this process, handled at its next check."""
    os.kill(os.getpid(), signal.SIGINT)


def _recorded_signals(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Every handler change made through ``signal.signal``, by signal."""
    changed: list[int] = []
    real = signal.signal

    def record(signum: int, handler: Any) -> Any:
        changed.append(signum)
        return real(signum, handler)

    monkeypatch.setattr(signal, "signal", record)
    return changed


@pytest.mark.parametrize("command", ["backup", "restore"])
def test_pg_cli_reports_a_ctrl_c_during_the_engine_as_interrupted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    assert threading.current_thread() is threading.main_thread()
    config, password = _restore_config(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda _, **__: config)

    def engine(*args: object, **kwargs: object) -> NoReturn:
        _send_sigint()
        time.sleep(5)
        raise AssertionError("the Ctrl-C did not reach the engine")

    monkeypatch.setattr(pg_backup, "create_pg_backup", engine)
    monkeypatch.setattr(pg_restore, "restore_pg_bundle", engine)
    changed = _recorded_signals(monkeypatch)
    handler = signal.getsignal(signal.SIGINT)
    assert cli.main(_engine_argv(command, tmp_path, password)) == 3
    assert signal.getsignal(signal.SIGINT) is handler
    assert signal.SIGINT in changed and signal.SIGTERM not in changed
    expected = {"status": "error", "code": f"{command}_interrupted"}
    if command == "restore":
        expected["recovery"] = "owner_check_required"
    assert _cli_payload(capsys.readouterr(), "err") == expected


class _InterruptingBackup:
    """A backup result whose first read during reporting meets a Ctrl-C."""

    members: tuple[object, ...] = ()
    audit_boundary: tuple[object, ...] = ()

    def __init__(self, bundle_path: Path) -> None:
        self.bundle_path = bundle_path

    @property
    def instance_id(self) -> UUID:
        _send_sigint()
        return INSTANCE_ID


class _InterruptingRestore:
    pending_projection = 0
    unreadable_texts = None

    def __init__(self, run_id: UUID) -> None:
        self._run_id = run_id

    @property
    def run_id(self) -> UUID:
        _send_sigint()
        return self._run_id


class _InterruptingNotes(list[str]):
    """Notes whose first inspection meets a second Ctrl-C."""

    def __len__(self) -> int:
        _send_sigint()
        return super().__len__()


@pytest.mark.parametrize(
    "point", ["backup_report", "restore_report", "restore_refusal"]
)
def test_pg_cli_ignores_a_ctrl_c_once_the_engine_has_finished(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    point: str,
) -> None:
    """A real Ctrl-C after the engine has returned, while the success line is
    built, or while a refusal's recovery is mapped, is ignored: the one JSON
    line and the exit status are unchanged. SIGINT's previous handler is
    restored afterwards, and SIGTERM's is never touched."""
    assert threading.current_thread() is threading.main_thread()
    config, password = _restore_config(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda _, **__: config)
    bundle = tmp_path / "bundle"
    run_id = uuid4()
    if point == "backup_report":
        monkeypatch.setattr(
            pg_backup, "create_pg_backup", lambda *a, **k: _InterruptingBackup(bundle)
        )
    else:
        refusal = pg_restore.PgRestoreError("data_unavailable")
        refusal.__notes__ = _InterruptingNotes(["target is activated"])
        _stub_restore(
            monkeypatch,
            cast(Any, _InterruptingRestore(run_id))
            if point == "restore_report"
            else refusal,
        )
    changed = _recorded_signals(monkeypatch)
    handler = signal.getsignal(signal.SIGINT)
    command = point.split("_")[0]
    try:
        status: int | None = cli.main(_engine_argv(command, tmp_path, password))
    except KeyboardInterrupt:
        status = None
    assert signal.getsignal(signal.SIGINT) is handler
    assert signal.SIGINT in changed and signal.SIGTERM not in changed
    captured = capsys.readouterr()
    if point == "backup_report":
        assert status == 0
        assert _cli_payload(captured, "out")["bundle"] == str(bundle)
    elif point == "restore_report":
        assert status == 0
        assert _cli_payload(captured, "out")["run_id"] == str(run_id)
    else:
        assert status == 3
        assert _cli_payload(captured, "err") == {
            "status": "error",
            "code": "data_unavailable",
            "recovery": "preserve_target",
        }


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("function", "extension_member"),
        ("sequence", "extension_member"),
        ("different-instance", "instance_mismatch"),
        ("definition", "catalogue_definition_mismatch"),
        ("history", "catalogue_history_mismatch"),
    ],
)
def test_pg_backup_live_snapshot_refusals_precede_output(
    tmp_path: Path,
    postgres_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    code: str,
) -> None:
    config, password = _pg_backup_config(tmp_path, postgres_database)
    initialise_instance(postgres_database.owner.login(), INSTANCE_ID, NOW)
    monkeypatch.setattr(pg_tools, "_tool_major", lambda _: 17)
    if change == "different-instance":
        config = config.model_copy(update={"instance_id": OTHER_INSTANCE_ID})
    else:
        with pg_connect(postgres_database.conninfo()) as admin:
            match change:
                case "function":
                    admin.execute(
                        "ALTER EXTENSION vector ADD FUNCTION cairn.octets(bytea)"
                    )
                case "sequence":
                    admin.execute("CREATE SEQUENCE cairn.backup_probe")
                    admin.execute(
                        "ALTER EXTENSION vector ADD SEQUENCE cairn.backup_probe"
                    )
                case "definition":
                    admin.execute("CREATE TABLE cairn.unexpected (a integer)")
                case "history":
                    admin.execute("SET LOCAL session_replication_role = replica")
                    admin.execute(
                        "UPDATE cairn.schema_migrations SET sql_sha256 = %s",
                        (bytes(32),),
                    )
    output = tmp_path / "backups"
    with pytest.raises(PgBackupError) as caught:
        create_pg_backup(
            config, output, backup_password_file=password, clock=lambda: NOW
        )
    _assert_closed_pg_error(caught.value, code)
    assert not output.exists()


@pytest.mark.postgres
@pytest.mark.parametrize(
    "postgres_empty_database", [EmptyDatabase(encoding="LATIN1")], indirect=True
)
def test_pg_backup_refuses_a_live_non_utf8_database(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password = _pg_backup_config(tmp_path, postgres_empty_database)
    monkeypatch.setattr(pg_tools, "_tool_major", lambda _: 17)
    output = tmp_path / "backups"
    with pytest.raises(PgBackupError) as caught:
        create_pg_backup(
            config, output, backup_password_file=password, clock=lambda: NOW
        )
    _assert_closed_pg_error(caught.value, "server_encoding_not_utf8")
    assert not output.exists()


type PgConnection = psycopg.Connection[Any]


def _pg_payload(
    connection: PgConnection,
    *,
    realm: str,
    principal: UUID,
    payload: bytes,
    expected_payload: bytes | None = None,
) -> int:
    assertion, evidence = str(uuid4()), str(uuid4())
    expected = payload if expected_payload is None else expected_payload
    digest = hashlib.sha256(expected).digest()
    connection.execute(
        "INSERT INTO cairn.assertions "
        "(assertion_id, realm_id, scope_segments, classification, source_type, "
        "principal_id, recorded_at) VALUES (%s, %s, '[]', 'internal', 'agent-claim', %s, %s)",
        (assertion, realm, str(principal), TS),
    )
    connection.execute(
        "INSERT INTO cairn.evidence_records "
        "(evidence_id, realm_id, scope_segments, classification, payload_digest, "
        "assertion_id, payload_length, recorded_at) "
        "VALUES (%s, %s, '[]', 'internal', %s, %s, %s, %s)",
        (evidence, realm, digest, assertion, len(expected), TS),
    )
    row = connection.execute(
        "INSERT INTO cairn.attic_payloads (evidence_id, payload, digest) "
        "VALUES (%s, %s, %s) RETURNING id",
        (evidence, payload, digest),
    ).fetchone()
    assert row is not None
    return int(row[0])


def _receipt_bytes(_value: None, receipt: MutationReceipt) -> bytes:
    """A canonical stored result that holds its receipt alone."""
    return json.dumps(
        {
            "mutation_receipt": {
                "command_digest": receipt.command_digest.hex(),
                "mutation_id": str(receipt.mutation_id),
            }
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def _no_replay(_stored: bytes) -> tuple[None, MutationReceipt]:
    raise AssertionError("a fresh key replays nothing")


def _pg_fact(
    connection: PgConnection,
    database: PostgresDatabase,
    config: CairnConfig,
    payload_id: int,
    principal: UUID,
) -> str:
    """A fact of the assertion ``_pg_payload`` made, and the audited ingest
    that accounts for it, with its stored result, under a lease of its own
    once the last owner of ``database`` has let it go."""
    fact_id = uuid4()
    row = connection.execute(
        "INSERT INTO cairn.facts (fact_id, realm_id, scope_segments, body, trust, "
        "classification, assertion_id, recorded_at) "
        "SELECT %s, e.realm_id, '[]', %s, 'candidate', 'internal', e.assertion_id, %s "
        "FROM cairn.evidence_records e JOIN cairn.attic_payloads p USING (evidence_id) "
        "WHERE p.id = %s RETURNING assertion_id",
        (str(fact_id), b"pending projection", TS, payload_id),
    ).fetchone()
    assert row is not None
    lease_free(database)
    owner = ownership.open_owner(config)
    try:
        CatalogueTransactions(
            owner.acquire().store,
            writer_gate=threading.Lock(),
            clock=lambda: NOW,
            uuid_factory=uuid4,
        ).mutate_idempotent(
            AuditDraft(
                chain_kind=ChainKind.REALM,
                chain_identity=REALM,
                principal_id=principal,
                credential_verifier_id=None,
                grant_id=None,
                action_kind=ActionKind.DATA,
                action_code="ingest",
                source_scope=None,
                requested_scope=Scope(REALM, ()),
                target_scope=None,
                outcome=Outcome.ALLOW,
                reason_code="assertion_ingested",
                affected_assertion_ids=(UUID(row[0]),),
                affected_fact_ids=(fact_id,),
                affected_evidence_ids=(),
                affected_grant_ids=(),
                classification_transition=None,
                trust_transition=None,
                evidence_reference=None,
                evidence_digest=None,
                correlation_id=uuid4(),
                idempotency_key=None,
                mutation_id=None,
                command_digest=None,
                replay_of_mutation_id=None,
                safe_request_fingerprint=None,
            ),
            principal_id=principal,
            operation="ingest",
            idempotency_key=uuid4(),
            command_digest=bytes(32),
            result_schema="cairn.authority.assertion/v1",
            mutation=lambda _tx: None,
            encode=_receipt_bytes,
            decode=_no_replay,
        )
    finally:
        owner.release()
    return str(fact_id)


def _pg_data_rows(connection: PgConnection) -> dict[tuple[str, str], list[str]]:
    """Every row of each table whose data the backup carries."""
    return {
        (schema, table): sorted(
            repr(row)
            for row in connection.execute(
                psycopg.sql.SQL("SELECT * FROM {}").format(
                    psycopg.sql.Identifier(schema, table)
                )
            ).fetchall()
        )
        for schema, table in TARGET_TABLES
        if schema == "cairn" and table not in {"instance_gate", "store_activation"}
    }


@pytest.mark.postgres
def test_pg_backup_restores_the_exported_snapshot_while_writes_commit(
    tmp_path: Path,
    postgres_database: PostgresDatabase,
    postgres_empty_database: PostgresDatabase,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = postgres_tools(pytestconfig)
    use_container_runner(monkeypatch, tools.docker, tools.container, tmp_path)
    config, password = _pg_backup_config(tmp_path, postgres_database)
    initialise_instance(postgres_database.owner.login(), INSTANCE_ID, NOW)

    def bootstrap(realm: str) -> UUID:
        lease_free(postgres_database)
        return bootstrap_realm(
            config,
            realm_id=realm,
            label=realm,
            clock=lambda: NOW,
            uuid_factory=uuid4,
            entropy=os.urandom,
        ).principal_id

    principal = bootstrap(REALM)
    source = postgres_database.conninfo()
    archive_payload = b"before export\x00\xff"
    with pg_connect(source) as writer:
        first_id = _pg_payload(
            writer, realm=REALM, principal=principal, payload=archive_payload
        )
        writer.execute(
            "INSERT INTO cairn_index.attic_search (payload_id, vector) VALUES (%s, NULL)",
            (first_id,),
        )
    with pg_connect(source, autocommit=True) as observer:
        before_heads = pg_backup._audit_boundary(observer)
        before_rows = _pg_data_rows(observer)
        before_payloads = observer.execute(
            "SELECT id, evidence_id, payload, digest FROM cairn.attic_payloads ORDER BY id"
        ).fetchall()
        for table in (
            "cairn.instance_gate",
            "cairn.store_activation",
            "cairn_index.attic_search",
        ):
            assert observer.execute(
                psycopg.sql.SQL("SELECT count(*) FROM {}").format(
                    psycopg.sql.Identifier(*table.split("."))
                )
            ).fetchone() == (1,)

    read_heads = pg_backup._audit_boundary

    def after_export(control: PgConnection) -> tuple[AuditChainHead, ...]:
        assert control.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS
        bootstrap("after-export")
        with pg_connect(source, autocommit=True) as committed:
            # The commit moved a head that the snapshot's head read must not see.
            assert read_heads(committed) != before_heads
        return read_heads(control)

    monkeypatch.setattr(pg_backup, "_audit_boundary", after_export)
    dump = pg_backup._dump

    def dump_with_writes(
        login: PgLogin, snapshot: str, archive: BinaryIO
    ) -> BundleMember:
        with ThreadPoolExecutor(max_workers=1) as executor:
            with (
                pg_connect(source) as blocker,
                pg_connect(source, autocommit=True) as observer,
            ):
                blocker.execute(
                    "LOCK TABLE cairn.memory_proposal_decisions "
                    "IN ACCESS EXCLUSIVE MODE NOWAIT"
                )
                pending = executor.submit(dump, login, snapshot, archive)
                deadline = time.monotonic() + 15
                while True:
                    if pending.done():
                        pending.result()
                        pytest.fail("pg_dump exited before waiting for the lock")
                    waiting = observer.execute(
                        "SELECT EXISTS (SELECT FROM pg_stat_activity "
                        "WHERE datname = current_database() AND usename = 'cairn_backup' "
                        "AND wait_event_type = 'Lock' AND %s = ANY(pg_blocking_pids(pid)))",
                        (blocker.info.backend_pid,),
                    ).fetchone()
                    if waiting == (True,):
                        break
                    assert time.monotonic() < deadline, (
                        "pg_dump did not wait for the lock"
                    )
                    time.sleep(0.01)

                # The writer uses only its tables. Opening a new serving
                # owner here would run a definition check on the locked table.
                with pg_connect(postgres_database.app.conninfo()) as writer:
                    # Fail, not hang, if the writer ever meets the locked table.
                    writer.execute("SET lock_timeout = '15s'")
                    writer.execute(
                        "INSERT INTO cairn.realms (realm_id, created_at) VALUES (%s, %s)",
                        ("during-dump", TS),
                    )
                    writer.execute(
                        "INSERT INTO cairn.audit_heads "
                        "(chain_kind, chain_identity, last_sequence, last_hash) "
                        "VALUES ('realm', %s, 0, %s)",
                        ("during-dump", bytes(32)),
                    )
                    late_id = _pg_payload(
                        writer,
                        realm="during-dump",
                        principal=principal,
                        payload=b"committed while the dump was blocked",
                    )
                    assert late_id > first_id
                assert not pending.done()
            return pending.result(timeout=15)

    monkeypatch.setattr(pg_backup, "_dump", dump_with_writes)
    result = create_pg_backup(
        config, tmp_path / "backups", backup_password_file=password, clock=lambda: NOW
    )
    manifest = read_manifest(result.bundle_path)
    assert result.audit_boundary == before_heads
    assert manifest["audit_boundary"] == [asdict(head) for head in before_heads]
    assert member_digests_verify(result.bundle_path, manifest)
    with pg_connect(source) as observer:
        assert read_heads(observer) != before_heads
        assert observer.execute(
            "SELECT realm_id FROM cairn.realms ORDER BY realm_id"
        ).fetchall() == [(REALM,), ("after-export",), ("during-dump",)]
        assert observer.execute(
            "SELECT count(*) FROM cairn.attic_payloads"
        ).fetchone() == (2,)

    target = postgres_empty_database
    owner_password = password.with_name("cairn_owner")
    owner_password.write_text(target.owner.password + "\n")
    owner_password.chmod(0o600)
    assert config.store is not None
    owner_login = build_login(
        config.store.model_copy(
            update={
                "database": target.dbname,
                "user": target.owner.user,
                "password_file": owner_password,
            }
        )
    )
    with (result.bundle_path / pg_backup.ARCHIVE_NAME).open(
        "rb", buffering=0
    ) as archive:
        pg_tools.restore(
            archive,
            login=owner_login,
            options=(
                "--single-transaction",
                "--no-owner",
                "--no-acl",
                "--exit-on-error",
            ),
        )
    with pg_connect(target.conninfo()) as restored:
        assert read_heads(restored) == before_heads
        assert _pg_data_rows(restored) == before_rows
        assert restored.execute("SELECT realm_id FROM cairn.realms").fetchall() == [
            (REALM,)
        ]
        assert (
            restored.execute(
                "SELECT id, evidence_id, payload, digest FROM cairn.attic_payloads ORDER BY id"
            ).fetchall()
            == before_payloads
        )
        assert before_payloads[0][2] == archive_payload
        for schema, table in TARGET_TABLES:
            if schema == "cairn_index" or table in {
                "instance_gate",
                "store_activation",
            }:
                assert restored.execute(
                    psycopg.sql.SQL("SELECT count(*) FROM {}").format(
                        psycopg.sql.Identifier(schema, table)
                    )
                ).fetchone() == (0,)
        assert _pg_payload(
            restored, realm=REALM, principal=principal, payload=b"inserted on restore"
        ) > max(row[0] for row in before_payloads)


# PostgreSQL restore load, slice 8.4.


def _restore_bundle_fixture(
    bundle: Path, payload: bytes = _PG_CHUNK_CANARY
) -> dict[str, Any]:
    bundle.mkdir()
    baseline = load_pg_migration_set()
    manifest = {
        "schema_version": pg_backup.PG_BACKUP_SCHEMA_VERSION,
        "store": "postgres",
        "instance_id": str(INSTANCE_ID),
        "created_at": TS,
        "server_version_num": 170012,
        "pgvector_version": EXTENSION_VERSION,
        "pgvector_schema": "public",
        "definition_digest": baseline.definition_digest,
        "migration_history": [
            {"version": m.version, "name": m.name, "sql_sha256": m.sha256.hex()}
            for m in baseline.migrations
        ],
        "audit_boundary": [
            {
                "chain_kind": "realm",
                "chain_identity": REALM,
                "sequence": 0,
                "head_digest": "0" * 64,
            }
        ],
        "members": [
            {
                "name": pg_backup.ARCHIVE_NAME,
                "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        ],
    }
    (bundle / pg_backup.ARCHIVE_NAME).write_bytes(payload)
    (bundle / MANIFEST_FILENAME).write_text(json.dumps(manifest))
    return manifest


def _v1_bundle_fixture(bundle: Path) -> Path:
    """A ``cairn.backup/v1`` bundle as a Cairn 2.x SQLite instance wrote it:
    a fixed manifest and catalogue member, built without SQLite, which
    Cairn v3 can no longer write or read."""
    payload = b"SQLite format 3\x00" + bytes(84)
    bundle.mkdir()
    (bundle / "catalogue.sqlite3").write_bytes(payload)
    manifest = {
        "schema_version": "cairn.backup/v1",
        "instance_id": str(INSTANCE_ID),
        "created_at": TS,
        "catalogue_schema_version": 13,
        "audit_boundary": [
            {
                "chain_kind": "realm",
                "chain_identity": REALM,
                "sequence": 0,
                "head_digest": "0" * 64,
            }
        ],
        "members": [
            {
                "name": "catalogue.sqlite3",
                "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        ],
    }
    (bundle / MANIFEST_FILENAME).write_text(json.dumps(manifest, indent=2))
    return bundle


def _restore_config(
    tmp_path: Path, database: PostgresDatabase | None = None
) -> tuple[CairnConfig, Path]:
    config, backup_password = _pg_backup_config(tmp_path, database)
    owner_password = backup_password.with_name("cairn_owner")
    owner_password.write_text(
        (_PG_CANARY.decode() if database is None else database.owner.password) + "\n"
    )
    owner_password.chmod(0o600)
    return config, owner_password


def _restore_action(
    config: CairnConfig, bundle: Path, password: Path, *, attested: bool = True
) -> None:
    pg_restore._load_pg_restore(
        config, bundle, owner_password_file=password, attest_trusted_source=attested
    )


class _ReachedInRestore(Exception):
    """Raised instead of pytest.fail by test code that restore calls.

    pytest.fail raises a BaseException, which restore's boundary turns into a
    plain KeyboardInterrupt, and pytest then stops the whole session. This
    becomes a closed code, so the test also records the reason in its own list
    and asserts that the list is empty once restore returns.
    """


def _reached(reasons: list[str], reason: str) -> NoReturn:
    reasons.append(reason)
    raise _ReachedInRestore(reason)


def _restore_code(action: Callable[[], object], *, detail: str = "") -> str:
    with pytest.raises(pg_restore.PgRestoreError) as caught:
        action()
    error = caught.value
    assert error.detail == detail
    assert str(error) == (f"{error.code}: {detail}" if detail else error.code)
    _assert_pg_frames_clean(error, "_load_pg_restore")
    assert error.__cause__ is error.__context__ is None
    return error.code


class _RestoreTarget:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.events: list[str] = []
        self.archive: FileIO | None = None
        self.payload = _PG_CHUNK_CANARY
        self.stage_directory: Path | None = None
        self.toc = _pg_toc()
        self.schema = b"SET client_encoding = 'UTF8';\n"
        self.schemas = [0, 0, 0]
        # One list of rows per event-trigger read; none once they run out.
        self.event_triggers: list[list[tuple[str]]] = []
        self.roles: list[str] = []
        self.owner_session = ("UTF8", "UTF8", "cairn_owner", "cairn_owner")
        self.app_session = ("UTF8", "UTF8", "cairn_app", "cairn_app")
        self.role_rows = [
            (role, *ROLE_COLUMNS.values())
            for role in ("cairn_app", "cairn_backup", "cairn_owner")
        ]
        self.memberships: list[tuple[Any, ...]] = []
        self.vector = [
            (
                "public",
                "public",
                "{public}",
                EXTENSION_VERSION,
                "123",
                "false",
                "false",
                "0",
            )
        ]
        self.usage = [(True, True, True)]
        self.preflight_vector: list[tuple[Any, ...]] | None = None
        self.default_privileges = 0
        self.grants = {
            "cairn_owner": [("CONNECT",), ("CREATE",)],
            "cairn_app": [("CONNECT",)],
            "cairn_backup": [("CONNECT",)],
            "public": [],
        }
        self.active: tuple[bool] | None = (False,)
        self.prior_active = False
        self.inspect_failure: BaseException | None = None
        self.runner_failure: BaseException | None = None
        self.connect_failure: BaseException | None = None
        self.probe_connect_failure: BaseException | None = None
        self.lease_failure: BaseException | None = None
        self.version_failure: pg_tools.ToolError | None = None
        self.load_timeouts: list[float | None] = []

        target = self

        class Lease:
            holder = object()

            def __init__(
                self, login: PgLogin, *, run_id: UUID, propagate_connect_error: bool
            ) -> None:
                assert login.user == "cairn_owner"
                assert run_id.version == 4

            def acquire(self) -> None:
                target.events.append("acquire")
                if target.lease_failure:
                    raise target.lease_failure

            def check(self) -> None:
                assert target.events.count("acquire") == 1
                target.events.append("lease check")

            def release(self) -> None:
                target.events.append("release")

        monkeypatch.setattr(pg_restore, "PostgresLease", Lease)
        monkeypatch.setattr(psycopg, "connect", self.connect)
        monkeypatch.setattr(pg_restore._RestoreConnection, "connect", self.connect)
        monkeypatch.setattr(pg_tools, "check_versions", self.check_versions)
        monkeypatch.setattr(pg_tools, "restore", self.restore)

    def connect(
        self,
        *,
        user: str,
        hostaddr: str,
        password: str,
        autocommit: bool,
        **_kwargs: Any,
    ) -> Any:
        assert autocommit and hostaddr == "127.0.0.1"
        assert password == (_PG_CANARY.decode() if user == "cairn_owner" else "unused")
        self.roles.append(user)
        if self.connect_failure:
            raise self.connect_failure
        if "load" in self.events and self.probe_connect_failure:
            raise self.probe_connect_failure
        settings = self.owner_session if user == "cairn_owner" else self.app_session
        target = self

        class Control:
            info = SimpleNamespace(server_version=170012)
            opening: tuple[str, ...] = ()

            def execute(self, sql: str, parameters: Any = None) -> Any:
                if len(self.opening) < 2:
                    self.opening += (sql,)
                    assert (
                        self.opening
                        == (
                            "BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY",
                            "SET LOCAL search_path = pg_catalog, pg_temp; SET LOCAL jit = off",
                        )[: len(self.opening)]
                    )
                    return None
                rows: list[Any]
                if sql == EXTENSION_STATE:
                    target.events.append("vector")
                    rows = target.vector
                    if (
                        "versions" in target.events
                        and target.preflight_vector is not None
                    ):
                        rows = target.preflight_vector
                elif sql == pg_restore._CONTROL:
                    target.events.append(f"settings:{user}")
                    rows = [settings]
                elif sql == _PRESENT:
                    assert parameters == {"schemas": ["cairn", "cairn_index"]}
                    target.events.append("empty")
                    rows = [(target.schemas.pop(0),)]
                elif sql == pg_restore._EVENT_TRIGGERS:
                    rows = target.event_triggers.pop(0) if target.event_triggers else []
                elif sql == pg_restore._ROLE_STATE:
                    assert parameters == (["cairn_app", "cairn_backup", "cairn_owner"],)
                    rows = target.role_rows
                elif sql == pg_restore._DATABASE_PRIVILEGES:
                    privileges, role = parameters
                    rows = [row for row in target.grants[role] if row[0] in privileges]
                elif sql == _DEFAULT_PRIVILEGES:
                    assert parameters == {
                        "roles": ["cairn_app", "cairn_backup", "cairn_owner"]
                    }
                    rows = [(target.default_privileges,)]
                elif sql == _EXTENSION:
                    assert set(parameters.values()) == {
                        "cairn_owner",
                        "cairn_app",
                        "cairn_backup",
                        "vector",
                    }
                    rows = target.usage
                elif sql == pg_restore._LOAD_ACTIVE:
                    assert user == "cairn_owner"
                    assert parameters == (r"^cairn-restore-[0-9a-f]{32}$",)
                    if "load" in target.events:
                        target.events.append("settled")
                        rows = [target.active] if target.active is not None else []
                    else:
                        target.events.append("prior load")
                        rows = [(target.prior_active,)]
                else:
                    assert "pg_auth_members" in sql, sql
                    rows = target.memberships
                return SimpleNamespace(
                    fetchone=lambda: rows[0] if rows else None, fetchall=lambda: rows
                )

            def close(self) -> None:
                target.events.append(f"close:{user}")

        return Control()

    def check_versions(self, version: int) -> None:
        assert version == 170012
        self.events.append("versions")
        if self.version_failure:
            raise self.version_failure

    def restore(
        self,
        archive: FileIO,
        *,
        login: PgLogin | None = None,
        stdout: BinaryIO | None = None,
        options: tuple[str, ...],
        timeout: float | None = None,
    ) -> None:
        if self.archive is None:
            self.archive = archive
        assert archive is self.archive
        assert os.fstat(archive.fileno()).st_mode & 0o777 == 0o600
        assert archive.tell() == 0
        assert archive.read() == self.payload
        if login is None:
            assert stdout is not None
            [option] = options
            self.events.append(option)
            if self.inspect_failure:
                raise self.inspect_failure
            stdout.write({"-l": self.toc, "-s": self.schema}[option])
        else:
            self.events.append("load")
            self.load_timeouts.append(timeout)
            assert options == (
                "--single-transaction",
                "--no-owner",
                "--no-acl",
                "--exit-on-error",
            )
            assert login.user == "cairn_owner"
            application = dict(login.parameters)["application_name"]
            prefix, value = application.rsplit("-", 1)
            assert prefix == "cairn-restore" and UUID(hex=value).hex == value
            assert self.events[-2:] == ["lease check", "load"]
            if self.runner_failure:
                raise self.runner_failure


@pytest.fixture
def pg_restore_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> _RestoreTarget:
    target = _RestoreTarget(monkeypatch)

    def private(*, prefix: str) -> str:
        directory = mkdtemp(prefix=prefix, dir=tmp_path)
        target.stage_directory = Path(directory)
        assert target.stage_directory.stat().st_mode & 0o777 == 0o700
        return directory

    monkeypatch.setattr(pg_restore, "mkdtemp", private)
    return target


def test_pg_restore_load_order_and_descriptor(
    tmp_path: Path, pg_restore_target: _RestoreTarget, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    open_regular = pg_restore._open_regular
    opened: list[str] = []

    def counted(path: Path) -> FileIO:
        opened.append(path.name)
        return open_regular(path)

    mock_calls: list[tuple[str, int]] = []

    def address(host: str, port: int) -> str:
        mock_calls.append((host, port))
        return "127.0.0.1"

    monkeypatch.setattr(ownership, "resolve_hostaddr", address)
    monkeypatch.setattr(pg_restore, "_open_regular", counted)
    _restore_action(config, bundle, password)

    target = pg_restore_target
    assert opened == [MANIFEST_FILENAME, pg_backup.ARCHIVE_NAME]
    assert mock_calls == [("127.0.0.1", 5432)]
    assert target.roles == ["cairn_owner", "cairn_owner", "cairn_app", "cairn_owner"]
    assert target.events == [
        "vector",
        "close:cairn_owner",
        "-l",
        "-s",
        "versions",
        "settings:cairn_owner",
        "empty",
        "vector",
        "close:cairn_owner",
        "settings:cairn_app",
        "close:cairn_app",
        "acquire",
        "prior load",
        "empty",
        "close:cairn_owner",
        "lease check",
        "load",
        "lease check",
        "release",
    ]
    assert target.archive is not None and target.archive.closed
    assert target.stage_directory is not None and not target.stage_directory.exists()


def test_pg_restore_stages_multiple_chunks_on_one_descriptor(
    tmp_path: Path, pg_restore_target: _RestoreTarget
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    target = pg_restore_target
    target.payload = b"\x00\xff" * (1 << 20) + b"last chunk"
    _restore_bundle_fixture(bundle, target.payload)
    _restore_action(config, bundle, password)
    assert target.events[-3:] == ["load", "lease check", "release"]
    assert target.archive is not None and target.archive.closed


@pytest.mark.parametrize(
    ("attested", "foreign", "code"),
    [
        (True, True, "instance_mismatch"),
        (False, True, "instance_mismatch"),
        (False, False, "provenance_unattested"),
    ],
)
def test_pg_restore_checks_identity_then_attestation_before_other_reads(
    tmp_path: Path,
    pg_restore_target: _RestoreTarget,
    monkeypatch: pytest.MonkeyPatch,
    attested: bool,
    foreign: bool,
    code: str,
) -> None:
    config, password = _restore_config(tmp_path)
    if foreign:
        config = config.model_copy(update={"instance_id": OTHER_INSTANCE_ID})
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    opened: list[str] = []
    original = pg_restore._open_regular

    def record(path: Path) -> FileIO:
        opened.append(path.name)
        return original(path)

    monkeypatch.setattr(pg_restore, "_open_regular", record)
    assert (
        _restore_code(
            partial(_restore_action, config, bundle, password, attested=attested)
        )
        == code
    )
    assert opened == [MANIFEST_FILENAME]
    assert pg_restore_target.roles == []
    assert pg_restore_target.stage_directory is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("unknown", None),
        ("schema_version", "cairn.backup/v1"),
        ("schema_version", "cairn.backup/v3"),
        ("store", "sqlite"),
        ("instance_id", []),
        ("instance_id", "not-a-uuid"),
        ("instance_id", INSTANCE_ID.hex),
        ("created_at", "yesterday"),
        ("created_at", TS.replace(".000000", ".0")),
        ("server_version_num", True),
        ("server_version_num", 0),
        ("pgvector_version", ""),
        ("pgvector_schema", []),
        ("definition_digest", "A" * 64),
        ("migration_history", []),
        ("migration_history", [1]),
        (
            "migration_history",
            [{"version": True, "name": "cairn", "sql_sha256": "0" * 64}],
        ),
        ("migration_history", [{"version": 1, "name": "", "sql_sha256": "0" * 64}]),
        ("migration_history", [{"version": 1, "name": "cairn", "sql_sha256": ""}]),
        ("audit_boundary", {}),
        ("audit_boundary", [{"extra": "unknown"}]),
        (
            "audit_boundary",
            [
                {
                    "chain_kind": "realm",
                    "chain_identity": REALM,
                    "sequence": True,
                    "head_digest": "0" * 64,
                }
            ],
        ),
        ("members", []),
        ("members", [{}, {}]),
        ("members", [1]),
        ("members", [{"name": "../catalogue.pgdump", "bytes": 0, "sha256": "0" * 64}]),
        ("members", [{"name": "catalogue.pgdump", "bytes": False, "sha256": "0" * 64}]),
        ("members", [{"name": "catalogue.pgdump", "bytes": -1, "sha256": "0" * 64}]),
        ("members", [{"name": "catalogue.pgdump", "bytes": 0, "sha256": ""}]),
    ],
)
def test_pg_restore_refuses_a_non_v2_manifest_before_the_target(
    tmp_path: Path, pg_restore_target: _RestoreTarget, field: str, value: object
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    document = _restore_bundle_fixture(bundle)
    document[field] = value
    (bundle / MANIFEST_FILENAME).write_text(json.dumps(document))
    assert (
        _restore_code(partial(_restore_action, config, bundle, password))
        == "manifest_invalid"
    )
    assert pg_restore_target.roles == []
    assert pg_restore_target.stage_directory is None


@pytest.mark.parametrize(
    "contents", [b'{"store":"postgres","store":"postgres"}', b"\xff", b"[", None]
)
def test_pg_restore_refuses_duplicate_fields_or_unreadable_manifest(
    tmp_path: Path, pg_restore_target: _RestoreTarget, contents: bytes | None
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    document = _restore_bundle_fixture(bundle)
    path = bundle / MANIFEST_FILENAME
    if contents is None:
        path.unlink()
    elif contents.startswith(b'{"store"'):
        path.write_text('{"store":"postgres",' + json.dumps(document)[1:])
    else:
        path.write_bytes(contents)
    assert _restore_code(partial(_restore_action, config, bundle, password)) == (
        "bundle_unreadable" if contents is None else "manifest_invalid"
    )
    assert pg_restore_target.roles == []


def test_pg_restore_refuses_an_oversized_regular_manifest_without_reading_it(
    tmp_path: Path, pg_restore_target: _RestoreTarget, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    with (bundle / MANIFEST_FILENAME).open("ab") as file:
        file.truncate((256 << 20) + 1)
    unexpected: list[str] = []

    class UnreadableManifest(FileIO):
        def read(self, size: int | None = -1, /) -> bytes:
            _reached(unexpected, "the oversized manifest was read")

    monkeypatch.setattr(pg_restore, "FileIO", UnreadableManifest)
    code = _restore_code(partial(_restore_action, config, bundle, password))
    assert unexpected == []
    assert code == "manifest_invalid"
    assert pg_restore_target.roles == []


def test_pg_restore_accepts_valid_manifest_above_the_old_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    fstat = os.fstat

    def manifest_stat(fd: int) -> SimpleNamespace:
        return SimpleNamespace(st_mode=fstat(fd).st_mode, st_size=(32 << 20) + 1)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", manifest_stat)
        manifest = pg_restore._read_manifest(bundle)
    assert manifest.instance_id == INSTANCE_ID


def test_pg_restore_bounds_manifest_read_if_the_file_grows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    path = bundle / MANIFEST_FILENAME
    stored = path.stat().st_size

    class GrowingManifest(FileIO):
        def read(self, size: int | None = -1, /) -> bytes:
            # Sized from the file, far below the cap: a read sized from the
            # cap would ask for 256 MiB whatever the manifest holds.
            assert size == stored + 1
            with path.open("ab") as writer:
                writer.write(b"  ")
            return super().read(size)

    monkeypatch.setattr(pg_restore, "FileIO", GrowingManifest)
    with pytest.raises(pg_restore.PgRestoreError) as caught:
        pg_restore._read_manifest(bundle)
    assert caught.value.code == "manifest_invalid"


def test_pg_restore_refuses_v1_without_touching_its_target(
    tmp_path: Path, pg_restore_target: _RestoreTarget
) -> None:
    bundle = _v1_bundle_fixture(tmp_path / "bundle")
    target, password = _restore_config(tmp_path)
    assert read_manifest(bundle)["schema_version"] == "cairn.backup/v1"
    assert (
        _restore_code(partial(_restore_action, target, bundle, password))
        == "manifest_invalid"
    )
    assert pg_restore_target.roles == []
    assert pg_restore_target.stage_directory is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("definition_digest", "0" * 64),
        ("pgvector_schema", "other"),
        ("pgvector_version", "0.8.8"),
        ("server_version_num", 160099),
        ("migration_history", None),
    ],
)
def test_pg_restore_refuses_incompatibility_before_staging(
    tmp_path: Path, pg_restore_target: _RestoreTarget, field: str, value: object
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    document = _restore_bundle_fixture(bundle)
    if field == "migration_history":
        document[field][0]["sql_sha256"] = "0" * 64
    else:
        document[field] = value
    (bundle / MANIFEST_FILENAME).write_text(json.dumps(document))
    assert (
        _restore_code(partial(_restore_action, config, bundle, password))
        == "bundle_incompatible"
    )
    assert pg_restore_target.stage_directory is None
    assert pg_restore_target.roles == (
        ["cairn_owner"] if field == "pgvector_schema" else []
    )


@pytest.mark.parametrize(
    "damage",
    ["digest", "truncated", "long", "oversized", "link", "fifo", "directory", "absent"],
)
def test_pg_restore_refuses_bad_member_before_running_the_tools(
    tmp_path: Path, pg_restore_target: _RestoreTarget, damage: str
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    # An empty FIFO otherwise agrees with both the declared length and hash.
    payload = b"" if damage == "fifo" else _PG_CHUNK_CANARY
    pg_restore_target.payload = payload
    _restore_bundle_fixture(bundle, payload)
    member = bundle / pg_backup.ARCHIVE_NAME
    if damage == "digest":
        member.write_bytes(b"!" * len(_PG_CHUNK_CANARY))
    elif damage == "truncated":
        payload = _PG_CHUNK_CANARY[:-1]
        member.write_bytes(payload)
        document = read_manifest(bundle)
        # An independently wrong byte count still refuses when the hash agrees.
        document["members"][0]["sha256"] = hashlib.sha256(payload).hexdigest()
        (bundle / MANIFEST_FILENAME).write_text(json.dumps(document))
    elif damage == "long":
        member.write_bytes(_PG_CHUNK_CANARY + b"!")
    elif damage == "oversized":
        with member.open("ab") as file:
            file.truncate(8 << 20)
    else:
        member.unlink()
        if damage == "link":
            path = tmp_path / "other"
            path.write_bytes(_PG_CHUNK_CANARY)
            member.symlink_to(path)
        elif damage == "fifo":
            os.mkfifo(member)
        elif damage == "directory":
            member.mkdir()
    unopenable = damage in {"link", "fifo", "directory", "absent"}
    assert _restore_code(partial(_restore_action, config, bundle, password)) == (
        "bundle_unreadable" if unopenable else "digest_mismatch"
    )
    assert pg_restore_target.events == ["vector", "close:cairn_owner"]
    assert (
        pg_restore_target.stage_directory is not None
        and not pg_restore_target.stage_directory.exists()
    )


@pytest.mark.parametrize("failing", ["open", "read"])
def test_pg_restore_does_not_call_an_unreadable_archive_damaged(
    tmp_path: Path,
    pg_restore_target: _RestoreTarget,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)

    class FailingFile(FileIO):
        def read(self, size: int | None = -1, /) -> bytes:
            raise OSError(errno.EIO, "Input/output error")

    original = pg_restore._open_regular

    def fail(path: Path) -> FileIO:
        if path.name != pg_backup.ARCHIVE_NAME:
            return original(path)
        if failing == "open":
            raise PermissionError(errno.EACCES, "Permission denied")
        return FailingFile(path, "r")

    monkeypatch.setattr(pg_restore, "_open_regular", fail)
    assert (
        _restore_code(partial(_restore_action, config, bundle, password))
        == "bundle_unreadable"
    )
    assert pg_restore_target.events == ["vector", "close:cairn_owner"]
    assert (
        pg_restore_target.stage_directory is not None
        and not pg_restore_target.stage_directory.exists()
    )


def test_pg_restore_bounds_reads_and_removes_only_its_own_staging(
    tmp_path: Path, pg_restore_target: _RestoreTarget, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)

    class RecordingFile(FileIO):
        def read(self, size: int | None = -1, /) -> bytes:
            assert size is not None and 0 < size <= len(_PG_CHUNK_CANARY) + 1
            return super().read(size)

    original = pg_restore._open_regular

    def record(path: Path) -> FileIO:
        if path.name == pg_backup.ARCHIVE_NAME:
            return RecordingFile(path, "r")
        return original(path)

    def mismatch(file: BinaryIO, chunk: bytes) -> None:
        assert pg_restore_target.stage_directory is not None
        (pg_restore_target.stage_directory / "foreign").write_bytes(b"untouched")
        assert isinstance(file, FileIO)
        file.write(b"!" * len(chunk))

    monkeypatch.setattr(pg_restore, "_open_regular", record)
    monkeypatch.setattr(pg_restore, "_write_all", mismatch)
    assert (
        _restore_code(partial(_restore_action, config, bundle, password))
        == "stage_failed"
    )
    assert pg_restore_target.stage_directory is not None
    assert {
        p.name: p.read_bytes() for p in pg_restore_target.stage_directory.iterdir()
    } == {"foreign": b"untouched"}
    assert "-l" not in pg_restore_target.events


@pytest.mark.parametrize(
    ("kind", "entry"),
    [
        ("extra", "TABLE DATA cairn instance_gate"),
        ("extra", "TABLE DATA cairn store_activation"),
        ("extra", "TABLE DATA cairn_index attic_search"),
        ("extra", "SCHEMA - foreign_schema"),
        ("extra", "TABLE foreign_schema realms"),
        ("extra", "COMMENT cairn TABLE realms"),
        ("missing", "TABLE cairn realms"),
        ("missing", "TABLE DATA cairn realms"),
        ("missing", "SEQUENCE SET cairn attic_payloads_id_seq"),
        ("missing", "SEQUENCE SET cairn projection_outbox_sequence_seq"),
        ("encoding", "LATIN1"),
        ("encoding", ""),
    ],
)
def test_pg_restore_checks_the_complete_archive_before_lease(
    tmp_path: Path, pg_restore_target: _RestoreTarget, kind: str, entry: str
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    target = pg_restore_target
    if kind == "extra":
        target.toc += b"9999; 0 0 " + entry.encode() + b" cairn_owner\n"
    elif kind == "missing":
        target.toc = b"\n".join(
            line
            for line in target.toc.split(b"\n")
            if b" " + entry.encode() + b" cairn_owner" not in line
        )
    else:
        target.schema = (
            b"" if not entry else b"SET client_encoding = 'LATIN1';\n" + target.schema
        )

    assert (
        _restore_code(partial(_restore_action, config, bundle, password))
        == "archive_invalid"
    )
    assert target.roles == ["cairn_owner"]
    assert "load" not in target.events and "acquire" not in target.events
    assert target.archive is not None and target.archive.closed


def test_pg_restore_preserves_an_offline_inspection_tool_refusal(
    tmp_path: Path, pg_restore_target: _RestoreTarget
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    pg_restore_target.inspect_failure = pg_tools.ToolError(
        "tool_unavailable", _PG_CANARY.decode()
    )
    assert (
        _restore_code(partial(_restore_action, config, bundle, password))
        == "tool_unavailable"
    )
    assert pg_restore_target.events == ["vector", "close:cairn_owner", "-l"]


def test_pg_restore_preserves_the_exact_version_detail(
    tmp_path: Path, pg_restore_target: _RestoreTarget
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    detail = "server_version_num=170012, pg_dump=17, pg_restore=16"
    pg_restore_target.version_failure = pg_tools.ToolError(
        "postgres_version_unsupported", detail
    )
    assert (
        _restore_code(partial(_restore_action, config, bundle, password), detail=detail)
        == "postgres_version_unsupported"
    )
    assert "acquire" not in pg_restore_target.events


@pytest.mark.parametrize(
    ("attribute", "value", "code"),
    [
        (
            "owner_session",
            ("LATIN1", "UTF8", "cairn_owner", "cairn_owner"),
            "server_encoding_not_utf8",
        ),
        (
            "app_session",
            ("UTF8", "LATIN1", "cairn_app", "cairn_app"),
            "client_encoding_not_utf8",
        ),
        (
            "owner_session",
            ("UTF8", "UTF8", "cairn_owner", "cairn_app"),
            "store_role_mismatch",
        ),
        (
            "app_session",
            ("UTF8", "UTF8", "cairn_backup", "cairn_app"),
            "store_role_mismatch",
        ),
        ("role_rows", [], "store_role_invalid"),
        ("memberships", [("a", "b", False, False, True)], "store_role_invalid"),
        ("default_privileges", 1, "target_privileges_invalid"),
        ("vector", [], "bundle_incompatible"),
        (
            "vector",
            [("public", "public", "{public}", "0.8.8", "123", "false", "false", "0")],
            "bundle_incompatible",
        ),
        (
            "vector",
            [
                (
                    "public",
                    "public",
                    "{public}",
                    EXTENSION_VERSION,
                    None,
                    "false",
                    "false",
                    "0",
                )
            ],
            "store_extension_invalid",
        ),
        ("usage", [(False, True, True)], "store_extension_invalid"),
        ("usage", [(True, False, True)], "store_extension_invalid"),
        ("usage", [(True, True, False)], "store_extension_invalid"),
        (
            "preflight_vector",
            [
                (
                    "other",
                    "other",
                    "{other}",
                    EXTENSION_VERSION,
                    "123",
                    "false",
                    "false",
                    "0",
                )
            ],
            "bundle_incompatible",
        ),
        ("grants", {"cairn_owner": [("CONNECT",)]}, "target_privileges_invalid"),
        (
            "grants",
            {"cairn_owner": [("CONNECT",), ("CREATE",), ("CREATE WITH GRANT OPTION",)]},
            "target_privileges_invalid",
        ),
        ("schemas", [1], "target_not_empty"),
        ("schemas", [0, 1], "target_not_empty"),
        ("event_triggers", [[("a",)]], "target_not_empty"),
        ("event_triggers", [[], [("a",)]], "target_not_empty"),
        ("prior_active", True, "load_outcome_unknown"),
    ],
)
def test_pg_restore_preflight_or_leased_recheck_refuses_before_archive_sql(
    tmp_path: Path,
    pg_restore_target: _RestoreTarget,
    attribute: str,
    value: Any,
    code: str,
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    reads = len(value) if attribute == "event_triggers" else 0
    if attribute == "grants":
        pg_restore_target.grants.update(value)
    else:
        setattr(pg_restore_target, attribute, value)

    detail = "event_triggers=a" if attribute == "event_triggers" else ""
    assert (
        _restore_code(partial(_restore_action, config, bundle, password), detail=detail)
        == code
    )
    assert "load" not in pg_restore_target.events
    if attribute == "event_triggers":
        # The second read is the recheck under the lease.
        assert pg_restore_target.events.count("acquire") == reads - 1
    if attribute == "prior_active":
        assert pg_restore_target.events[-4:] == [
            "acquire",
            "prior load",
            "close:cairn_owner",
            "release",
        ]
    if attribute == "default_privileges":
        assert "acquire" not in pg_restore_target.events
    if attribute == "schemas" and value == []:
        assert pg_restore_target.events[-2:] in (
            ["empty", "close:cairn_owner"],
            ["close:cairn_owner", "release"],
        )


@pytest.mark.parametrize(
    ("size", "budget"), [(17, 600.0 + 17 / 262144), (1 << 30, 600.0 + 4096.0)]
)
def test_pg_restore_load_has_a_time_budget_from_the_archive_size(
    tmp_path: Path, pg_restore_target: _RestoreTarget, size: int, budget: float
) -> None:
    # Ten minutes, the owner's own write-transaction limit, plus one second
    # for every 256 KiB of archive.
    assert pg_restore._load_budget(size) == budget
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    _restore_action(config, bundle, password)
    assert pg_restore_target.load_timeouts == [
        pg_restore._load_budget(len(_PG_CHUNK_CANARY))
    ]


@pytest.mark.parametrize(("present", "code"), [(0, "load_failed"), (2, "unknown")])
def test_pg_restore_settles_a_load_that_ran_out_of_time(
    tmp_path: Path, pg_restore_target: _RestoreTarget, present: int, code: str
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    pg_restore_target.runner_failure = pg_tools.ToolError("tool_timeout")
    pg_restore_target.schemas = [0, 0, present]
    expected = "load_outcome_unknown" if code == "unknown" else code
    assert _restore_code(partial(_restore_action, config, bundle, password)) == expected
    assert pg_restore_target.events[-3:] == ["empty", "close:cairn_owner", "release"]


def test_pg_restore_checks_password_before_connecting(
    tmp_path: Path, pg_restore_target: _RestoreTarget
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    password.write_bytes(_PG_CANARY + b"\nsecond line\n")
    assert (
        _restore_code(partial(_restore_action, config, bundle, password))
        == "tool_password_invalid"
    )
    assert pg_restore_target.roles == []


@pytest.mark.parametrize(
    ("active", "present", "code"),
    [
        ((False,), 0, "load_failed"),
        ((False,), 1, "load_outcome_unknown"),
        ((True,), 0, "load_outcome_unknown"),
        (None, 0, "load_outcome_unknown"),
    ],
)
def test_pg_restore_requires_settlement_before_classifying_failure(
    tmp_path: Path,
    pg_restore_target: _RestoreTarget,
    active: tuple[bool] | None,
    present: int,
    code: str,
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    target = pg_restore_target
    target.runner_failure = pg_tools.ToolError("tool_failed", _PG_CANARY.decode())
    target.schemas = [0, 0, present]
    target.active = active
    assert _restore_code(partial(_restore_action, config, bundle, password)) == code
    assert target.events[-3:] == (["empty"] if active == (False,) else ["settled"]) + [
        "close:cairn_owner",
        "release",
    ]
    assert target.roles[-2:] == ["cairn_owner", "cairn_owner"]


def test_pg_restore_cannot_settle_when_the_probe_connection_fails(
    tmp_path: Path, pg_restore_target: _RestoreTarget
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    driver = psycopg.OperationalError("injected outcome probe connection failure")
    pg_restore_target.probe_connect_failure = driver
    pg_restore_target.runner_failure = pg_tools.ToolError("tool_failed")
    assert (
        _restore_code(partial(_restore_action, config, bundle, password))
        == "load_outcome_unknown"
    )
    assert driver.__traceback__ is None
    assert pg_restore_target.events[-2:] == ["load", "release"]


def test_pg_restore_scrubs_a_retained_lease_connection_failure(
    tmp_path: Path, pg_restore_target: _RestoreTarget, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    driver = psycopg.OperationalError("injected lease connection failure")

    def wait_conn(*args: Any, **kwargs: Any) -> Any:
        raise driver

    def connect(**keywords: Any) -> Any:
        # The lease replaces the login's string keepalive values with integers.
        if isinstance(keywords.get("keepalives_idle"), int):
            return psycopg.Connection.connect(**keywords)
        return pg_restore_target.connect(**keywords)

    monkeypatch.setattr(pg_restore, "PostgresLease", PostgresLease)
    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(psycopg.waiting, "wait_conn", wait_conn)
    assert (
        _restore_code(partial(_restore_action, config, bundle, password))
        == "data_unavailable"
    )
    assert driver.__traceback__ is None
    assert "load" not in pg_restore_target.events


@pytest.mark.parametrize("descriptor", ["passfile", "archive"])
def test_pg_restore_settles_descriptor_close_faults_after_a_successful_child(
    tmp_path: Path,
    pg_restore_target: _RestoreTarget,
    monkeypatch: pytest.MonkeyPatch,
    descriptor: str,
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    target = pg_restore_target
    target.schemas = [0, 0, 2]
    fault = OSError("injected descriptor close failure")
    if descriptor == "passfile":

        @contextmanager
        def close_fault(**kwargs: Any) -> Iterator[TextIO]:
            with TemporaryFile(**kwargs) as file:
                yield file
            raise fault

        def run(tool: str, options: list[str], **kwargs: Any) -> bytes:
            assert tool == "pg_restore" and "--single-transaction" in options
            target.events.append("child succeeded")
            return b""

        def restore(
            archive: FileIO,
            *,
            login: PgLogin | None = None,
            stdout: BinaryIO | None = None,
            options: tuple[str, ...],
            timeout: float | None = None,
        ) -> None:
            target.restore(
                archive, login=login, stdout=stdout, options=options, timeout=timeout
            )
            if login is not None:
                archive.seek(0)
                _REAL_PG_RESTORE(archive, login=login, options=options, timeout=timeout)

        monkeypatch.setattr(pg_tools, "TemporaryFile", close_fault)
        monkeypatch.setattr(pg_tools, "_run", run)
        monkeypatch.setattr(pg_tools, "restore", restore)
    else:

        class CloseFault(FileIO):
            def close(self) -> None:
                if not self.closed:
                    super().close()
                    target.events.append("archive closed")
                    raise fault

        def temporary(*args: Any, **kwargs: Any) -> FileIO:
            with TemporaryFile(*args, **kwargs) as file:
                return CloseFault(os.dup(file.fileno()), "w+")

        monkeypatch.setattr(pg_restore, "TemporaryFile", temporary)

    assert (
        _restore_code(partial(_restore_action, config, bundle, password))
        == "load_outcome_unknown"
    )
    event = "child succeeded" if descriptor == "passfile" else "archive closed"
    assert (
        target.events.index("load")
        < target.events.index(event)
        < target.events.index("settled")
    )
    assert target.events[-4:] == ["settled", "empty", "close:cairn_owner", "release"]
    assert target.archive is not None and target.archive.closed
    if descriptor == "passfile":
        _assert_pg_frames_clean(fault, "close_fault")
    else:
        assert fault.__traceback__ is None


def test_pg_restore_refuses_a_lease_collision_and_cleans_up(
    tmp_path: Path, pg_restore_target: _RestoreTarget
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    pg_restore_target.lease_failure = LeaseError("already_locked")
    assert (
        _restore_code(partial(_restore_action, config, bundle, password))
        == "catalogue_in_use"
    )
    assert pg_restore_target.events[-2:] == ["acquire", "release"]
    assert pg_restore_target.archive is not None and pg_restore_target.archive.closed


class _ExitStatus(int):
    pass


@pytest.mark.parametrize("finish", [False, True], ids=["load", "restore"])
@pytest.mark.parametrize("handling", ["except", "finally", "generator-close"])
def test_pg_restore_refuses_calls_while_handling_an_error(
    monkeypatch: pytest.MonkeyPatch, finish: bool, handling: str
) -> None:
    accesses: list[str] = []

    def unexpected(*args: object, **kwargs: object) -> Any:
        accesses.append("restore touched its inputs or started work")
        raise AssertionError(accesses[-1])

    class Unreadable:
        __getattribute__ = __bool__ = __fspath__ = __truediv__ = unexpected

    entry = pg_restore.restore_pg_bundle if finish else pg_restore._load_pg_restore
    config = cast(CairnConfig, Unreadable())
    path = cast(Path, Unreadable())
    attested = cast(bool, Unreadable())

    def refuse() -> None:
        active = sys.exception()
        assert active is not None
        before = active.__traceback__, active.__cause__, active.__context__
        with pytest.raises(pg_restore.PgRestoreError) as caught:
            entry(
                config, path, owner_password_file=path, attest_trusted_source=attested
            )
        refusal = caught.value
        assert type(refusal) is pg_restore.PgRestoreError and refusal is not active
        assert refusal.code == "restore_called_while_handling_error"
        assert refusal.args == (refusal.code,)
        assert refusal.__cause__ is refusal.__context__ is None
        assert sys.exception() is active
        assert before == (active.__traceback__, active.__cause__, active.__context__)
        frame = active.__traceback__
        while frame is not None:
            assert frame.tb_frame.f_code is not entry.__code__
            frame = frame.tb_next
        frame = refusal.__traceback__
        assert frame is not None and frame.tb_next is not None
        boundary = frame.tb_next
        assert boundary.tb_frame.f_code is entry.__code__ and boundary.tb_next is None
        assert boundary.tb_frame.f_locals == {"refusal": refusal}

    def interrupted() -> Generator[None]:
        try:
            yield
        finally:
            assert isinstance(sys.exception(), GeneratorExit)
            refuse()

    monkeypatch.setattr(pg_restore, "_RestoreCall", unexpected)
    monkeypatch.setattr(pg_restore, "_load_bundle", unexpected)
    monkeypatch.setattr(pg_restore, "FileIO", unexpected)
    monkeypatch.setattr(Path, "open", unexpected)
    monkeypatch.setattr(os, "open", unexpected)
    monkeypatch.setattr(psycopg, "connect", unexpected)
    original = RuntimeError("caller error")
    if handling == "except":
        try:
            raise original
        except RuntimeError:
            refuse()
    elif handling == "finally":
        try:
            try:
                raise original
            finally:
                assert sys.exception() is original
                refuse()
        except RuntimeError as resumed:
            assert resumed is original
        else:
            pytest.fail("the caller's error was suppressed")
    else:
        generator = interrupted()
        next(generator)
        generator.close()
    assert accesses == []


@pytest.mark.parametrize("finish", [False, True], ids=["load", "restore"])
@pytest.mark.parametrize(
    ("failure", "expected_type", "args"),
    [
        (AsyncCancelledError(_PG_CANARY.decode()), KeyboardInterrupt, ()),
        (
            CancelledError(_PG_CANARY.decode()),
            pg_restore.PgRestoreError,
            ("data_unavailable",),
        ),
        (KeyboardInterrupt(_PG_CANARY.decode()), KeyboardInterrupt, ()),
        (GeneratorExit(_PG_CANARY.decode()), KeyboardInterrupt, ()),
        (BaseExceptionGroup("group", [KeyboardInterrupt()]), KeyboardInterrupt, ()),
        (SystemExit(), SystemExit, (None,)),
        (SystemExit(None), SystemExit, (None,)),
        (SystemExit(0), SystemExit, (0,)),
        (SystemExit(42), SystemExit, (42,)),
        (SystemExit(-256), SystemExit, (-256,)),
        (SystemExit(True), SystemExit, (1,)),
        (SystemExit(_ExitStatus(42)), SystemExit, (1,)),
        (SystemExit(_PG_CANARY.decode()), SystemExit, (1,)),
        (SystemExit(42, 43), SystemExit, (1,)),
    ],
)
def test_pg_restore_uses_fixed_cancellation_and_exit_types(
    tmp_path: Path,
    pg_restore_target: _RestoreTarget,
    failure: BaseException,
    expected_type: type[BaseException],
    args: tuple[object, ...],
    finish: bool,
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    pg_restore_target.runner_failure = failure
    with pytest.raises(expected_type) as caught:
        action = _finish_restore if finish else _restore_action
        action(config, bundle, password)
    error = caught.value
    assert error is not failure and type(error) is expected_type
    assert error.args == args
    assert not hasattr(error, "__notes__")
    assert error.__cause__ is error.__context__ is None
    boundary = "restore_pg_bundle" if finish else "_load_pg_restore"
    _assert_pg_frames_clean(error, boundary)
    assert failure.__traceback__ is None
    if isinstance(error, SystemExit):
        assert type(error.code) is type(args[0]) and error.code == args[0]
    assert pg_restore_target.events[-1] == "release"
    assert pg_restore_target.archive is not None and pg_restore_target.archive.closed


@pytest.mark.parametrize("finish", [False, True], ids=["load", "restore"])
@pytest.mark.parametrize(("status", "expected"), [(None, None), (42, 42), (True, 1)])
def test_pg_restore_reads_builtin_exit_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    finish: bool,
    status: int | None,
    expected: int | None,
) -> None:
    class Exit(SystemExit):
        pass

    unexpected: list[str] = []

    def read_code(_: SystemExit) -> None:
        _reached(unexpected, "read the caller's code property")

    monkeypatch.setattr(Exit, "code", property(read_code))
    failure = Exit(status)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise failure

    monkeypatch.setattr(pg_restore, "_load_bundle", fail)
    config, password = _restore_config(tmp_path)
    action = _finish_restore if finish else _restore_action
    with pytest.raises(SystemExit) as caught:
        action(config, tmp_path / "bundle", password)
    assert unexpected == []
    refusal = caught.value
    assert type(refusal) is SystemExit and refusal.args == (expected,)
    assert refusal.__cause__ is refusal.__context__ is None


@pytest.mark.parametrize("site", ["load", "restore", "commit", "probe"])
@pytest.mark.parametrize("position", ["root", "cause", "context", "group", "scrub"])
def test_pg_restore_scrub_cannot_replace_refusal_or_skip_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: str, position: str
) -> None:
    unexpected: list[str] = []
    config, password = _restore_config(tmp_path)
    run = uuid4()
    receipt = pg_restore._Receipt(run, "f" * 64)
    retained: list[tuple[Exception, TracebackType]] = []
    probes: list[str] = []
    scrub_failures: list[bool] = []
    slots = vars(BaseException)

    def capture(error: Exception) -> Exception:
        canary = _PG_CANARY.decode()
        try:
            raise error
        except Exception:
            if not (canary and error.__traceback__ is not None):
                _reached(unexpected, "capture lost the traceback")
            retained.append((error, error.__traceback__))
        return error

    def fail() -> None:
        frozen = capture(TokenError("invalid_request", _PG_CANARY.decode()))
        ordinary = capture(RuntimeError(_PG_CANARY.decode()))
        if position in {"root", "group"}:
            slots["__cause__"].__set__(frozen, ordinary)
            if position == "group":
                raise ExceptionGroup("group", [frozen])
            raise frozen
        if position == "cause":
            slots["__cause__"].__set__(ordinary, frozen)
            slots["__context__"].__set__(frozen, capture(ValueError()))
        if position == "context":
            middle = capture(ValueError())
            slots["__cause__"].__set__(ordinary, middle)
            slots["__context__"].__set__(middle, frozen)
        raise ordinary

    def scrub_fails(_: TracebackType) -> None:
        scrub_failures.append(True)
        raise RuntimeError(_PG_CANARY.decode())

    def write(
        owner: PgLogin, name: str, change: object, commit: pg_restore._Commit
    ) -> None:
        commit.xid = "318"
        if site == "commit":
            fail()
        raise psycopg.OperationalError()

    def execute(text: str, params: tuple[str, ...] = ()) -> SimpleNamespace:
        if text == pg_restore._XACT_STATUS:
            if params != ("318",):
                _reached(unexpected, f"probed {params}")
            probes.append(params[0])
            if site == "probe":
                fail()
            return SimpleNamespace(fetchone=lambda: ("aborted",))
        if text != pg_restore._ACTIVATION_ROWS:
            _reached(unexpected, text)
        return SimpleNamespace(fetchall=list)

    def load(
        *args: Any, call: pg_restore._RestoreCall | None = None, **options: Any
    ) -> None:
        if site in {"load", "restore"}:
            fail()
        if config.store is None or call is None:
            _reached(unexpected, "load without a store or call")
        owner, _ = pg_restore._logins(config.store, password, load_pg_migration_set())
        pg_restore._commit_phase(
            owner,
            run,
            pg_restore._ACTIVATE_APP_PREFIX,
            lambda _: None,
            call=call,
            receipt=receipt,
            failed="activation_failed",
        )

    monkeypatch.setattr(pg_restore, "_load_bundle", load)
    monkeypatch.setattr(pg_restore, "_write_owner_transaction", write)
    monkeypatch.setattr(pg_restore, "_check_control", lambda *_: None)
    monkeypatch.setattr(
        pg_restore,
        "_control",
        lambda _, **kwargs: nullcontext(SimpleNamespace(execute=execute)),
    )
    if position == "scrub":
        monkeypatch.setattr(pg_migration, "clear_frames", scrub_fails)
    action = _restore_action if site == "load" else _finish_restore
    with pytest.raises(pg_restore.PgRestoreError) as caught:
        action(config, tmp_path / "bundle", password)
    refusal = caught.value
    code = {
        "commit": "activation_failed",
        "probe": "activation_outcome_unknown",
    }.get(site, "data_unavailable")
    assert type(refusal) is pg_restore.PgRestoreError and refusal.code == code
    assert refusal.__cause__ is refusal.__context__ is None
    assert probes == (["318"] if site in {"commit", "probe"} else [])
    if position == "scrub":
        assert scrub_failures
    else:
        for failure, captured in retained:
            assert failure.__traceback__ is None
            assert failure.__cause__ is failure.__context__ is None
            assert captured.tb_frame.f_locals == {}
    assert unexpected == []


def test_pg_restore_detaches_driver_and_worker_tracebacks(
    tmp_path: Path, pg_restore_target: _RestoreTarget, monkeypatch: pytest.MonkeyPatch
) -> None:
    unexpected: list[str] = []
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    driver = psycopg.OperationalError(_PG_CANARY.decode())
    pg_restore_target.connect_failure = driver
    assert (
        _restore_code(partial(_restore_action, config, bundle, password))
        == "data_unavailable"
    )
    assert driver.__traceback__ is None

    pg_restore_target.connect_failure = None
    worker = RuntimeError(_PG_CHUNK_CANARY.decode())

    def worker_fails(reader: BinaryIO) -> bytes:
        content = reader.read()
        if content != pg_restore_target.toc:
            _reached(unexpected, "inspection read another listing")
        raise worker

    monkeypatch.setattr(pg_backup, "_read_inspection", worker_fails)
    assert (
        _restore_code(partial(_restore_action, config, bundle, password))
        == "data_unavailable"
    )
    assert worker.__traceback__ is None
    assert pg_restore_target.archive is not None and pg_restore_target.archive.closed
    assert unexpected == []


def _live_restore_bundle(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    source: PostgresDatabase,
) -> tuple[CairnConfig, Path]:
    tools = postgres_tools(pytestconfig)
    use_container_runner(monkeypatch, tools.docker, tools.container, tmp_path)
    config, password = _pg_backup_config(tmp_path, source)
    initialise_instance(source.owner.login(), INSTANCE_ID, NOW)
    return config, password


def _schemas(connection: PgConnection) -> tuple[Any, ...] | None:
    return connection.execute(
        "SELECT count(*) FROM pg_catalog.pg_namespace WHERE nspname IN ('cairn', 'cairn_index')"
    ).fetchone()


def _historical_grant(connection: PgConnection, principal: UUID, grant: UUID) -> None:
    connection.execute(
        "INSERT INTO cairn.grants "
        "(grant_id, principal_id, realm_id, scope_segments, operations, "
        "read_clearance, write_classifications, created_at) "
        "VALUES (%s, %s, %s, '[]', '[]', 'internal', '[]', %s)",
        (str(grant), str(principal), REALM, TS),
    )


@pytest.mark.postgres
def test_pg_restore_keeps_and_verifies_denials_with_and_without_digests(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    postgres_database: PostgresDatabase,
    postgres_empty_database: PostgresDatabase,
) -> None:
    """Older releases stored a digest on a key conflict and on a screened
    addressing field. Those events restore and verify, byte for byte, beside
    the ones that hold none."""
    source, target = postgres_database, postgres_empty_database
    config, backup_password = _live_restore_bundle(
        tmp_path, pytestconfig, monkeypatch, source
    )
    with pg_connect(source.conninfo(), autocommit=True) as admin:
        admin.execute(
            "INSERT INTO cairn.principals (principal_id, kind, label, created_at) "
            "VALUES (%s, 'workload', 'refused-workload', %s)",
            (str(PRINCIPAL_ID), TS),
        )
        admin.execute(
            "INSERT INTO cairn.credentials "
            "(credential_id, principal_id, verifier, created_at) "
            "VALUES (%s, %s, %s, %s)",
            (str(CREDENTIAL_ID), str(PRINCIPAL_ID), bytes(32), TS),
        )
    actor = Actor(PRINCIPAL_ID, CREDENTIAL_ID)
    owner = ownership.open_owner(config)
    try:
        transactions = CatalogueTransactions(
            owner.acquire().store,
            writer_gate=threading.Lock(),
            clock=lambda: NOW,
            uuid_factory=uuid4,
        )
        for digest in (hashlib.sha256(b"refused text").digest(), None):
            refused = instance_denial_draft(
                str(INSTANCE_ID),
                actor,
                "ingest",
                "secret_provider_token",
                uuid4(),
                action_kind=ActionKind.DATA,
                safe_request_fingerprint=digest,
            )
            transactions.append_audit(refused)
            transactions.append_audit(
                replace(
                    refused,
                    reason_code="idempotency_conflict",
                    idempotency_key=uuid4(),
                    command_digest=digest,
                    safe_request_fingerprint=None,
                )
            )
    finally:
        owner.release()

    def events(database: PostgresDatabase) -> list[tuple[Any, ...]]:
        with pg_connect(database.conninfo()) as connection:
            return connection.execute(
                "SELECT canonical_event, event_hash FROM cairn.audit_events "
                "ORDER BY sequence"
            ).fetchall()

    before = events(source)
    assert len(before) == 4
    bundle = create_pg_backup(
        config, tmp_path, backup_password_file=backup_password, clock=lambda: NOW
    ).bundle_path
    target_config, owner_password = _restore_config(tmp_path, target)
    _finish_restore(target_config, bundle, owner_password)
    assert events(target) == before


@pytest.mark.postgres
def test_pg_restore_live_loads_historical_rows_and_attic_bytes_without_activation(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    postgres_database: PostgresDatabase,
    postgres_empty_database: PostgresDatabase,
) -> None:
    source = postgres_database
    target = postgres_empty_database
    config, backup_password = _live_restore_bundle(
        tmp_path, pytestconfig, monkeypatch, source
    )
    bootstrapped = bootstrap_realm(
        config,
        realm_id=REALM,
        label=REALM,
        clock=lambda: NOW,
        uuid_factory=uuid4,
        entropy=os.urandom,
    )
    principal, grant = uuid4(), uuid4()
    payload = b"attic bye\x00\xff\x80"
    with pg_connect(source.conninfo(), autocommit=True) as admin:
        admin.execute(
            "INSERT INTO cairn.principals (principal_id, kind, label, created_at) "
            "VALUES (%s, 'workload', 'historical-workload', %s)",
            (str(principal), TS),
        )
        with pytest.raises(psycopg.IntegrityError) as refused:
            _historical_grant(admin, principal, grant)
        assert refused.value.sqlstate == "23Q01"
        with admin.transaction():
            admin.execute("SET LOCAL session_replication_role = replica")
            _historical_grant(admin, principal, grant)
        payload_id = _pg_payload(
            admin, realm=REALM, principal=bootstrapped.principal_id, payload=payload
        )
        admin.execute(
            "INSERT INTO cairn_index.attic_search (payload_id, vector) VALUES (%s, NULL)",
            (payload_id,),
        )
        fact_id = _pg_fact(admin, source, config, payload_id, bootstrapped.principal_id)
        work_id = str(uuid4())
        admin.execute(
            "INSERT INTO cairn.projection_outbox (work_id, kind, fact_id, created_at, attempts) "
            "VALUES (%s, 'fact-rebuild', %s, %s, 0)",
            (work_id, fact_id, TS),
        )
        source_pending = admin.execute(
            "SELECT sequence, work_id FROM cairn.projection_outbox ORDER BY sequence"
        ).fetchall()
        assert len(source_pending) == 1 and source_pending[0][1] == work_id

    bundle = create_pg_backup(
        config, tmp_path, backup_password_file=backup_password, clock=lambda: NOW
    ).bundle_path
    target_config, owner_password = _restore_config(tmp_path, target)
    _restore_action(target_config, bundle, owner_password)

    with pg_connect(target.conninfo(), autocommit=True) as restored:
        assert _schemas(restored) == (2,)
        assert restored.execute(
            "SELECT principal_id, expires_at FROM cairn.grants WHERE grant_id = %s",
            (str(grant),),
        ).fetchone() == (str(principal), None)
        with pytest.raises(psycopg.IntegrityError) as refused:
            _historical_grant(restored, principal, uuid4())
        assert refused.value.sqlstate == "23Q01"
        assert restored.execute(
            "SELECT id, payload, digest FROM cairn.attic_payloads"
        ).fetchall() == [(payload_id, payload, hashlib.sha256(payload).digest())]
        for schema, table in TARGET_TABLES:
            if schema == "cairn_index" or table in {
                "instance_gate",
                "store_activation",
            }:
                assert restored.execute(
                    psycopg.sql.SQL("SELECT count(*) FROM {}").format(
                        psycopg.sql.Identifier(schema, table)
                    )
                ).fetchone() == (0,)
        assert (
            restored.execute(
                "SELECT sequence, work_id FROM cairn.projection_outbox ORDER BY sequence"
            ).fetchall()
            == source_pending
        )
        assert restored.execute(
            "SELECT pg_catalog.has_schema_privilege('cairn_app', 'cairn', 'USAGE')"
        ).fetchone() == (False,)
    lease_free(target)
    lease = PostgresLease(target.owner.login(), run_id=uuid4())
    try:
        lease.acquire()
        lease.check()
    finally:
        lease.release()
    lease_free(target)
    serving_owner = ownership.open_owner(target_config)
    try:
        with pytest.raises(LeaseError) as refused_open:
            serving_owner.acquire()
        assert (refused_open.value.code, refused_open.value.detail) == (
            "data_unavailable",
            None,
        )
    finally:
        serving_owner.release()


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("drift", "code"),
    [
        ("populated", "target_not_empty"),
        ("other_schema", "bundle_incompatible"),
        ("grant", "target_privileges_invalid"),
        ("default_privileges", "target_privileges_invalid"),
        ("vector_usage", "store_extension_invalid"),
    ],
)
def test_pg_restore_live_target_preflight_refuses_drift(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    postgres_database: PostgresDatabase,
    postgres_empty_database: PostgresDatabase,
    drift: str,
    code: str,
) -> None:
    source = postgres_database
    target = postgres_empty_database
    config, backup_password = _live_restore_bundle(
        tmp_path, pytestconfig, monkeypatch, source
    )
    bundle = create_pg_backup(
        config, tmp_path, backup_password_file=backup_password, clock=lambda: NOW
    ).bundle_path
    target_config, owner_password = _restore_config(tmp_path, target)
    with pg_connect(target.conninfo(), autocommit=True) as admin:
        if drift == "populated":
            admin.execute("CREATE SCHEMA cairn_index")
        elif drift == "other_schema":
            admin.execute("CREATE SCHEMA another")
            admin.execute("ALTER EXTENSION vector SET SCHEMA another")
        elif drift == "grant":
            admin.execute(
                psycopg.sql.SQL("REVOKE CREATE ON DATABASE {} FROM cairn_owner").format(
                    psycopg.sql.Identifier(target.dbname)
                )
            )
        elif drift == "default_privileges":
            admin.execute(
                "ALTER DEFAULT PRIVILEGES FOR ROLE cairn_owner GRANT USAGE ON SCHEMAS TO cairn_app"
            )
            admin.execute(
                "ALTER DEFAULT PRIVILEGES FOR ROLE cairn_owner GRANT SELECT ON TABLES TO cairn_app"
            )
        elif drift == "vector_usage":
            admin.execute("REVOKE USAGE ON SCHEMA public FROM PUBLIC")
            admin.execute("GRANT USAGE ON SCHEMA public TO cairn_owner, cairn_app")
        assert (
            _restore_code(
                partial(_restore_action, target_config, bundle, owner_password)
            )
            == code
        )
        assert _schemas(admin) == (int(drift == "populated"),)


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("triggers", "detail"),
    [
        (("audit_ddl",), "event_triggers=audit_ddl"),
        (("audit_ddl", "Hold Load"), 'event_triggers="Hold Load", audit_ddl'),
    ],
)
def test_pg_restore_live_refuses_and_names_event_triggers(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    postgres_database: PostgresDatabase,
    postgres_empty_database: PostgresDatabase,
    triggers: tuple[str, ...],
    detail: str,
) -> None:
    source = postgres_database
    target = postgres_empty_database
    config, backup_password = _live_restore_bundle(
        tmp_path, pytestconfig, monkeypatch, source
    )
    bundle = create_pg_backup(
        config, tmp_path, backup_password_file=backup_password, clock=lambda: NOW
    ).bundle_path
    target_config, owner_password = _restore_config(tmp_path, target)
    with pg_connect(target.conninfo(), autocommit=True) as admin:
        # A foreign schema alone is allowed; only the event triggers refuse.
        admin.execute("""
            CREATE SCHEMA restore_test;
            CREATE FUNCTION restore_test.noop() RETURNS event_trigger
            LANGUAGE plpgsql AS $$ BEGIN END; $$
        """)
        for name in triggers:
            admin.execute(
                psycopg.sql.SQL(
                    "CREATE EVENT TRIGGER {} ON ddl_command_end "
                    "EXECUTE FUNCTION restore_test.noop()"
                ).format(psycopg.sql.Identifier(name))
            )
        assert (
            _restore_code(
                partial(_restore_action, target_config, bundle, owner_password),
                detail=detail,
            )
            == "target_not_empty"
        )
        assert _schemas(admin) == (0,)
        for name in triggers:
            admin.execute(
                psycopg.sql.SQL("DROP EVENT TRIGGER {}").format(
                    psycopg.sql.Identifier(name)
                )
            )
        # Without event triggers the same target loads.
        _restore_action(target_config, bundle, owner_password)
        assert _schemas(admin) == (2,)


# pg_restore 17 sends this simple-protocol Query at the end of the load.
_RESTORE_COMMIT = "COMMIT"
_COMMIT_PAUSE_LOCK = 24804


def _pause_restore_commit(admin: PgConnection) -> None:
    # A deferred trigger makes COMMIT block at a known point. The event
    # trigger schedules it during CREATE SCHEMA, inside pg_restore's own
    # transaction. The helpers live outside the two Cairn schemas.
    admin.execute("""
        CREATE SCHEMA restore_test;
        CREATE TABLE restore_test.pause (value int);
        CREATE FUNCTION restore_test.wait_at_commit() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_catalog.pg_advisory_xact_lock(24804);
            RETURN NEW;
        END;
        $$;
        CREATE CONSTRAINT TRIGGER hold_commit AFTER INSERT ON restore_test.pause
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION restore_test.wait_at_commit();
        CREATE FUNCTION restore_test.schedule_pause() RETURNS event_trigger
        LANGUAGE plpgsql SECURITY DEFINER AS $$
        BEGIN
            INSERT INTO restore_test.pause VALUES (1);
        END;
        $$;
        CREATE EVENT TRIGGER hold_restore_commit ON ddl_command_end
        WHEN TAG IN ('CREATE SCHEMA') EXECUTE FUNCTION restore_test.schedule_pause()
    """)


def _wait_for(condition: Callable[[], bool], failure: str) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, failure
        time.sleep(0.01)


@contextmanager
def _settled_test_session(
    target: PostgresDatabase, login: PostgresLogin | None = None
) -> Iterator[PgConnection]:
    with pg_connect((login or target).conninfo(), autocommit=True) as raw:
        pid = raw.info.backend_pid
        yield raw
    # The observer connects to a different database, outside the restore guard.
    with pg_connect(target.conninfo("postgres"), autocommit=True) as observer:
        _wait_for(
            lambda: (
                observer.execute(
                    "SELECT 1 FROM pg_catalog.pg_stat_activity WHERE pid = %s", (pid,)
                ).fetchone()
                is None
            ),
            f"test backend {pid} did not exit",
        )


def _wait_for_test_app_sessions(target: PostgresDatabase) -> None:
    # The test opens an application owner between tenures. It can open several
    # connections and the target should have no app sessions at this point.
    with pg_connect(target.conninfo("postgres"), autocommit=True) as observer:
        _wait_for(
            lambda: (
                observer.execute(
                    "SELECT 1 FROM pg_catalog.pg_stat_activity WHERE datname = %s AND usename = %s",
                    (target.dbname, target.app.user),
                ).fetchone()
                is None
            ),
            "test app backends did not exit",
        )


@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["closed", "running"])
def test_pg_restore_live_distinguishes_rollback_from_running_commit(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    postgres_database: PostgresDatabase,
    postgres_empty_database: PostgresDatabase,
    mode: Literal["closed", "running"],
) -> None:
    source = postgres_database
    target = postgres_empty_database
    config, backup_password = _live_restore_bundle(
        tmp_path, pytestconfig, monkeypatch, source
    )
    bundle = create_pg_backup(
        config, tmp_path, backup_password_file=backup_password, clock=lambda: NOW
    ).bundle_path
    target_config, owner_password = _restore_config(tmp_path, target)
    with (
        Relay(target.host, target.port) as relay,
        pg_connect(target.conninfo(), autocommit=True) as blocker,
        pg_connect(target.conninfo(), autocommit=True) as observer,
    ):
        if mode == "running":
            blocker.execute(
                "SELECT pg_catalog.pg_advisory_lock(%s)", (_COMMIT_PAUSE_LOCK,)
            )
            restore = pg_tools.restore

            def paused_load(*args: Any, **kwargs: Any) -> None:
                # Restore refuses a target with an event trigger, so the
                # pause goes in after its checks and leaves before the retry.
                if kwargs.get("login") is None:
                    restore(*args, **kwargs)
                    return
                _pause_restore_commit(blocker)
                try:
                    restore(*args, **kwargs)
                finally:
                    blocker.execute("DROP EVENT TRIGGER hold_restore_commit")

            monkeypatch.setattr(pg_tools, "restore", paused_load)

        def check_backend() -> None:
            def settled_or_blocked() -> bool:
                row = observer.execute(
                    "SELECT query, wait_event_type FROM pg_catalog.pg_stat_activity "
                    "WHERE datname = pg_catalog.current_database() AND "
                    "application_name LIKE 'cairn-restore-%'"
                ).fetchone()
                return (
                    row == (_RESTORE_COMMIT, "Lock")
                    if mode == "running"
                    else row is None
                )

            _wait_for(
                settled_or_blocked,
                "the restore backend did not settle or reach the commit lock",
            )
            assert _schemas(observer) == (0,)

        relay.arm(mode, text=_RESTORE_COMMIT, on_fire=check_backend)
        assert target_config.store is not None
        relay_config = target_config.model_copy(
            update={
                "store": target_config.store.model_copy(update={"port": relay.port}),
            }
        )
        expired = threading.Event()

        def release_blocker() -> None:
            expired.set()
            blocker.close()

        deadline = threading.Timer(60, release_blocker)
        if mode == "running":
            deadline.start()
        try:
            assert _restore_code(
                partial(_restore_action, relay_config, bundle, owner_password)
            ) == ("load_outcome_unknown" if mode == "running" else "load_failed")
            assert relay.fired == [mode] and relay.armed == 0
            assert not relay.errors
            assert _schemas(observer) == (0,)
            if mode == "running":
                lease_free(target)
                assert (
                    _restore_code(
                        partial(_restore_action, target_config, bundle, owner_password)
                    )
                    == "load_outcome_unknown"
                )
                assert _schemas(observer) == (0,)
        finally:
            if mode == "running":
                deadline.cancel()
                deadline.join()
                assert not expired.is_set(), (
                    "the restore exceeded the independent commit deadline"
                )
        if mode == "running":
            assert blocker.execute(
                "SELECT pg_catalog.pg_advisory_unlock(%s)", (_COMMIT_PAUSE_LOCK,)
            ).fetchone() == (True,)
            _wait_for(
                lambda: _schemas(observer) == (2,),
                "the unacknowledged commit did not land",
            )
            assert observer.execute(
                "SELECT count(*) FROM cairn.store_activation"
            ).fetchone() == (0,)
        else:
            # A known rollback allows retry against the very same target.
            lease_free(target)
            _restore_action(target_config, bundle, owner_password)
            assert _schemas(observer) == (2,)


def _finish_restore(
    config: CairnConfig, bundle: Path, password: Path
) -> pg_restore.PgRestoreResult:
    return pg_restore.restore_pg_bundle(
        config, bundle, owner_password_file=password, attest_trusted_source=True
    )


def _finish_error(action: Callable[[], object], code: str) -> pg_restore.PgRestoreError:
    with pytest.raises(pg_restore.PgRestoreError) as caught:
        action()
    error = caught.value
    assert error.code == code
    assert error.__cause__ is error.__context__ is None
    _assert_pg_frames_clean(error, "restore_pg_bundle")
    return error


class _SettlementSignals:
    def __init__(
        self,
        tmp_path: Path,
        target: _RestoreTarget,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.events: list[str] = []
        self.phase = "prepare"
        self.interrupt_at = ""
        self.reply_lost = True
        self.reply = "COMMIT"
        self.status = "committed"
        self.receipt_matches = True
        self.probe_unavailable = False
        self.commit_failure: BaseException | None = None
        self.probe_close_failure: BaseException | None = None
        self.driver = psycopg.OperationalError(_PG_CANARY.decode())
        self.config, self.password = _restore_config(tmp_path)
        self.bundle = tmp_path / "bundle"
        manifest = _restore_bundle_fixture(self.bundle)
        self.archive_sha256 = manifest["members"][0]["sha256"]
        self.run_id = uuid4()
        record = pg_restore._Commit.record

        def connect(**keywords: Any) -> Any:
            name = keywords["application_name"]
            for phase in ("prepare", "activate"):
                if name == f"cairn-restore-{phase}-{self.run_id.hex}":
                    return SimpleNamespace(
                        execute=partial(self.write, phase),
                        close=partial(self.step, phase, "writer close"),
                    )
            if keywords["options"].startswith("-c statement_timeout="):
                assert keywords["connect_timeout"] == 5
                self.step(self.phase, "probe connect")
                if self.probe_unavailable:
                    raise AssertionError(
                        "settlement connected after an acknowledgement"
                    )
                return SimpleNamespace(execute=self.read, close=self.close_probe)
            return target.connect(**keywords)

        def at_record(commit: pg_restore._Commit, outcome: Any) -> None:
            phase = "prepare" if commit.receipt is None else "activate"
            self.step(phase, "verdict recording")
            record(commit, outcome)
            self.step(phase, "verdict recorded")

        @contextmanager
        def check_logging() -> Iterator[None]:
            with quiet_postgres_driver():
                yield
            self.events.append("restore returned")

        monkeypatch.setattr(pg_restore, "uuid4", lambda: self.run_id)
        monkeypatch.setattr(pg_restore._RestoreConnection, "connect", connect)
        monkeypatch.setattr(pg_restore._Commit, "record", at_record)
        monkeypatch.setattr(pg_restore, "_prepare_loaded", lambda *_: None)
        monkeypatch.setattr(pg_restore, "_await_lease_end", lambda *_: None)
        monkeypatch.setattr(pg_restore, "_verify_loaded", self.verify)
        monkeypatch.setattr(pg_restore, "_write_activation", self.activate)
        monkeypatch.setattr(pg_restore, "quiet_postgres_driver", check_logging)
        monkeypatch.setattr(
            pg_restore, "preflight", lambda *a, **kw: str(self.config.instance_id)
        )

    def step(self, phase: str, point: str) -> None:
        self.events.append(f"{phase} {point}")
        if phase == self.phase and point == self.interrupt_at:
            signal.raise_signal(signal.SIGINT)
            self.events.append("signal returned")

    def write(self, phase: str, query: str, args: Any = None) -> SimpleNamespace:
        if query == "COMMIT":
            self.step(phase, "before reply")
            if phase == self.phase:
                if self.commit_failure is not None:
                    raise self.commit_failure
                if self.reply_lost:
                    raise self.driver
                return SimpleNamespace(statusmessage=self.reply)
            return SimpleNamespace(statusmessage="COMMIT")
        values = {
            "SHOW session_replication_role": ("origin",),
            pg_restore._WRITER_XID: ("318",),
        }
        return SimpleNamespace(fetchone=lambda: values[query])

    def read(self, query: str, args: Any = None) -> SimpleNamespace:
        if query == pg_restore._CONTROL:
            return SimpleNamespace(
                fetchone=lambda: ("UTF8", "UTF8", "cairn_owner", "cairn_owner")
            )
        if query == pg_restore._XACT_STATUS:
            assert args == ("318",)
            self.step(self.phase, "probe query")
            return SimpleNamespace(fetchone=lambda: (self.status,))
        if query == pg_restore._ACTIVATION_ROWS:
            self.step(self.phase, "probe receipt")
            run = self.run_id if self.receipt_matches else uuid4()
            rows = [(str(run), bytes.fromhex(self.archive_sha256))]
            return SimpleNamespace(
                fetchall=lambda: rows if self.status == "committed" else []
            )
        assert query in {
            "BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY",
            "SET LOCAL search_path = pg_catalog, pg_temp; SET LOCAL jit = off",
        }
        return SimpleNamespace()

    def close_probe(self) -> None:
        self.step(self.phase, "probe close")
        if self.probe_close_failure is not None:
            raise self.probe_close_failure

    def verify(self, *_: Any) -> tuple[tuple[int, str], int, None]:
        self.events.append("verify")
        return (0, ""), 0, None

    def activate(self, *_: Any) -> None:
        self.events.append("activate")

    def run(self) -> pg_restore.PgRestoreResult:
        return _finish_restore(self.config, self.bundle, self.password)

    def assert_interrupt(self, note: str, *, probed: bool = True) -> None:
        previous = signal.getsignal(signal.SIGINT)
        with pytest.raises(KeyboardInterrupt) as caught:
            self.run()
        assert signal.getsignal(signal.SIGINT) is previous
        error = caught.value
        assert type(error) is KeyboardInterrupt and error.args == ()
        assert error.__cause__ is error.__context__ is None
        assert error.__notes__ == [note]
        assert f"{self.phase} writer close" in self.events
        assert f"{self.phase} verdict recorded" in self.events
        assert (f"{self.phase} probe query" in self.events) == probed
        assert (f"{self.phase} probe close" in self.events) == probed
        if self.interrupt_at:
            assert self.events.count("signal returned") == 1
        assert "restore returned" not in self.events
        assert ("verify" in self.events) == (self.phase == "activate")
        assert ("activate" in self.events) == (self.phase == "activate")


@pytest.fixture
def settlement_signals(
    tmp_path: Path, pg_restore_target: _RestoreTarget, monkeypatch: pytest.MonkeyPatch
) -> _SettlementSignals:
    return _SettlementSignals(tmp_path, pg_restore_target, monkeypatch)


@pytest.mark.parametrize("phase", ["prepare", "activate"])
@pytest.mark.parametrize(
    "point",
    [
        "before reply",
        "writer close",
        "probe connect",
        "probe query",
        "probe close",
        "verdict recording",
        "verdict recorded",
    ],
)
def test_pg_restore_defers_sigint_at_every_settlement_step(
    settlement_signals: _SettlementSignals, phase: str, point: str
) -> None:
    settlement_signals.phase = phase
    settlement_signals.interrupt_at = point
    settlement_signals.assert_interrupt(
        "post_load_committed" if phase == "prepare" else "target is activated"
    )


def test_pg_restore_sigint_closing_acknowledged_activation_needs_no_probe(
    settlement_signals: _SettlementSignals,
) -> None:
    case = settlement_signals
    case.phase = "activate"
    case.interrupt_at = "writer close"
    case.reply_lost = False
    case.probe_unavailable = True
    case.assert_interrupt("target is activated", probed=False)
    assert "activate probe connect" not in case.events
    assert case.events.index("activate verdict recorded") < case.events.index(
        "activate writer close"
    )


def test_pg_restore_sigint_closing_rolled_back_prepare_keeps_writer_verdict(
    settlement_signals: _SettlementSignals,
) -> None:
    case = settlement_signals
    case.interrupt_at = "writer close"
    case.reply_lost = False
    case.reply = "ROLLBACK"
    case.assert_interrupt("post_load_failed", probed=False)


def test_pg_restore_sigint_closing_probe_keeps_foreign_receipt_verdict(
    settlement_signals: _SettlementSignals,
) -> None:
    case = settlement_signals
    case.phase = "activate"
    case.interrupt_at = "probe close"
    case.receipt_matches = False
    case.assert_interrupt("activation_receipt_conflict")
    assert case.events.index("activate verdict recorded") < case.events.index(
        "activate probe close"
    )


def test_pg_restore_sigint_closing_probe_keeps_aborted_xid_without_receipt_verdict(
    settlement_signals: _SettlementSignals,
) -> None:
    case = settlement_signals
    case.phase = "activate"
    case.interrupt_at = "probe close"
    case.status = "aborted"
    case.assert_interrupt("activation_failed")
    assert "activate probe receipt" in case.events


def test_pg_restore_sigint_scrubbing_lost_prepare_reply_probes_then_stops(
    settlement_signals: _SettlementSignals, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = settlement_signals
    case.interrupt_at = "scrubbing"

    def scrub(traceback: TracebackType) -> None:
        if traceback.tb_frame.f_code is pg_restore._commit_phase.__code__:
            case.step("prepare", "scrubbing")
        clear_frames(traceback)

    monkeypatch.setattr(pg_migration, "clear_frames", scrub)
    case.assert_interrupt("post_load_committed")
    assert case.events.index("signal returned") < case.events.index(
        "prepare probe query"
    )


def test_pg_restore_sigint_during_scrub_outside_settlement_propagates(
    settlement_signals: _SettlementSignals, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = settlement_signals
    cause = OSError(_PG_CANARY.decode())
    unexpected: list[str] = []

    def fail(_: Path) -> None:
        try:
            raise cause
        except OSError:
            raise case.driver from cause

    def scrub(traceback: TracebackType) -> None:
        clear_frames(traceback)
        assert case.driver.__traceback__ is cause.__traceback__ is None
        assert case.driver.__cause__ is case.driver.__context__ is None
        signal.raise_signal(signal.SIGINT)
        _reached(unexpected, "scrub consumed SIGINT")

    previous = signal.getsignal(signal.SIGINT)
    monkeypatch.setattr(pg_restore, "_read_manifest", fail)
    monkeypatch.setattr(pg_migration, "clear_frames", scrub)
    with pytest.raises(KeyboardInterrupt) as caught:
        case.run()
    assert unexpected == []
    assert type(caught.value) is KeyboardInterrupt and caught.value.args == ()
    assert caught.value.__cause__ is caught.value.__context__ is None
    _assert_pg_frames_clean(caught.value, "restore_pg_bundle")
    assert signal.getsignal(signal.SIGINT) is previous
    assert not case.events


def test_pg_restore_probe_close_error_cannot_replace_deferred_writer_sigint(
    settlement_signals: _SettlementSignals,
) -> None:
    case = settlement_signals
    case.phase = "activate"
    case.interrupt_at = "before reply"
    case.probe_close_failure = OSError(_PG_CANARY.decode())
    case.assert_interrupt("target is activated")
    assert case.probe_close_failure.__traceback__ is None


def test_pg_restore_probe_close_error_cannot_replace_writer_system_exit(
    settlement_signals: _SettlementSignals,
) -> None:
    case = settlement_signals
    case.phase = "activate"
    case.commit_failure = SystemExit(17)
    case.probe_close_failure = OSError(_PG_CANARY.decode())
    previous = signal.getsignal(signal.SIGINT)
    with pytest.raises(SystemExit) as caught:
        case.run()
    error = caught.value
    assert type(error) is SystemExit and error is not case.commit_failure
    assert error.code == 17 and error.__notes__ == ["target is activated"]
    assert error.__cause__ is error.__context__ is None
    assert case.probe_close_failure.__traceback__ is None
    assert (
        "activate probe close" in case.events and "restore returned" not in case.events
    )
    assert signal.getsignal(signal.SIGINT) is previous


def test_pg_restore_probe_close_system_exit_keeps_recorded_aborted_verdict(
    settlement_signals: _SettlementSignals,
) -> None:
    case = settlement_signals
    case.phase = "activate"
    case.status = "aborted"
    case.probe_close_failure = SystemExit(17)
    previous = signal.getsignal(signal.SIGINT)
    with pytest.raises(SystemExit) as caught:
        case.run()
    error = caught.value
    assert error is not case.probe_close_failure and error.code == 17
    assert error.__notes__ == ["activation_failed"]
    assert error.__cause__ is error.__context__ is None
    assert signal.getsignal(signal.SIGINT) is previous


def test_pg_restore_driver_waits_share_the_connection_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = iter([10.0, 12.0, 14.0, 16.0])
    waits: list[float | None] = []

    def wait(raw: object, gen: object, interval: float, timeout: float | None) -> None:
        waits.append(timeout)

    def cursor() -> PQGen[None]:
        yield WAIT_R

    def wait_poll(
        gen: object, fileno: int, interval: float, timeout: float | None
    ) -> None:
        assert fileno == 7
        waits.append(timeout)

    monkeypatch.setattr(pg_restore, "monotonic", lambda: next(now))
    monkeypatch.setattr(psycopg.Connection, "wait", wait)
    monkeypatch.setattr(psycopg.waiting, "wait_poll", wait_poll)
    connection = object.__new__(pg_restore._RestoreConnection)
    # A closed status keeps the driver's finaliser quiet.
    cast(Any, connection).pgconn = SimpleNamespace(
        socket=7, status=psycopg.pq.ConnStatus.BAD
    )
    cursor_wait = cursor()
    connection.wait(cursor_wait)
    connection.deadline = 15.0
    connection.wait(cursor_wait)
    connection.wait(cursor_wait)
    connection.wait(cursor_wait, timeout=0.5)
    connection.wait(cursor_wait)
    assert waits == [None, 5.0, 3.0, 0.5, 0.0]


def test_pg_restore_repeated_interrupts_cannot_stretch_a_deadline_wait() -> None:
    # A silent socket, with SIGINT delivered by the OS every 35 ms: more often
    # than the driver's 100 ms wait slice, which a signal restarts. A wait
    # that ignores the deadline would block forever on the silent socket, so
    # a watchdog writes to it after eight seconds and the generator then
    # finishes: the wait returns without the timeout and the test fails
    # rather than hanging the run.
    quiet, peer = socket.socketpair()
    connection = object.__new__(pg_restore._RestoreConnection)
    cast(Any, connection).pgconn = SimpleNamespace(
        socket=quiet.fileno(), status=psycopg.pq.ConnStatus.BAD
    )
    main = threading.main_thread().ident
    assert main is not None
    stop = threading.Event()
    sent: list[float] = []
    hard_stop = time.monotonic() + 8.0

    def silent() -> PQGen[None]:
        while time.monotonic() < hard_stop:
            yield WAIT_R

    def watchdog() -> None:
        if not stop.wait(8.0):
            peer.send(b"x")

    def interrupt() -> None:
        give_up = time.monotonic() + 4.0
        while not stop.wait(0.035) and time.monotonic() < give_up:
            signal.pthread_kill(main, signal.SIGINT)
            sent.append(time.monotonic())

    with (
        closing(quiet),
        closing(peer),
        pytest.raises(KeyboardInterrupt),
        pg_restore._defer_interrupts(),
    ):
        pump = threading.Thread(target=interrupt)
        guard = threading.Thread(target=watchdog)
        pump.start()
        guard.start()
        try:
            started = time.monotonic()
            connection.deadline = started + 1.0
            with pytest.raises(psycopg.OperationalError, match="wait timeout"):
                connection.wait(silent())
            elapsed = time.monotonic() - started
        finally:
            stop.set()
            pump.join()
            guard.join()
    assert len(sent) >= 10
    assert 1.0 <= elapsed < 1.5


def test_pg_restore_settlement_probe_has_its_own_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[dict[str, Any]] = []
    probes: list[pg_restore._RestoreConnection] = []

    def connect(**keywords: Any) -> pg_restore._RestoreConnection:
        opened.append(keywords)
        probe = object.__new__(pg_restore._RestoreConnection)
        cast(Any, probe).execute = lambda *_: None
        cast(Any, probe).close = lambda: None
        probes.append(probe)
        return probe

    monkeypatch.setattr(pg_restore._RestoreConnection, "connect", connect)
    monkeypatch.setattr(pg_restore, "monotonic", lambda: 100.0)
    login = cast(PgLogin, SimpleNamespace(keywords=lambda: {"user": "cairn_owner"}))
    with pg_restore._control(login, settlement=True):
        pass
    with pg_restore._control(login):
        pass
    assert [probe.deadline for probe in probes] == [105.0, None]
    assert opened[0]["connect_timeout"] == 5
    assert opened[0]["options"] == "-c statement_timeout=5000"
    assert "connect_timeout" not in opened[1] and "options" not in opened[1]


def test_pg_restore_holds_an_interrupt_for_at_most_forty_seconds() -> None:
    # Ruling 5: Ctrl-C is deferred while a commit is settled, so the bound on
    # that I/O is what an operator waits. It must not follow the ten-minute
    # write-transaction limit.
    assert pg_restore._COMMIT_TIMEOUT_S == 30.0
    assert pg_restore._PROBE_TIMEOUT_S == 5.0
    documented = pg_restore.restore_pg_bundle.__doc__
    assert documented is not None
    assert "about 40 seconds at most" in " ".join(documented.split())


@pytest.mark.parametrize("exit_path", ["normal", "error", "signal", "signal_and_error"])
def test_pg_restore_deferred_sigint_restores_custom_handler(exit_path: str) -> None:
    def custom_handler(signum: int, frame: object) -> None:
        pytest.fail("SIGINT escaped the deferred region")

    previous = signal.signal(signal.SIGINT, custom_handler)
    assert previous is not None
    try:
        body = OSError("body failure")
        if exit_path == "normal":
            with pg_restore._defer_interrupts():
                assert signal.getsignal(signal.SIGINT) is not custom_handler
        else:
            expected = KeyboardInterrupt if exit_path.startswith("signal") else OSError
            with pytest.raises(expected) as caught, pg_restore._defer_interrupts():
                installed = signal.getsignal(signal.SIGINT)
                with pg_restore._defer_interrupts():
                    assert signal.getsignal(signal.SIGINT) is installed
                    if exit_path.startswith("signal"):
                        signal.raise_signal(signal.SIGINT)
                        signal.raise_signal(signal.SIGINT)
                assert signal.getsignal(signal.SIGINT) is installed
                if exit_path.endswith("error"):
                    raise body
            if expected is KeyboardInterrupt:
                assert type(caught.value) is KeyboardInterrupt
                assert caught.value.args == ()
            else:
                assert caught.value is body
        assert signal.getsignal(signal.SIGINT) is custom_handler
        with pg_restore._defer_interrupts():
            pass
    finally:
        signal.signal(signal.SIGINT, previous)


def test_pg_restore_signal_deferral_is_a_noop_off_main_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(*_: Any) -> None:
        pytest.fail("worker touched a signal handler")

    def worker() -> bool:
        with pg_restore._defer_interrupts():
            return threading.current_thread() is not threading.main_thread()

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(signal, "signal", unexpected)
        patch.setattr(signal, "getsignal", unexpected)
        assert pool.submit(worker).result()


def test_pg_restore_closes_an_interrupt_during_call_construction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupt = KeyboardInterrupt(_PG_CANARY.decode())

    def construct() -> None:
        raise interrupt

    monkeypatch.setattr(pg_restore, "_RestoreCall", construct)
    config, password = _restore_config(tmp_path)
    with pytest.raises(KeyboardInterrupt) as caught:
        _finish_restore(config, tmp_path / "bundle", password)
    refusal = caught.value
    assert type(refusal) is KeyboardInterrupt and refusal is not interrupt
    assert refusal.args == () and not hasattr(refusal, "__notes__")
    assert refusal.__cause__ is refusal.__context__ is None
    frame = refusal.__traceback__
    while frame is not None and frame.tb_frame.f_code.co_name != "restore_pg_bundle":
        frame = frame.tb_next
    assert frame is not None and frame.tb_frame.f_locals == {"refusal": refusal}


@pytest.mark.parametrize("interrupted", [False, True])
def test_pg_restore_manifest_refusal_discards_incoming_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    unexpected: list[str] = []
    failure = KeyboardInterrupt() if interrupted else RuntimeError()
    evidence = pg_restore._Receipt(uuid4(), "f" * 64).evidence
    for note in (
        "target is activated",
        "activation_receipt_conflict",
        "post_load_outcome_unknown",
        f"activation_outcome_unknown: {evidence}",
        f"activation_outcome_unknown: {_PG_CANARY.decode()}",
    ):
        failure.add_note(note)
    linked = RuntimeError(_PG_CANARY.decode())

    def read_manifest(_: Path) -> None:
        retained = _PG_CANARY.decode()
        try:
            raise linked
        except RuntimeError:
            if not retained:
                _reached(unexpected, "the canary was not retained")
            raise failure from linked

    monkeypatch.setattr(pg_restore, "_read_manifest", read_manifest)
    config, password = _restore_config(tmp_path)
    error_type = KeyboardInterrupt if interrupted else pg_restore.PgRestoreError
    with pytest.raises(error_type) as caught:
        _finish_restore(config, tmp_path / "bundle", password)
    refusal = caught.value
    assert type(refusal) is error_type and refusal is not failure
    assert refusal.args == (() if interrupted else ("data_unavailable",))
    assert not hasattr(refusal, "__notes__")
    assert refusal.__cause__ is refusal.__context__ is None
    _assert_pg_frames_clean(refusal, "restore_pg_bundle")
    frame = refusal.__traceback__
    while frame is not None and frame.tb_frame.f_code.co_name != "restore_pg_bundle":
        frame = frame.tb_next
    assert frame is not None and frame.tb_frame.f_locals == {"refusal": refusal}
    assert failure.__cause__ is failure.__context__ is None
    assert linked.__traceback__ is None
    assert unexpected == []


def test_pg_restore_refuses_an_unrecognised_error_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failure = pg_restore.PgRestoreError("data_unavailable")
    failure.code = cast(pg_restore.RestoreCode, _PG_CANARY.decode())

    def read_manifest(_: Path) -> None:
        raise failure

    monkeypatch.setattr(pg_restore, "_read_manifest", read_manifest)
    config, password = _restore_config(tmp_path)
    refusal = _finish_error(
        partial(_finish_restore, config, tmp_path / "bundle", password),
        "data_unavailable",
    )
    assert type(refusal) is pg_restore.PgRestoreError and refusal is not failure
    assert refusal.args == ("data_unavailable",)


@pytest.mark.parametrize("site", ["manifest", "commit"])
def test_pg_restore_never_constructs_a_caller_interrupt(
    tmp_path: Path,
    pg_restore_target: _RestoreTarget,
    monkeypatch: pytest.MonkeyPatch,
    site: str,
) -> None:
    constructor_calls = 0
    note_reads = 0
    settlements: list[str] = []

    class Stop(BaseException):
        def __init__(self, wrapped: BaseException | None = None) -> None:
            nonlocal constructor_calls
            if wrapped is None:
                constructor_calls += 1
                active = sys.exception()
                self.wrapped = getattr(active, "wrapped", active)
                self.__notes__ = list(getattr(active, "__notes__", ()))
            else:
                self.wrapped = wrapped
            super().__init__(_PG_CANARY.decode())

        def __getattribute__(self, name: str) -> Any:
            nonlocal note_reads
            if name == "__notes__":
                note_reads += 1
            return super().__getattribute__(name)

    driver = psycopg.OperationalError(_PG_CANARY.decode())
    failure = Stop(driver)
    failure.add_note(_PG_CANARY.decode())
    note_reads = 0

    def read_manifest(_: Path) -> None:
        raise failure from driver

    def write(
        owner: PgLogin, name: str, change: object, commit: pg_restore._Commit
    ) -> None:
        commit.xid = "318"
        raise failure from driver

    @contextmanager
    def settle(
        owner: PgLogin, xid: str, receipt: pg_restore._Receipt | None
    ) -> Iterator[bool]:
        settlements.append(xid)
        yield False

    if site == "manifest":
        monkeypatch.setattr(pg_restore, "_read_manifest", read_manifest)
    else:
        monkeypatch.setattr(pg_restore, "_write_owner_transaction", write)
        monkeypatch.setattr(pg_restore, "_settle_phase", settle)
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    with pytest.raises(KeyboardInterrupt) as caught:
        _finish_restore(config, bundle, password)
    assert constructor_calls == note_reads == 0
    assert settlements == (["318"] if site == "commit" else [])
    refusal = caught.value
    assert type(refusal) is KeyboardInterrupt and refusal.args == ()
    assert getattr(refusal, "__notes__", []) == (
        ["post_load_failed"] if site == "commit" else []
    )
    assert not hasattr(refusal, "wrapped")
    assert refusal.__cause__ is refusal.__context__ is None
    _assert_pg_frames_clean(refusal, "restore_pg_bundle")


@pytest.mark.parametrize(
    ("fault", "code"),
    [
        ("definition", "catalogue_definition_mismatch"),
        ("history", "catalogue_history_mismatch"),
        ("metadata", "instance_mismatch"),
        ("marker", "catalogue_identity_mismatch"),
        *(
            (f"{schema}.{table}", "target_not_empty")
            for schema, table in TARGET_TABLES
            if schema == "cairn_index" or table in {"store_activation", "instance_gate"}
        ),
        ("none", ""),
    ],
)
def test_pg_restore_checks_loaded_state_before_grants_and_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, code: str
) -> None:
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    manifest = pg_restore._read_manifest(bundle)
    baseline = load_pg_migration_set()
    holder = (123, "1/2", "20261201120000000000")
    events: list[str] = []

    def execute(statement: str | psycopg.sql.Composable) -> SimpleNamespace:
        text = statement if isinstance(statement, str) else statement.as_string()
        if "SELECT EXISTS" in text:
            table = text.split("FROM ")[-1].rstrip(")").replace('"', "")
            rows: list[tuple[object, ...]] = [(fault == table,)]
            events.append(table)
        elif "INSERT INTO cairn.instance_gate" in text:
            events.append("seed")
            rows = []
        elif "schema_migrations" in text:
            rows = list(manifest.history) if fault != "history" else []
        elif "catalogue_metadata" in text:
            identifier = uuid4() if fault == "metadata" else INSTANCE_ID
            rows = [("cairn.catalogue/v1", str(identifier))]
        else:
            assert "FROM cairn.store_marker" in text
            rows = [(STORE_MARKER,)] if fault != "marker" else []
        return SimpleNamespace(fetchall=lambda: rows, fetchone=lambda: rows[0])

    raw: Any = SimpleNamespace(execute=execute)

    def prove(connection: PgConnection, expected: LeaseHolder) -> None:
        assert connection is raw and expected == holder
        events.append("prove")

    def grant(connection: PgConnection, expected: LeaseHolder) -> None:
        assert connection is raw and expected == holder
        events.append("grant")

    monkeypatch.setattr(pg_restore, "require_holder", prove)
    monkeypatch.setattr(pg_restore, "apply_privileges_held", grant)
    monkeypatch.setattr(pg_restore, "first_not_owned", lambda *args: None)
    monkeypatch.setattr(pg_restore, "first_foreign_access_method", lambda *args: None)
    monkeypatch.setattr(
        pg_restore,
        "_require_dedicated_target",
        lambda *args, **_: events.append("activity"),
    )
    monkeypatch.setattr(
        pg_restore,
        "definition_digest",
        lambda _: baseline.definition_digest if fault != "definition" else "",
    )
    if code:
        with pytest.raises(pg_restore.PgRestoreError) as caught:
            pg_restore._prepare_loaded(holder, manifest, baseline, raw)
        assert caught.value.code == code
        assert "grant" not in events and "seed" not in events
    else:
        pg_restore._prepare_loaded(holder, manifest, baseline, raw)
        assert events == [
            "prove",
            *(
                f"{s}.{t}"
                for s, t in pg_restore._local_tables(frozenset(TARGET_TABLES))
            ),
            "seed",
            "grant",
            "prove",
            "activity",
        ]


@pytest.mark.parametrize(
    "failure",
    [
        "close",
        "unsettled",
        "null_status",
        "probe",
        "absent",
        "aborted_with_receipt",
        "missing",
        "foreign",
        "digest",
        "duplicate",
        "missing_xid",
        "non_text_xid",
        "interrupt_settlement",
        "interrupt_close",
        "interrupt_conflict",
        "late_interrupt",
        "late_failure",
        "probe_close",
        "acknowledged_late_interrupt",
        "replica",
    ],
)
def test_pg_restore_activation_settlement_scrubs_retained_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    unexpected: list[str] = []
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    manifest = _restore_bundle_fixture(bundle)
    driver = psycopg.OperationalError(_PG_CANARY.decode())
    probe_error = psycopg.OperationalError(_PG_CANARY.decode())
    close_error = OSError(_PG_CANARY.decode())
    interrupt = KeyboardInterrupt(_PG_CANARY.decode())
    cleanup_error = OSError(_PG_CANARY.decode())
    run = uuid4()
    sha256 = manifest["members"][0]["sha256"]
    receipt = pg_restore._Receipt(run, sha256)
    receipt_reads = []
    commands: list[str] = []
    original_refusal = pg_restore._refusal
    refusal_types: list[type[BaseException]] = []

    def observe_refusal(error: BaseException) -> BaseException:
        refusal_types.append(type(error))
        return original_refusal(error)

    def write_execute(text: str, params: object = None) -> SimpleNamespace:
        commands.append(text)
        if text == "COMMIT":
            if failure in {"interrupt_close", "interrupt_conflict", "late_failure"}:
                raise interrupt
            if failure not in {"close", "acknowledged_late_interrupt"}:
                raise driver
            return SimpleNamespace(statusmessage="COMMIT")
        rows: list[tuple[object, ...]] = []
        if text == "SHOW session_replication_role":
            rows = [("replica" if failure == "replica" else "origin",)]
        if text == pg_restore._WRITER_XID and failure != "missing_xid":
            rows = [(318 if failure == "non_text_xid" else "318",)]
        return SimpleNamespace(fetchone=lambda: next(iter(rows), None))

    def close_writer() -> None:
        if failure in {"close", "interrupt_close"}:
            raise close_error

    def read_execute(text: str, params: object = None) -> SimpleNamespace:
        if text == pg_restore._CONTROL:
            rows: list[tuple[object, ...]] = [
                ("UTF8", "UTF8", "cairn_owner", "cairn_owner")
            ]
        elif text == pg_restore._XACT_STATUS:
            if params != ("318",):
                _reached(unexpected, f"probed {params}")
            if failure == "interrupt_settlement":
                raise interrupt
            rows = [
                (
                    {
                        "unsettled": "in progress",
                        "absent": "aborted",
                        "aborted_with_receipt": "aborted",
                        "null_status": None,
                    }.get(failure, "committed"),
                )
            ]
        elif text == pg_restore._ACTIVATION_ROWS:
            receipt_reads.append(True)
            rows = (
                []
                if failure in {"absent", "missing"}
                else [
                    (
                        str(uuid4())
                        if failure in {"foreign", "interrupt_conflict"}
                        else str(run),
                        bytes(32) if failure == "digest" else bytes.fromhex(sha256),
                    )
                ]
            )
            if failure == "duplicate":
                rows *= 2
        else:
            rows = []
        return SimpleNamespace(
            fetchone=lambda: next(iter(rows), None), fetchall=lambda: rows
        )

    def close_probe() -> None:
        if failure == "probe_close":
            raise cleanup_error

    def connect(**keywords: Any) -> Any:
        if keywords["password"] != _PG_CANARY.decode():
            _reached(unexpected, "connected with another password")
        if keywords["application_name"] == f"cairn-restore-activate-{run.hex}":
            return SimpleNamespace(execute=write_execute, close=close_writer)
        if failure == "probe":
            raise probe_error
        return SimpleNamespace(execute=read_execute, close=close_probe)

    def worker(
        *args: Any, call: pg_restore._RestoreCall, **kwargs: Any
    ) -> pg_restore.PgRestoreResult:
        if config.store is None:
            _reached(unexpected, "worker without a store")
        owner, _ = pg_restore._logins(config.store, password, load_pg_migration_set())

        def change(_: PgConnection) -> None:
            commands.append("change")

        pg_restore._commit_phase(
            owner,
            run,
            pg_restore._ACTIVATE_APP_PREFIX,
            change,
            call=call,
            receipt=receipt,
            failed="activation_failed",
        )
        return pg_restore.PgRestoreResult(run, 0)

    @contextmanager
    def quiet_then_fail() -> Iterator[None]:
        try:
            with quiet_postgres_driver():
                yield
        finally:
            if failure in {"late_interrupt", "acknowledged_late_interrupt"}:
                raise interrupt
            if failure == "late_failure":
                raise cleanup_error

    monkeypatch.setattr(pg_restore._RestoreConnection, "connect", connect)
    monkeypatch.setattr(pg_restore, "_load_bundle", worker)
    monkeypatch.setattr(pg_restore, "_refusal", observe_refusal)
    monkeypatch.setattr(pg_restore, "quiet_postgres_driver", quiet_then_fail)
    action = partial(_finish_restore, config, bundle, password)
    if failure in {"close", "late_failure", "probe_close"}:
        refusal = _finish_error(action, "data_unavailable")
        assert type(refusal) is pg_restore.PgRestoreError
        assert refusal.__notes__ == ["target is activated"]
        assert refusal_types == (
            [OSError, pg_restore.PgRestoreError]
            if failure in {"close", "probe_close"}
            else [KeyboardInterrupt, OSError]
        )
        assert close_error.__traceback__ is None
    elif failure in {
        "interrupt_settlement",
        "interrupt_close",
        "interrupt_conflict",
        "late_interrupt",
        "acknowledged_late_interrupt",
    }:
        with pytest.raises(KeyboardInterrupt) as caught:
            action()
        assert type(caught.value) is KeyboardInterrupt and caught.value is not interrupt
        assert caught.value.args == ()
        assert caught.value.__notes__ == [
            {
                "interrupt_conflict": "activation_receipt_conflict",
                "interrupt_settlement": f"activation_outcome_unknown: {receipt.evidence}",
            }.get(failure, "target is activated")
        ]
        assert caught.value.__cause__ is caught.value.__context__ is None
        _assert_pg_frames_clean(caught.value, "restore_pg_bundle")
        if failure == "interrupt_close":
            assert close_error.__traceback__ is None
    elif failure == "replica":
        _finish_error(action, "target_privileges_invalid")
        assert "change" not in commands and "COMMIT" not in commands
    elif failure in {"missing_xid", "non_text_xid"}:
        _finish_error(action, "data_unavailable")
        assert refusal_types == [pg_restore.PgRestoreError]
        assert commands[-2:] == ["change", pg_restore._WRITER_XID]
        assert "COMMIT" not in commands
    else:
        code = {
            "absent": "activation_failed",
            "foreign": "activation_receipt_conflict",
            "digest": "activation_receipt_conflict",
            "duplicate": "activation_receipt_conflict",
        }.get(failure, "activation_outcome_unknown")
        error = _finish_error(action, code)
        assert error.detail == (
            receipt.evidence if code == "activation_outcome_unknown" else ""
        )
        assert driver.__traceback__ is None
    if failure == "probe":
        assert probe_error.__traceback__ is None
    assert bool(receipt_reads) == (
        failure
        not in {
            "unsettled",
            "null_status",
            "probe",
            "close",
            "replica",
            "missing_xid",
            "non_text_xid",
            "interrupt_settlement",
            "acknowledged_late_interrupt",
        }
    )
    assert commands[0] == "BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE"
    assert commands[1].startswith("SET LOCAL transaction_timeout = 0; ")
    assert "SET LOCAL synchronous_commit = on" in commands[1]
    if failure not in {"replica", "missing_xid", "non_text_xid"}:
        assert commands[-3:] == ["change", pg_restore._WRITER_XID, "COMMIT"]
    assert unexpected == []


def test_pg_restore_scrubs_a_retained_startup_driver_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unexpected: list[str] = []
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    driver = psycopg.OperationalError(_PG_CANARY.decode())

    def connect(**keywords: Any) -> Any:
        if keywords["password"] != _PG_CANARY.decode():
            _reached(unexpected, "connected with another password")
        raise driver

    def worker(*args: Any, **kwargs: Any) -> None:
        if config.store is None:
            _reached(unexpected, "worker without a store")
        baseline = load_pg_migration_set()
        owner, _ = pg_restore._logins(config.store, password, baseline)
        pg_startup.preflight(owner, baseline.roles, allow_unactivated=True)

    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(pg_restore, "_load_bundle", worker)
    _finish_error(
        partial(_finish_restore, config, bundle, password), "data_unavailable"
    )
    assert driver.__traceback__ is None
    assert driver.__cause__ is driver.__context__ is None
    assert unexpected == []


def _write_every_text(
    config: CairnConfig, bootstrapped: BootstrapResult
) -> dict[str, UUID]:
    actor = Actor(bootstrapped.principal_id, bootstrapped.credential_id)
    owner = ownership.open_owner(config)
    try:
        return write_every_text(owner.acquire().store, actor, REALM, NOW)
    finally:
        owner.release()


def _damage_other_reasons(
    admin: PgConnection, config: CairnConfig, bootstrapped: BootstrapResult
) -> None:
    actor = Actor(bootstrapped.principal_id, bootstrapped.credential_id)
    owner = ownership.open_owner(config)
    try:
        reasons = write_other_reasons(owner.acquire().store, actor, REALM, NOW)
    finally:
        owner.release()
    admin.execute("SET session_replication_role = replica")
    for table in reasons:
        changed = admin.execute(
            pg_sql.SQL("UPDATE cairn.{} SET reason = %s").format(
                pg_sql.Identifier(table)
            ),
            (b"\xff secret",),
        )
        assert changed.rowcount == 1, table


def _damage_every_text(
    admin: PgConnection, config: CairnConfig, bootstrapped: BootstrapResult
) -> None:
    facts = _write_every_text(config, bootstrapped)
    for name, column in STORED_TEXTS.items():
        require_bound(admin, str(facts[name]), column)
    admin.execute("SET session_replication_role = replica")
    for name, column in STORED_TEXTS.items():
        table = {"body": "facts", "reason": "fact_invalidations"}[column]
        changed = admin.execute(
            pg_sql.SQL("UPDATE cairn.{} SET {} = %s WHERE fact_id = %s").format(
                pg_sql.Identifier(table), pg_sql.Identifier(column)
            ),
            (b"\xff secret", str(facts[name])),
        )
        assert changed.rowcount == 1, name


@dataclass(frozen=True)
class _LiveFinish:
    config: CairnConfig
    bundle: Path
    password: Path
    target: PostgresDatabase
    pending: str

    def run(self) -> pg_restore.PgRestoreResult:
        return _finish_restore(self.config, self.bundle, self.password)


@pytest.fixture
def pg_restore_finish_case(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    postgres_database: PostgresDatabase,
    postgres_empty_database: PostgresDatabase,
) -> _LiveFinish:
    tools = postgres_tools(pytestconfig)
    use_container_runner(monkeypatch, tools.docker, tools.container, tmp_path)
    source = postgres_database
    source_config, source_password = _pg_backup_config(tmp_path, source)
    damage: str = getattr(request, "param", "")
    if damage == "identity":
        source_config = source_config.model_copy(update={"instance_id": uuid4()})
    initialise_instance(source.owner.login(), source_config.instance_id, NOW)
    bootstrapped = bootstrap_realm(
        source_config,
        realm_id=REALM,
        label=REALM,
        clock=lambda: NOW,
        uuid_factory=uuid4,
        entropy=os.urandom,
    )
    pending = str(uuid4())
    if damage.startswith("older_release"):
        # It wrote no custody digest.
        monkeypatch.setattr(transactions, "commits_custody", lambda _: False)
    with pg_connect(source.conninfo(), autocommit=True) as admin:
        payload_id = _pg_payload(
            admin,
            realm=REALM,
            principal=bootstrapped.principal_id,
            payload=b"attic bytes\x00\xff",
            expected_payload={
                "payload_digest": b"other bytes\x00\xff",
                "payload_length": b"longer expected bytes",
            }.get(damage),
        )
        fact = _pg_fact(
            admin, source, source_config, payload_id, bootstrapped.principal_id
        )
        admin.execute(
            "INSERT INTO cairn.projection_outbox (work_id, kind, fact_id, created_at, attempts) "
            "VALUES (%s, 'fact-rebuild', %s, %s, 0)",
            (pending, fact, TS),
        )
        if damage.startswith("text"):
            # The guard refuses every update of a fact.
            admin.execute("SET session_replication_role = replica")
            admin.execute("UPDATE cairn.facts SET body = %s", (b"\xff secret",))
        elif damage == "every_text":
            _damage_every_text(admin, source_config, bootstrapped)
        elif damage == "other_reasons":
            _damage_other_reasons(admin, source_config, bootstrapped)
        elif damage == "uncovered_hash":
            # The reason of a fact that is still valid.
            admin.execute(
                "INSERT INTO cairn.text_hashes VALUES (%s, 'reason', sha256('x'))",
                (fact,),
            )
        elif damage.startswith("bound_"):
            facts = _write_every_text(source_config, bootstrapped)
            require_bound(admin, str(facts["replacement"]), "body")
            admin.execute("SET session_replication_role = replica")
            for statement in _BOUND_DAMAGE[damage]:
                changed = admin.execute(statement, (str(facts["replacement"]),))
                assert changed.rowcount == 1, statement
        elif damage == "orphan_hash":
            admin.execute("SET session_replication_role = replica")
            _insert_text_hashes(admin, str(uuid4()))
        elif damage == "bound" or damage.startswith("older_release"):
            facts = _write_every_text(source_config, bootstrapped)
            if damage.startswith("older_release_started"):
                # This release's first start, and what became of a row later.
                monkeypatch.setattr(transactions, "commits_custody", commits_custody)
                assert _start_and_count_checkpoints(source_config, source) == 1
            change = damage.partition(":")[2]
            if change:
                admin.execute("SET session_replication_role = replica")
                statement, name = _COVERED_CHANGES[change]
                assert admin.execute(statement, (str(facts[name]),)).rowcount == 1
    bundle = create_pg_backup(
        source_config,
        tmp_path,
        backup_password_file=source_password,
        clock=lambda: NOW,
    ).bundle_path
    if damage in {"identity", "heads", "older_release_heads"}:
        manifest = read_manifest(bundle)
        if damage == "identity":
            manifest["instance_id"] = str(INSTANCE_ID)
        else:
            manifest["audit_boundary"][0]["head_digest"] = "f" * 64
        (bundle / MANIFEST_FILENAME).write_text(json.dumps(manifest))
    config, password = _restore_config(tmp_path, postgres_empty_database)
    return _LiveFinish(config, bundle, password, postgres_empty_database, pending)


_UNREADABLE_BODY = b"UPDATE cairn.facts SET body = '\\xff' WHERE fact_id = %s"
_NO_HASH = b"DELETE FROM cairn.text_hashes WHERE fact_id = %s"
_WRONG_HASH = (
    b"UPDATE cairn.text_hashes SET sha256 = sha256('other') WHERE fact_id = %s"
)
_OTHER_CHANGE = b"UPDATE cairn.facts SET trust = 'validated' WHERE fact_id = %s"
_BOUND_DAMAGE = {
    "bound_text": (_UNREADABLE_BODY,),
    "bound_text_no_hash": (_UNREADABLE_BODY, _NO_HASH),
    "bound_text_wrong_hash": (_UNREADABLE_BODY, _WRONG_HASH),
    "bound_text_and_change": (_UNREADABLE_BODY, _OTHER_CHANGE),
    "bound_no_hash": (_NO_HASH,),
    "bound_wrong_hash": (_WRONG_HASH,),
}
_TEXT_HASHES = [
    ("body", hashlib.sha256(b"pending projection").digest()),
    ("reason", hashlib.sha256(b"a reason").digest()),
]


# One change to each kind of row that a checkpoint covers and to a stored
# result, and the text of ``STORED_TEXTS`` it is made for.
_COVERED_CHANGES = {
    "fact": (
        b"UPDATE cairn.facts SET trust = 'validated' WHERE fact_id = %s",
        "ingested",
    ),
    "assertion": (
        b"UPDATE cairn.assertions SET source_type = 'human' WHERE assertion_id = "
        b"(SELECT assertion_id FROM cairn.facts WHERE fact_id = %s)",
        "ingested",
    ),
    "invalidation": (
        b"UPDATE cairn.fact_invalidations SET reason = 'edited' WHERE fact_id = %s",
        "withdrawn",
    ),
    "result": (
        b"UPDATE cairn.idempotency_records SET result_schema = 'cairn.another/v1' "
        b"WHERE operation = 'ingest' "
        b"AND position(convert_to(%s, 'UTF8') IN result_bytes) > 0",
        "ingested",
    ),
    "text": (
        b"UPDATE cairn.facts SET body = '\\xff' WHERE fact_id = %s",
        "ingested",
    ),
}


def _start_and_count_checkpoints(
    config: CairnConfig, database: PostgresDatabase
) -> int:
    """A server's start and stop, then the catalogue's checkpoints."""

    async def run() -> None:
        async with LifespanManager(build_application(config), startup_timeout=60):
            pass

    lease_free(database)
    anyio.run(run)
    lease_free(database)
    return cast(
        int,
        _pg_single(
            database,
            "SELECT count(*) FROM cairn.audit_events "
            "WHERE action_code = 'bind-custody'",
        ),
    )


def _insert_text_hashes(admin: PgConnection, fact: str) -> None:
    for text, digest in _TEXT_HASHES:
        admin.execute(
            "INSERT INTO cairn.text_hashes (fact_id, text, sha256) VALUES (%s, %s, %s)",
            (fact, text, digest),
        )


def _refuses_app_open(
    config: CairnConfig, database: PostgresDatabase, detail: str | None
) -> None:
    lease_free(database)
    owner = ownership.open_owner(config)
    try:
        with pytest.raises(LeaseError) as caught:
            owner.acquire()
        assert (caught.value.code, caught.value.detail) == ("data_unavailable", detail)
    finally:
        owner.release()


@pytest.mark.postgres
def test_pg_restore_finish_live_activates_and_preserves_pending_without_provider_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pg_restore_finish_case: _LiveFinish,
) -> None:
    case = pg_restore_finish_case
    config = case.config.model_copy(update={"semantic": SemanticConfig(enabled=True)})
    provider_calls = []

    def count(*args: Any, **kwargs: Any) -> Any:
        provider_calls.append(True)
        raise AssertionError("restore used the embedder")

    verify = pg_restore._verify_loaded

    def before_verify(*args: Any) -> Any:
        # A real application open, after the owner has released its lease.
        _refuses_app_open(config, case.target, "store_not_activated")
        _wait_for_test_app_sessions(case.target)
        return verify(*args)

    monkeypatch.setattr(composition, "build_deterministic_embedding", count)
    monkeypatch.setattr(composition, "open_openai_embedding", count)
    monkeypatch.setattr(pg_restore, "_verify_loaded", before_verify)
    result = _finish_restore(config, case.bundle, case.password)
    assert result.pending_projection == 1
    assert provider_calls == []

    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        ((run, digest, created_at),) = admin.execute(
            "SELECT run_id, archive_sha256, created_at FROM cairn.store_activation"
        ).fetchall()
        assert run == str(result.run_id)
        assert digest.hex() == read_manifest(case.bundle)["members"][0]["sha256"]
        assert canonical_timestamp(parse_timestamp(created_at)) == created_at
        epoch, verification_run = admin.execute(READ_GATE).fetchone() or (None, None)
        assert epoch == 1 and UUID(verification_run) != result.run_id
        assert admin.execute(
            "SELECT work_id FROM cairn.projection_outbox"
        ).fetchall() == [(case.pending,)]
        # The restore loads without ACLs and applies the manifest, so the
        # application role holds the grant `cairn derive-descriptors` needs.
        assert admin.execute(
            "SELECT pg_catalog.has_table_privilege("
            "'cairn_app', 'cairn.fact_derived_descriptors', 'INSERT')"
        ).fetchall() == [(True,)]
    server = ownership.open_owner(config)
    try:
        assert isinstance(server.acquire().store, postgres_store.PostgresStore)
    finally:
        server.release()

    output = tmp_path / "backup-of-restore"
    output.mkdir()
    after = create_pg_backup(
        config,
        output,
        backup_password_file=case.password.with_name("cairn_backup"),
        clock=lambda: NOW,
    )
    with (after.bundle_path / pg_backup.ARCHIVE_NAME).open(
        "rb", buffering=0
    ) as archive:
        toc = pg_backup._inspection(archive, "-l")
    assert b"TABLE cairn store_activation " in toc
    assert b"TABLE DATA cairn store_activation " not in toc


@pytest.mark.postgres
@pytest.mark.parametrize("pg_restore_finish_case", ["bound"], indirect=True)
def test_pg_restore_finish_live_carries_the_text_hashes(
    pg_restore_finish_case: _LiveFinish,
) -> None:
    case = pg_restore_finish_case
    case.run()
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        kept = admin.execute(
            "SELECT fact_id, text, sha256 FROM cairn.text_hashes"
        ).fetchall()
        texts = admin.execute(
            "SELECT fact_id, 'body', sha256(body) FROM cairn.facts UNION ALL "
            "SELECT fact_id, 'reason', sha256(reason) FROM cairn.fact_invalidations"
        ).fetchall()
    assert len(kept) > len(STORED_TEXTS) and set(kept) == set(texts)


@pytest.mark.postgres
@pytest.mark.parametrize("accept", [False, True])
@pytest.mark.parametrize(
    ("pg_restore_finish_case", "found"),
    [
        ("bound_text", "stored_text_unreadable"),
        ("bound_text_no_hash", "custody_binding_mismatch"),
        ("bound_text_wrong_hash", "custody_binding_mismatch"),
        ("bound_text_and_change", "custody_binding_mismatch"),
        ("bound_no_hash", "custody_text_hash_invalid"),
        ("bound_wrong_hash", "custody_text_hash_invalid"),
        ("uncovered_hash", "custody_text_hash_invalid"),
    ],
    indirect=["pg_restore_finish_case"],
)
def test_pg_restore_finish_live_judges_the_text_hashes_before_activation(
    monkeypatch: pytest.MonkeyPatch,
    pg_restore_finish_case: _LiveFinish,
    found: str,
    accept: bool,
) -> None:
    """As ``cairn verify`` judges them, and nothing but a damaged text whose
    hash still proves it is accepted."""
    case = pg_restore_finish_case
    codes: list[str] = []

    def recorded(*args: Any, **options: Any) -> Any:
        try:
            return verify_store(*args, **options)
        except VerificationError as error:
            codes.append(error.code)
            raise

    monkeypatch.setattr(pg_restore, "verify_store", recorded)
    run = partial(_accepting, case) if accept else case.run
    if found == "stored_text_unreadable" and accept:
        counted = run().unreadable_texts
        assert counted is not None and counted.bodies == 1
        assert codes == []
        return
    unreadable = found == "stored_text_unreadable"
    _finish_error(run, found if unreadable else "verification_failed")
    assert codes == [found]
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        assert admin.execute(pg_restore._ACTIVATION_ROWS).fetchall() == []
    _refuses_app_open(case.config, case.target, "store_not_activated")


@pytest.mark.postgres
@pytest.mark.parametrize("pg_restore_finish_case", ["bound"], indirect=True)
def test_pg_restore_whose_verification_waits_for_a_lock_in_vain_is_no_finding(
    monkeypatch: pytest.MonkeyPatch, pg_restore_finish_case: _LiveFinish
) -> None:
    case = pg_restore_finish_case

    def locked(*args: Any, **options: Any) -> Any:
        with pg_connect(case.target.conninfo()) as admin:
            admin.execute("LOCK TABLE cairn.facts IN ACCESS EXCLUSIVE MODE")
            try:
                return verify_store(*args, **options)
            finally:
                admin.rollback()

    monkeypatch.setattr(pg_restore, "verify_store", locked)
    _finish_error(case.run, "data_unavailable")
    _refuses_app_open(case.config, case.target, "store_not_activated")


@pytest.mark.postgres
@pytest.mark.parametrize("pg_restore_finish_case", ["orphan_hash"], indirect=True)
def test_pg_restore_refuses_a_text_hash_of_no_fact(
    pg_restore_finish_case: _LiveFinish,
) -> None:
    """The foreign key is part of the archive, so the load itself fails and
    leaves the target empty."""
    case = pg_restore_finish_case
    _finish_error(case.run, "load_failed")
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        assert _schemas(admin) == (0,)


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("pg_restore_finish_case", "code", "detail"),
    [
        ("identity", "instance_mismatch", None),
        ("payload_digest", "verification_failed", "store_not_activated"),
        ("payload_length", "verification_failed", "store_not_activated"),
        ("heads", "audit_boundary_mismatch", "store_not_activated"),
    ],
    indirect=["pg_restore_finish_case"],
)
def test_pg_restore_finish_live_refuses_inconsistent_archive(
    pg_restore_finish_case: _LiveFinish,
    code: str,
    detail: str | None,
) -> None:
    case = pg_restore_finish_case
    _finish_error(case.run, code)
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        assert admin.execute(pg_restore._ACTIVATION_ROWS).fetchall() == []
        if code == "instance_mismatch":
            row = admin.execute(
                "SELECT instance_id FROM cairn.catalogue_metadata"
            ).fetchone()
            assert row is not None and row != (str(INSTANCE_ID),)
            assert admin.execute(READ_GATE).fetchall() == []
    _refuses_app_open(case.config, case.target, detail)


@pytest.mark.postgres
@pytest.mark.parametrize("pg_restore_finish_case", ["text"], indirect=True)
def test_pg_restore_finish_live_refuses_and_names_an_unreadable_text(
    pg_restore_finish_case: _LiveFinish,
) -> None:
    """The refusal comes once the load has committed, so the target cannot be
    used again: the run with the option needs an empty one."""
    case = pg_restore_finish_case
    error = _finish_error(case.run, "stored_text_unreadable")
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        assert admin.execute(pg_restore._ACTIVATION_ROWS).fetchall() == []
        ((fact,),) = admin.execute("SELECT fact_id FROM cairn.facts").fetchall()
    assert error.unreadable == UnreadableTexts(1, 0, 1, (fact,))
    assert "secret" not in str(error)
    _refuses_app_open(case.config, case.target, "store_not_activated")
    _finish_error(partial(_accepting, case), "target_not_empty")


def _accepting(case: _LiveFinish) -> pg_restore.PgRestoreResult:
    return pg_restore.restore_pg_bundle(
        case.config,
        case.bundle,
        owner_password_file=case.password,
        attest_trusted_source=True,
        accept_unreadable_texts=True,
    )


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("pg_restore_finish_case", "bodies"),
    [("text", 1), ("", 0)],
    indirect=["pg_restore_finish_case"],
)
def test_pg_restore_finish_live_restores_and_counts_accepted_texts(
    pg_restore_finish_case: _LiveFinish, bodies: int
) -> None:
    case = pg_restore_finish_case
    result = _accepting(case)
    assert result.unreadable_texts is not None
    assert result.unreadable_texts.bodies == result.unreadable_texts.facts == bodies
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        ((run, _),) = admin.execute(pg_restore._ACTIVATION_ROWS).fetchall()
        assert run == str(result.run_id)
        ((body,),) = admin.execute("SELECT body FROM cairn.facts").fetchall()
    assert (body == b"\xff secret") is bool(bodies)
    if bodies:
        with pytest.raises(VerificationError, match="stored_text_unreadable"):
            verify_catalogue(case.config)
    else:
        assert verify_catalogue(case.config).unreadable_texts is None
    accepted = verify_catalogue(case.config, stored_text="report")
    assert accepted.unreadable_texts == result.unreadable_texts


@pytest.mark.postgres
@pytest.mark.parametrize("accept", [False, True])
@pytest.mark.parametrize("pg_restore_finish_case", ["other_reasons"], indirect=True)
def test_the_restore_command_names_and_accepts_the_reasons_of_no_fact(
    pg_restore_finish_case: _LiveFinish,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    accept: bool,
) -> None:
    case = pg_restore_finish_case
    monkeypatch.setattr(cli, "load_config", lambda _, **__: case.config)
    argv = _restore_argv(case.bundle, case.password)
    if accept:
        assert cli.main([*argv, "--accept-unreadable-texts"]) == 0
    else:
        assert cli.main(argv) == 4
    captured = capsys.readouterr()
    assert "secret" not in captured.out + captured.err
    printed = _cli_payload(captured, "out" if accept else "err")
    if not accept:
        assert printed["code"] == "stored_text_unreadable"
    found = printed["unreadable_texts"]
    assert (found["facts"], found["other_reasons"]) == (0, 5)
    assert [row["table"] for row in found["others"]] == [
        "memory_disagreements",
        "memory_proposal_decisions",
        "memory_proposals",
        "memory_resolutions",
        "memory_session_abandonments",
    ]


@pytest.mark.postgres
@pytest.mark.parametrize("pg_restore_finish_case", ["every_text"], indirect=True)
def test_pg_restore_finish_live_accepts_a_damaged_text_of_every_writer(
    pg_restore_finish_case: _LiveFinish,
) -> None:
    """A session's, a proposal's and a superseding ingest's among them, whose
    own verification reads the text too."""
    case = pg_restore_finish_case
    found = _accepting(case).unreadable_texts
    columns = list(STORED_TEXTS.values())
    assert found is not None
    assert (found.bodies, found.reasons) == (
        columns.count("body"),
        columns.count("reason"),
    )
    with pytest.raises(VerificationError, match="stored_text_unreadable"):
        verify_catalogue(case.config)
    assert verify_catalogue(case.config, stored_text="report").unreadable_texts == found


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("pg_restore_finish_case", "schemas"),
    [
        ("bound", {"cairn.audit/v1", "cairn.audit/v3"}),
        ("older_release", {"cairn.audit/v1", "cairn.audit/v2"}),
    ],
    indirect=["pg_restore_finish_case"],
)
def test_pg_restore_finish_live_verifies_events_with_and_without_a_custody_digest(
    pg_restore_finish_case: _LiveFinish, schemas: set[str]
) -> None:
    case = pg_restore_finish_case
    case.run()
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        rows = admin.execute(
            "SELECT DISTINCT convert_from(canonical_event, 'UTF8')::json->>'schema' "
            "FROM cairn.audit_events"
        ).fetchall()
    assert {schema for (schema,) in rows} == schemas
    verify_catalogue(case.config)


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("pg_restore_finish_case", "unbound", "checkpoints"),
    [
        ("older_release", True, 1),
        ("older_release_started", False, 1),
        ("bound", False, 0),
    ],
    indirect=["pg_restore_finish_case"],
)
def test_the_first_start_after_a_restore_writes_the_checkpoint_a_bundle_lacks(
    monkeypatch: pytest.MonkeyPatch,
    pg_restore_finish_case: _LiveFinish,
    unbound: bool,
    checkpoints: int,
) -> None:
    """The bundle of an upgraded catalogue from before its first start, of
    one from after it, and of one that this release wrote alone."""
    monkeypatch.setattr(transactions, "commits_custody", commits_custody)
    case = pg_restore_finish_case
    case.run()
    assert (verify_catalogue(case.config).unbound_write_count > 0) is unbound
    for _ in range(2):
        assert _start_and_count_checkpoints(case.config, case.target) == checkpoints
        assert verify_catalogue(case.config).unbound_write_count == 0


@pytest.mark.postgres
@pytest.mark.parametrize("accept", [False, True])
@pytest.mark.parametrize(
    "pg_restore_finish_case",
    [f"older_release_started:{change}" for change in _COVERED_CHANGES],
    indirect=True,
)
def test_pg_restore_finish_live_judges_the_rows_a_checkpoint_covers(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    pg_restore_finish_case: _LiveFinish,
    accept: bool,
) -> None:
    case = pg_restore_finish_case
    codes: list[str] = []

    def recorded(*args: Any, **options: Any) -> Any:
        try:
            return verify_store(*args, **options)
        except VerificationError as error:
            codes.append(error.code)
            raise

    monkeypatch.setattr(pg_restore, "verify_store", recorded)
    run = partial(_accepting, case) if accept else case.run
    if not request.node.callspec.params["pg_restore_finish_case"].endswith(":text"):
        _finish_error(run, "verification_failed")
        assert codes == ["custody_binding_mismatch"]
    elif accept:
        found = run().unreadable_texts
        assert found is not None and found.bodies == 1
        assert _start_and_count_checkpoints(case.config, case.target) == 1
    else:
        _finish_error(run, "stored_text_unreadable")


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("pg_restore_finish_case", "code"),
    [
        ("payload_digest", "verification_failed"),
        ("heads", "audit_boundary_mismatch"),
        ("older_release_heads", "audit_boundary_mismatch"),
    ],
    indirect=["pg_restore_finish_case"],
)
def test_pg_restore_finish_live_accepts_nothing_but_unreadable_texts(
    pg_restore_finish_case: _LiveFinish, code: str
) -> None:
    _finish_error(partial(_accepting, pg_restore_finish_case), code)


@pytest.mark.postgres
@pytest.mark.parametrize("owner", ["load", "verification"])
def test_pg_restore_finish_live_waits_for_its_own_lease_to_end(
    monkeypatch: pytest.MonkeyPatch, pg_restore_finish_case: _LiveFinish, owner: str
) -> None:
    """The server may end a session well after its close has returned."""
    timers: list[threading.Timer] = []

    class Lingering(PostgresLease):
        def release(self) -> None:
            timers.append(threading.Timer(0.5, super().release))
            timers[-1].start()

    module = pg_restore if owner == "load" else pg_lease
    monkeypatch.setattr(module, "PostgresLease", Lingering)
    try:
        assert pg_restore_finish_case.run().pending_projection == 1
    finally:
        for timer in timers:
            timer.join()
    assert timers


def _terminate_owner_lease(case: _LiveFinish) -> None:
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        assert admin.execute(
            "SELECT pg_catalog.pg_terminate_backend(l.pid, 5000) "
            "FROM pg_catalog.pg_locks l JOIN pg_catalog.pg_stat_activity a USING (pid) "
            "WHERE a.datname = pg_catalog.current_database() AND a.usename = 'cairn_owner' "
            "AND l.locktype = 'advisory' AND l.classid = %s AND l.objid = %s "
            "AND l.objsubid = 2 AND l.granted",
            LEASE_KEY,
        ).fetchall() == [(True,)]


@pytest.mark.postgres
@pytest.mark.parametrize("loss", ["load", "first", "middle", "grants", "replacement"])
def test_pg_restore_finish_live_refuses_when_owner_lease_is_lost(
    monkeypatch: pytest.MonkeyPatch,
    pg_restore_finish_case: _LiveFinish,
    loss: str,
) -> None:
    case = pg_restore_finish_case
    replace_lease = PostgresLease(case.target.owner.login(), run_id=uuid4())
    restore = pg_tools.restore
    grant = pg_privileges._apply_grants
    lease_ended = threading.Event()
    unexpected: list[str] = []

    def during_load(*args: Any, **kwargs: Any) -> None:
        if kwargs.get("login") is None:
            restore(*args, **kwargs)
            return
        with pg_connect(case.target.conninfo(), autocommit=True) as blocker:
            _pause_restore_commit(blocker)
            blocker.execute(
                "SELECT pg_catalog.pg_advisory_lock(%s)", (_COMMIT_PAUSE_LOCK,)
            )

            def end_lease_during_commit() -> None:
                try:
                    with pg_connect(
                        case.target.conninfo(), autocommit=True
                    ) as observer:
                        _wait_for(
                            lambda: (
                                observer.execute(
                                    "SELECT wait_event_type FROM pg_catalog.pg_stat_activity "
                                    "WHERE datname = pg_catalog.current_database() "
                                    "AND application_name ~ '^cairn-restore-[0-9a-f]{32}$' "
                                    "AND query = %s",
                                    (_RESTORE_COMMIT,),
                                ).fetchone()
                                == ("Lock",)
                            ),
                            "the load did not reach its blocked commit",
                        )
                    _terminate_owner_lease(case)
                finally:
                    blocker.execute(
                        "SELECT pg_catalog.pg_advisory_unlock(%s)",
                        (_COMMIT_PAUSE_LOCK,),
                    )

            with ThreadPoolExecutor(max_workers=1) as worker:
                cut = worker.submit(end_lease_during_commit)
                restore(*args, **kwargs)
                cut.result()
                lease_ended.set()

    def during_grants(raw: PgConnection, *args: Any) -> None:
        grant(raw, *args)
        if raw.execute(
            "SELECT pg_catalog.has_schema_privilege('cairn_app', 'cairn', 'USAGE')"
        ).fetchone() != (True,):
            _reached(unexpected, "grants were not applied")
        _terminate_owner_lease(case)
        if loss == "replacement":
            replace_lease.acquire()
            replace_lease.check()
        lease_ended.set()

    def before_first(*args: Any) -> None:
        _terminate_owner_lease(case)
        lease_ended.set()
        prepare(*args)

    def before_middle(raw: PgConnection) -> None:
        lock_migrations(raw)
        _terminate_owner_lease(case)
        lease_ended.set()

    prepare = pg_restore._prepare_loaded
    lock_migrations = pg_privileges._lock_migrations
    if loss == "load":
        monkeypatch.setattr(pg_tools, "restore", during_load)
    elif loss == "first":
        monkeypatch.setattr(pg_restore, "_prepare_loaded", before_first)
        monkeypatch.setattr(
            pg_restore,
            "definition_digest",
            lambda _: _reached(unexpected, "digest after lease loss"),
        )
    elif loss == "middle":
        monkeypatch.setattr(pg_privileges, "_lock_migrations", before_middle)
        monkeypatch.setattr(
            pg_privileges,
            "_apply_grants",
            lambda *args: _reached(unexpected, "grant after lease loss"),
        )
    else:
        monkeypatch.setattr(pg_privileges, "_apply_grants", during_grants)
    try:
        _finish_error(case.run, "data_unavailable")
    finally:
        replace_lease.release()
    assert unexpected == []
    assert lease_ended.is_set()
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        assert admin.execute(READ_GATE).fetchall() == []
        assert admin.execute(pg_restore._ACTIVATION_ROWS).fetchall() == []
    _refuses_app_open(case.config, case.target, None)


@pytest.mark.postgres
@pytest.mark.parametrize("checkpoint", ["_verify_loaded", "_activate"])
def test_pg_restore_finish_live_interruption_between_tenures(
    monkeypatch: pytest.MonkeyPatch,
    pg_restore_finish_case: _LiveFinish,
    checkpoint: str,
) -> None:
    case = pg_restore_finish_case
    interrupt = KeyboardInterrupt(_PG_CANARY.decode())

    def stop(*args: Any) -> None:
        raise interrupt

    monkeypatch.setattr(pg_restore, checkpoint, stop)
    with pytest.raises(KeyboardInterrupt) as caught:
        case.run()
    assert caught.value is not interrupt and caught.value.args == ()
    assert caught.value.__cause__ is caught.value.__context__ is None
    _assert_pg_frames_clean(caught.value, "restore_pg_bundle")
    assert interrupt.__traceback__ is None
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        row = admin.execute(READ_GATE).fetchone()
        assert row is not None and row[0] == int(checkpoint == "_activate")
        assert admin.execute(pg_restore._ACTIVATION_ROWS).fetchall() == []
    _refuses_app_open(case.config, case.target, "store_not_activated")


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("publication", "verification_superseded"),
        ("grant", "target_privileges_invalid"),
        ("app_default", "store_role_defaults"),
        ("lease", "catalogue_in_use"),
        ("receipt", "activation_receipt_conflict"),
        ("outbox", "verification_superseded"),
        ("heads", "audit_boundary_mismatch"),
    ],
)
def test_pg_restore_finish_live_rechecks_before_writing_receipt(
    monkeypatch: pytest.MonkeyPatch,
    pg_restore_finish_case: _LiveFinish,
    change: str,
    code: str,
) -> None:
    case = pg_restore_finish_case
    activate = pg_restore._activate
    competing = ownership.open_owner(case.config, allow_unactivated=True)
    receipt = (str(uuid4()), b"x" * 32)

    def interleave(*args: Any) -> None:
        if change in {"publication", "lease"}:
            competing.acquire()
            if change == "publication":
                competing.release()
                _wait_for_test_app_sessions(case.target)
        elif change == "outbox":
            with _settled_test_session(case.target, case.target.app) as raw:
                assert (
                    raw.execute(
                        "DELETE FROM cairn.projection_outbox WHERE work_id = %s",
                        (case.pending,),
                    ).rowcount
                    == 1
                )
        elif change == "heads":
            with _settled_test_session(case.target, case.target.app) as raw:
                assert (
                    raw.execute(
                        "INSERT INTO cairn.audit_heads VALUES ('realm', 'late-realm', 0, %s)",
                        (bytes(32),),
                    ).rowcount
                    == 1
                )
        elif change == "app_default":
            with pg_connect(case.target.conninfo("postgres"), autocommit=True) as raw:
                raw.execute(
                    psycopg.sql.SQL(
                        "ALTER ROLE cairn_app IN DATABASE {} "
                        "SET session_replication_role TO replica"
                    ).format(psycopg.sql.Identifier(case.target.dbname))
                )
        else:
            with _settled_test_session(case.target, case.target.owner) as raw:
                if change == "grant":
                    raw.execute("REVOKE SELECT ON cairn.audit_events FROM cairn_backup")
                else:
                    raw.execute(
                        "INSERT INTO cairn.store_activation VALUES (1, %s, %s, %s)",
                        (*receipt, TS),
                    )
        activate(*args)

    monkeypatch.setattr(pg_restore, "_activate", interleave)
    try:
        _finish_error(case.run, code)
    finally:
        competing.release()
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        assert admin.execute(pg_restore._ACTIVATION_ROWS).fetchall() == (
            [receipt] if change == "receipt" else []
        )


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("phase", "mode"),
    [
        (phase, mode)
        for phase in ("prepare", "activate")
        for mode in (
            "refused",
            "discarded",
            "closed",
            "running",
            "interrupt_landed",
            "interrupt_aborted",
        )
    ]
    + [
        ("prepare", "neutral_gate"),
        ("prepare", "lease_loss"),
        ("prepare", "withheld"),
        ("activate", "withheld"),
        ("activate", "aborted_with_receipt"),
        ("activate", "interrupt_settlement"),
        ("activate", "interrupt_close"),
    ],
)
def test_pg_restore_finish_live_resolves_owner_commit(
    monkeypatch: pytest.MonkeyPatch,
    pg_restore_finish_case: _LiveFinish,
    phase: str,
    mode: str,
) -> None:
    case = pg_restore_finish_case
    target = case.target
    lock = 24805
    paused = mode in {"running", "lease_loss", "withheld"}
    side_effect = READ_GATE if phase == "prepare" else pg_restore._ACTIVATION_ROWS
    failure = "post_load_failed" if phase == "prepare" else "activation_failed"
    unknown = (
        "post_load_outcome_unknown"
        if phase == "prepare"
        else "activation_outcome_unknown"
    )
    writer = pg_restore._write_owner_transaction
    settle = pg_restore._settle_phase
    xid: list[str] = []
    probes: list[str] = []
    unexpected: list[str] = []
    commit_overruns: list[float] = []
    landed_without_reply = {
        "discarded",
        "interrupt_landed",
        "interrupt_settlement",
        "interrupt_close",
    }
    interrupt = (
        SystemExit(_PG_CANARY.decode())
        if phase == "activate"
        else KeyboardInterrupt(_PG_CANARY.decode())
    )

    @contextmanager
    def settlement(
        owner: PgLogin, txid: str, receipt: pg_restore._Receipt | None
    ) -> Iterator[bool | Literal["conflict"] | None]:
        probes.append(txid)
        if mode == "aborted_with_receipt":
            if receipt is None:
                _reached(unexpected, "activation settled without a receipt")
            with pg_connect(target.owner.conninfo(), autocommit=True) as other:
                other.execute(
                    "INSERT INTO cairn.store_activation VALUES (1, %s, %s, %s)",
                    (str(receipt.run_id), bytes.fromhex(receipt.archive_sha256), TS),
                )
        if mode == "interrupt_settlement":
            raise interrupt
        with settle(owner, txid, receipt) as outcome:
            yield outcome

    with (
        Relay(target.host, target.port) as relay,
        pg_connect(target.conninfo("postgres"), autocommit=True) as observer,
        ExitStack() as resources,
    ):
        if mode == "refused" or paused:
            body = (
                "RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'test refusal';"
                if mode == "refused"
                else f"PERFORM pg_catalog.pg_advisory_xact_lock({lock});"
            )
            with _settled_test_session(target) as setup:
                setup.execute(f"""
                    CREATE SCHEMA restore_test;
                    CREATE TABLE restore_test.pause (value int);
                    GRANT USAGE ON SCHEMA restore_test TO cairn_owner;
                    GRANT INSERT ON restore_test.pause TO cairn_owner;
                    CREATE FUNCTION restore_test.at_commit() RETURNS trigger
                    LANGUAGE plpgsql AS $$
                    BEGIN
                        {body}
                        RETURN NEW;
                    END;
                    $$;
                    CREATE CONSTRAINT TRIGGER hold_commit AFTER INSERT ON restore_test.pause
                    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
                    EXECUTE FUNCTION restore_test.at_commit()
                """)
        blockers: list[PgConnection] = []
        release_lease: list[Future[None]] = []

        def status() -> str | None:
            row = observer.execute(pg_restore._XACT_STATUS, (xid[0],)).fetchone()
            return None if row is None else row[0]

        def at_commit(raw: PgConnection) -> None:
            if paused:
                blocker = resources.enter_context(
                    pg_connect(target.conninfo(), autocommit=True)
                )
                blocker.execute("SELECT pg_catalog.pg_advisory_lock(%s)", (lock,))
                blockers.append(blocker)
            if mode == "refused" or paused:
                raw.execute("INSERT INTO restore_test.pause VALUES (1)")

            pid = raw.info.backend_pid
            # The display name is deliberately unrelated to the writer phase.
            raw.execute("SET application_name = 'renamed-restore-writer'")
            execute = raw.execute

            def wait_for_commit_lock() -> None:
                _wait_for(
                    lambda: (
                        observer.execute(
                            "SELECT application_name, query, wait_event_type "
                            "FROM pg_catalog.pg_stat_activity WHERE pid = %s",
                            (pid,),
                        ).fetchone()
                        == ("renamed-restore-writer", "COMMIT", "Lock")
                    ),
                    "the renamed writer did not reach its commit lock",
                )

            def check_cut() -> None:
                if mode == "running":
                    wait_for_commit_lock()
                    assert status() == "in progress"
                elif mode in landed_without_reply:
                    assert status() == "committed"
                else:
                    _wait_for(
                        lambda: status() == "aborted", "the writer did not roll back"
                    )
                    if mode == "neutral_gate":
                        with pg_connect(
                            target.owner.conninfo(), autocommit=True
                        ) as other:
                            other.execute(
                                "INSERT INTO cairn.instance_gate VALUES (1, 0, NULL)"
                            )
                            assert other.execute(READ_GATE).fetchall() == [(0, None)]

            def execute_commit(text: str, *args: Any, **kwargs: Any) -> Any:
                cursor = execute(text, *args, **kwargs) if text != "COMMIT" else None
                if text == pg_restore._WRITER_XID:
                    if cursor is None or (row := cursor.fetchone()) is None:
                        _reached(unexpected, "the writer had no transaction ID")
                    xid.append(row[0])
                    return SimpleNamespace(fetchone=lambda: row)
                if text != "COMMIT":
                    return cursor
                try:
                    return execute(text, *args, **kwargs)
                except psycopg.Error as error:
                    if mode.startswith("interrupt") and mode != "interrupt_settlement":
                        raise interrupt from error
                    raise
                finally:
                    ended = time.monotonic()
                    # The product's own deadline, set before this call began.
                    assert isinstance(raw, pg_restore._RestoreConnection)
                    assert raw.deadline is not None
                    commit_overruns.append(ended - raw.deadline)

            if mode == "lease_loss":
                pool = resources.enter_context(ThreadPoolExecutor(max_workers=1))

                def end_lease() -> None:
                    try:
                        wait_for_commit_lock()
                        _terminate_owner_lease(case)
                    finally:
                        blockers[0].close()

                release_lease.append(pool.submit(end_lease))
            elif mode == "running":
                relay.arm("running", on_fire=check_cut)
            elif mode in landed_without_reply:
                relay.arm("discarded", on_fire=check_cut)
            elif mode in {
                "closed",
                "neutral_gate",
                "interrupt_aborted",
                "aborted_with_receipt",
            }:
                relay.arm("closed", on_fire=check_cut)
            monkeypatch.setattr(raw, "execute", execute_commit)
            if mode == "interrupt_close":
                close = raw.close

                def close_then_fail() -> None:
                    close()
                    raise OSError(_PG_CANARY.decode())

                monkeypatch.setattr(raw, "close", close_then_fail)

        def write(
            owner: PgLogin,
            name: str,
            change: Callable[[PgConnection], None],
            commit: pg_restore._Commit,
        ) -> None:
            if not name.startswith(f"cairn-restore-{phase}-"):
                writer(owner, name, change, commit)
                return

            def before_commit(raw: PgConnection) -> None:
                change(raw)
                at_commit(raw)

            writer(
                owner
                if mode in {"lease_loss", "refused", "withheld"}
                else relay.login(owner),
                name,
                before_commit,
                commit,
            )

        monkeypatch.setattr(pg_restore, "_write_owner_transaction", write)
        monkeypatch.setattr(pg_restore, "_settle_phase", settlement)
        if phase == "prepare" and mode != "discarded":
            monkeypatch.setattr(
                pg_restore,
                "_verify_loaded",
                lambda *args: _reached(unexpected, "verification started"),
            )

        if mode == "discarded":
            result = case.run()
            assert result.pending_projection == 1
        elif mode.startswith("interrupt"):
            with pytest.raises(type(interrupt)) as caught:
                case.run()
            assert caught.value is not interrupt and _PG_CANARY.decode() not in str(
                caught.value
            )
            assert caught.value.__cause__ is caught.value.__context__ is None
            notes = getattr(caught.value, "__notes__", [])
            if mode == "interrupt_settlement":
                assert len(notes) == 1 and notes[0].startswith(
                    "activation_outcome_unknown: "
                )
            elif mode in {"interrupt_landed", "interrupt_close"}:
                assert notes == [
                    "post_load_committed"
                    if phase == "prepare"
                    else "target is activated"
                ]
            else:
                assert notes == [failure]
            _assert_pg_frames_clean(caught.value, "restore_pg_bundle")
        elif mode == "withheld":
            # Nothing cuts the connection: only the writer's own deadline ends
            # the wait for a COMMIT reply the server withholds. Shortened here;
            # another test pins its value. The watchdog releases the lock if
            # the deadline is missing, so the test fails instead of hanging.
            monkeypatch.setattr(pg_restore, "_COMMIT_TIMEOUT_S", 2.0)
            expired = threading.Event()

            def release_commit() -> None:
                expired.set()
                blockers[0].close()

            watchdog = threading.Timer(20, release_commit)
            watchdog.start()
            try:
                error = _finish_error(case.run, unknown)
            finally:
                watchdog.cancel()
                watchdog.join()
            assert not expired.is_set(), "the writer's commit deadline did not fire"
            resolution = time.get_clock_info("monotonic").resolution
            (overrun,) = commit_overruns
            assert -resolution <= overrun < 1.0
            assert bool(error.detail) == (phase == "activate")
            assert status() == "in progress"
            with pg_connect(target.conninfo(), autocommit=True) as check:
                assert check.execute(side_effect).fetchall() == []
            blockers[0].close()
            _wait_for(
                lambda: status() == "committed",
                "the unacknowledged commit did not land",
            )
        elif mode == "running":
            error = _finish_error(case.run, unknown)
            assert bool(error.detail) == (phase == "activate")
            with pg_connect(target.conninfo(), autocommit=True) as check:
                assert check.execute(side_effect).fetchall() == []
            blockers[0].close()
            _wait_for(
                lambda: status() == "committed",
                "the unacknowledged commit did not land",
            )
        elif mode == "lease_loss":
            _finish_error(case.run, "data_unavailable")
            release_lease[0].result()
            assert status() == "committed"
        elif mode == "aborted_with_receipt":
            error = _finish_error(case.run, unknown)
            assert error.detail and status() == "aborted"
        else:
            _finish_error(case.run, failure)
            assert status() == "aborted"

        assert unexpected == []
        assert len(xid) == 1
        assert probes == ([] if mode in {"refused", "lease_loss"} else xid)
        assert not relay.armed and not relay.errors
        with pg_connect(target.conninfo(), autocommit=True) as check:
            rows = check.execute(side_effect).fetchall()
            present = mode in landed_without_reply | {
                "running",
                "withheld",
                "lease_loss",
                "neutral_gate",
                "aborted_with_receipt",
            }
            assert bool(rows) is present
            if phase == "prepare" and mode != "discarded":
                assert check.execute(pg_restore._ACTIVATION_ROWS).fetchall() == []
                if present:
                    assert rows == [(0, None)]
            if phase == "activate" and present:
                assert len(rows) == 1
                assert (
                    rows[0][1].hex()
                    == read_manifest(case.bundle)["members"][0]["sha256"]
                )


def test_pg_restore_finish_does_not_continue_after_unacknowledged_load(
    tmp_path: Path,
    pg_restore_target: _RestoreTarget,
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    pg_restore_target.runner_failure = pg_tools.ToolError("tool_failed")
    pg_restore_target.schemas = [0, 0, 2]
    _finish_error(
        partial(_finish_restore, config, bundle, password), "load_outcome_unknown"
    )
    assert pg_restore_target.events[-4:] == [
        "settled",
        "empty",
        "close:cairn_owner",
        "release",
    ]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("epoch", "verification_superseded"),
        ("run_id", "verification_superseded"),
        ("role", "store_role_mismatch"),
        ("foreign", "activation_receipt_conflict"),
        ("zero", "activation_failed"),
        ("wrong_return", "activation_receipt_conflict"),
        ("duplicate_return", "activation_receipt_conflict"),
        ("wrong_read", "activation_receipt_conflict"),
        ("duplicate_read", "activation_receipt_conflict"),
        ("none", ""),
    ],
)
def test_pg_restore_activation_requires_verified_gate_and_exact_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, code: str
) -> None:
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    manifest = pg_restore._read_manifest(bundle)
    baseline = load_pg_migration_set()
    gate = (1, str(uuid4()))
    receipt = pg_restore._Receipt(uuid4(), "f" * 64)
    expected = (str(receipt.run_id), bytes.fromhex(receipt.archive_sha256))
    foreign = (str(uuid4()), b"x" * 32)
    commands: list[str] = []
    inserted = False

    def execute(
        text: str, parameters: tuple[object, ...] | None = None
    ) -> SimpleNamespace:
        nonlocal inserted
        commands.append(text)
        rows: list[tuple[object, ...]] = []
        if text == pg_restore._CONTROL:
            role = "cairn_app" if change == "role" else "cairn_owner"
            rows = [("UTF8", "UTF8", role, role)]
        elif "pg_try_advisory_xact_lock" in text:
            assert parameters == LEASE_KEY
            rows = [(True,)]
        elif text == READ_GATE + " FOR UPDATE":
            rows = [
                (
                    gate[0] + int(change == "epoch"),
                    str(uuid4()) if change == "run_id" else gate[1],
                )
            ]
        elif text == pg_restore._ACTIVATION_ROWS:
            if change == "foreign" or (inserted and change == "wrong_read"):
                rows = [foreign]
            elif inserted:
                rows = (
                    [expected, expected] if change == "duplicate_read" else [expected]
                )
        elif text.startswith("SELECT count(*) FROM cairn.projection_outbox"):
            rows = [(1,)]
        elif text.startswith("INSERT INTO cairn.store_activation"):
            assert "RETURNING run_id, archive_sha256" in text
            assert parameters is not None and tuple(parameters)[:2] == expected
            inserted = change != "zero"
            if inserted:
                rows = [foreign if change == "wrong_return" else expected]
                if change == "duplicate_return":
                    rows *= 2
        return SimpleNamespace(fetchall=lambda: rows, fetchone=lambda: rows[0])

    for name in (
        "_lock_migrations",
        "_guard_relations",
        "_require_dedicated_target",
        "_check_provisioning",
        "check_object_privileges",
        "conflicting_role_defaults",
    ):
        monkeypatch.setattr(pg_restore, name, lambda *args, **_: None)
    monkeypatch.setattr(
        pg_restore, "definition_digest", lambda _: baseline.definition_digest
    )
    monkeypatch.setattr(
        pg_restore, "_audit_boundary", lambda _: manifest.audit_boundary
    )
    raw: Any = SimpleNamespace(execute=execute)
    if code:
        with pytest.raises(pg_restore.PgRestoreError) as caught:
            pg_restore._write_activation(baseline, manifest, gate, 1, receipt, raw)
        assert caught.value.code == code
        if change in {"epoch", "role", "run_id", "foreign"}:
            assert not inserted
    else:
        pg_restore._write_activation(baseline, manifest, gate, 1, receipt, raw)
        assert commands[2] == READ_GATE + " FOR UPDATE"
        assert commands.count(pg_restore._ACTIVATION_ROWS) == 2


@pytest.mark.parametrize("usesysid", [None, 123], ids=["userless", "other-role"])
def test_pg_restore_dedicated_target_counts_only_sessions_with_users(
    usesysid: int | None,
) -> None:
    statements: list[str] = []

    def execute(text: str, params: object = None) -> SimpleNamespace:
        statements.append(text)
        if len(statements) == 1:
            assert text == "SELECT pg_catalog.pg_stat_clear_snapshot()"
            return SimpleNamespace()
        assert params == (456,)
        assert "usename" not in text and "backend_type" not in text
        # One other backend on the target, distinct from both writer and holder.
        counted = usesysid is not None or "AND usesysid IS NOT NULL" not in text
        return SimpleNamespace(fetchone=lambda: (counted,))

    raw: Any = SimpleNamespace(execute=execute)
    if usesysid is None:
        pg_restore._require_dedicated_target(raw, 456)
    else:
        with pytest.raises(pg_restore.PgRestoreError) as caught:
            pg_restore._require_dedicated_target(raw, 456)
        assert caught.value.code == "target_in_use"
    assert len(statements) == 2


@pytest.mark.postgres
@pytest.mark.skipif(
    os.environ.get("CAIRN_BACKUP_TEST_AUTOVACUUM") != "1",
    reason="set CAIRN_BACKUP_TEST_AUTOVACUUM=1 to wait for a real autovacuum worker",
)
def test_pg_restore_live_ignores_an_autovacuum_worker(
    postgres_empty_database: PostgresDatabase,
) -> None:
    target = postgres_empty_database
    with _settled_test_session(target) as admin:
        admin.execute("""
            CREATE TABLE public.restore_autovacuum_probe
            WITH (autovacuum_vacuum_insert_threshold = 0,
                  autovacuum_vacuum_cost_delay = 20,
                  autovacuum_vacuum_cost_limit = 10)
            AS SELECT n, repeat('x', 128) FROM generate_series(1, 300000) n
        """)
    with (
        pg_connect(target.conninfo("postgres"), autocommit=True) as admin,
        pg_connect(target.owner.conninfo(), autocommit=True) as owner,
    ):
        deadline = time.monotonic() + 90  # The fixture uses the one-minute naptime.
        identity = "SELECT usesysid, backend_type FROM pg_catalog.pg_stat_activity WHERE pid = %s"
        while time.monotonic() < deadline:
            row = admin.execute(
                "SELECT pid FROM pg_catalog.pg_stat_activity "
                "WHERE datname = %s AND backend_type = 'autovacuum worker'",
                (target.dbname,),
            ).fetchone()
            if row is not None:
                pid = row[0]
                before = owner.execute(identity, (pid,)).fetchone()
                if before is not None:
                    assert before == (None, None)
                    pg_restore._require_dedicated_target(owner)
                    after = owner.execute(identity, (pid,)).fetchone()
                    if after is not None:
                        assert after == before
                        return
            time.sleep(0.05)
        pytest.fail(
            "did not observe the same autovacuum worker before and after the guard"
        )


@pytest.mark.postgres
@pytest.mark.parametrize("phase", ["prepare", "activate", "late_activate"])
def test_pg_restore_live_refuses_a_connected_app_backend(
    monkeypatch: pytest.MonkeyPatch,
    pg_restore_finish_case: _LiveFinish,
    phase: str,
) -> None:
    case = pg_restore_finish_case
    method = "_prepare_loaded" if phase == "prepare" else "_write_activation"
    original = getattr(pg_restore, method)
    observed = []

    def with_app(*args: Any) -> None:
        raw = args[-1]
        with pg_connect(case.target.app.conninfo(), autocommit=True) as app:
            datid = app.execute(
                "SELECT oid FROM pg_catalog.pg_database WHERE datname = current_database()"
            ).fetchone()
            assert datid is not None
            assert raw.execute(
                "SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user"
            ).fetchone() == (False,)
            row = raw.execute(
                "SELECT datid, pid, state FROM pg_catalog.pg_stat_activity WHERE pid = %s",
                (app.info.backend_pid,),
            ).fetchone()
            assert row == (datid[0], app.info.backend_pid, None)
            observed.append(row)
            original(*args)

    with ExitStack() as held:

        def late_app(
            raw: PgConnection, manifest: pg_privileges.PrivilegeManifest
        ) -> None:
            pg_privileges.check_object_privileges(raw, manifest)
            app = held.enter_context(
                pg_connect(case.target.app.conninfo(), autocommit=True)
            )
            observed.append(app.info.backend_pid)

        if phase == "late_activate":
            monkeypatch.setattr(pg_restore, "check_object_privileges", late_app)
        else:
            monkeypatch.setattr(pg_restore, method, with_app)
        _finish_error(case.run, "target_in_use")
    assert len(observed) == 1
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        assert admin.execute(pg_restore._ACTIVATION_ROWS).fetchall() == []
        assert bool(admin.execute(READ_GATE).fetchall()) == (phase != "prepare")


@pytest.mark.postgres
@pytest.mark.parametrize("defect", ["access_method", "owner"])
def test_pg_restore_live_guards_relations_before_the_digest(
    monkeypatch: pytest.MonkeyPatch,
    pg_restore_finish_case: _LiveFinish,
    defect: str,
) -> None:
    case = pg_restore_finish_case
    prepare = pg_restore._prepare_loaded

    def inject(*args: Any) -> None:
        with _settled_test_session(case.target) as admin:
            if defect == "access_method":
                admin.execute(
                    "CREATE ACCESS METHOD restore_test_am TYPE TABLE HANDLER heap_tableam_handler"
                )
                admin.execute("CREATE TABLE cairn.probe (id int) USING restore_test_am")
                admin.execute("ALTER TABLE cairn.probe OWNER TO cairn_owner")
            else:
                admin.execute("CREATE TABLE cairn.probe (id int)")
        prepare(*args)

    unexpected: list[str] = []
    monkeypatch.setattr(pg_restore, "_prepare_loaded", inject)
    monkeypatch.setattr(
        pg_restore,
        "definition_digest",
        lambda _: _reached(unexpected, "digest before guard"),
    )
    _finish_error(case.run, "catalogue_definition_mismatch")
    assert unexpected == []
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        assert admin.execute(READ_GATE).fetchall() == []


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("grant", "target_privileges_invalid"),
        ("receipt", "activation_receipt_conflict"),
        ("definition", "catalogue_definition_mismatch"),
        ("owner", "catalogue_definition_mismatch"),
        ("zero", "activation_failed"),
    ],
)
def test_pg_restore_live_rechecks_under_activation_lease(
    monkeypatch: pytest.MonkeyPatch,
    pg_restore_finish_case: _LiveFinish,
    mode: str,
    code: str,
) -> None:
    case = pg_restore_finish_case
    check = pg_restore._require_dedicated_target
    foreign = (str(uuid4()), b"x" * 32)
    changed: list[str] = []

    def after_privileges(
        raw: PgConnection, manifest: pg_privileges.PrivilegeManifest
    ) -> None:
        pg_privileges.check_object_privileges(raw, manifest)
        if mode == "zero" and changed:
            # Stand in for a zero-row command after the definition passed.
            # Use the writer's connection, which already holds the table lock.
            raw.execute("""
                CREATE FUNCTION cairn.ignore_receipt() RETURNS trigger
                LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END; $$;
                CREATE TRIGGER ignore_receipt BEFORE INSERT ON cairn.store_activation
                FOR EACH ROW EXECUTE FUNCTION cairn.ignore_receipt()
            """)

    def inject(
        raw: PgConnection, holder_pid: int | None = None, *, settle: float = 0.0
    ) -> None:
        check(raw, holder_pid, settle=settle)
        if holder_pid is not None or changed:
            return
        if mode == "zero":
            changed.append(mode)
            return
        # This is after the gate lock and app preflight. The other session
        # commits before the receipt lock or the owner catalogue inventory.
        with (
            _settled_test_session(case.target, case.target.owner) as owner,
            owner.transaction(),
        ):
            owner.execute("SET LOCAL lock_timeout = '1s'")
            if mode == "grant":
                owner.execute("REVOKE SELECT ON cairn.audit_events FROM cairn_backup")
            elif mode == "receipt":
                owner.execute(
                    "INSERT INTO cairn.store_activation VALUES (1, %s, %s, %s)",
                    (*foreign, TS),
                )
            elif mode == "definition":
                owner.execute("CREATE TABLE cairn.probe (id int)")
        changed.append(mode)

    activation = pg_restore._write_activation

    def with_foreign_owner(*args: Any) -> None:
        # App preflight has finished. Change only ownership, which the digest omits.
        with _settled_test_session(case.target) as admin:
            admin.execute("ALTER TABLE cairn.attic_payloads OWNER TO postgres")
        changed.append(mode)
        activation(*args)

    unexpected: list[str] = []

    def digest_before_owner_change(raw: PgConnection) -> str:
        if changed:
            _reached(
                unexpected,
                "activation reached the digest before rejecting foreign ownership",
            )
        return definition_digest(raw)

    if mode == "owner":
        monkeypatch.setattr(pg_restore, "_write_activation", with_foreign_owner)
        monkeypatch.setattr(pg_restore, "definition_digest", digest_before_owner_change)
    monkeypatch.setattr(pg_restore, "_require_dedicated_target", inject)
    monkeypatch.setattr(pg_restore, "check_object_privileges", after_privileges)
    _finish_error(case.run, code)
    assert unexpected == []
    assert changed == [mode]
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        assert admin.execute(pg_restore._ACTIVATION_ROWS).fetchall() == (
            [foreign] if mode == "receipt" else []
        )


@pytest.mark.postgres
def test_pg_restore_live_blocks_writers_after_activation_table_locks(
    monkeypatch: pytest.MonkeyPatch, pg_restore_finish_case: _LiveFinish
) -> None:
    case = pg_restore_finish_case
    checked: list[str] = []
    unexpected: list[str] = []

    def write_after_locks(
        raw: PgConnection, manifest: pg_privileges.PrivilegeManifest
    ) -> None:
        pg_privileges.check_object_privileges(raw, manifest)
        with _settled_test_session(case.target) as writer:
            writer.execute("SET lock_timeout = '200ms'")
            for table in ("store_activation", "audit_heads", "projection_outbox"):
                # Not pytest.raises: its failure would cross restore's boundary.
                try:
                    writer.execute(
                        psycopg.sql.SQL("DELETE FROM {} WHERE false").format(
                            psycopg.sql.Identifier("cairn", table)
                        )
                    )
                except psycopg.errors.LockNotAvailable:
                    pass
                else:
                    _reached(unexpected, f"a writer was not blocked on {table}")
                checked.append(table)

    monkeypatch.setattr(pg_restore, "check_object_privileges", write_after_locks)
    result = case.run()
    assert unexpected == []
    assert checked == ["store_activation", "audit_heads", "projection_outbox"]
    assert result.pending_projection == 1
    with pg_connect(case.target.conninfo(), autocommit=True) as admin:
        assert admin.execute(
            "SELECT run_id FROM cairn.store_activation"
        ).fetchall() == [(str(result.run_id),)]


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("setting", "stored", "pinned"),
    [
        ("synchronous_commit", "off", "on"),
        ("quote_all_identifiers", "on", "off"),
        ("statement_timeout", "50ms", "0"),
        ("idle_in_transaction_session_timeout", "5s", "0"),
        ("transaction_timeout", "1s", "10min"),
        ("search_path", "public", "pg_catalog, pg_temp"),
        ("jit", "on", "off"),
        ("lock_timeout", "5s", "1min"),
        ("transaction_isolation", "repeatable read", "read committed"),
        ("transaction_read_only", "on", "off"),
    ],
)
def test_pg_restore_live_pins_both_owner_transactions(
    monkeypatch: pytest.MonkeyPatch,
    pg_restore_finish_case: _LiveFinish,
    setting: str,
    stored: str,
    pinned: str,
) -> None:
    case = pg_restore_finish_case
    observed: list[tuple[str, str]] = []
    writer = pg_restore._write_owner_transaction
    connect = pg_restore._RestoreConnection.connect
    default = (
        f"default_{setting}"
        if setting in {"transaction_isolation", "transaction_read_only"}
        else setting
    )

    if setting in {"quote_all_identifiers", "synchronous_commit"}:
        with _settled_test_session(case.target) as admin:
            admin.execute(
                psycopg.sql.SQL(
                    "ALTER ROLE cairn_owner IN DATABASE {} SET {} = {}"
                ).format(
                    psycopg.sql.Identifier(case.target.dbname),
                    psycopg.sql.Identifier(setting),
                    psycopg.sql.Literal(stored),
                )
            )

    restore = pg_tools.restore

    def observe_load(*args: Any, **kwargs: Any) -> None:
        # The trigger observes the real pg_restore session from inside its
        # load. Restore refuses a target with an event trigger, so it goes in
        # after the target checks, and its session ends before the load.
        if kwargs.get("login") is not None:
            with _settled_test_session(case.target) as admin:
                admin.execute("""
                    CREATE SCHEMA restore_test;
                    CREATE TABLE restore_test.load_setting (value text);
                    CREATE FUNCTION restore_test.capture_load_setting() RETURNS event_trigger
                    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
                    BEGIN
                        IF session_user = 'cairn_owner' AND
                           current_setting('application_name') ~ '^cairn-restore-[0-9a-f]{32}$'
                        THEN
                            INSERT INTO restore_test.load_setting
                            VALUES (current_setting('synchronous_commit'));
                        END IF;
                    END;
                    $$;
                    CREATE EVENT TRIGGER record_restore_load_setting ON ddl_command_end
                    WHEN TAG IN ('CREATE SCHEMA')
                    EXECUTE FUNCTION restore_test.capture_load_setting()
                """)
        restore(*args, **kwargs)

    def with_default(**kwargs: Any) -> PgConnection:
        raw = connect(**kwargs)
        name = kwargs.get("application_name", "")
        if name.startswith(
            (pg_restore._PREPARE_APP_PREFIX, pg_restore._ACTIVATE_APP_PREFIX)
        ):
            raw.execute(
                "SELECT pg_catalog.set_config(%s, %s, false)", (default, stored)
            )
        return raw

    def observe(
        owner: PgLogin,
        name: str,
        change: Callable[[PgConnection], None],
        commit: pg_restore._Commit,
    ) -> None:
        def changed(raw: PgConnection) -> None:
            if setting == "transaction_timeout":
                time.sleep(1.1)
            row = raw.execute(
                "SELECT pg_catalog.current_setting(%s)", (setting,)
            ).fetchone()
            assert row is not None
            observed.append((name.split("-")[2], row[0]))
            change(raw)

        writer(owner, name, changed, commit)

    monkeypatch.setattr(pg_restore._RestoreConnection, "connect", with_default)
    monkeypatch.setattr(pg_restore, "_write_owner_transaction", observe)
    if setting == "synchronous_commit":
        monkeypatch.setattr(pg_tools, "restore", observe_load)
    assert case.run().pending_projection == 1
    assert observed == [("prepare", pinned), ("activate", pinned)]
    if setting == "quote_all_identifiers":
        # The role default reaches the load's pg_restore session too, which
        # would store every function's search_path quoted.
        with pg_connect(case.target.conninfo(), autocommit=True) as admin:
            assert admin.execute(
                "SELECT DISTINCT c FROM pg_catalog.pg_proc p, "
                "pg_catalog.unnest(p.proconfig) c "
                "WHERE p.pronamespace = 'cairn'::pg_catalog.regnamespace "
                "AND c LIKE 'search\\_path=%'"
            ).fetchall() == [("search_path=pg_catalog, pg_temp",)]
    elif setting == "synchronous_commit":
        with pg_connect(case.target.conninfo(), autocommit=True) as admin:
            assert admin.execute(
                "SELECT DISTINCT value FROM restore_test.load_setting"
            ).fetchall() == [("on",)]


@pytest.mark.parametrize(
    "after_close", [False, True], ids=["open-pool", "lingering-worker"]
)
def test_pg_restore_pool_driver_record_never_reaches_a_buffer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_close: bool
) -> None:
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    manifest = pg_restore._read_manifest(bundle)
    config, password = _restore_config(tmp_path)
    assert config.store is not None
    _, login = pg_restore._logins(config.store, password, load_pg_migration_set())
    lease = PostgresLease(login, run_id=uuid4())
    lease._ownership = pg_lease.Ownership(
        101, "1/2", "20261201120000000000", 1, str(uuid4())
    )
    attempted = threading.Event()
    unblock = threading.Event()
    worker: list[threading.Thread] = []
    if not after_close:
        unblock.set()

    def fail_connect(*args: Any, **kwargs: Any) -> PgConnection:
        worker.append(threading.current_thread())
        attempted.set()
        assert unblock.wait(5)
        raise psycopg.OperationalError(_PG_CANARY.decode())

    monkeypatch.setattr(psycopg.Connection, "connect", classmethod(fail_connect))
    monkeypatch.setattr(
        postgres_store.PostgresStore,
        "_resolve_utf8",
        lambda *_: (
            frozenset(),
            pg_migration.Extension("public", "public", "public", 101),
        ),
    )

    class Owner:
        def acquire(self) -> ownership.Owned:
            self.store = postgres_store.PostgresStore(
                login, lease=lease, pool_timeout=0.05
            )
            assert attempted.wait(5)
            return ownership.Owned(self.store, lease)

        def release(self) -> None:
            if after_close:
                self.store._pool.close(timeout=0)
            else:
                self.store.close()

    def wait_for_pool(
        store: postgres_store.PostgresStore, *args: Any, **kwargs: Any
    ) -> Any:
        store._checkout()
        pytest.fail("pool unexpectedly connected")

    monkeypatch.setattr(pg_restore, "open_owner", lambda *args, **kwargs: Owner())
    monkeypatch.setattr(pg_restore, "verify_store", wait_for_pool)
    loggers = [
        logging.getLogger(name) for name in ("psycopg", "psycopg.pool", "psycopg_pool")
    ]
    buffer = BufferingHandler(100)
    for logger in loggers:
        logger.addHandler(buffer)
    try:
        with pytest.raises(StoreError, match="store_no_connection"):
            pg_restore._verify_loaded(config, login, manifest)
    finally:
        unblock.set()
        for thread in worker:
            thread.join(5)
            assert not thread.is_alive()
        for logger in loggers:
            logger.removeHandler(buffer)
    assert buffer.buffer == []


@pytest.mark.parametrize("site", ["startup", "lease", "store", "verifier", "ownership"])
@pytest.mark.parametrize("restoring", [False, True])
def test_pg_restore_driver_scrub_is_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: str, restoring: bool
) -> None:
    config, password = _restore_config(tmp_path)
    assert config.store is not None
    baseline = load_pg_migration_set()
    _, login = pg_restore._logins(config.store, password, baseline)
    nested = psycopg.OperationalError("nested")
    driver = psycopg.OperationalError("outer")
    ids: list[TracebackType] = []

    def fail(*args: Any, **kwargs: Any) -> Any:
        retained = _PG_CANARY.decode()
        try:
            raise nested
        except psycopg.Error as cause:
            assert retained and cause.__traceback__
            ids.append(cause.__traceback__)
            # Both links lead to the nested error, and its cause loops back.
            cause.__cause__ = driver
            raise driver from cause

    def action() -> None:
        monkeypatch.setattr(psycopg, "connect", fail)
        if site == "startup":
            assert pg_startup._connect(login) is None
        elif site == "lease":
            raw = SimpleNamespace(send_query=fail, finish=lambda: None)
            assert pg_lease._ask(raw, "SELECT 1", 1) is None
        elif site == "store":
            monkeypatch.setattr(postgres_store, "_send", fail)
            with pytest.raises(StoreError, match="store_connection_lost"):
                postgres_store._exchange(
                    SimpleNamespace(finish=lambda: None), b"", None, None, 1
                )
        elif site == "verifier":
            with pytest.raises(postgres_verifier.PostgresUnavailable):
                postgres_verifier._connect(cast(Any, SimpleNamespace(login=login)))
        else:
            monkeypatch.setattr(PostgresLease, "acquire", fail)
            owner = ownership.open_owner(config, login=login, hostaddr="127.0.0.1")
            with pytest.raises(LeaseError, match="data_unavailable"):
                owner.acquire()

    with pg_migration.discard_restore_driver_errors() if restoring else nullcontext():
        action()
    if restoring:
        assert ids[0].tb_frame.f_locals == {}
        for error in (nested, driver):
            assert error.__traceback__ is None
            assert error.__cause__ is error.__context__ is None
    else:
        assert ids[0].tb_frame.f_locals["retained"] == _PG_CANARY.decode()
        assert driver.__cause__ is nested


@pytest.mark.parametrize("phase", ["prepare", "activate"])
@pytest.mark.parametrize(
    "outcome", [True, False, None], ids=["committed", "aborted", "unknown"]
)
def test_pg_restore_commit_wait_reraises_a_fresh_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, outcome: bool | None
) -> None:
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _restore_bundle_fixture(bundle)
    assert config.store is not None
    owner, _ = pg_restore._logins(config.store, password, load_pg_migration_set())
    run = uuid4()
    sent = KeyboardInterrupt(_PG_CANARY.decode())
    observations = []
    unexpected: list[str] = []
    receipt = pg_restore._Receipt(run, "f" * 64) if phase == "activate" else None

    def interrupt(*args: Any) -> None:
        commit = args[-1]
        commit.xid = "318"
        raise sent

    @contextmanager
    def observe(*args: Any) -> Iterator[bool | None]:
        observations.append(args[1:])
        yield outcome

    def load(*args: Any, call: pg_restore._RestoreCall, **kwargs: Any) -> None:
        pg_restore._commit_phase(
            owner,
            run,
            f"cairn-restore-{phase}-",
            lambda _: None,
            call=call,
            failed="post_load_failed" if receipt is None else "activation_failed",
            receipt=receipt,
        )
        _reached(unexpected, "restore resumed after interrupt")

    monkeypatch.setattr(pg_restore, "_write_owner_transaction", interrupt)
    monkeypatch.setattr(pg_restore, "_settle_phase", observe)
    with monkeypatch.context() as patch:
        patch.setattr(pg_restore, "_load_bundle", load)
        with pytest.raises(KeyboardInterrupt) as caught:
            _finish_restore(config, bundle, password)
    assert unexpected == []
    assert observations == [("318", receipt)]
    assert caught.value is not sent and caught.value.args == ()
    assert caught.value.__cause__ is caught.value.__context__ is None
    if outcome is None:
        notes = [
            "post_load_outcome_unknown"
            if receipt is None
            else f"activation_outcome_unknown: {receipt.evidence}"
        ]
    elif outcome is True:
        notes = ["post_load_committed" if receipt is None else "target is activated"]
    else:
        notes = ["post_load_failed" if receipt is None else "activation_failed"]
    assert getattr(caught.value, "__notes__", []) == notes

    def read_manifest(_: Path) -> None:
        raise caught.value

    monkeypatch.setattr(pg_restore, "_read_manifest", read_manifest)
    with pytest.raises(KeyboardInterrupt) as second:
        _finish_restore(config, bundle, password)
    assert second.value is not caught.value
    assert not hasattr(second.value, "__notes__")


@pytest.mark.parametrize("failure", ["recovered_prepare", "interrupt", "probe_close"])
def test_pg_restore_settlement_detaches_retained_errors_before_resuming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    unexpected: list[str] = []
    config, password = _restore_config(tmp_path)
    run = uuid4()
    nested = psycopg.OperationalError("linked driver error")
    group = ExceptionGroup("linked driver group", [nested])
    writer = psycopg.OperationalError("writer lost its reply")
    interrupt = KeyboardInterrupt("interrupted writer")
    probe = psycopg.OperationalError("probe close failed")
    retained = (writer, interrupt, probe, group, nested)
    checked: list[bool] = []
    settlement_tracebacks: list[TracebackType] = []
    receipt = pg_restore._Receipt(run, "f" * 64) if failure == "probe_close" else None

    def write(
        owner: PgLogin, name: str, change: object, commit: pg_restore._Commit
    ) -> None:
        commit.xid = "318"
        try:
            raise nested
        except psycopg.Error:
            raise (interrupt if failure == "interrupt" else writer) from group

    @contextmanager
    def settle(
        owner: PgLogin, xid: str, expected: pg_restore._Receipt | None
    ) -> Iterator[bool]:
        if xid != "318" or expected != receipt:
            _reached(unexpected, f"settled {xid}")
        yield True
        if failure == "probe_close":
            raise probe

    def load(*args: Any, call: pg_restore._RestoreCall, **_: Any) -> None:
        if config.store is None:
            _reached(unexpected, "load without a store")
        owner, app = pg_restore._logins(config.store, password, load_pg_migration_set())
        try:
            pg_restore._commit_phase(
                owner,
                run,
                pg_restore._PREPARE_APP_PREFIX
                if receipt is None
                else pg_restore._ACTIVATE_APP_PREFIX,
                lambda _: None,
                call=call,
                receipt=receipt,
                failed="post_load_failed" if receipt is None else "activation_failed",
            )
        finally:
            if not all(error.__traceback__ is None for error in retained):
                _reached(unexpected, "a retained traceback survived")
            _assert_no_restore_state_in_tracebacks(*retained)
            checked.append(True)
        if failure != "recovered_prepare" or app is owner:
            _reached(unexpected, f"load resumed after {failure}")
        raise OSError("a later restore step failed")

    def retain_settlement_traceback(traceback: TracebackType) -> None:
        if traceback.tb_frame.f_code is pg_restore._commit_phase.__code__:
            settlement_tracebacks.append(traceback)
        clear_frames(traceback)

    monkeypatch.setattr(pg_migration, "clear_frames", retain_settlement_traceback)
    monkeypatch.setattr(pg_restore, "_write_owner_transaction", write)
    monkeypatch.setattr(pg_restore, "_settle_phase", settle)
    monkeypatch.setattr(pg_restore, "_load_bundle", load)
    with pytest.raises(
        KeyboardInterrupt if failure == "interrupt" else pg_restore.PgRestoreError
    ) as caught:
        _finish_restore(config, tmp_path / "bundle", password)
    assert checked == [True]
    assert caught.value.__cause__ is caught.value.__context__ is None
    _assert_no_restore_state_in_tracebacks(caught.value, *retained)
    assert settlement_tracebacks
    for traceback in settlement_tracebacks:
        assert not any(
            isinstance(value, (pg_restore._RestoreCall, PgLogin))
            for value in traceback.tb_frame.f_locals.values()
        )
    assert unexpected == []


@pytest.mark.postgres
@pytest.mark.parametrize("lose_lease", [False, True])
def test_pg_restore_live_checks_manifest_heads_on_the_custody_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    pg_restore_finish_case: _LiveFinish,
    lose_lease: bool,
) -> None:
    unexpected: list[str] = []
    case = pg_restore_finish_case
    real_open = postgres_verifier.open_verification_connection
    make_heads = pg_backup._audit_heads
    in_snapshot = False
    seen = []

    @contextmanager
    def observe(*args: Any, **kwargs: Any) -> Iterator[Any]:
        nonlocal in_snapshot
        with real_open(*args, **kwargs) as snapshot:
            in_snapshot = True
            try:
                yield snapshot
            finally:
                in_snapshot = False

    def compare(rows: list[Any]) -> Any:
        if not in_snapshot:
            _reached(unexpected, "heads compared outside the snapshot")
        seen.append(True)
        return make_heads(rows)

    original = verification._verify_store

    def verify_then_cut(*args: Any, **kwargs: Any) -> verification.VerificationReport:
        result = original(*args, **kwargs)
        if lose_lease:
            with pg_connect(case.target.conninfo(), autocommit=True) as admin:
                if admin.execute(
                    "SELECT pg_catalog.pg_terminate_backend(l.pid, 5000) "
                    "FROM pg_catalog.pg_locks l JOIN pg_catalog.pg_stat_activity a USING (pid) "
                    "WHERE a.datname = pg_catalog.current_database() AND a.usename = 'cairn_app' "
                    "AND l.locktype = 'advisory' AND l.classid = %s AND l.objid = %s "
                    "AND l.objsubid = 2 AND l.granted",
                    LEASE_KEY,
                ).fetchall() != [(True,)]:
                    _reached(unexpected, "the app lease was not ended")
        return result

    monkeypatch.setattr(postgres_verifier, "open_verification_connection", observe)
    monkeypatch.setattr(pg_restore, "_audit_heads", compare)
    monkeypatch.setattr(verification, "_verify_store", verify_then_cut)
    if lose_lease:
        _finish_error(case.run, "data_unavailable")
        _refuses_app_open(case.config, case.target, "store_not_activated")
    else:
        assert case.run().pending_projection == 1
    assert seen == [True]
    assert unexpected == []


# --- End to end through the command (slice 8, PR 8.7) ------------------------------


def _config_file(path: Path, config: CairnConfig) -> Path:
    path.write_text(yaml.safe_dump(config.model_dump(mode="json")), encoding="utf-8")
    return path


@dataclass
class _CliRestore:
    source: PostgresDatabase
    target: PostgresDatabase
    source_config: CairnConfig
    target_config: CairnConfig
    backup_password: Path
    owner_password: Path
    root: Path

    def configs(self, **update: Any) -> tuple[Path, Path]:
        """Both configurations written as files, ``update`` applied to each."""
        return (
            _config_file(
                self.root / "source.yaml", self.source_config.model_copy(update=update)
            ),
            _config_file(
                self.root / "target.yaml", self.target_config.model_copy(update=update)
            ),
        )

    def backup_argv(self, config_file: Path) -> list[str]:
        return [
            "backup",
            "--config",
            str(config_file),
            "--output",
            str(self.root / "backups"),
            "--backup-password-file",
            str(self.backup_password),
        ]

    def restore_argv(self, config_file: Path, bundle: str) -> list[str]:
        return [
            "restore",
            "--config",
            str(config_file),
            "--bundle",
            bundle,
            "--owner-password-file",
            str(self.owner_password),
            "--attest-trusted-source",
        ]


@pytest.fixture
def cli_restore(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    postgres_database: PostgresDatabase,
    postgres_empty_database: PostgresDatabase,
) -> _CliRestore:
    """An initialised source and a provisioned empty target on the test
    server, with the pinned tools run in its container."""
    tools = postgres_tools(pytestconfig)
    use_container_runner(monkeypatch, tools.docker, tools.container, tmp_path)
    (tmp_path / "source").mkdir()
    (tmp_path / "target").mkdir()
    source_config, backup_password = _pg_backup_config(
        tmp_path / "source", postgres_database
    )
    target_config, owner_password = _restore_config(
        tmp_path / "target", postgres_empty_database
    )
    cadence = source_config.delivery.model_copy(update={"interval_seconds": 1})
    initialise_instance(postgres_database.owner.login(), INSTANCE_ID, NOW)
    return _CliRestore(
        postgres_database,
        postgres_empty_database,
        source_config.model_copy(update={"delivery": cadence}),
        target_config.model_copy(update={"delivery": cadence}),
        backup_password,
        owner_password,
        tmp_path,
    )


def _token(config: CairnConfig, database: PostgresDatabase) -> str:
    """Bootstraps, and returns once the bootstrap's own lease is free."""
    token = bootstrap_realm(
        config,
        realm_id=REALM,
        label=REALM,
        clock=lambda: NOW,
        uuid_factory=uuid4,
        entropy=os.urandom,
    ).token
    lease_free(database)
    return token


def _facts(login: PostgresLogin | PostgresDatabase) -> set[str]:
    with pg_connect(login.conninfo(), autocommit=True) as raw:
        return {str(row[0]) for row in raw.execute("SELECT fact_id FROM cairn.facts")}


def _dump_waits_on(database: PostgresDatabase, blocker: int) -> bool:
    """A ``cairn_backup`` backend waits on ``blocker``'s lock. The backup's
    control session only reads the catalogue before pg_dump starts, so the
    waiting backend is pg_dump's."""
    with pg_connect(database.conninfo(), autocommit=True) as observer:
        return observer.execute(
            "SELECT EXISTS (SELECT FROM pg_catalog.pg_stat_activity "
            "WHERE datname = pg_catalog.current_database() "
            "AND usename = 'cairn_backup' "
            "AND wait_event_type = 'Lock' "
            "AND %s = ANY(pg_catalog.pg_blocking_pids(pid)))",
            (blocker,),
        ).fetchone() == (True,)


def _assert_no_password(passwords: set[str], *texts: str) -> None:
    for text in texts:
        assert not any(password in text for password in passwords)


@pytest.mark.postgres
@pytest.mark.parametrize("transport", ["rest", "mcp"])
def test_pg_backup_and_restore_through_the_command_while_serving(
    cli_restore: _CliRestore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    transport: str,
) -> None:
    """Back up through ``cli.main`` beside a served instance, with a write
    committed while pg_dump is running (held on a lock of a table the write
    does not touch, as the engine's snapshot test holds it), restore
    through ``cli.main`` into a provisioned empty database, then serve the
    restored store: same identity, audit heads equal to the bundle's
    boundary, the write made during the dump absent, the Attic search rows
    rebuilt across a restart in the middle of their repair, the Attic
    payloads and the facts readable, recall by words without ``semantic:``
    (the plan's 8.8), and a new write. No password reaches either
    command's output."""
    case = cli_restore
    source_file, target_file = case.configs()
    token = _token(case.source_config, case.source)
    payloads = ["First Attic payload", "Second Attic payload"]
    passwords = {
        case.source.app.password,
        case.source.backup.password,
        case.target.owner.password,
    }

    async def serve_and_back_up() -> tuple[str, list[str], str]:
        application = build_application(case.source_config)
        async with LifespanManager(application), _client(application) as client:
            (before,) = await _remember(
                client, token, transport, "Staging runs PostgreSQL 17."
            )
            evidence = [
                await _ingest_evidence(client, transport, token, text)
                for text in payloads
            ]
            await _until(
                lambda: (
                    _pg_single(
                        case.source, "SELECT count(*) FROM cairn.evidence_outbox"
                    )
                    == 0
                ),
                "the Attic delivery",
            )
            status: list[int] = []

            async def back_up() -> None:
                status.append(
                    await anyio.to_thread.run_sync(
                        cli.main, case.backup_argv(source_file)
                    )
                )

            blocker = pg_connect(case.source.conninfo())
            try:
                blocker.execute(
                    "LOCK TABLE cairn.memory_proposal_decisions "
                    "IN ACCESS EXCLUSIVE MODE NOWAIT"
                )
                async with anyio.create_task_group() as group:
                    group.start_soon(back_up)
                    try:
                        pid = blocker.info.backend_pid
                        await _until(
                            lambda: _dump_waits_on(case.source, pid),
                            "pg_dump waiting on the lock",
                        )
                        with anyio.fail_after(30):
                            (during,) = await _remember(
                                client, token, transport, "Written during the dump."
                            )
                        assert status == [], "the backup ended before the write"
                    finally:
                        blocker.rollback()
            finally:
                blocker.close()
        assert status == [0]
        return before, evidence, during

    before, evidence, during = anyio.run(serve_and_back_up)
    captured = capsys.readouterr()
    _assert_no_password(passwords, captured.out, captured.err)
    backup = json.loads(captured.out)
    bundle = Path(backup["bundle"])
    manifest = read_manifest(bundle)
    assert backup == {
        "status": "ok",
        "operation": "backup",
        "store": "postgres",
        "instance_id": str(INSTANCE_ID),
        "bundle": str(bundle),
        "members": manifest["members"],
        "audit_boundary": manifest["audit_boundary"],
    }
    assert {before, during} <= _facts(case.source)

    assert cli.main(case.restore_argv(target_file, str(bundle))) == 0
    captured = capsys.readouterr()
    _assert_no_password(passwords, captured.out, captured.err)
    assert captured.out.count("\n") == 1
    restore = json.loads(captured.out)
    assert set(restore) == {
        "status",
        "operation",
        "store",
        "instance_id",
        "bundle",
        "run_id",
        "pending_projection",
    }
    assert (restore["status"], restore["operation"], restore["store"]) == (
        "ok",
        "restore",
        "postgres",
    )
    assert (restore["instance_id"], restore["bundle"]) == (
        str(INSTANCE_ID),
        str(bundle),
    )
    with _settled_test_session(case.target) as admin:
        assert admin.execute(
            "SELECT instance_id FROM cairn.catalogue_metadata"
        ).fetchall() == [(str(INSTANCE_ID),)]
        assert [asdict(head) for head in pg_backup._audit_boundary(admin)] == manifest[
            "audit_boundary"
        ]
        assert admin.execute(pg_restore._ACTIVATION_ROWS).fetchall() == [
            (restore["run_id"], bytes.fromhex(manifest["members"][0]["sha256"]))
        ]
        assert admin.execute(
            "SELECT count(*) FROM cairn.projection_outbox"
        ).fetchone() == (restore["pending_projection"],)
        assert admin.execute(
            "SELECT count(*) FROM cairn_index.attic_search"
        ).fetchone() == (0,)
        restored_facts = {
            str(row[0]) for row in admin.execute("SELECT fact_id FROM cairn.facts")
        }
    # The snapshot was taken before the write made during the dump.
    assert before in restored_facts and during not in restored_facts
    assert restored_facts < _facts(case.source)

    def search_rows() -> int:
        return cast(
            int,
            _pg_single(case.target, "SELECT count(*) FROM cairn_index.attic_search"),
        )

    # The first start builds one Attic search row, then stops in the middle
    # of the repair.
    real_index = PostgresAttic._index
    indexed: list[int] = []

    def one_row(attic: PostgresAttic, payload_id: int, payload: bytes) -> Any:
        indexed.append(payload_id)
        if len(indexed) == 1:
            return real_index(attic, payload_id, payload)
        return "unadmitted", None

    async def interrupted_repair() -> None:
        await anyio.to_thread.run_sync(lease_free, case.target)
        async with LifespanManager(build_application(case.target_config)):
            await _until(lambda: search_rows() == 1, "the first Attic search row")

    monkeypatch.setattr(PostgresAttic, "_index", one_row)
    anyio.run(interrupted_repair)
    monkeypatch.setattr(PostgresAttic, "_index", real_index)
    assert search_rows() == 1

    async def serve_restored() -> None:
        await anyio.to_thread.run_sync(lease_free, case.target)
        application = build_application(case.target_config)
        async with LifespanManager(application), _client(application) as client:
            await _until(lambda: search_rows() == 2, "the Attic search repair")
            for evidence_id, text in zip(evidence, payloads, strict=True):
                read = await _read_evidence(client, transport, token, evidence_id)
                assert read.get("payload") == text, read
            recalled = await _call(
                client,
                token,
                transport,
                "recall",
                {"scope": MEMORY_SCOPE, "query": "staging PostgreSQL"},
            )
            assert "Staging runs PostgreSQL 17." in [
                hit["body"] for hit in recalled["hits"]
            ], recalled
            await _remember(client, token, transport, "Written after the restore.")

    anyio.run(serve_restored)
    assert len(_facts(case.target)) == len(restored_facts) + 1
    lease_free(case.target)
    capsys.readouterr()
    assert cli.main(["verify", "--config", str(target_file)]) == 0
    search = json.loads(capsys.readouterr().out)["attic_search"]
    assert (search["outcome"], search["missing"], search["mismatched"]) == (
        "search_consistent",
        0,
        0,
    )
    assert search["searchable"] + search["unsearchable"] == 2


class _Services:
    """The authority, proposal and session services on an owned store of
    ``config``, as the server composes them, with an advancing clock."""

    def __init__(
        self, config: CairnConfig, actor: Actor, clock: Callable[[], datetime]
    ) -> None:
        self.owner = ownership.open_owner(config)
        store = self.owner.acquire().store
        tx = CatalogueTransactions(
            store, writer_gate=threading.Lock(), clock=clock, uuid_factory=uuid4
        )
        screen = SecretScreen()
        self.authority = CairnAuthority(store, tx, clock, uuid4, True, screen)
        self.proposals = CairnProposals(store, tx, clock, screen, self.authority)
        self.sessions = CairnSessions(store, tx, clock, uuid4, screen, self.authority)
        self.actor = actor

    def call(self, service: Any, method: str, command: Any, key: UUID) -> Any:
        return getattr(service, method)(
            self.actor, command, idempotency_key=key, correlation_id=uuid4()
        )


def _counts(database: PostgresDatabase) -> tuple[int, int]:
    """Every fact, and the facts derived by an accepted proposal."""
    return (
        cast(int, _pg_single(database, "SELECT count(*) FROM cairn.facts")),
        cast(
            int,
            _pg_single(
                database,
                "SELECT count(*) FROM cairn.facts WHERE derived_from IS NOT NULL",
            ),
        ),
    )


@pytest.mark.postgres
def test_pg_restore_resumes_pending_work_and_keeps_decisions_at_most_once(
    cli_restore: _CliRestore, capsys: pytest.CaptureFixture[str]
) -> None:
    """A PostgreSQL backup holding a pending, an accepted and a rejected
    proposal and a prepared session turn not yet committed, restored and
    activated through the command. On the restored store the pending
    proposal and the turn are resumed once; the accepted and rejected
    decisions replay their stored receipts; and a retry of each, by its
    key, changes no fact."""
    case = cli_restore
    source_file, target_file = case.configs()
    booted = bootstrap_realm(
        case.source_config,
        realm_id=REALM,
        label=REALM,
        clock=lambda: NOW,
        uuid_factory=uuid4,
        entropy=os.urandom,
    )
    actor = Actor(booted.principal_id, booted.credential_id)
    ticks = iter(range(1, 1_000_000))

    def clock() -> datetime:
        return NOW + timedelta(milliseconds=next(ticks))

    job = Scope(REALM, (ScopeSegment("job", "restore"),))
    realm = Scope(REALM, ())
    keys = {name: uuid4() for name in ("pending", "accepted", "rejected", "commit")}
    sid, tid, attempt = uuid4(), uuid4(), uuid4()

    lease_free(case.source)
    source = _Services(case.source_config, actor, clock)
    try:
        ingest = source.call(
            source.authority,
            "ingest",
            IngestAssertion(
                job,
                Classification.INTERNAL,
                SourceType.AGENT_CLAIM,
                tuple(
                    FactDraft(f"A finding to promote, {name}", None, None)
                    for name in ("pending", "accepted", "rejected")
                ),
                evidence_payload=b"Restore at-most-once evidence",
            ),
            uuid4(),
        )
        assert isinstance(ingest, Committed), ingest
        accepts: dict[str, AcceptProposal] = {}
        for name, fact_id in zip(
            ("pending", "accepted", "rejected"), ingest.value.fact_ids, strict=True
        ):
            proposal = ProposeMemory(job, uuid4(), fact_id, realm, f"Promote {name}")
            proposed = source.call(source.proposals, "propose", proposal, uuid4())
            assert isinstance(proposed, Committed), proposed
            accepts[name] = AcceptProposal(
                job,
                proposal.proposal_id,
                ingest.value.evidence_id,
                Classification.INTERNAL,
            )
        rejection = RejectProposal(job, accepts["rejected"].proposal_id, "Not enough")
        decided = {
            "accepted": source.call(
                source.proposals, "accept", accepts["accepted"], keys["accepted"]
            ),
            "rejected": source.call(
                source.proposals, "reject", rejection, keys["rejected"]
            ),
        }
        assert all(isinstance(d, Committed) for d in decided.values()), decided
        for step in (
            session_api.OpenSession(realm, sid, Classification.INTERNAL),
            session_api.BeginTurn(realm, sid, tid, attempt),
            session_api.PrepareTurn(
                realm,
                sid,
                tid,
                attempt,
                "A completed response",
                (
                    session_api.DurableObservation("First observation"),
                    session_api.DurableObservation("Second observation"),
                ),
            ),
        ):
            method = type(step).__name__.removesuffix("Session").removesuffix("Turn")
            done = source.call(source.sessions, method.lower(), step, uuid4())
            assert isinstance(done, Committed), done
    finally:
        source.owner.release()
    before = _counts(case.source)
    assert before == (4, 1)

    assert cli.main(case.backup_argv(source_file)) == 0
    bundle = json.loads(capsys.readouterr().out)["bundle"]
    assert cli.main(case.restore_argv(target_file, bundle)) == 0
    capsys.readouterr()
    assert _counts(case.target) == before

    lease_free(case.target)
    target = _Services(case.target_config, actor, clock)
    try:
        # The decisions made before the backup replay their stored results.
        for name, (method, command) in {
            "accepted": ("accept", accepts["accepted"]),
            "rejected": ("reject", rejection),
        }.items():
            again = target.call(target.proposals, method, command, keys[name])
            assert isinstance(again, Replayed), (name, again)
            assert again.value == decided[name].value
            assert again.mutation_receipt == decided[name].mutation_receipt
        # The rejected proposal stays rejected, and the accepted one is not
        # accepted twice, whatever the key.
        for name in ("rejected", "accepted"):
            refused = target.call(target.proposals, "accept", accepts[name], uuid4())
            assert not isinstance(refused, (Committed, Replayed)), (name, refused)
        assert _counts(case.target) == before

        # The pending proposal and the prepared turn are resumed once.
        resumed = target.call(
            target.proposals, "accept", accepts["pending"], keys["pending"]
        )
        assert isinstance(resumed, Committed), resumed
        commit = session_api.CommitTurn(realm, sid, tid)
        committed = target.call(target.sessions, "commit", commit, keys["commit"])
        assert isinstance(committed, Committed), committed
        assert committed.value.state == "committed"
        after = _counts(case.target)
        assert after == (before[0] + 3, before[1] + 1)

        # A retry of each, by its key, replays and writes nothing.
        for service, method, command, key, first in (
            (target.proposals, "accept", accepts["pending"], keys["pending"], resumed),
            (target.sessions, "commit", commit, keys["commit"], committed),
        ):
            again = target.call(service, method, command, key)
            assert isinstance(again, Replayed), (method, again)
            assert again.mutation_receipt == first.mutation_receipt
        refused = target.call(target.proposals, "accept", accepts["pending"], uuid4())
        assert not isinstance(refused, (Committed, Replayed)), refused
        assert _counts(case.target) == after
    finally:
        target.owner.release()
    lease_free(case.target)
    assert cli.main(["verify", "--config", str(target_file)]) == 0
    assert json.loads(capsys.readouterr().out)["fact_count"] == after[0]


def _pg_single(database: PostgresDatabase, statement: str) -> object:
    with pg_connect(database.conninfo(), autocommit=True) as raw:
        row = raw.execute(statement).fetchone()
    assert row is not None
    return row[0]


@pytest.mark.postgres
def test_pg_restore_through_the_command_spends_only_on_inherited_work(
    cli_restore: _CliRestore,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """With ``semantic:`` and the test embedder: restore embeds nothing; the
    first start drains the projection row the source still had pending and
    queues none of the facts the bundle carries without a row, since they
    are above ``repair_cap`` (``projection_repair_over_cap``); with the cap
    above them the index completes. Recall then reaches a fact that shares
    no word with the query (``color`` for ``colour``, the test embedder's
    trigrams) first in the vector list alone, with ``semantic_degraded``
    false; when the query cannot be embedded at all it answers by words
    with it true. The store holds an Attic payload too: one offline
    ``verify`` reports both the vector and the Attic counts complete, and
    ``repair-index --dry-run`` reports nothing owed."""
    case = cli_restore
    semantic = SemanticConfig(enabled=True)
    embedded: list[str] = []
    queries_fail = False

    def counting(mode: str) -> DeterministicEmbedding:
        embedding = build_deterministic_embedding(mode)
        create = embedding.projection.create_batch

        async def counted(texts: list[str], /) -> list[list[float]]:
            embedded.extend(texts)
            return await create(texts)

        setattr(embedding.projection, "create_batch", counted)  # noqa: B010
        query = embedding.query.create_batch

        async def failing(texts: list[str], /) -> list[list[float]]:
            if queries_fail:
                raise EmbeddingError("embedding_unavailable")
            return await query(texts)

        setattr(embedding.query, "create_batch", failing)  # noqa: B010
        return embedding

    monkeypatch.setattr(composition, "build_deterministic_embedding", counting)
    source = case.source_config.model_copy(update={"semantic": semantic})
    token = _token(source, case.source)
    indexed_bodies = ["Indexed fact about kaniko.", "Indexed fact about colour."]
    pending_body = "Pending fact about tekton."
    payload_text = "Attic payload beside the vectors"
    real_drain = delivery._drain_once

    async def write_source() -> None:
        application = build_application(source)
        async with LifespanManager(application), _client(application) as client:
            await _remember(client, token, "rest", *indexed_bodies)
            # Its fact is FACT, indexed too; its payload goes to the Attic.
            await _ingest_evidence(client, "rest", token, payload_text)
            await _until(
                lambda: (
                    len(_source_indexed(case.source)) == 3
                    and _pg_single(
                        case.source, "SELECT count(*) FROM cairn.evidence_outbox"
                    )
                    == 0
                ),
                "source indexing and Attic delivery",
            )

        async def hold(*args: Any, **kwargs: Any) -> tuple[int, int]:
            await anyio.sleep_forever()
            raise AssertionError("delivery drain resumed")

        monkeypatch.setattr(delivery, "_drain_once", hold)
        await anyio.to_thread.run_sync(lease_free, case.source)
        application = build_application(source)
        async with LifespanManager(application), _client(application) as client:
            await _remember(client, token, "rest", pending_body)
        monkeypatch.setattr(delivery, "_drain_once", real_drain)

    anyio.run(write_source)
    assert _pg_single(case.source, "SELECT count(*) FROM cairn.projection_outbox") == 1

    capped = case.target_config.delivery.model_copy(update={"repair_cap": 1})
    source_file, target_file = case.configs(semantic=semantic, delivery=capped)
    assert cli.main(case.backup_argv(source_file)) == 0
    bundle = json.loads(capfd.readouterr().out)["bundle"]
    embedded.clear()
    assert cli.main(case.restore_argv(target_file, bundle)) == 0
    assert json.loads(capfd.readouterr().out)["pending_projection"] == 1
    assert embedded == []

    def bodies() -> list[str]:
        return sorted(
            body
            for body in (*indexed_bodies, FACT, pending_body)
            if any(body in text for text in embedded)
        )

    async def start(config: CairnConfig, expected: int) -> None:
        await anyio.to_thread.run_sync(lease_free, case.target)
        application = build_application(config)
        async with LifespanManager(application):
            await _until(
                lambda: (
                    len(_source_indexed(case.target)) == expected
                    and _pg_single(
                        case.target, "SELECT count(*) FROM cairn.projection_outbox"
                    )
                    == 0
                ),
                f"{expected} indexed facts",
            )

    target = case.target_config.model_copy(
        update={"semantic": semantic, "delivery": capped}
    )
    anyio.run(start, target, 1)
    assert bodies() == [pending_body]
    events = [
        json.loads(line)
        for line in capfd.readouterr().err.splitlines()
        if line.startswith("{")
    ]
    assert [
        event["remaining"]
        for event in events
        if event.get("event") == "projection_repair_over_cap"
    ] == [3]

    raised = case.target_config.delivery.model_copy(update={"repair_cap": 10})

    async def complete_then_recall() -> tuple[dict[str, Any], dict[str, Any]]:
        nonlocal queries_fail
        await anyio.to_thread.run_sync(lease_free, case.target)
        application = build_application(
            case.target_config.model_copy(
                update={"semantic": semantic, "delivery": raised}
            )
        )
        async with LifespanManager(application), _client(application) as client:
            await _until(
                lambda: (
                    len(_source_indexed(case.target)) == 4
                    and _pg_single(
                        case.target, "SELECT count(*) FROM cairn.projection_outbox"
                    )
                    == 0
                    and _pg_single(
                        case.target, "SELECT count(*) FROM cairn_index.attic_search"
                    )
                    == 1
                ),
                "4 indexed facts and the Attic search row",
            )
            # No word of "color" is in any fact: only the vector list can
            # rank the colour fact.
            graded = await _call(
                client,
                token,
                "rest",
                "recall",
                {"scope": MEMORY_SCOPE, "query": "color"},
            )
            # A whole attempt fails: the query cannot be embedded at all.
            queries_fail = True
            degraded = await _call(
                client,
                token,
                "rest",
                "recall",
                {"scope": MEMORY_SCOPE, "query": "colour"},
            )
        return graded, degraded

    graded, degraded = anyio.run(complete_then_recall)
    colour = "Indexed fact about colour."
    assert graded["semantic_degraded"] is False, graded
    assert graded["policy"] == "fused/v2: body words, body vectors", graded
    # Best in every list that scores. Without the vector leg there is no
    # hit at all, with the flag still false.
    assert graded["hits"], graded
    assert graded["hits"][0]["body"] == colour, graded
    assert graded["hits"][0]["relevance_score"] == _BEST, graded
    assert degraded["semantic_degraded"] is True, degraded
    assert colour in [hit["body"] for hit in degraded["hits"]], degraded
    assert bodies() == sorted([*indexed_bodies, FACT, pending_body])
    _, target_file = case.configs(semantic=semantic, delivery=raised)
    lease_free(case.target)
    capfd.readouterr()
    assert cli.main(["verify", "--config", str(target_file)]) == 0
    verified = json.loads(capfd.readouterr().out)
    assert verified["semantic_index"] == {
        "outcome": "index_consistent",
        "indexed": 4,
        "missing": 0,
        "defective": 0,
    }
    search = verified["attic_search"]
    assert (search["outcome"], search["missing"], search["mismatched"]) == (
        "search_consistent",
        0,
        0,
    )
    assert search["searchable"] + search["unsearchable"] == 1
    assert verified["projection_outbox_depth"] == 0
    lease_free(case.target)
    assert cli.main(["repair-index", "--dry-run", "--config", str(target_file)]) == 0
    repaired = json.loads(capfd.readouterr().out)
    assert (repaired["status"], repaired["affected"], repaired["unrepairable"]) == (
        "ok",
        0,
        0,
    )


def _source_indexed(database: PostgresDatabase) -> set[str]:
    with pg_connect(database.conninfo(), autocommit=True) as raw:
        return _indexed(raw)


# --- Restore across schema versions ---------------------------------------------
#
# The packaged steps have their own tests at the end. The others play a release
# with the real baseline and two synthetic steps, as the runner's own tests
# prove it, from a database at version 1. Version 2 creates two probe tables,
# each with an identity column and so a sequence; version 3 drops one of them.

_PACKAGED_SET = Path(pg_migration.__file__).with_name("pg")
_PROBE_CREATE = (
    "probe_create",
    "CREATE TABLE cairn.probe_one (a bigint GENERATED ALWAYS AS IDENTITY);\n"
    "CREATE TABLE cairn.probe_two (b bigint GENERATED ALWAYS AS IDENTITY);\n",
    {"dropped": [], "created": ["cairn.probe_one", "cairn.probe_two"]},
)
_PROBE_DROP = (
    "probe_drop",
    "DROP TABLE cairn.probe_one;\n",
    {"dropped": ["cairn.probe_one"], "created": []},
)
_PROBE_STEPS = (_PROBE_CREATE, _PROBE_DROP)
_PROBE_ONE = ("cairn", "probe_one")
_PROBE_TWO = ("cairn", "probe_two")
_PROBE_SEQUENCES = {_PROBE_ONE: ("probe_one_a_seq",), _PROBE_TWO: ("probe_two_b_seq",)}
# The two tables the packaged step 2 drops, which version 1 still has.
_CACHES = frozenset(
    {
        ("cairn", "projection_extraction_cache"),
        ("cairn", "projection_embedding_cache"),
    }
)
# Step 4 creates and drops no table; version 2 lacks the table step 3 creates.
_VERSION_3_TABLES = frozenset(TARGET_TABLES)
_VERSION_2_TABLES = _VERSION_3_TABLES - {("cairn", "text_hashes")}
_VERSION_1_TABLES = _VERSION_2_TABLES | _CACHES
# The head's table set of the release that packages the first n steps.
_PROBE_HEAD_TABLES = {
    0: _VERSION_1_TABLES,
    1: _VERSION_1_TABLES | {_PROBE_ONE, _PROBE_TWO},
    2: _VERSION_1_TABLES | {_PROBE_TWO},
}


def _write_release(
    root: Path,
    steps: tuple[tuple[str, str, dict[str, list[str]]], ...],
    pins: list[str] | None = None,
) -> Path:
    """A packaged set in ``root``: the real baseline, ``steps`` as versions
    2 onwards pinning ``pins`` (distinct placeholders by default), and
    version 1's privileges, with the backup role's SELECT on each probe table the
    release's head holds and its sequence, as a real step's privileges would
    grant it."""
    root.mkdir(parents=True, exist_ok=True)
    baseline = (_PACKAGED_SET / "0001_baseline.sql").read_bytes()
    (root / "0001_baseline.sql").write_bytes(baseline)
    pins = pins or [f"{n:064x}" for n in range(1, len(steps) + 1)]
    manifest = pg_catalogue.version_1_manifest()
    entries = []
    for version, ((name, text, tables), pin) in enumerate(
        zip(steps, pins, strict=True), 2
    ):
        resource = f"{version:04d}_{name}.sql"
        (root / resource).write_text(text)
        entries.append(
            {
                "version": version,
                "name": name,
                "resource": resource,
                "sha256": hashlib.sha256(text.encode()).hexdigest(),
                "definition_digest": pin,
                "tables": tables,
            }
        )
    if entries:
        manifest["steps"] = entries
        manifest["definition_digest"] = pins[-1]
    granted = manifest["privileges"]["roles"]["cairn_backup"]
    for schema, table in sorted(_PROBE_HEAD_TABLES[len(steps)] - _VERSION_1_TABLES):
        granted["tables"][f"{schema}.{table}"] = {"privileges": ["SELECT"]}
        for sequence in _PROBE_SEQUENCES[schema, table]:
            granted["sequences"][f"{schema}.{sequence}"] = {"privileges": ["SELECT"]}
    (root / "manifest.json").write_text(json.dumps(manifest))
    return root


def _probe_pins(
    root: Path, database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    """Each probe step's real definition digest, read by one run on
    ``database`` (at version 1) that records them and rolls back."""
    _write_release(root, _PROBE_STEPS)
    seen: list[str] = []

    class Recorded(Exception):
        pass

    def record(connection: PgConnection, migration: Any, pinned: str) -> None:
        seen.append(definition_digest(connection))

    def stop(connection: PgConnection) -> None:
        raise Recorded

    with monkeypatch.context() as patch:
        patch.setattr(pg_migration, "_check_definition", record)
        patch.setattr(pg_migration, "_check_head", lambda *arguments: None)
        patch.setattr(pg_migration, "_before_commit", stop)
        with pytest.raises(Recorded):
            pg_migration.apply_baseline(database.owner.login(), lambda: NOW, root=root)
    assert len(seen) == 2
    return seen


def _play_release(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    head_tables: frozenset[tuple[str, str]] | None = None,
) -> None:
    """This process plays the release that packages ``root``'s set: backup,
    restore, start-up, the verifier and the privileges read it, and the
    head's table set is that release's: ``head_tables``, or the probe
    release's of as many steps."""
    real_set, real_privileges = (
        load_pg_migration_set,
        pg_privileges.load_privilege_manifest,
    )
    if head_tables is None:
        head_tables = _PROBE_HEAD_TABLES[len(real_set(root).migrations) - 1]
    for module in (pg_backup, pg_restore, pg_startup, postgres_verifier):
        monkeypatch.setattr(module, "load_pg_migration_set", lambda *_: real_set(root))
    if ("cairn", "text_hashes") not in head_tables:
        # A release whose head lacks the table has no verifier that reads it.
        monkeypatch.setattr(verification, "_verify_text_hashes", lambda *_: None)
    triggers = json.loads((root / "manifest.json").read_text())["triggers"]
    monkeypatch.setattr(
        postgres_verifier,
        "_manifest_triggers",
        lambda: frozenset((entry["table"], entry["name"]) for entry in triggers),
    )
    for module in (pg_privileges, pg_restore):
        monkeypatch.setattr(
            module, "load_privilege_manifest", lambda *_: real_privileges(root)
        )
    monkeypatch.setattr(
        pg_restore,
        "apply_steps_held",
        partial(pg_migration.apply_steps_held, root=root),
    )
    monkeypatch.setattr(
        pg_tables,
        "TARGET_TABLES",
        {table: TARGET_TABLES.get(table, "copied") for table in head_tables},
    )
    monkeypatch.setattr(
        pg_tables, "TABLE_SEQUENCES", {**pg_tables.TABLE_SEQUENCES, **_PROBE_SEQUENCES}
    )


def _toc_for(tables: frozenset[tuple[str, str]]) -> bytes:
    """``_pg_toc`` for another table set."""
    toc = _pg_toc()
    for schema, name in sorted(set(TARGET_TABLES) - tables):
        toc = b"\n".join(
            line
            for line in toc.split(b"\n")
            if not line.endswith(f"TABLE {schema} {name} cairn_owner".encode())
            and not line.endswith(f"TABLE DATA {schema} {name} cairn_owner".encode())
        )
    extra = sorted(tables - set(TARGET_TABLES))
    for number, (schema, name) in enumerate(extra, 9000):
        toc += b"%d; 0 0 TABLE %s %s cairn_owner\n" % (
            number,
            schema.encode(),
            name.encode(),
        )
        toc += b"%d; 0 0 TABLE DATA %s %s cairn_owner\n" % (
            number + 100,
            schema.encode(),
            name.encode(),
        )
        for sequence in _PROBE_SEQUENCES.get((schema, name), ()):
            toc += _toc_sequence(number + 200, schema, sequence)
    return toc


def _toc_sequence(number: int, schema: str, name: str) -> bytes:
    return (
        f"{number}; 0 0 SEQUENCE {schema} {name} cairn_owner\n"
        f"{number + 100}; 0 0 SEQUENCE SET {schema} {name} cairn_owner\n"
    ).encode()


def test_the_table_set_at_each_version_is_derived_from_the_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``tables_at`` walks back from the head's set: this release's head is
    ``TARGET_TABLES``, as is its version 3, its version 2 has no text hashes,
    and its version 1 still has the caches."""
    packaged = load_pg_migration_set()
    assert packaged.head == 4 and not _CACHES & set(TARGET_TABLES)
    assert pg_tables.tables_at(packaged, 4) == frozenset(TARGET_TABLES)
    assert pg_tables.tables_at(packaged, 3) == _VERSION_3_TABLES
    assert pg_tables.tables_at(packaged, 2) == _VERSION_2_TABLES
    assert pg_tables.tables_at(packaged, 1) == _VERSION_1_TABLES
    root = _write_release(tmp_path / "set", _PROBE_STEPS)
    _play_release(monkeypatch, root)
    release = load_pg_migration_set(root)
    assert [pg_tables.tables_at(release, version) for version in (1, 2, 3)] == [
        _PROBE_HEAD_TABLES[0],
        _PROBE_HEAD_TABLES[1],
        _PROBE_HEAD_TABLES[2],
    ]
    for version in (0, 4):
        with pytest.raises(ValueError, match="packaged schema version"):
            pg_tables.tables_at(release, version)


def test_the_sequence_set_at_each_version_follows_its_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A table's sequences come and go with it, whichever step creates or
    drops it."""
    baseline = {
        ("cairn", "attic_payloads_id_seq"),
        ("cairn", "projection_outbox_sequence_seq"),
    }
    one, two = ("cairn", "probe_one_a_seq"), ("cairn", "probe_two_b_seq")
    packaged = load_pg_migration_set()
    for version in (1, 2, 3, 4):
        tables = pg_tables.tables_at(packaged, version)
        assert pg_tables.sequences_of(tables) == baseline
    root = _write_release(tmp_path / "set", _PROBE_STEPS)
    _play_release(monkeypatch, root)
    release = load_pg_migration_set(root)
    assert [
        pg_tables.sequences_of(pg_tables.tables_at(release, version))
        for version in (1, 2, 3)
    ] == [baseline, baseline | {one, two}, baseline | {two}]
    without = frozenset(TARGET_TABLES) - {("cairn", "attic_payloads")}
    assert pg_tables.sequences_of(without) == {
        ("cairn", "projection_outbox_sequence_seq")
    }


@pytest.mark.postgres
def test_the_declared_sequences_are_the_catalogues_own(
    postgres_version_1_database: PostgresDatabase,
    postgres_database: PostgresDatabase,
) -> None:
    """``TABLE_SEQUENCES`` names every sequence a real catalogue holds, at
    version 1 and at the head, under the table that owns it."""
    packaged = load_pg_migration_set()
    for database, version in (
        (postgres_version_1_database, 1),
        (postgres_database, packaged.head),
    ):
        with pg_connect(database.conninfo()) as admin:
            owned = admin.execute(
                "SELECT n.nspname::text, t.relname::text, s.relname::text "
                "FROM pg_catalog.pg_class s "
                "JOIN pg_catalog.pg_namespace n ON n.oid = s.relnamespace "
                "LEFT JOIN pg_catalog.pg_depend d ON d.objid = s.oid "
                "AND d.classid = 'pg_catalog.pg_class'::pg_catalog.regclass "
                "AND d.refclassid = 'pg_catalog.pg_class'::pg_catalog.regclass "
                "AND d.deptype IN ('a', 'i') "
                "LEFT JOIN pg_catalog.pg_class t ON t.oid = d.refobjid "
                "WHERE s.relkind = 'S' AND n.nspname IN ('cairn', 'cairn_index')"
            ).fetchall()
        assert sorted(owned) == sorted(
            (schema, table, sequence)
            for schema, table in pg_tables.tables_at(packaged, version)
            for sequence in pg_tables.TABLE_SEQUENCES.get((schema, table), ())
        )


@pytest.mark.parametrize("version", [1, 2, 3, 4])
@pytest.mark.parametrize("kind", ["SEQUENCE", "SEQUENCE SET"])
@pytest.mark.parametrize("damage", ["intact", "missing", "extra"])
def test_the_packaged_versions_archives_hold_exactly_their_sequences(
    version: int, kind: str, damage: str
) -> None:
    tables = pg_tables.tables_at(load_pg_migration_set(), version)
    toc = _toc_for(tables)
    if damage == "missing":
        absent = f" {kind} cairn attic_payloads_id_seq ".encode()
        toc = b"\n".join(line for line in toc.split(b"\n") if absent not in line)
    if damage == "extra":
        toc += f"9999; 0 0 {kind} cairn other_id_seq cairn_owner\n".encode()
    if damage == "intact":
        pg_backup._check_toc(toc, tables)
    else:
        with pytest.raises(PgBackupError, match="archive_invalid"):
            pg_backup._check_toc(toc, tables)


def test_an_index_schema_sequence_is_defined_in_the_archive_without_its_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dump leaves out all of ``cairn_index``'s data, sequence values
    included."""
    owner = ("cairn_index", "fact_state")
    monkeypatch.setattr(
        pg_tables,
        "TABLE_SEQUENCES",
        {**pg_tables.TABLE_SEQUENCES, owner: ("fact_state_id_seq",)},
    )
    tables = frozenset(TARGET_TABLES)
    toc = _pg_toc() + b"9000; 0 0 SEQUENCE cairn_index fact_state_id_seq cairn_owner\n"
    pg_backup._check_toc(toc, tables)
    toc += b"9001; 0 0 SEQUENCE SET cairn_index fact_state_id_seq cairn_owner\n"
    with pytest.raises(PgBackupError, match="archive_invalid"):
        pg_backup._check_toc(toc, tables)


@pytest.mark.parametrize("drift", ["created-absent", "dropped-present"])
def test_a_head_table_set_that_disagrees_with_the_steps_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drift: str
) -> None:
    root = _write_release(tmp_path / "set", _PROBE_STEPS)
    _play_release(monkeypatch, root)
    head = set(_PROBE_HEAD_TABLES[2])
    if drift == "created-absent":
        head.discard(_PROBE_TWO)
    else:
        head.add(_PROBE_ONE)
    monkeypatch.setattr(pg_tables, "TARGET_TABLES", dict.fromkeys(head, "copied"))
    with pytest.raises(pg_migration.PgMigrationError, match="invalid_manifest"):
        pg_tables.tables_at(load_pg_migration_set(root), 1)


def _versioned_bundle(
    bundle: Path, release: Path, history: list[tuple[int, str]], digest: int | str
) -> None:
    """``_restore_bundle_fixture`` recording ``history`` as (version, name)
    rows, each with the release's resource hash where it has one, and the
    release's pin for version ``digest``, or ``digest`` itself."""
    document = _restore_bundle_fixture(bundle)
    packaged = load_pg_migration_set(release)
    hashes = {(m.version, m.name): m.sha256.hex() for m in packaged.migrations}
    document["migration_history"] = [
        {"version": v, "name": n, "sql_sha256": hashes.get((v, n), "ab" * 32)}
        for v, n in history
    ]
    document["definition_digest"] = (
        packaged.digests[digest - 1] if isinstance(digest, int) else digest
    )
    (bundle / MANIFEST_FILENAME).write_text(json.dumps(document))


_FULL = [(1, "baseline"), (2, "probe_create"), (3, "probe_drop")]


@pytest.mark.parametrize(
    ("history", "digest"),
    [
        # A later release's bundle: a version past this release's head.
        ([*_FULL, (4, "probe_later")], "cd" * 32),
        # A history that is no packaged prefix.
        ([(1, "baseline"), (2, "probe_other")], 2),
        ([(1, "baseline"), (3, "probe_drop")], 2),
        ([(2, "probe_create")], 1),
        # A packaged prefix with another version's pin, or none.
        (_FULL[:2], 1),
        (_FULL[:2], 3),
        (_FULL[:1], 2),
        (_FULL, "cd" * 32),
    ],
)
def test_pg_restore_refuses_a_bundle_at_no_version_of_this_release(
    tmp_path: Path,
    pg_restore_target: _RestoreTarget,
    monkeypatch: pytest.MonkeyPatch,
    history: list[tuple[int, str]],
    digest: int | str,
) -> None:
    root = _write_release(tmp_path / "set", _PROBE_STEPS)
    _play_release(monkeypatch, root)
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _versioned_bundle(bundle, root, history, digest)
    assert (
        _restore_code(partial(_restore_action, config, bundle, password))
        == "bundle_incompatible"
    )
    assert pg_restore_target.stage_directory is None
    assert pg_restore_target.roles == []


@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("archive", [1, 2, 3])
def test_pg_restore_checks_the_archive_against_its_versions_tables(
    tmp_path: Path,
    pg_restore_target: _RestoreTarget,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    archive: int,
) -> None:
    """A bundle at an earlier version is loaded when its archive holds
    exactly that version's tables, and refused as ``archive_invalid``
    before the lease when it holds another version's."""
    root = _write_release(tmp_path / "set", _PROBE_STEPS)
    _play_release(monkeypatch, root)
    config, password = _restore_config(tmp_path)
    bundle = tmp_path / "bundle"
    _versioned_bundle(bundle, root, _FULL[:version], version)
    pg_restore_target.toc = _toc_for(_PROBE_HEAD_TABLES[archive - 1])
    if archive == version:
        _restore_action(config, bundle, password)
        assert "load" in pg_restore_target.events
    else:
        assert (
            _restore_code(partial(_restore_action, config, bundle, password))
            == "archive_invalid"
        )
        assert "acquire" not in pg_restore_target.events
        assert "load" not in pg_restore_target.events


@pytest.mark.parametrize("outcome", ["applied", "refused", "short"])
def test_pg_restore_applies_pending_steps_after_the_gate_and_before_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """A version 1 bundle under a release whose head is 3: once the loaded
    state is checked and the gate seeded, the runner applies the pending
    steps in the same transaction under the held lease, then the head's
    grants. A refusal of the runner, or an answer short of the head, is
    ``post_load_failed`` before any grant."""
    from cairn.catalogue.migration_common import Migrated

    root = _write_release(tmp_path / "set", _PROBE_STEPS)
    _play_release(monkeypatch, root)
    release = load_pg_migration_set(root)
    bundle = tmp_path / "bundle"
    _versioned_bundle(bundle, root, _FULL[:1], 1)
    manifest = pg_restore._read_manifest(bundle)
    holder = (123, "1/2", "20261201120000000000")
    events: list[str] = []

    def execute(statement: str | psycopg.sql.Composable) -> SimpleNamespace:
        text = statement if isinstance(statement, str) else statement.as_string()
        rows: list[tuple[object, ...]] = []
        if "SELECT EXISTS" in text:
            rows = [(False,)]
        elif "INSERT INTO cairn.instance_gate" in text:
            events.append("seed")
        elif "schema_migrations" in text:
            rows = list(manifest.history)
        elif "catalogue_metadata" in text:
            rows = [("cairn.catalogue/v1", str(INSTANCE_ID))]
        else:
            rows = [(STORE_MARKER,)]
        return SimpleNamespace(fetchall=lambda: rows, fetchone=lambda: rows[0])

    raw: Any = SimpleNamespace(execute=execute)

    def steps(
        connection: Any, expected: LeaseHolder, version: int, clock: Any
    ) -> Migrated:
        assert connection is raw and expected == holder and version == 1
        assert clock().tzinfo is UTC
        events.append("steps")
        if outcome == "refused":
            raise pg_migration.PgMigrationError("definition_digest_mismatch")
        return Migrated(1, 3 if outcome == "applied" else 2, ("probe_create",))

    monkeypatch.setattr(pg_restore, "apply_steps_held", steps)
    monkeypatch.setattr(pg_restore, "require_holder", lambda *args: None)
    monkeypatch.setattr(
        pg_restore, "apply_privileges_held", lambda *args: events.append("grant")
    )
    monkeypatch.setattr(pg_restore, "first_not_owned", lambda *args: None)
    monkeypatch.setattr(pg_restore, "first_foreign_access_method", lambda *args: None)
    monkeypatch.setattr(
        pg_restore, "_require_dedicated_target", lambda *args, **_: None
    )
    # The loaded definition is the bundle's version's pin, not the head's.
    monkeypatch.setattr(pg_restore, "definition_digest", lambda _: release.digests[0])
    if outcome == "applied":
        pg_restore._prepare_loaded(holder, manifest, release, raw)
        assert events == ["seed", "steps", "grant"]
    else:
        with pytest.raises(pg_restore.PgRestoreError) as caught:
            pg_restore._prepare_loaded(holder, manifest, release, raw)
        assert caught.value.code == "post_load_failed"
        assert events == ["seed", "steps"]


@pytest.mark.postgres
def test_pg_backup_refuses_a_catalogue_behind_the_release_as_schema_behind(
    tmp_path: Path,
    postgres_version_1_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backup is head-only: version 1 under a release whose head is 3 is
    refused before anything is written."""
    config, password = _pg_backup_config(tmp_path, postgres_version_1_database)
    release = pg_catalogue.write_version_1(tmp_path / "release-1")
    owner = postgres_version_1_database.owner.login()
    initialise_instance(owner, INSTANCE_ID, NOW, root=release)
    monkeypatch.setattr(pg_tools, "_tool_major", lambda _: 17)
    _play_release(monkeypatch, _write_release(tmp_path / "set", _PROBE_STEPS))
    output = tmp_path / "backups"
    with pytest.raises(PgBackupError) as caught:
        create_pg_backup(
            config, output, backup_password_file=password, clock=lambda: NOW
        )
    _assert_closed_pg_error(caught.value, "catalogue_schema_behind")
    assert not output.exists()


def _older_bundle(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    source: PostgresDatabase,
    version: int,
) -> tuple[Path, list[str]]:
    """A bundle of ``source`` taken at ``version`` by the release whose head
    that is, and the probe steps' real pins."""
    tools = postgres_tools(pytestconfig)
    use_container_runner(monkeypatch, tools.docker, tools.container, tmp_path)
    pins = _probe_pins(tmp_path / "pins", source, monkeypatch)
    config, password = _pg_backup_config(tmp_path, source)
    release = pg_catalogue.write_version_1(tmp_path / "release-1")
    initialise_instance(source.owner.login(), INSTANCE_ID, NOW, root=release)
    output = tmp_path / "backups"
    with monkeypatch.context() as patch:
        steps = _PROBE_STEPS[: version - 1]
        older = _write_release(tmp_path / "older", steps, pins[: version - 1])
        _play_release(patch, older)
        if version > 1:
            login = source.owner.login()
            pg_migration.migrate_catalogue(login, INSTANCE_ID, lambda: NOW, root=older)
            pg_privileges.apply_privileges(login, root=older)
        bundle = create_pg_backup(
            config, output, backup_password_file=password, clock=lambda: NOW
        ).bundle_path
    assert len(read_manifest(bundle)["migration_history"]) == version
    return bundle, pins


def _target_state(target: PostgresDatabase) -> dict[str, Any]:
    with pg_connect(target.conninfo(), autocommit=True) as admin:
        return {
            "digest": definition_digest(admin),
            "history": [
                row[0]
                for row in admin.execute(
                    "SELECT name FROM cairn.schema_migrations ORDER BY version"
                ).fetchall()
            ],
            "tables": {
                row[0]
                for row in admin.execute(
                    "SELECT tablename::text FROM pg_catalog.pg_tables "
                    "WHERE schemaname = 'cairn' AND tablename LIKE 'probe_%'"
                ).fetchall()
            },
            "gate": admin.execute(
                "SELECT count(*) FROM cairn.instance_gate"
            ).fetchone(),
            "receipts": admin.execute(pg_restore._ACTIVATION_ROWS).fetchall(),
            "app_reads": admin.execute(
                "SELECT pg_catalog.has_table_privilege("
                "'cairn_app', 'cairn.realms', 'SELECT')"
            ).fetchone(),
        }


@pytest.mark.postgres
@pytest.mark.parametrize("version", [1, 2])
def test_pg_restore_migrates_an_earlier_versions_bundle_to_the_head(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    postgres_version_1_database: PostgresDatabase,
    postgres_empty_database: PostgresDatabase,
    version: int,
) -> None:
    """A bundle taken at version 1 or 2, restored by the release whose head
    is 3: loaded at its own version, the pending steps applied under the
    restore's lease, the head's grants applied, verified and activated. The
    restored store starts, and its own backup is a head bundle."""
    bundle, pins = _older_bundle(
        tmp_path, pytestconfig, monkeypatch, postgres_version_1_database, version
    )
    target = postgres_empty_database
    _play_release(monkeypatch, _write_release(tmp_path / "head", _PROBE_STEPS, pins))
    config, password = _restore_config(tmp_path, target)
    result = _finish_restore(config, bundle, password)
    state = _target_state(target)
    assert state["digest"] == pins[-1]
    assert state["history"] == ["baseline", "probe_create", "probe_drop"]
    assert state["tables"] == {"probe_two"}
    assert state["gate"] == (1,)
    assert state["receipts"] == [
        (
            str(result.run_id),
            bytes.fromhex(read_manifest(bundle)["members"][0]["sha256"]),
        )
    ]
    assert state["app_reads"] == (True,)
    server = ownership.open_owner(config)
    try:
        assert isinstance(server.acquire().store, postgres_store.PostgresStore)
    finally:
        server.release()
    lease_free(target)
    output = tmp_path / "backup-of-restore"
    after = create_pg_backup(
        config,
        output,
        backup_password_file=password.with_name("cairn_backup"),
        clock=lambda: NOW,
    )
    recorded = read_manifest(after.bundle_path)
    assert [row["name"] for row in recorded["migration_history"]] == state["history"]
    assert recorded["definition_digest"] == pins[-1]


@pytest.mark.postgres
def test_pg_restore_step_failure_after_the_load_leaves_the_bundles_version(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    postgres_version_1_database: PostgresDatabase,
    postgres_empty_database: PostgresDatabase,
) -> None:
    """The last step's result differs from its pin: the runner refuses, the
    post-load transaction rolls back whole, and restore reports
    ``post_load_failed`` (recovery ``restore_target_dirty``). The target
    holds the load at the bundle's version, with no gate, grant or receipt,
    and start-up refuses it as behind the release."""
    bundle, pins = _older_bundle(
        tmp_path, pytestconfig, monkeypatch, postgres_version_1_database, 1
    )
    target = postgres_empty_database
    wrong = [pins[0], "ef" * 32]
    _play_release(monkeypatch, _write_release(tmp_path / "head", _PROBE_STEPS, wrong))
    config, password = _restore_config(tmp_path, target)
    error = _finish_error(
        partial(_finish_restore, config, bundle, password), "post_load_failed"
    )
    assert getattr(error, "__notes__", []) == []
    assert (
        pg_restore.PgRestoreError("post_load_failed").code in cli._RESTORE_TARGET_LOADED
    )
    assert _target_state(target) == {
        "digest": load_pg_migration_set().digests[0],
        "history": ["baseline"],
        "tables": set(),
        "gate": (0,),
        "receipts": [],
        "app_reads": (False,),
    }
    _refuses_app_open(config, target, "catalogue_schema_behind")


@pytest.mark.postgres
@pytest.mark.parametrize("version", [1, 2, 3])
def test_the_packaged_release_restores_an_older_releases_bundle(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    postgres_empty_database: PostgresDatabase,
    version: int,
) -> None:
    """The upgrade's own path, with nothing synthetic but the older release:
    a store at version 1, whose caches hold rows, or at version 2 or 3, is
    refused by this release's backup until it is migrated. The bundle its own
    release took restores into this one at the head and activated, without the
    caches and with no text hash, and the restored store starts and gives a
    head bundle."""
    tools = postgres_tools(pytestconfig)
    use_container_runner(monkeypatch, tools.docker, tools.container, tmp_path)
    source: PostgresDatabase = request.getfixturevalue(
        f"postgres_version_{version}_database"
    )
    target = postgres_empty_database
    write, tables = {
        1: (pg_catalogue.write_version_1, _VERSION_1_TABLES),
        2: (pg_catalogue.write_version_2, _VERSION_2_TABLES),
        3: (pg_catalogue.write_version_3, _VERSION_3_TABLES),
    }[version]
    older = write(tmp_path / "older-release")
    initialise_instance(source.owner.login(), INSTANCE_ID, NOW, root=older)
    if version == 1:
        with pg_connect(source.conninfo()) as admin:
            admin.execute(
                "INSERT INTO cairn.projection_extraction_cache "
                "VALUES ('k', 'f', '{}', %s)",
                (TS,),
            )
            admin.execute(
                "INSERT INTO cairn.projection_embedding_cache VALUES ('k', '[]', %s)",
                (TS,),
            )
    source_config, password = _pg_backup_config(tmp_path, source)
    source_config = source_config.model_copy(update={"instance_id": INSTANCE_ID})
    with monkeypatch.context() as patch:
        # The custody that release wrote, without a digest.
        _play_release(patch, older, tables)
        patch.setattr(transactions, "commits_custody", lambda _: False)
        bootstrapped = bootstrap_realm(
            source_config,
            realm_id=REALM,
            label=REALM,
            clock=lambda: NOW,
            uuid_factory=uuid4,
            entropy=os.urandom,
        )
        _write_every_text(source_config, bootstrapped)
    lease_free(source)

    def back_up(config: CairnConfig, name: str, secret: Path) -> Path:
        return create_pg_backup(
            config, tmp_path / name, backup_password_file=secret, clock=lambda: NOW
        ).bundle_path

    with pytest.raises(PgBackupError) as caught:
        back_up(source_config, "refused", password)
    _assert_closed_pg_error(caught.value, "catalogue_schema_behind")
    with monkeypatch.context() as patch:
        _play_release(patch, older, tables)
        bundle = back_up(source_config, "older", password)
    packaged = load_pg_migration_set()
    recorded = read_manifest(bundle)
    assert len(recorded["migration_history"]) == version
    assert recorded["definition_digest"] == packaged.digests[version - 1]

    config, owner_password = _restore_config(tmp_path, target)
    result = _finish_restore(config, bundle, owner_password)
    state = _target_state(target)
    assert state["digest"] == packaged.definition_digest
    assert state["history"] == [m.name for m in packaged.migrations]
    assert state["receipts"] == [
        (str(result.run_id), bytes.fromhex(recorded["members"][0]["sha256"]))
    ]
    assert state["app_reads"] == (True,)
    with pg_connect(target.conninfo()) as admin:
        restored = admin.execute(
            "SELECT schemaname::text, tablename::text FROM pg_catalog.pg_tables "
            "WHERE schemaname IN ('cairn', 'cairn_index')"
        ).fetchall()
        assert admin.execute("SELECT * FROM cairn.text_hashes").fetchall() == []
    assert set(restored) == set(TARGET_TABLES)
    assert verify_catalogue(config).unbound_write_count > 0
    assert _start_and_count_checkpoints(config, target) == 1
    assert _start_and_count_checkpoints(config, target) == 1
    assert verify_catalogue(config).unbound_write_count == 0
    after = back_up(config, "head", owner_password.with_name("cairn_backup"))
    head = read_manifest(after)
    assert [row["version"] for row in head["migration_history"]] == [1, 2, 3, 4]
    assert head["definition_digest"] == packaged.definition_digest
