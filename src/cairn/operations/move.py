"""Move a stopped schema-13 SQLite catalogue and its Attic to PostgreSQL."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum, auto
from functools import partial
from hashlib import file_digest, sha256
from io import FileIO
from pathlib import Path
from threading import current_thread, main_thread
from time import monotonic
from typing import Any, Literal
from uuid import UUID, uuid4

from psycopg import Error as DriverError
from psycopg import errors
from yaml import YAMLError

from cairn import __version__
from cairn.catalogue import pg_migration
from cairn.catalogue.pg_definition import SCHEMAS, definition_digest
from cairn.catalogue.pg_lease import READ_GATE, LeaseHolder, require_holder
from cairn.catalogue.pg_migration import (
    EXTENSION_STATE,
    PgLogin,
    PgMigrationSet,
    sound_extension,
)
from cairn.catalogue.pg_privileges import (
    DATABASE,
    PgPrivilegeError,
    Privilege,
    _expected_object_grants,
    _lock_migrations,
    apply_privileges_held,
    check_memberships,
    check_object_privileges,
    effective_privileges,
    load_privilege_manifest,
)
from cairn.catalogue.pg_startup import (
    _EXTENSION,
    _PRESENT,
    EXTENSION,
    PgStartupError,
    conflicting_role_defaults,
    preflight,
)
from cairn.catalogue.postgres_store import PostgresStore
from cairn.catalogue.sqlite import canonical_timestamp
from cairn.catalogue.verification import VerificationError, verify_store
from cairn.legacy_sqlite import SourceError, open_schema13
from cairn.legacy_sqlite._retained_sqlite import DataDirectoryLease, restore_bundle
from cairn.legacy_sqlite.custody import verify_source_custody
from cairn.legacy_sqlite.schema13 import (
    SCHEMA_VERSION,
    Schema13,
    _scratch_directory,
)
from cairn.operations import move_load, pg_restore
from cairn.operations.backup import MANIFEST_FILENAME
from cairn.operations.pg_backup import _write_all
from cairn.operations.restore import RestoreError
from cairn.runtime.cli import _move_signals, _MoveCancellation, _MoveSignalOwnerRequired
from cairn.runtime.config import CairnConfig, ConfigError, StoreConfig
from cairn.runtime.lease import LeaseError
from cairn.runtime.logging import quiet_postgres_driver
from cairn.runtime.ownership import build_login, open_owner

type ReceiptFields = dict[str, object]
type Connection = pg_restore.Connection

_SOURCE_CODES = frozenset(
    {
        "attic_file_invalid",
        "attic_file_unavailable",
        "attic_integrity_failed",
        "attic_schema_invalid",
        "audit_chain_invalid",
        "audit_event_invalid",
        "audit_head_invalid",
        "audit_projection_invalid",
        "catalogue_identity_mismatch",
        "catalogue_schema_invalid",
        "catalogue_unavailable",
        "custody_attic_disabled",
        "custody_copies_disagree",
        "custody_outbox_duplicate",
        "custody_payload_invalid",
        "custody_payload_missing",
        "custody_payload_unexpected",
        "instance_mismatch",
        "migration_history_invalid",
        "packaged_migrations_invalid",
        "source_read_failed",
        "source_schema_invalid",
        "source_scratch_invalid",
        "source_scratch_unavailable",
        "source_scratch_write_failed",
        "source_table_unknown",
        "source_text_invalid",
    }
)
_BUNDLE_CODES = frozenset(
    {
        "attic_integrity_failed",
        "audit_boundary_mismatch",
        "audit_boundary_unreadable",
        "bundle_unreadable",
        "data_directory_not_empty",
        "data_directory_unavailable",
        "digest_mismatch",
        "install_failed",
        "instance_mismatch",
        "lease_release_failed",
        "manifest_invalid",
    }
)
_MOVE_CODES = frozenset(
    {
        "already_locked",
        "move_failed",
        "move_called_while_handling_error",
        "move_requires_signal_owner",
        "move_outcome_unknown",
        "move_interrupted",
        "move_receipt_failed",
        "move_receipt_unavailable",
        "move_receipt_in_checkout",
        "move_receipt_in_source",
        "postgres_store_required",
        "source_directory_changed",
        "source_required",
        "source_verification_failed",
    }
)
_CODES = (
    _SOURCE_CODES
    | _BUNDLE_CODES
    | _MOVE_CODES
    | move_load.CODES
    | pg_restore._RESTORE_CODES
)
_METADATA = "SELECT instance_id FROM cairn.catalogue_metadata"
# Only the settlement probe and the preflight use this query, in read-only
# transactions. Either schema by itself is enough to refuse the target.
_METADATA_PRESENT = (
    "SELECT pg_catalog.to_regclass('cairn.catalogue_metadata') IS NOT NULL"
)
_MOVE_APP_PREFIX = "cairn-move-"
_MOVE_APP_PATTERN = (
    rf"^{_MOVE_APP_PREFIX}(baseline|load|grants|activation)-[0-9a-f]{{32}}$"
)


# Parallels pg_restore._Receipt. A directory move has no archive digest,
# and a bundle move records the SQLite manifest's digest.
@dataclass(frozen=True, slots=True)
class _Receipt:
    run_id: UUID
    archive_sha256: str | None

    @property
    def row(self) -> tuple[str, bytes | None]:
        digest = self.archive_sha256
        return str(self.run_id), bytes.fromhex(digest) if digest is not None else None


class MoveError(Exception):
    """Only closed codes and allowlisted recovery data leave the move."""

    def __init__(
        self,
        code: str,
        *,
        recovery: str = "fix_and_retry",
        table: str = "",
        constraint: str = "",
        receipt: _Receipt | None = None,
        phase: str | None = None,
        transaction_id: str | None = None,
    ) -> None:
        self.code = code if type(code) is str and code in _CODES else "move_failed"
        self.recovery = recovery
        self.table = table
        self.constraint = constraint
        self.receipt = receipt
        self.phase = phase
        self.transaction_id = transaction_id
        super().__init__(self.code)


@dataclass(slots=True)
class _Progress:
    receipt: _Receipt
    cancellation: _MoveCancellation
    phase: str | None = None
    commits: dict[str, _MovePhase] = field(default_factory=dict)

    def refusal(self, error: BaseException) -> MoveError:
        return _phase_refusal(self, *_closed_failure(error))


def _phase_refusal(
    progress: _Progress, code: str, table: str = "", constraint: str = ""
) -> MoveError:
    active = (
        progress.commits.get(progress.phase) if progress.phase is not None else None
    )
    baseline = progress.commits.get("baseline")
    activation = progress.commits.get("activation")
    receipt = None
    xid = None
    if (
        active is not None
        and active.xid is not None
        and active.verdict is _Verdict.UNKNOWN
    ):
        code = (
            "activation_outcome_unknown"
            if progress.phase == "activation"
            else "move_outcome_unknown"
        )
        recovery = "owner_check_required"
        receipt, xid = progress.receipt, active.xid
    elif active is not None and active.checking_activation:
        recovery = "owner_check_required"
        receipt = progress.receipt
    elif (
        activation is not None
        and activation.verdict in {_Verdict.COMMITTED, _Verdict.CONFLICT}
    ) or code == "activation_receipt_conflict":
        if activation is not None and activation.verdict is _Verdict.CONFLICT:
            code = "activation_receipt_conflict"
        recovery = "preserve_target"
        receipt = progress.receipt
    elif baseline is not None and baseline.verdict is _Verdict.COMMITTED:
        recovery = "move_target_dirty"
    else:
        recovery = "fix_and_retry"
    return MoveError(
        code,
        table=table,
        constraint=constraint,
        recovery=recovery,
        receipt=receipt,
        phase=progress.phase,
        transaction_id=xid,
    )


# Parallels pg_migration.clear_error_frames, which leaves diagnostic fields
# intact. Only the move boundary clears payloads before detaching frames.
def _scrub_move_error(error: BaseException) -> None:
    slots = vars(BaseException)
    pending = [error]
    seen: set[int] = set()
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        pending.extend(
            link for link in (item.__cause__, item.__context__) if link is not None
        )
        if isinstance(item, BaseExceptionGroup):
            pending.extend(item.exceptions)
        if isinstance(item, DriverError):
            DriverError.__init__(item)
        elif isinstance(item, OSError):
            item.filename = item.filename2 = item.strerror = None
        elif isinstance(item, UnicodeDecodeError):
            item.object = b""
        elif isinstance(item, (UnicodeEncodeError, UnicodeTranslateError)):
            item.object = ""
        elif isinstance(item, SystemExit) and type(item.code) is not int:
            item.code = None
        if isinstance(item, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
            item.cmd = ()
            item.output = item.stderr = None
        elif isinstance(
            item, (json.JSONDecodeError, tomllib.TOMLDecodeError, YAMLError)
        ):
            vars(item).clear()
        slots["args"].__set__(item, ())
        vars(item).pop("__notes__", None)
    pg_migration.clear_error_frames(error)


def _closed_failure(error: BaseException) -> tuple[str, str, str]:
    code = "move_failed"
    if isinstance(error, move_load.MoveLoadError):
        safe = move_load.MoveLoadError(
            error.code, table=error.table, constraint=error.constraint
        )
        return safe.code, safe.table, safe.constraint
    if isinstance(error, (MoveError, pg_restore.PgRestoreError)):
        code = error.code
    elif isinstance(error, _MoveSignalOwnerRequired):
        code = "move_requires_signal_owner"
    elif isinstance(error, SourceError):
        code = (
            error.code if error.code in _SOURCE_CODES else "source_verification_failed"
        )
    elif isinstance(error, RestoreError):
        code = error.code if error.code in _BUNDLE_CODES else "bundle_unreadable"
    elif isinstance(
        error, (VerificationError, LeaseError, ConfigError, PgStartupError)
    ):
        code = pg_restore._refusal(error).args[0]
    elif isinstance(error, pg_migration.PgMigrationError):
        code = "packaged_migrations_invalid"
    elif isinstance(error, PgPrivilegeError):
        code = "target_privileges_invalid"
    elif isinstance(error, errors.LockNotAvailable):
        code = "catalogue_in_use"
    elif isinstance(error, DriverError):
        code = "data_unavailable"
    elif not isinstance(error, Exception):
        code = "move_interrupted"
    return code, "", ""


def move_store(
    config: CairnConfig,
    *,
    source_dir: Path | None,
    bundle: Path | None,
    owner_password_file: Path,
    receipt_dir: Path,
    show_receipt: Callable[[str], None],
    _cancellation: _MoveCancellation | None = None,
) -> None:
    """Run the move and emit the receipt fields before attempting activation."""
    progress = None
    cancellation = _cancellation
    with ExitStack() as handlers:
        try:
            if sys.exception() is not None:
                refusal = MoveError("move_called_while_handling_error")
            elif current_thread() is not main_thread():
                refusal = MoveError("move_requires_signal_owner")
            else:
                try:
                    if cancellation is None:
                        cancellation = handlers.enter_context(_move_signals())
                    if receipt_dir.name:
                        try:
                            # Bind the relative name without resolving symlinks.
                            receipt_dir = receipt_dir.absolute()
                        except OSError as error:
                            raise MoveError("move_receipt_unavailable") from error
                    progress = _Progress(_Receipt(uuid4(), None), cancellation)
                    with (
                        pg_migration.discard_restore_driver_errors(),
                        quiet_postgres_driver(include_workers=True),
                    ):
                        _move(
                            config,
                            source_dir,
                            bundle,
                            owner_password_file,
                            receipt_dir,
                            show_receipt,
                            progress,
                        )
                    return
                except BaseException as error:
                    try:
                        refusal = (
                            MoveError(_closed_failure(error)[0])
                            if progress is None
                            else progress.refusal(error)
                        )
                    except BaseException as secondary:
                        _scrub_move_error(secondary)
                        refusal = (
                            MoveError("move_interrupted")
                            if progress is None
                            else _phase_refusal(progress, "move_interrupted")
                        )
                    finally:
                        _scrub_move_error(error)
        finally:
            del (
                config,
                source_dir,
                bundle,
                owner_password_file,
                receipt_dir,
                show_receipt,
            )
            del _cancellation, progress, cancellation, handlers
        try:
            raise refusal from None
        except MoveError:
            refusal.__context__ = None
            raise


def _take_source_lease(
    cleanup: ExitStack, data: Path, instance: UUID, checkpoint: Callable[[], None]
) -> None:
    checkpoint()
    lease = DataDirectoryLease(data, instance)
    cleanup.callback(lease.release)
    try:
        lease.acquire()
    except LeaseError as error:
        if error.code == "already_locked":
            raise MoveError("already_locked") from error
        raise


def _directory_identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _check_source_pin(path: Path, physical: Path, identity: tuple[int, int]) -> None:
    try:
        if all(
            _directory_identity(item.stat(follow_symlinks=False)) == identity
            for item in (path, physical)
        ):
            return
    except OSError as error:
        _scrub_move_error(error)
    raise MoveError("source_directory_changed")


def _move(
    config: CairnConfig,
    source_dir: Path | None,
    bundle: Path | None,
    owner_password_file: Path,
    receipt_dir: Path,
    show_receipt: Callable[[str], None],
    progress: _Progress,
) -> None:
    if config.store is None:
        raise MoveError("postgres_store_required")
    if (source_dir is None) == (bundle is None):
        raise MoveError("source_required")
    started = monotonic()
    checkpoint = progress.cancellation.checkpoint
    checkpoint()
    with ExitStack() as cleanup:
        source_identity = None
        if source_dir is not None:
            try:
                pin = os.open(
                    source_dir,
                    _DIRECTORY_FLAGS,
                )
                cleanup.callback(os.close, pin)
                source_identity = _directory_identity(os.fstat(pin))
                input_path = source_dir.resolve(strict=True)
            except OSError as error:
                raise MoveError("data_unavailable") from error
            _check_source_pin(source_dir, input_path, source_identity)
            _take_source_lease(cleanup, input_path, config.instance_id, checkpoint)
            checkpoint()
            _check_source_pin(source_dir, input_path, source_identity)
        else:
            assert bundle is not None
            input_path = Path(os.path.realpath(bundle))
            if not input_path.is_dir():
                raise MoveError("bundle_unreadable")
        destination = cleanup.enter_context(
            _receipt_destination(receipt_dir, input_path, source_identity)
        )
        checkpoint()
        scratch_parent = None
        if source_dir is None:
            scratch = Path(cleanup.enter_context(_scratch_directory(input_path, None)))
            progress.receipt = replace(
                progress.receipt,
                archive_sha256=_restore_source(config, input_path, scratch, checkpoint),
            )
            input_path, scratch_parent = scratch, scratch.parent
            _take_source_lease(cleanup, input_path, config.instance_id, checkpoint)
        checkpoint()
        if source_dir is not None:
            assert source_identity is not None
            _check_source_pin(source_dir, input_path, source_identity)
        source = cleanup.enter_context(
            open_schema13(input_path, scratch_parent=scratch_parent)
        )
        checkpoint()
        if source_dir is not None:
            assert source_identity is not None
            _check_source_pin(source_dir, input_path, source_identity)
        verify_source_custody(
            source, config.instance_id, attic_enabled=config.attic.enabled
        )
        checkpoint()
        durations = {"source": monotonic() - started}

        baseline = pg_migration.load_pg_migration_set()
        owner, app = _logins(config.store, owner_password_file, baseline)
        instance = str(config.instance_id)
        checkpoint()
        version = _target_preflight(owner, app, baseline, instance)
        durations["preflight"] = monotonic() - started - durations["source"]
        load = _load_target(owner, source, instance, progress, durations)

        verifying = monotonic()
        progress.phase = "verification"
        checkpoint()
        _require_seeded_gate(app)
        checkpoint()
        gate, pending = _verify_target(config, app, load.audit_heads)
        checkpoint()
        if gate[0] != 1 or pending:
            raise MoveError("verification_superseded")
        _activation_preflight(app, baseline, config.instance_id)
        checkpoint()
        durations["verification"] = monotonic() - verifying
        fields = _receipt_fields(
            source, load, progress.receipt, instance, version, durations
        )
        document = json.dumps(fields, sort_keys=True)
        progress.phase = "activation"
        checkpoint()
        outcome = _MovePhase("activation_failed")
        with pg_restore._owner_lease(owner, progress.receipt.run_id) as activation:
            show_receipt(document)
            _commit(
                owner,
                progress,
                "activation",
                "activation_failed",
                partial(
                    _write_verified_activation,
                    baseline,
                    gate,
                    progress.receipt,
                    load.audit_heads,
                    holder=activation.holder,
                    move_phase=outcome,
                ),
                outcome=outcome,
            )
        progress.phase = "receipt"
        try:
            path = receipt_dir / f"move-{progress.receipt.run_id}.json"
            with _publish_receipt(destination, progress.receipt.run_id, document) as fd:
                requested = path.stat(follow_symlinks=False)
                if _directory_identity(requested) != _directory_identity(os.fstat(fd)):
                    raise MoveError("move_receipt_failed")
        except OSError as error:
            raise MoveError("move_receipt_failed") from error


def _restore_source(
    config: CairnConfig, bundle: Path, scratch: Path, checkpoint: Callable[[], None]
) -> str:
    sqlite = CairnConfig(
        schema_version=config.schema_version,
        instance_id=config.instance_id,
        mode=config.mode,
        http=config.http,
        attic=config.attic,
        paths=config.paths.model_copy(update={"data": scratch}),
    )

    def manifest_digest() -> str:
        try:
            with pg_restore._open_regular(bundle / MANIFEST_FILENAME) as manifest:
                return file_digest(manifest, "sha256").hexdigest()
        except OSError as error:
            raise MoveError("bundle_unreadable") from error

    digest = manifest_digest()
    checkpoint()
    restore_bundle(sqlite, bundle)
    checkpoint()
    if manifest_digest() != digest:
        raise MoveError("digest_mismatch")
    return digest


def _require_seeded_gate(app: PgLogin) -> None:
    # Ownership publishes inside acquire(). This sample catches earlier
    # publication. The returned generation catches a later publication,
    # but by then acquire() has already advanced the gate.
    with pg_restore._control(app) as connection:
        if connection.execute(READ_GATE).fetchall() != [(0, None)]:
            raise MoveError("verification_superseded")


# Parallels pg_restore._verify_loaded. Move compares the loaded audit digest
# against the verifier's rows, while restore has a PostgreSQL bundle manifest.
def _verify_target(
    config: CairnConfig, app: PgLogin, expected: move_load.AuditHeads
) -> tuple[tuple[int, str], int]:
    def check_heads(rows: list[Any]) -> None:
        # Parallels move_load._audit_heads, which queries a connection rather
        # than accepting the verifier's rows.
        digest = sha256()
        for kind, identity, sequence, last in rows:
            digest.update(
                json.dumps(
                    [kind, identity, sequence, bytes(last).hex()], separators=(",", ":")
                ).encode()
                + b"\n"
            )
        if (
            move_load.AuditHeads(
                len(rows), sum(row[2] for row in rows), digest.hexdigest()
            )
            != expected
        ):
            raise VerificationError("audit_boundary_mismatch")

    owner = open_owner(
        config,
        login=app,
        hostaddr=dict(app.parameters)["hostaddr"],
        allow_unactivated=True,
    )
    try:
        owned = owner.acquire()
        assert isinstance(owned.store, PostgresStore)
        report = verify_store(
            owned.store, config.instance_id, check_audit_heads=check_heads
        )
        generation = owned.postgres_generation
        assert generation is not None
        return generation, report.projection_outbox_depth
    except LeaseError as error:
        if error.code == "already_locked":
            raise MoveError("catalogue_in_use") from error
        raise
    finally:
        owner.release()


# Parallels the preflight in pg_restore._activate. Move does this before
# entering its separate activation lease and preparing the receipt.
def _activation_preflight(
    app: PgLogin, baseline: PgMigrationSet, instance_id: UUID
) -> None:
    if preflight(app, baseline.roles, allow_unactivated=True) != str(instance_id):
        raise pg_restore.PgRestoreError("instance_mismatch")


# Parallels pg_restore._target_preflight. A SQLite move has no PostgreSQL
# manifest or pg_dump/pg_restore dependency and reports a foreign instance.
def _target_preflight(
    owner: PgLogin, app: PgLogin, baseline: PgMigrationSet, instance: str
) -> int:
    roles = baseline.roles
    with pg_restore._control(owner) as control:
        version = control.info.server_version
        if version // 10000 != 17:
            raise pg_restore.PgRestoreError("postgres_version_unsupported")
        pg_restore._check_control(control, roles.owner)
        _require_empty_target(instance, control)
        pg_restore._check_provisioning(control, roles.owner, roles.app, roles.backup)
        extension = control.execute(EXTENSION_STATE, {"app": roles.app}).fetchall()
        usage = control.execute(
            _EXTENSION,
            {
                "owner": roles.owner,
                "app": roles.app,
                "backup": roles.backup,
                "extension": EXTENSION,
            },
        ).fetchall()
        if sound_extension(extension) is None or usage != [(True, True, True)]:
            raise pg_restore.PgRestoreError("store_extension_invalid")
    with pg_restore._control(app) as control:
        pg_restore._check_control(control, roles.app)
    return version


# Parallels pg_restore._logins. Move uses a fixed owner lock timeout and
# neither needs an archive lease identity nor the restore tool environment.
def _logins(
    store: StoreConfig,
    password_file: Path,
    baseline: PgMigrationSet,
) -> tuple[PgLogin, PgLogin]:
    owner = build_login(
        store.model_copy(
            update={"user": baseline.roles.owner, "password_file": password_file}
        )
    )
    options = dict(owner.parameters)
    options["options"] = (
        f"{options.get('options', '')} -c lock_timeout={pg_migration.LOCK_TIMEOUT}".lstrip()
    )
    owner = replace(owner, parameters=tuple(options.items()))
    app = build_login(store, hostaddr=options["hostaddr"])
    return owner, app


def _schema_count(connection: Connection) -> object:
    return connection.execute(_PRESENT, {"schemas": list(SCHEMAS)}).fetchone()


# Parallels pg_restore._require_empty and distinguishes an existing foreign instance.
def _require_empty_target(instance: str, connection: Connection) -> None:
    if _schema_count(connection) == (0,):
        return
    try:
        if connection.execute(_METADATA_PRESENT).fetchone() == (True,):
            rows = connection.execute(_METADATA).fetchall()
            if len(rows) == 1 and rows != [(instance,)]:
                raise MoveError("instance_mismatch")
    except (
        errors.UndefinedColumn,
        errors.UndefinedTable,
        errors.InsufficientPrivilege,
    ) as error:
        _scrub_move_error(error)
    raise MoveError("target_not_empty")


def _check_baseline_state(connection: Connection, committed: bool) -> bool:
    if not committed:
        return _schema_count(connection) == (0,)
    return _check_loaded_state(None, connection, False)


def _check_loaded_state(
    instance: str | None, connection: Connection, committed: bool
) -> bool:
    return (
        _schema_count(connection) == (2,)
        and connection.execute(_METADATA).fetchall()
        == ([(instance,)] if committed else [])
        and connection.execute(READ_GATE).fetchall() == [(0, None)]
        and not connection.execute(pg_restore._ACTIVATION_ROWS).fetchall()
    )


# Parallels pg_restore._load_active. The same owner activity query also
# recognises move writers, whose application names include the write phase.
def _load_active(control: Connection) -> bool:
    pattern = f"{pg_restore._LOAD_APP_PATTERN}|{_MOVE_APP_PATTERN}"
    return control.execute(pg_restore._LOAD_ACTIVE, (pattern,)).fetchone() != (False,)


def _load_target(
    owner: PgLogin,
    source: Schema13,
    instance: str,
    progress: _Progress,
    durations: dict[str, float],
) -> move_load.MoveLoadResult:
    loaded: move_load.MoveLoadResult | None = None

    def load(holder: LeaseHolder, connection: Connection) -> None:
        nonlocal loaded
        loaded = move_load.load_source(connection, holder, source)

    before_grants: dict[str, frozenset[Privilege]]

    def grant(holder: LeaseHolder, connection: Connection) -> None:
        nonlocal before_grants
        require_holder(connection, holder)
        before_grants = _effective_object_grants(
            connection, load_privilege_manifest().roles
        )
        apply_privileges_held(connection, holder)
        require_holder(connection, holder)

    def inspect_grants(connection: Connection, committed: bool) -> bool:
        return _check_grant_state(instance, connection, committed, before_grants)

    progress.cancellation.checkpoint()
    with pg_restore._owner_lease(owner, progress.receipt.run_id) as lease:
        progress.cancellation.checkpoint()
        with pg_restore._control(owner) as control:
            if _load_active(control):
                raise pg_restore.PgRestoreError("load_outcome_unknown")
            _require_empty_target(instance, control)
        lease.check()
        holder = lease.holder
        phases: tuple[
            tuple[
                str,
                str,
                Callable[[Connection], None],
                Callable[[Connection, bool], bool],
            ],
            ...,
        ] = (
            (
                "baseline",
                "baseline_failed",
                partial(move_load.create_baseline, holder=holder),
                _check_baseline_state,
            ),
            (
                "load",
                "load_failed",
                partial(load, holder),
                partial(_check_loaded_state, instance),
            ),
            (
                "grants",
                "target_privileges_invalid",
                partial(grant, holder),
                inspect_grants,
            ),
        )
        for phase, failure, change, inspect in phases:
            started = monotonic()
            _commit(owner, progress, phase, failure, change, inspect)
            durations[phase] = monotonic() - started
        lease.check()
    assert loaded is not None
    return loaded


def _effective_object_grants(
    connection: Connection, roles: Iterable[str]
) -> dict[str, frozenset[Privilege]]:
    return {
        role: frozenset(
            grant
            for grant in effective_privileges(connection, role)
            if grant[0] != DATABASE
        )
        for role in sorted(roles)
    }


def _check_grant_state(
    instance: str,
    connection: Connection,
    committed: bool,
    before: dict[str, frozenset[Privilege]],
) -> bool:
    if not _check_loaded_state(instance, connection, True):
        return False
    manifest = load_privilege_manifest()
    check_memberships(connection, (manifest.owner, manifest.app, manifest.backup))
    if committed:
        check_object_privileges(connection, manifest)
        return True
    # A well-formed inventory must describe the loaded objects. A difference
    # from the post-grants manifest alone proves nothing about this state.
    _expected_object_grants(connection, manifest)
    return _effective_object_grants(connection, manifest.roles) == before


def _commit(
    owner: PgLogin,
    progress: _Progress,
    phase: str,
    failed: str,
    change: Callable[[Connection], None],
    check_state: Callable[[Connection, bool], bool] | None = None,
    *,
    outcome: _MovePhase | None = None,
) -> None:
    progress.phase = phase
    progress.cancellation.checkpoint()
    if outcome is None:
        outcome = _MovePhase(failed)
    progress.commits[phase] = outcome
    try:
        _commit_move_phase(
            owner,
            f"{_MOVE_APP_PREFIX}{phase}-{progress.receipt.run_id.hex}",
            change,
            outcome,
            check_state=check_state,
            receipt=progress.receipt if phase == "activation" else None,
            checkpoint=progress.cancellation.checkpoint,
        )
    except LeaseError as error:
        raise MoveError("lease_not_held") from error


class _Verdict(Enum):
    UNKNOWN = auto()
    COMMITTED = auto()
    ABORTED = auto()
    CONFLICT = auto()


@dataclass(slots=True)
class _MovePhase:
    failed: str
    xid: str | None = None
    verdict: _Verdict = _Verdict.UNKNOWN
    checking_activation: bool = False

    def record(self, outcome: bool | Literal["conflict"] | None) -> None:
        self.verdict = {
            True: _Verdict.COMMITTED,
            False: _Verdict.ABORTED,
            "conflict": _Verdict.CONFLICT,
            None: _Verdict.UNKNOWN,
        }[outcome]


# Parallels pg_restore._commit_phase and _recover_commit. Move owns the
# phase verdict and checkpoints without restore’s raising SIGINT scope.
def _commit_move_phase(
    owner: PgLogin,
    name: str,
    change: Callable[[Connection], None],
    phase: _MovePhase,
    *,
    receipt: _Receipt | None,
    check_state: Callable[[Connection, bool], bool] | None,
    checkpoint: Callable[[], None],
) -> None:
    try:
        _write_move_transaction(owner, name, change, phase, checkpoint)
    except BaseException as error:
        if phase.xid is None:
            if isinstance(error, errors.LockNotAvailable):
                raise pg_restore.PgRestoreError("catalogue_in_use") from error
            if isinstance(error, (OSError, DriverError)):
                raise MoveError(phase.failed) from error
            raise
        if phase.verdict is not _Verdict.UNKNOWN:
            raise
        _scrub_move_error(error)
        if pg_restore._is_interrupt(error):
            _probe_move_phase(owner, phase, receipt, check_state)
            raise
    if phase.verdict is _Verdict.UNKNOWN:
        _probe_move_phase(owner, phase, receipt, check_state)
    if phase.verdict is _Verdict.ABORTED:
        raise MoveError(phase.failed)
    if phase.verdict is _Verdict.CONFLICT:
        raise pg_restore.PgRestoreError("activation_receipt_conflict")
    if phase.verdict is _Verdict.UNKNOWN:
        raise MoveError(
            "move_outcome_unknown" if receipt is None else "activation_outcome_unknown"
        )


# Parallels pg_restore._write_owner_transaction for flag-only cancellation
# and a typed phase verdict recorded before close.
def _write_move_transaction(
    owner: PgLogin,
    name: str,
    change: Callable[[Connection], None],
    phase: _MovePhase,
    checkpoint: Callable[[], None],
) -> None:
    raw = pg_restore._RestoreConnection.connect(
        **(owner.keywords() | {"application_name": name}), autocommit=True
    )
    try:
        raw.execute("BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE")
        pg_migration.pin_migration_transaction(raw, pg_migration.MIGRATION_WRITE_PINS)
        if raw.execute("SHOW session_replication_role").fetchone() != ("origin",):
            raise MoveError("target_state_invalid")
        change(raw)
        row = raw.execute(pg_restore._WRITER_XID).fetchone()
        if row is None or not isinstance(row[0], str):
            raise pg_restore.PgRestoreError("data_unavailable")
        xid = row[0]
        if not (xid.isascii() and xid.isdigit()):
            raise pg_restore.PgRestoreError("data_unavailable")
        checkpoint()
        raw.deadline = monotonic() + pg_restore._COMMIT_TIMEOUT_S
        phase.xid = xid
        try:
            status = raw.execute("COMMIT").statusmessage
        except DriverError as error:
            if pg_migration._commit_error(raw, error).code == "migration_failed":
                phase.record(False)
                raise MoveError(phase.failed) from error
            raise
        if status == "COMMIT":
            phase.record(True)
        elif status == "ROLLBACK":
            phase.record(False)
            raise MoveError(phase.failed)
    finally:
        # The connection is private. Closing it rolls back an unsent COMMIT
        # without any ROLLBACK round trip. A sent COMMIT is settled separately.
        active = sys.exception()
        try:
            raw.close()
        except BaseException as error:
            if active is None:
                raise
            _scrub_move_error(error)


# Parallels the probe handling in pg_restore._recover_commit for a move phase.
def _probe_move_phase(
    owner: PgLogin,
    phase: _MovePhase,
    receipt: _Receipt | None,
    check_state: Callable[[Connection, bool], bool] | None,
) -> None:
    assert phase.xid is not None
    try:
        with _settle_phase(
            owner, phase.xid, receipt, check_state=check_state
        ) as outcome:
            phase.record(outcome)
    except BaseException as error:
        _scrub_move_error(error)
        if phase.verdict is not _Verdict.UNKNOWN or pg_restore._is_interrupt(error):
            raise


# Parallels pg_restore._settle_phase. Move must check baseline, load and
# grants state as well as a possibly NULL activation digest.
@contextmanager
def _settle_phase(
    owner: PgLogin,
    xid: str,
    receipt: _Receipt | None,
    *,
    check_state: Callable[[Connection, bool], bool] | None = None,
) -> Iterator[bool | Literal["conflict"] | None]:
    """Yield the verdict before closing the probe connection."""
    with pg_restore._control(owner, settlement=True) as control:
        pg_restore._check_control(control, owner.user)
        status = control.execute(pg_restore._XACT_STATUS, (xid,)).fetchone()
        outcome: bool | Literal["conflict"] | None = None
        if status in {("committed",), ("aborted",)}:
            committed = status == ("committed",)
            if receipt is None:
                # A synchronous standby wait can hide committed changes, so the next
                # tenure can fail with data_unavailable.
                if check_state is not None and check_state(control, committed):
                    outcome = committed
            else:
                rows = control.execute(pg_restore._ACTIVATION_ROWS).fetchall()
                expected = receipt.row
                if rows and rows != [expected]:
                    outcome = "conflict"
                elif committed == bool(rows):
                    outcome = committed
        yield outcome


# Parallels pg_restore._write_activation. Move verifies an already held
# lease and binds the typed phase to the receipt check and insertion.
def _write_verified_activation(
    baseline: PgMigrationSet,
    verified_gate: tuple[int, str],
    receipt: _Receipt,
    expected_heads: move_load.AuditHeads,
    raw: Connection,
    *,
    holder: LeaseHolder,
    move_phase: _MovePhase,
) -> None:
    def conflict() -> pg_restore.PgRestoreError:
        move_phase.record("conflict")
        move_phase.checking_activation = False
        return pg_restore.PgRestoreError("activation_receipt_conflict")

    require_holder(raw, holder)
    roles = baseline.roles
    pg_restore._check_control(raw, roles.owner)
    try:
        _lock_migrations(raw)
    except PgPrivilegeError as error:
        raise pg_restore.PgRestoreError("target_privileges_invalid") from error
    pg_restore._guard_relations(raw, roles.owner)
    if raw.execute(READ_GATE + " FOR UPDATE").fetchall() != [verified_gate]:
        raise pg_restore.PgRestoreError("verification_superseded")
    pg_restore._require_dedicated_target(raw, holder[0])
    # Keep receipt writers and changes to the verified rows out until COMMIT.
    move_phase.checking_activation = True
    raw.execute("LOCK TABLE cairn.store_activation IN SHARE ROW EXCLUSIVE MODE")
    if raw.execute(pg_restore._ACTIVATION_ROWS).fetchall():
        raise conflict()
    move_phase.checking_activation = False
    raw.execute("LOCK TABLE cairn.audit_heads, cairn.projection_outbox IN SHARE MODE")
    if raw.execute("SELECT count(*) FROM cairn.projection_outbox").fetchone() != (0,):
        raise pg_restore.PgRestoreError("verification_superseded")
    if move_load._audit_heads(raw) != expected_heads:
        raise pg_restore.PgRestoreError("audit_boundary_mismatch")
    # Restore detects what it can see in this inventory and the session checks.
    # The operator must freeze the target until activation commits, including
    # role membership and privilege changes issued from any database in the cluster.
    if definition_digest(raw) != baseline.definition_digest:
        raise pg_restore.PgRestoreError("catalogue_definition_mismatch")
    pg_restore._check_provisioning(raw, roles.owner, roles.app, roles.backup)
    if conflicting_role_defaults(raw, roles.app):
        raise pg_restore.PgRestoreError("store_role_defaults")
    try:
        check_object_privileges(raw, load_privilege_manifest())
    except PgPrivilegeError as error:
        raise pg_restore.PgRestoreError("target_privileges_invalid") from error
    expected = receipt.row
    inserted = raw.execute(
        "INSERT INTO cairn.store_activation "
        "(singleton, run_id, archive_sha256, created_at) VALUES (1, %s, %s, %s) "
        "RETURNING run_id, archive_sha256",
        (*expected, canonical_timestamp(datetime.now(UTC))),
    ).fetchall()
    if inserted != [expected]:
        if inserted:
            raise conflict()
        raise pg_restore.PgRestoreError("activation_failed")
    if raw.execute(pg_restore._ACTIVATION_ROWS).fetchall() != [expected]:
        raise conflict()
    pg_restore._require_dedicated_target(raw, holder[0])
    require_holder(raw, holder)


def _receipt_fields(
    source: Schema13,
    load: move_load.MoveLoadResult,
    receipt: _Receipt,
    instance: str,
    version: int,
    durations: dict[str, float],
) -> ReceiptFields:
    commit, dirty = _checkout_commit()
    return {
        "operation": "move",
        "run_id": str(receipt.run_id),
        "archive_sha256": receipt.archive_sha256,
        "instance_id": instance,
        "source_schema_version": SCHEMA_VERSION,
        "sqlite_history": [
            {"version": v, "name": n, "sql_sha256": digest.hex(), "applied_at": at}
            for v, n, digest, at in source.history
        ],
        "tables": {table: asdict(digest) for table, digest in load.tables.items()},
        "audit_heads": asdict(load.audit_heads) | {"heads_equal": True},
        "facts_owed": load.tables["facts"].row_count,
        "facts_queued": 0,
        "duration_seconds": durations,
        "cairn_version": __version__,
        "cairn_commit": commit,
        "cairn_checkout_dirty": dirty,
        "postgres_version_num": version,
        "pgvector_version": pg_migration.EXTENSION_VERSION,
        "codes": [],
    }


def _checkout_commit() -> tuple[str | None, bool | None]:
    try:
        return _read_checkout_commit()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        _scrub_move_error(error)
        return None, None


def _read_checkout_commit() -> tuple[str | None, bool | None]:
    package = Path(os.path.realpath(__file__)).parents[1]

    def git(directory: Path, *args: str) -> bytes:
        return subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "--no-replace-objects",
                "-c",
                "core.fsmonitor=false",
                "-C",
                os.fspath(directory),
                *args,
            ],
            env={
                key: value
                for key, value in os.environ.items()
                if not key.startswith("GIT_")
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=2,
        ).stdout

    root = Path(
        os.fsdecode(git(package, "rev-parse", "--show-toplevel").removesuffix(b"\n"))
    )
    if not (root / "src" / "cairn").samefile(package):
        return None, None
    with pg_restore._open_regular(root / "pyproject.toml") as metadata:
        project = tomllib.load(metadata).get("project")
    if not isinstance(project, dict) or project.get("name") != "drystane-cairn":
        return None, None
    git(
        root,
        "ls-files",
        "--error-unmatch",
        "--",
        "pyproject.toml",
        "src/cairn/__init__.py",
    )
    commit = git(root, "rev-parse", "--verify", "HEAD^{commit}").strip()
    if re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", commit) is None:
        return None, None
    dirty = bool(
        git(
            root,
            "status",
            "--porcelain=v1",
            "--untracked-files=normal",
            "--ignore-submodules=none",
        )
    )
    return commit.decode("ascii"), dirty


_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _check_receipt_ancestry(directory: int, source: tuple[int, int]) -> None:
    fd = os.dup(directory)
    try:
        while True:
            identity = _directory_identity(os.fstat(fd))
            if identity == source:
                raise MoveError("move_receipt_in_source")
            for marker in (".git", ".git/HEAD"):
                try:
                    info = os.stat(marker, dir_fd=fd)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    raise MoveError("move_receipt_in_checkout")
            parent = os.open("..", _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = parent
            if _directory_identity(os.fstat(fd)) == identity:
                break
    finally:
        os.close(fd)


@contextmanager
def _receipt_destination(
    path: Path, source: Path, source_identity: tuple[int, int] | None = None
) -> Iterator[int]:
    # Bind ancestry validation and creation to the same parent. A pathname
    # replacement cannot redirect the mkdir or the eventual receipt write.
    with ExitStack() as cleanup:
        try:
            if path.is_symlink() or not path.name:
                raise MoveError("move_receipt_unavailable")
            if source_identity is None:
                source_identity = _directory_identity(source.stat())
            parent = os.open(path.parent.resolve(strict=True), _DIRECTORY_FLAGS)
            cleanup.callback(os.close, parent)
            _check_receipt_ancestry(parent, source_identity)
            with suppress(FileExistsError):
                os.mkdir(path.name, 0o700, dir_fd=parent)
            fd = os.open(path.name, _DIRECTORY_FLAGS, dir_fd=parent)
            cleanup.callback(os.close, fd)
            _check_receipt_ancestry(fd, source_identity)
            info = os.fstat(fd)
            if stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid():
                raise MoveError("move_receipt_unavailable")
            os.fsync(parent)
            with ExitStack() as scratch, _receipt_scratch(fd, scratch):
                pass
        except OSError as error:
            raise MoveError("move_receipt_unavailable") from error
        yield fd


@contextmanager
def _receipt_scratch(
    directory: int, cleanup: ExitStack
) -> Iterator[tuple[str, FileIO]]:
    name = f".cairn-move-{uuid4().hex}.tmp"
    fd = os.open(
        name,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC,
        0o600,
        dir_fd=directory,
    )
    try:
        output = cleanup.enter_context(FileIO(fd, "w"))
        os.fchmod(fd, 0o600)
        yield name, output
    finally:
        os.unlink(name, dir_fd=directory)


@contextmanager
def _publish_receipt(directory: int, run_id: UUID, document: str) -> Iterator[int]:
    with ExitStack() as cleanup:
        with _receipt_scratch(directory, cleanup) as (name, output):
            _write_all(output, (document + "\n").encode("utf-8"))
            os.fsync(output.fileno())
            os.link(
                name, f"move-{run_id}.json", src_dir_fd=directory, dst_dir_fd=directory
            )
        os.fsync(directory)
        yield output.fileno()
