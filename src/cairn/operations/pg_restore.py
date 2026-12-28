"""Load, verify and activate an attested PostgreSQL v2 bundle.

The load-only test entry stops before grants or activation. The full
restore keeps the load's owner lease through grants and gate seeding,
verifies under the application role, then activates as the owner.

The 256 MiB restore manifest limit can exclude stores with more than one
million realm heads.

A lost load reply with both schemas present gives load_outcome_unknown
after settlement. Only an acknowledged load enters post-load verification.
A matching owner session blocks retries with load_outcome_unknown, so check
pg_stat_activity for a cairn-restore- session on the target database.

A bundle records its schema version as its migration history, which must be
a prefix of this release's packaged history, and its definition digest,
which must be that version's pin; a later or unknown version is
bundle_incompatible. The archive's tables are checked against that
version's table set. A bundle behind the head is loaded at its own version,
and the pending steps run in the post-load owner transaction, after the
loaded state is checked and the gate seeded, before the grants: one commit,
settled like any other, holds the steps, the grants and the gate together.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import stat
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from io import FileIO
from pathlib import Path
from tempfile import TemporaryFile, mkdtemp
from threading import current_thread, main_thread
from time import monotonic, sleep
from typing import Any, Literal, cast, get_args
from uuid import UUID, uuid4

import psycopg
from psycopg import sql, waiting
from psycopg.abc import PQGen

from cairn.catalogue import pg_migration
from cairn.catalogue.errors import CatalogueStorageError
from cairn.catalogue.pg_definition import SCHEMAS, definition_digest
from cairn.catalogue.pg_lease import (
    READ_GATE,
    LeaseHolder,
    PostgresLease,
    require_holder,
)
from cairn.catalogue.pg_migration import (
    _CATALOGUE_FORMAT,
    EXTENSION_STATE,
    EXTENSION_VERSION,
    MIGRATION_WRITE_PINS,
    WRITE_TRANSACTION_TIMEOUT_MIN,
    PgLogin,
    PgMigrationError,
    PgMigrationSet,
    apply_steps_held,
    clear_error_frames,
    discard_restore_driver_errors,
    first_foreign_access_method,
    first_not_owned,
    load_pg_migration_set,
    pin_migration_transaction,
    sound_extension,
)
from cairn.catalogue.pg_privileges import (
    DATABASE_PRIVILEGES,
    PUBLIC,
    ROLE_COLUMNS,
    PgPrivilegeError,
    _lock_migrations,
    apply_privileges_held,
    check_memberships,
    check_object_privileges,
    load_privilege_manifest,
)
from cairn.catalogue.pg_startup import (
    _DEFAULT_PRIVILEGES,
    _EXTENSION,
    _PRESENT,
    EXTENSION,
    PgStartupCode,
    PgStartupError,
    conflicting_role_defaults,
    preflight,
)
from cairn.catalogue.pg_startup import (
    CODES as STARTUP_CODES,
)
from cairn.catalogue.postgres_store import DEFAULT_TIMEOUT_MS
from cairn.catalogue.postgres_verifier import STORE_MARKER
from cairn.catalogue.timestamps import canonical_timestamp, parse_timestamp
from cairn.catalogue.verification import (
    UnreadableTextError,
    UnreadableTexts,
    VerificationError,
    verify_store,
)
from cairn.operations import pg_tools
from cairn.operations.backup_common import (
    MANIFEST_FILENAME,
    AuditChainHead,
    BundleMember,
)
from cairn.operations.pg_backup import (
    ARCHIVE_NAME,
    PG_BACKUP_SCHEMA_VERSION,
    MigrationHistory,
    PgBackupError,
    _audit_boundary,
    _audit_heads,
    _check_archive,
    _write_all,
)
from cairn.operations.pg_tables import TargetTable, tables_at
from cairn.operations.restore_common import (
    RestoreError,
    _hex_digest,
    _validated_boundary,
)
from cairn.runtime.config import CairnConfig, ConfigError, StoreConfig
from cairn.runtime.lease import LeaseError
from cairn.runtime.logging import quiet_postgres_driver
from cairn.runtime.ownership import (
    LOGIN_CONNECT_TIMEOUT_S,
    PackagingError,
    build_login,
    open_owner,
)

_CHUNK_SIZE = 1 << 20
# With the packaged migration history, the measured fixed overhead was 948
# bytes. A realm head takes up to 260 bytes at 19 sequence digits, so 256 MiB
# admits just over one million realm heads.
_MANIFEST_LIMIT = 256 << 20
_MANIFEST_FIELDS = {
    "schema_version",
    "store",
    "instance_id",
    "created_at",
    "server_version_num",
    "pgvector_version",
    "pgvector_schema",
    "definition_digest",
    "migration_history",
    "audit_boundary",
    "members",
}
_HEAD_FIELDS = {"chain_kind", "chain_identity", "sequence", "head_digest"}
_READ_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
_LOAD_OPTIONS = ("--single-transaction", "--no-owner", "--no-acl", "--exit-on-error")
# pg_restore sets its own server timeouts to 0, so only the runner can bound
# the load, for example a commit waiting on an unavailable synchronous
# standby. The owner's own write-transaction limit, plus one second for every
# 256 KiB of archive: a 17 MB archive's whole restore was measured at 17 s.
_LOAD_BASE_S = WRITE_TRANSACTION_TIMEOUT_MIN * 60.0
_LOAD_BYTES_PER_S = 256 << 10
_LOAD_APP_PREFIX = "cairn-restore-"
_LOAD_APP_PATTERN = rf"^{_LOAD_APP_PREFIX}[0-9a-f]{{32}}$"
_PREPARE_APP_PREFIX = "cairn-restore-prepare-"
_ACTIVATE_APP_PREFIX = "cairn-restore-activate-"
_ACTIVATION_EVIDENCE = re.compile(
    r"run_id=[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
    r" archive_sha256=[0-9a-f]{64}"
)
# An event trigger in the target can run code inside the load, as cairn_owner
# or, for a SECURITY DEFINER function, as that function's owner. Restore
# refuses any, disabled ones included, and names each (Operator's decision on the
# empty-target check, 21 December 2026). Only a superuser can create one.
_EVENT_TRIGGERS = (
    "SELECT pg_catalog.quote_ident(e.evtname) "
    "FROM pg_catalog.pg_event_trigger e ORDER BY e.evtname"
)
_EVENT_TRIGGER_DETAIL = "event_triggers="
_ACTIVATION_ROWS = "SELECT run_id, archive_sha256 FROM cairn.store_activation"
_WRITER_XID = "SELECT pg_catalog.pg_current_xact_id()::text"
_XACT_STATUS = "SELECT pg_catalog.pg_xact_status(%s::pg_catalog.xid8)"
# At most 40 seconds of I/O per settlement: 30 for the COMMIT reply, 5 to
# connect and 5 for all probe statements. Closing a private connection is
# local. A COMMIT that has not answered in 30 seconds is treated as a lost
# reply and settled by the transaction-status probe, so Ctrl-C is never held
# for the ten-minute write-transaction limit (Operator's ruling 5, 2 December 2026).
# Repeated interrupts cannot stretch these waits: see _RestoreConnection.wait.
_COMMIT_TIMEOUT_S = 30.0
_PROBE_TIMEOUT_S = DEFAULT_TIMEOUT_MS / 1000
# The server ends a session, and frees its lock, only some time after the
# close here has returned. Each phase waits this long for the sessions of the
# one before it, and then refuses as for anybody else's.
_OWN_SESSIONS_END_S = 5.0
_OWN_SESSIONS_POLL_S = 0.05
_SESSION_LIVES = """
SELECT EXISTS (SELECT FROM pg_catalog.pg_locks
               WHERE pid = %s AND virtualtransaction = %s)
"""
_OTHER_SESSIONS = """
SELECT EXISTS (
    SELECT FROM pg_catalog.pg_stat_activity
    WHERE datid = (SELECT oid FROM pg_catalog.pg_database
                   WHERE datname = pg_catalog.current_database())
      AND usesysid IS NOT NULL
      AND pid <> pg_catalog.pg_backend_pid()
      AND pid IS DISTINCT FROM %s
)
"""


def _local_tables(tables: frozenset[TargetTable]) -> tuple[TargetTable, ...]:
    """The tables a bundle carries no data for, which must be empty once
    loaded: every ``cairn_index`` table, the gate and the receipt."""
    return tuple(
        (schema, table)
        for schema, table in sorted(tables)
        if schema == "cairn_index" or table in {"instance_gate", "store_activation"}
    )


_CONTROL = """
SELECT pg_catalog.current_setting('server_encoding'),
       pg_catalog.current_setting('client_encoding'),
       session_user::text, current_user::text
"""
_ROLE_STATE = (
    "SELECT rolname::text, "
    + ", ".join(ROLE_COLUMNS)
    + " FROM pg_catalog.pg_roles WHERE rolname = ANY(%s) ORDER BY 1"
)
_DATABASE_PRIVILEGES = """
SELECT p FROM pg_catalog.unnest(%s::text[]) p
WHERE pg_catalog.has_database_privilege(%s, pg_catalog.current_database(), p)
"""
_LOAD_ACTIVE = """
SELECT EXISTS (
    SELECT FROM pg_catalog.pg_stat_activity
    WHERE datname = pg_catalog.current_database() AND usename = current_user
      AND application_name ~ %s
)
"""

type Connection = psycopg.Connection[Any]
type RestoreCode = (
    pg_tools.ToolCode
    | PgStartupCode
    | Literal[
        "activation_failed",
        "activation_outcome_unknown",
        "activation_receipt_conflict",
        "archive_invalid",
        "audit_boundary_mismatch",
        "bundle_incompatible",
        "bundle_unreadable",
        "catalogue_in_use",
        "catalogue_history_mismatch",
        "catalogue_identity_mismatch",
        "client_encoding_not_utf8",
        "credentials_unavailable",
        "data_unavailable",
        "digest_mismatch",
        "instance_mismatch",
        "load_failed",
        "load_outcome_unknown",
        "manifest_invalid",
        "post_load_failed",
        "post_load_outcome_unknown",
        "packaged_migrations_invalid",
        "provenance_unattested",
        "restore_called_while_handling_error",
        "server_encoding_not_utf8",
        "stage_failed",
        "store_environment_override",
        "store_extension_invalid",
        "store_role_invalid",
        "store_role_mismatch",
        "store_value_invalid",
        "stored_text_unreadable",
        "target_not_empty",
        "target_in_use",
        "target_privileges_invalid",
        "verification_failed",
        "verification_superseded",
    ]
)
_TOOL_CODES = frozenset(get_args(pg_tools.ToolCode.__value__))
_RESTORE_CODES = _TOOL_CODES.union(
    *(get_args(codes) for codes in get_args(RestoreCode.__value__))
)


class PgRestoreError(Exception):
    """A closed refusal, with evidence for an unknown activation outcome,
    and with the affected facts for ``stored_text_unreadable``."""

    def __init__(
        self,
        code: RestoreCode,
        detail: str = "",
        *,
        unreadable: UnreadableTexts | None = None,
    ) -> None:
        if type(cast(object, code)) is not str or code not in _RESTORE_CODES:
            code = "data_unavailable"
        self.code = code
        self.unreadable = unreadable if code == "stored_text_unreadable" else None
        self.detail = (
            detail
            if code == "postgres_version_unsupported"
            or (code == "target_not_empty" and detail.startswith(_EVENT_TRIGGER_DETAIL))
            or (
                code == "activation_outcome_unknown"
                and _ACTIVATION_EVIDENCE.fullmatch(detail)
            )
            else ""
        )
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


@dataclass(frozen=True, slots=True)
class _Manifest:
    instance_id: UUID
    server_version_num: int
    pgvector_version: str
    pgvector_schema: str
    definition_digest: str
    history: MigrationHistory
    audit_boundary: tuple[AuditChainHead, ...]
    member: BundleMember


@dataclass(frozen=True, slots=True)
class PgRestoreResult:
    run_id: UUID
    pending_projection: int
    # Set when restore was told to accept them, though there be none.
    unreadable_texts: UnreadableTexts | None = None


@dataclass(frozen=True, slots=True)
class _Receipt:
    run_id: UUID
    archive_sha256: str

    @property
    def evidence(self) -> str:
        return f"run_id={self.run_id} archive_sha256={self.archive_sha256}"


@dataclass(slots=True)
class _RestoreCall:
    settlement: str | None = None


def restore_pg_bundle(
    config: CairnConfig,
    bundle_path: Path,
    *,
    owner_password_file: Path,
    attest_trusted_source: bool,
    accept_unreadable_texts: bool = False,
) -> PgRestoreResult:
    """Restore to a dedicated empty PostgreSQL database.

    A bundle with a fact body or a stored reason that is not valid UTF-8
    is refused as ``stored_text_unreadable``, once loaded and before
    activation. ``accept_unreadable_texts`` accepts that finding and no
    other: everything is restored and the result counts them.

    Refuse with restore_called_while_handling_error if called during exception
    handling, before using any arguments.

    Ctrl-C during commit settlement is held until a verdict is recorded, about
    40 seconds at most, however often it is pressed. A COMMIT still
    unanswered after 30 seconds is reported as outcome unknown and may still
    commit afterwards; kill -9 stops at once, and either way the next store
    start-up reads the activation receipt.
    """
    call = result = None
    try:
        if sys.exception() is None:
            call = _RestoreCall()
            with discard_restore_driver_errors(), quiet_postgres_driver():
                result = _load_bundle(
                    config,
                    bundle_path,
                    owner_password_file,
                    attest_trusted_source,
                    call=call,
                    accept_unreadable=accept_unreadable_texts,
                )
            assert result is not None
            return result
    except BaseException as error:
        refusal = _refusal(_scrub_error(error))
        if (
            call is not None
            and call.settlement is not None
            and call.settlement != str(refusal)
        ):
            refusal.add_note(call.settlement)
    else:
        refusal = PgRestoreError("restore_called_while_handling_error")
    finally:
        del config, bundle_path, owner_password_file, attest_trusted_source
        del accept_unreadable_texts, call, result
    try:
        raise refusal from None
    except BaseException:
        refusal.__context__ = None
        raise


def _load_pg_restore(
    config: CairnConfig,
    bundle_path: Path,
    *,
    owner_password_file: Path,
    attest_trusted_source: bool,
) -> None:
    """Load only, with the same exception-handling restriction as full restore."""
    try:
        if sys.exception() is None:
            with discard_restore_driver_errors():
                _load_bundle(
                    config, bundle_path, owner_password_file, attest_trusted_source
                )
            return
    except BaseException as error:
        refusal = _refusal(_scrub_error(error))
    else:
        refusal = PgRestoreError("restore_called_while_handling_error")
    finally:
        del config, bundle_path, owner_password_file, attest_trusted_source
    try:
        raise refusal from None
    except BaseException:
        refusal.__context__ = None
        raise


def _scrub_error(error: BaseException) -> BaseException:
    try:
        clear_error_frames(error)
    except BaseException as interrupted:
        if not _is_interrupt(error):
            return interrupted
    return error


def _refusal(error: BaseException) -> BaseException:
    if isinstance(error, SystemExit):
        code = vars(SystemExit)["code"].__get__(error)
        return SystemExit(code if code is None or type(code) is int else 1)
    if not isinstance(error, Exception):
        return KeyboardInterrupt()
    if isinstance(error, PgRestoreError):
        return PgRestoreError(error.code, error.detail, unreadable=error.unreadable)
    if isinstance(error, pg_tools.ToolError) and error.code in _TOOL_CODES:
        return PgRestoreError(error.code, error.detail)
    if isinstance(error, (PgMigrationError, PgPrivilegeError, PackagingError)):
        return PgRestoreError("packaged_migrations_invalid")
    if isinstance(error, PgStartupError):
        return PgRestoreError(error.code)
    if isinstance(error, LeaseError):
        if error.code == "already_locked":
            return PgRestoreError("catalogue_in_use")
        if error.code == "instance_mismatch":
            return PgRestoreError("instance_mismatch")
        if error.detail in STARTUP_CODES:
            return PgRestoreError(cast(PgStartupCode, error.detail))
    if isinstance(error, UnreadableTextError):
        return PgRestoreError("stored_text_unreadable", unreadable=error.unreadable)
    if isinstance(error, VerificationError):
        if error.code == "catalogue_unavailable":
            return PgRestoreError("data_unavailable")
        if error.code == "audit_boundary_mismatch":
            return PgRestoreError("audit_boundary_mismatch")
        return PgRestoreError("verification_failed")
    if isinstance(error, ConfigError):
        if error.code == "credentials_unavailable":
            return PgRestoreError("credentials_unavailable")
        if error.code == "store_environment_override":
            return PgRestoreError("store_environment_override")
        return PgRestoreError("store_value_invalid")
    return PgRestoreError("data_unavailable")


def _load_bundle(
    config: CairnConfig,
    bundle: Path,
    password_file: Path,
    attested: bool,
    *,
    call: _RestoreCall | None = None,
    accept_unreadable: bool = False,
) -> PgRestoreResult | None:
    manifest = _read_manifest(bundle)
    if manifest.instance_id != config.instance_id:
        raise PgRestoreError("instance_mismatch")
    if attested is not True:
        raise PgRestoreError("provenance_unattested")
    baseline = load_pg_migration_set()
    tables = tables_at(baseline, _bundle_version(manifest, baseline))
    owner, app = _logins(config.store, password_file, baseline)
    # The plan puts this read-only vector check before archive verification to
    # refuse a wrong target before staging a large archive.
    with _control(owner) as control:
        _check_vector_match(control, manifest, baseline)
    # Keep the lease through descriptor cleanup and any settlement it needs.
    with ExitStack() as tenure:
        attempted = False
        try:
            with _staged_archive(bundle, manifest.member) as archive:
                _inspect_archive(archive, tables)
                _target_preflight(owner, app, manifest, baseline)
                run_id = uuid4()
                lease = tenure.enter_context(_owner_lease(owner, run_id))
                with _control(owner) as control:
                    if _load_active(control):
                        raise PgRestoreError("load_outcome_unknown")
                    _require_empty(control)
                lease.check()
                archive.seek(0)
                attempted = True
                _load_archive(owner, run_id, archive, manifest.member.byte_count)
                lease.check()
        except OSError:
            if attempted:
                raise PgRestoreError(_failed_load(owner)) from None
            raise
        if call is None:
            return None
        _commit_phase(
            owner,
            run_id,
            _PREPARE_APP_PREFIX,
            partial(_prepare_loaded, lease.holder, manifest, baseline),
            call=call,
            failed="post_load_failed",
        )
        lease.check()
        holder = lease.holder
    _await_lease_end(owner, holder)
    gate, pending, unreadable = _verify_loaded(config, app, manifest, accept_unreadable)
    result = PgRestoreResult(run_id, pending, unreadable)
    _activate(owner, app, baseline, manifest, gate, run_id, pending, call)
    return result


def _prepare_loaded(
    holder: LeaseHolder, manifest: _Manifest, baseline: PgMigrationSet, raw: Connection
) -> None:
    # The manifest's history was checked to be this version's packaged prefix.
    version = len(manifest.history)
    require_holder(raw, holder)
    _guard_relations(raw, baseline.roles.owner)
    if definition_digest(raw) != baseline.digests[version - 1]:
        raise PgRestoreError("catalogue_definition_mismatch")
    if (
        tuple(
            raw.execute(
                "SELECT version, name, sql_sha256 FROM cairn.schema_migrations ORDER BY version"
            ).fetchall()
        )
        != manifest.history
    ):
        raise PgRestoreError("catalogue_history_mismatch")
    metadata = raw.execute("SELECT format, instance_id FROM cairn.catalogue_metadata")
    if metadata.fetchall() != [(_CATALOGUE_FORMAT, str(manifest.instance_id))]:
        raise PgRestoreError("instance_mismatch")
    if raw.execute("SELECT marker FROM cairn.store_marker").fetchall() != [
        (STORE_MARKER,)
    ]:
        raise PgRestoreError("catalogue_identity_mismatch")
    for schema, table in _local_tables(tables_at(baseline, version)):
        if raw.execute(
            sql.SQL("SELECT EXISTS (SELECT FROM {})").format(
                sql.Identifier(schema, table)
            )
        ).fetchone() != (False,):
            raise PgRestoreError("target_not_empty")
    # The runner holds the gate row while it applies steps, so it is seeded
    # first; the grants describe the head, so they follow the steps.
    raw.execute(
        "INSERT INTO cairn.instance_gate (singleton, epoch, run_id) VALUES (1, 0, NULL)"
    )
    if version < baseline.head:
        _apply_pending_steps(raw, holder, version, baseline)
    try:
        apply_privileges_held(raw, holder)
    except PgPrivilegeError as error:
        raise PgRestoreError("target_privileges_invalid") from error
    require_holder(raw, holder)
    _require_dedicated_target(raw, holder[0], settle=_OWN_SESSIONS_END_S)


def _apply_pending_steps(
    raw: Connection, holder: LeaseHolder, version: int, baseline: PgMigrationSet
) -> None:
    """The packaged steps after ``version``, in this owner transaction and
    under the held lease, as ``cairn store migrate`` applies them: each
    confirmed and compared with its pin, its history row recorded. The
    runner works in a savepoint, but any refusal here ends restore and the
    whole post-load transaction rolls back, leaving the target as loaded, at
    the bundle's version: ``post_load_failed``, ``restore_target_dirty``.
    The runner pins the session again, which restarts the transaction's
    write limit once; the commit and its settlement keep their deadlines."""
    try:
        result = apply_steps_held(raw, holder, version, partial(datetime.now, UTC))
    except PgMigrationError as error:
        raise PgRestoreError("post_load_failed") from error
    if result.version != baseline.head:
        raise PgRestoreError("post_load_failed")


def _guard_relations(raw: Connection, role: str) -> None:
    if first_not_owned(raw, role) is not None:
        raise PgRestoreError("catalogue_definition_mismatch")
    if first_foreign_access_method(raw) is not None:
        raise PgRestoreError("catalogue_definition_mismatch")


def _await_lease_end(owner: PgLogin, holder: LeaseHolder) -> None:
    """Waits for the server to end the lease transaction restore has closed.
    Past the bound it returns: the next owner then meets the lease itself."""
    pid, vxid, _ = holder
    deadline = monotonic() + _OWN_SESSIONS_END_S
    with _control(owner) as control:
        while control.execute(_SESSION_LIVES, (pid, vxid)).fetchone() != (False,):
            if monotonic() >= deadline:
                return
            sleep(_OWN_SESSIONS_POLL_S)


def _take_free_lease(raw: Connection) -> None:
    """The migration lease, once verification's own sessions have ended."""
    deadline = monotonic() + _OWN_SESSIONS_END_S
    while True:
        try:
            pg_migration._take_lease(raw)
            return
        except PgMigrationError as error:
            if error.code != "catalogue_in_use" or monotonic() >= deadline:
                raise
        sleep(_OWN_SESSIONS_POLL_S)


def _require_dedicated_target(
    raw: Connection, holder_pid: int | None = None, *, settle: float = 0.0
) -> None:
    """``settle`` is how long restore's own closed sessions may take to go."""
    # Resample visible user sessions in the target database on every check.
    # Restore detects what it can see. The operator must freeze the target
    # until activation commits, including role membership and privilege
    # changes issued from any database in the cluster.
    deadline = monotonic() + settle
    while True:
        raw.execute("SELECT pg_catalog.pg_stat_clear_snapshot()")
        if raw.execute(_OTHER_SESSIONS, (holder_pid,)).fetchone() == (False,):
            return
        if monotonic() >= deadline:
            raise PgRestoreError("target_in_use")
        sleep(_OWN_SESSIONS_POLL_S)


@quiet_postgres_driver(include_workers=True)
def _verify_loaded(
    config: CairnConfig,
    app: PgLogin,
    manifest: _Manifest,
    accept_unreadable: bool = False,
) -> tuple[tuple[int, str], int, UnreadableTexts | None]:
    owner = open_owner(
        config,
        login=app,
        hostaddr=dict(app.parameters)["hostaddr"],
        allow_unactivated=True,
    )
    try:
        owned = owner.acquire()

        def check_heads(rows: list[Any]) -> None:
            if _audit_heads(rows) != manifest.audit_boundary:
                raise VerificationError("audit_boundary_mismatch")

        report = verify_store(
            owned.store,
            manifest.instance_id,
            check_audit_heads=check_heads,
            stored_text="report" if accept_unreadable else "refuse",
        )
        return (
            owned.postgres_generation,
            report.projection_outbox_depth,
            report.unreadable_texts,
        )
    finally:
        owner.release()


def _activate(
    owner: PgLogin,
    app: PgLogin,
    baseline: PgMigrationSet,
    manifest: _Manifest,
    verified_gate: tuple[int, str],
    run_id: UUID,
    pending: int,
    call: _RestoreCall,
) -> None:
    roles = baseline.roles
    if preflight(app, roles, allow_unactivated=True) != str(manifest.instance_id):
        raise PgRestoreError("instance_mismatch")
    receipt = _Receipt(run_id, manifest.member.sha256)
    _commit_phase(
        owner,
        run_id,
        _ACTIVATE_APP_PREFIX,
        partial(_write_activation, baseline, manifest, verified_gate, pending, receipt),
        call=call,
        failed="activation_failed",
        receipt=receipt,
    )


def _write_activation(
    baseline: PgMigrationSet,
    manifest: _Manifest,
    verified_gate: tuple[int, str],
    pending: int,
    receipt: _Receipt,
    raw: Connection,
) -> None:
    roles = baseline.roles
    _check_control(raw, roles.owner)
    try:
        _lock_migrations(raw)
        _take_free_lease(raw)
    except PgPrivilegeError as error:
        raise PgRestoreError("target_privileges_invalid") from error
    except PgMigrationError as error:
        raise PgRestoreError("catalogue_in_use") from error
    _guard_relations(raw, roles.owner)
    if raw.execute(READ_GATE + " FOR UPDATE").fetchall() != [verified_gate]:
        raise PgRestoreError("verification_superseded")
    _require_dedicated_target(raw, settle=_OWN_SESSIONS_END_S)
    # Keep receipt writers and changes to the verified rows out until COMMIT.
    raw.execute("LOCK TABLE cairn.store_activation IN SHARE ROW EXCLUSIVE MODE")
    if raw.execute(_ACTIVATION_ROWS).fetchall():
        raise PgRestoreError("activation_receipt_conflict")
    raw.execute("LOCK TABLE cairn.audit_heads, cairn.projection_outbox IN SHARE MODE")
    if raw.execute("SELECT count(*) FROM cairn.projection_outbox").fetchone() != (
        pending,
    ):
        raise PgRestoreError("verification_superseded")
    if _audit_boundary(raw) != manifest.audit_boundary:
        raise PgRestoreError("audit_boundary_mismatch")
    # Restore detects what it can see in this inventory and the session checks.
    # The operator must freeze the target until activation commits, including
    # role membership and privilege changes issued from any database in the cluster.
    if definition_digest(raw) != baseline.definition_digest:
        raise PgRestoreError("catalogue_definition_mismatch")
    _check_provisioning(raw, roles.owner, roles.app, roles.backup)
    if conflicting_role_defaults(raw, roles.app):
        raise PgRestoreError("store_role_defaults")
    try:
        check_object_privileges(raw, load_privilege_manifest())
    except PgPrivilegeError as error:
        raise PgRestoreError("target_privileges_invalid") from error
    expected = (str(receipt.run_id), bytes.fromhex(receipt.archive_sha256))
    inserted = raw.execute(
        "INSERT INTO cairn.store_activation "
        "(singleton, run_id, archive_sha256, created_at) VALUES (1, %s, %s, %s) "
        "RETURNING run_id, archive_sha256",
        (*expected, canonical_timestamp(datetime.now(UTC))),
    ).fetchall()
    if inserted != [expected]:
        raise PgRestoreError(
            "activation_receipt_conflict" if inserted else "activation_failed"
        )
    if raw.execute(_ACTIVATION_ROWS).fetchall() != [expected]:
        raise PgRestoreError("activation_receipt_conflict")
    _require_dedicated_target(raw)


@dataclass(slots=True)
class _Commit:
    deferred: ExitStack
    call: _RestoreCall
    failed: RestoreCode
    receipt: _Receipt | None
    xid: str | None = None

    def record(self, outcome: bool | Literal["conflict"] | None) -> None:
        if outcome is True:
            note = (
                "post_load_committed" if self.receipt is None else "target is activated"
            )
        elif outcome is False:
            note = self.failed
        elif outcome == "conflict":
            note = "activation_receipt_conflict"
        elif self.receipt is None:
            note = "post_load_outcome_unknown"
        else:
            note = f"activation_outcome_unknown: {self.receipt.evidence}"
        self.call.settlement = note


_sigint_pending = False


def _record_sigint(signum: int, frame: object) -> None:
    global _sigint_pending
    _sigint_pending = True


@contextmanager
def _defer_interrupts() -> Iterator[None]:
    """Defer SIGINT to the outermost exit. Worker threads do nothing."""
    global _sigint_pending
    if current_thread() is not main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGINT)
    if previous is _record_sigint:
        yield
        return
    assert previous is not None
    try:
        signal.signal(signal.SIGINT, _record_sigint)
        yield
    finally:
        try:
            signal.signal(signal.SIGINT, previous)
        finally:
            if _sigint_pending:
                _sigint_pending = False
                raise KeyboardInterrupt from None


class _RestoreConnection(psycopg.Connection[Any]):
    deadline: float | None = None

    def wait[T](
        self, gen: PQGen[T], interval: float = 0.1, timeout: float | None = None
    ) -> T:
        # A server-side timeout cannot bound waiting for a lost network reply.
        if self.deadline is None:
            return super().wait(gen, interval, timeout)
        remaining = max(0.0, self.deadline - monotonic())
        timeout = remaining if timeout is None else min(timeout, remaining)
        # The driver's native wait restarts its slice whenever a signal
        # arrives, so a stream of Ctrl-C could hold it past the deadline.
        # Python's poll resumes with the time left, and the deadline is
        # rechecked after every slice. Interrupts are deferred here, so the
        # driver's cancel-on-interrupt path is not needed.
        return waiting.wait_poll(gen, self.pgconn.socket, interval, timeout)


def _commit_phase(
    owner: PgLogin,
    run_id: UUID,
    prefix: str,
    change: Callable[[Connection], None],
    *,
    call: _RestoreCall,
    failed: RestoreCode,
    receipt: _Receipt | None = None,
) -> None:
    commit = None
    try:
        with ExitStack() as deferred:
            commit = _Commit(deferred, call, failed, receipt)
            try:
                _write_owner_transaction(owner, prefix + run_id.hex, change, commit)
            except BaseException as error:
                if commit.xid is None:
                    if isinstance(error, (OSError, psycopg.Error)):
                        raise PgRestoreError(failed) from error
                    raise
                error = _scrub_error(error)
                if call.settlement is not None:
                    raise _refusal(error) from None
                # Only an exception raised by code can interrupt the writer here.
                pending = _refusal(error) if _is_interrupt(error) else None
            else:
                pending = None
            if call.settlement is None:
                _recover_commit(owner, commit, pending)
        if receipt is None:
            call.settlement = None
    finally:
        del owner, change, call, commit


def _recover_commit(
    owner: PgLogin, commit: _Commit, pending: BaseException | None
) -> None:
    try:
        assert commit.xid is not None
        outcome = None
        try:
            with _settle_phase(owner, commit.xid, commit.receipt) as outcome:
                commit.record(outcome)
        except BaseException as error:
            error = _scrub_error(error)
            if pending is None and (outcome is not None or _is_interrupt(error)):
                pending = _refusal(error)
        if commit.call.settlement is None:
            commit.record(None)
        if pending is not None:
            raise pending from None
        if outcome == "conflict":
            raise PgRestoreError("activation_receipt_conflict")
        if outcome is False:
            raise PgRestoreError(commit.failed)
        if outcome is None:
            if commit.receipt is None:
                raise PgRestoreError("post_load_outcome_unknown")
            raise PgRestoreError("activation_outcome_unknown", commit.receipt.evidence)
    finally:
        del owner, commit


def _is_interrupt(error: BaseException) -> bool:
    return not isinstance(error, Exception) or isinstance(error, CancelledError)


@contextmanager
def _preserve_interrupt() -> Iterator[None]:
    active = sys.exception()
    try:
        yield
    except BaseException as error:
        if active is None or not _is_interrupt(active):
            raise
        _scrub_error(error)


def _write_owner_transaction(
    owner: PgLogin, name: str, change: Callable[[Connection], None], commit: _Commit
) -> None:
    raw = _RestoreConnection.connect(
        **(owner.keywords() | {"application_name": name}), autocommit=True
    )
    try:
        raw.execute("BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE")
        # Both phases need the bounded transaction, fixed search path and a
        # durable commit. Both phases inventory privileges, including
        # routine signatures rendered by pg_get_function_identity_arguments.
        pin_migration_transaction(raw, MIGRATION_WRITE_PINS)
        raw.execute(
            "SELECT pg_catalog.set_config('lock_timeout', %s, true)",
            (pg_migration.LOCK_TIMEOUT,),
        )
        if raw.execute("SHOW session_replication_role").fetchone() != ("origin",):
            raise PgRestoreError("target_privileges_invalid")
        change(raw)
        xid = raw.execute(_WRITER_XID).fetchone()
        if xid is None or not isinstance(xid[0], str):
            raise PgRestoreError("data_unavailable")
        raw.deadline = monotonic() + _COMMIT_TIMEOUT_S
        # The caller keeps the region open through writer close and recovery.
        commit.deferred.enter_context(_defer_interrupts())
        commit.xid = xid[0]
        try:
            status = raw.execute("COMMIT").statusmessage
        except psycopg.Error as error:
            if pg_migration._commit_error(raw, error).code != "migration_failed":
                raise
            commit.record(False)
            raise PgRestoreError(commit.failed) from error
        if status == "COMMIT":
            commit.record(True)
        elif status == "ROLLBACK":
            commit.record(False)
            raise PgRestoreError(commit.failed)
    finally:
        with _preserve_interrupt():
            raw.close()


@contextmanager
def _settle_phase(
    owner: PgLogin, xid: str, receipt: _Receipt | None
) -> Iterator[bool | Literal["conflict"] | None]:
    """Yield the verdict before closing the probe connection."""
    with _control(owner, settlement=True) as control:
        _check_control(control, owner.user)
        status = control.execute(_XACT_STATUS, (xid,)).fetchone()
        outcome: bool | Literal["conflict"] | None = None
        if status in {("committed",), ("aborted",)}:
            committed = status == ("committed",)
            if receipt is None:
                # A synchronous standby wait can hide committed changes, so the next
                # tenure can fail with data_unavailable.
                outcome = committed
            else:
                rows = control.execute(_ACTIVATION_ROWS).fetchall()
                expected = (str(receipt.run_id), bytes.fromhex(receipt.archive_sha256))
                if rows and rows != [expected]:
                    outcome = "conflict"
                elif committed == bool(rows):
                    outcome = committed
        yield outcome


def _inspect_archive(archive: FileIO, tables: frozenset[TargetTable]) -> None:
    try:
        _check_archive(archive, scrub=clear_error_frames, tables=tables)
    except PgBackupError as error:
        if error.code == "archive_invalid" or error.code in _TOOL_CODES:
            raise PgRestoreError(cast(RestoreCode, error.code), error.detail) from None
        raise


def _read_manifest(bundle: Path) -> _Manifest:
    try:
        with _open_regular(bundle / MANIFEST_FILENAME) as file:
            size = os.fstat(file.fileno()).st_size
            if size > _MANIFEST_LIMIT:
                raise PgRestoreError("manifest_invalid")
            # Sized from the file, not the cap; one more byte shows growth.
            raw = file.read(size + 1)
    except OSError:
        raise PgRestoreError("bundle_unreadable") from None
    if len(raw) > size:
        raise PgRestoreError("manifest_invalid")
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
        return _parse_manifest(document)
    except (ValueError, RecursionError, CatalogueStorageError, RestoreError):
        raise PgRestoreError("manifest_invalid") from None


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise PgRestoreError("manifest_invalid")
    return fields


def _parse_manifest(document: object) -> _Manifest:
    if not isinstance(document, dict) or document.keys() != _MANIFEST_FIELDS:
        raise PgRestoreError("manifest_invalid")
    identifier = document["instance_id"]
    created_at = document["created_at"]
    pgvector_version = document["pgvector_version"]
    pgvector_schema = document["pgvector_schema"]
    server_version = document["server_version_num"]
    digest = document["definition_digest"]
    boundary = document["audit_boundary"]
    members = document["members"]
    if (
        document["schema_version"] != PG_BACKUP_SCHEMA_VERSION
        or document["store"] != "postgres"
        or type(identifier) is not str
        or type(created_at) is not str
        or type(server_version) is not int
        or server_version <= 0
        or type(pgvector_version) is not str
        or not pgvector_version
        or type(pgvector_schema) is not str
        or not pgvector_schema
        or not _hex_digest(digest)
        or not isinstance(boundary, list)
        or any(
            not isinstance(head, dict) or head.keys() != _HEAD_FIELDS
            for head in boundary
        )
        or not isinstance(members, list)
        or len(members) != 1
    ):
        raise PgRestoreError("manifest_invalid")
    instance_id = UUID(identifier)
    if (
        str(instance_id) != identifier
        or canonical_timestamp(parse_timestamp(created_at)) != created_at
    ):
        raise PgRestoreError("manifest_invalid")
    entry = members[0]
    if not isinstance(entry, dict) or entry.keys() != {"name", "bytes", "sha256"}:
        raise PgRestoreError("manifest_invalid")
    name, size, sha256 = entry["name"], entry["bytes"], entry["sha256"]
    if (
        name != ARCHIVE_NAME
        or type(size) is not int
        or size < 0
        or not _hex_digest(sha256)
    ):
        raise PgRestoreError("manifest_invalid")
    return _Manifest(
        instance_id,
        server_version,
        pgvector_version,
        pgvector_schema,
        digest,
        _parse_history(document["migration_history"]),
        _validated_boundary(boundary),
        BundleMember(ARCHIVE_NAME, size, sha256),
    )


def _parse_history(entries: object) -> MigrationHistory:
    if not isinstance(entries, list) or not entries:
        raise PgRestoreError("manifest_invalid")
    history: list[tuple[int, str, bytes]] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() != {
            "version",
            "name",
            "sql_sha256",
        }:
            raise PgRestoreError("manifest_invalid")
        version, name, digest = entry["version"], entry["name"], entry["sql_sha256"]
        if (
            type(version) is not int
            or version < 1
            or type(name) is not str
            or not name
            or not _hex_digest(digest)
        ):
            raise PgRestoreError("manifest_invalid")
        history.append((version, name, bytes.fromhex(digest)))
    return tuple(history)


def _bundle_version(manifest: _Manifest, baseline: PgMigrationSet) -> int:
    """The packaged schema version the bundle was taken at: its history is
    exactly this release's packaged prefix up to that version, and its
    definition digest that version's pin. A bundle from a later release, or
    with any other history or digest, is ``bundle_incompatible``."""
    packaged = tuple((m.version, m.name, m.sha256) for m in baseline.migrations)
    version = len(manifest.history)
    if (
        not 1 <= version <= baseline.head
        or manifest.history != packaged[:version]
        or manifest.definition_digest != baseline.digests[version - 1]
        or manifest.server_version_num // 10000 != 17
        or manifest.pgvector_version != EXTENSION_VERSION
    ):
        raise PgRestoreError("bundle_incompatible")
    return version


def _logins(
    store: StoreConfig, password_file: Path, baseline: PgMigrationSet
) -> tuple[PgLogin, PgLogin]:
    owner = build_login(
        store.model_copy(
            update={"user": baseline.roles.owner, "password_file": password_file}
        )
    )
    pg_tools.check_password(owner)
    app = build_login(store, hostaddr=dict(owner.parameters)["hostaddr"])
    return owner, app


def _open_regular(path: Path) -> FileIO:
    file = FileIO(os.open(path, _READ_FLAGS), "r")
    try:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise OSError("not a regular file")
    except BaseException:
        with suppress(OSError):
            file.close()
        raise
    return file


@contextmanager
def _staged_archive(bundle: Path, member: BundleMember) -> Iterator[FileIO]:
    try:
        directory = mkdtemp(prefix="cairn-restore-")
    except OSError:
        raise PgRestoreError("stage_failed") from None
    try:
        # An anonymous (or exclusively created, then unlinked) 0600 file.
        try:
            archive = TemporaryFile("w+b", buffering=0, dir=directory)
        except OSError:
            raise PgRestoreError("stage_failed") from None
        with closing(archive):
            try:
                _copy_member(bundle / member.name, member, archive)
            except OSError:
                raise PgRestoreError("stage_failed") from None
            yield archive
    finally:
        # The directory may contain a file this invocation did not create.
        with suppress(OSError):
            os.rmdir(directory)


def _copy_member(path: Path, member: BundleMember, archive: FileIO) -> None:
    remaining = member.byte_count
    digest = hashlib.sha256()
    try:
        source = _open_regular(path)
    except OSError:
        raise PgRestoreError("bundle_unreadable") from None
    with source:
        while remaining >= 0:
            try:
                chunk = source.read(min(_CHUNK_SIZE, remaining + 1))
            except OSError:
                raise PgRestoreError("bundle_unreadable") from None
            if not chunk:
                break
            _write_all(archive, chunk)
            digest.update(chunk)
            remaining -= len(chunk)
    if remaining or digest.hexdigest() != member.sha256:
        raise PgRestoreError("digest_mismatch")
    archive.seek(0)
    if (
        os.fstat(archive.fileno()).st_size != member.byte_count
        or hashlib.file_digest(archive, "sha256").hexdigest() != member.sha256
    ):
        raise PgRestoreError("stage_failed")


@contextmanager
def _control(login: PgLogin, *, settlement: bool = False) -> Iterator[Connection]:
    overrides: dict[str, int | str] = {}
    if settlement:
        overrides.update(
            connect_timeout=LOGIN_CONNECT_TIMEOUT_S,
            options=f"-c statement_timeout={DEFAULT_TIMEOUT_MS}",
        )
    control = _RestoreConnection.connect(
        **(login.keywords() | overrides), autocommit=True
    )
    try:
        if settlement:
            control.deadline = monotonic() + _PROBE_TIMEOUT_S
        control.execute("BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY")
        control.execute(
            "SET LOCAL search_path = pg_catalog, pg_temp; SET LOCAL jit = off"
        )
        yield control
    finally:
        with _preserve_interrupt():
            control.close()


def _check_vector_match(
    control: Connection, manifest: _Manifest, baseline: PgMigrationSet
) -> list[Any]:
    rows = control.execute(EXTENSION_STATE, {"app": baseline.roles.app}).fetchall()
    if len(rows) != 1 or (rows[0][0], rows[0][3]) != (
        manifest.pgvector_schema,
        manifest.pgvector_version,
    ):
        raise PgRestoreError("bundle_incompatible")
    return rows


def _check_control(control: Connection, role: str) -> None:
    settings = control.execute(_CONTROL).fetchone()
    if settings is None:
        raise PgRestoreError("data_unavailable")
    if settings[0] != "UTF8":
        raise PgRestoreError("server_encoding_not_utf8")
    if settings[1] != "UTF8":
        raise PgRestoreError("client_encoding_not_utf8")
    if settings[2:] != (role, role):
        raise PgRestoreError("store_role_mismatch")


def _target_preflight(
    owner: PgLogin, app: PgLogin, manifest: _Manifest, baseline: PgMigrationSet
) -> None:
    roles = baseline.roles
    with _control(owner) as control:
        pg_tools.check_versions(control.info.server_version)
        _check_control(control, roles.owner)
        _require_empty(control)
        _check_provisioning(control, roles.owner, roles.app, roles.backup)
        ext = sound_extension(_check_vector_match(control, manifest, baseline))
        usage = control.execute(
            _EXTENSION,
            {
                "owner": roles.owner,
                "app": roles.app,
                "backup": roles.backup,
                "extension": EXTENSION,
            },
        ).fetchall()
        if ext is None or usage != [(True, True, True)]:
            raise PgRestoreError("store_extension_invalid")
    with _control(app) as control:
        _check_control(control, roles.app)


def _check_provisioning(control: Connection, owner: str, app: str, backup: str) -> None:
    names = sorted((owner, app, backup))
    attrs = tuple(ROLE_COLUMNS.values())
    if control.execute(_ROLE_STATE, (names,)).fetchall() != [
        (name, *attrs) for name in names
    ]:
        raise PgRestoreError("store_role_invalid")
    try:
        check_memberships(control, names)
    except PgPrivilegeError:
        raise PgRestoreError("store_role_invalid") from None
    if control.execute(_DEFAULT_PRIVILEGES, {"roles": names}).fetchone() != (0,):
        raise PgRestoreError("target_privileges_invalid")

    manifest = load_privilege_manifest()
    privileges = [
        *DATABASE_PRIVILEGES,
        *(f"{p} WITH GRANT OPTION" for p in DATABASE_PRIVILEGES),
    ]
    for role, grants in manifest.roles.items():
        rows = control.execute(
            _DATABASE_PRIVILEGES, (privileges, "public" if role == PUBLIC else role)
        ).fetchall()
        if {row[0] for row in rows} != grants.database:
            raise PgRestoreError("target_privileges_invalid")


def _require_empty(control: Connection) -> None:
    if control.execute(_PRESENT, {"schemas": list(SCHEMAS)}).fetchone() != (0,):
        raise PgRestoreError("target_not_empty")
    if triggers := [row[0] for row in control.execute(_EVENT_TRIGGERS).fetchall()]:
        raise PgRestoreError(
            "target_not_empty", _EVENT_TRIGGER_DETAIL + ", ".join(triggers)
        )


def _load_active(control: Connection) -> bool:
    return control.execute(_LOAD_ACTIVE, (_LOAD_APP_PATTERN,)).fetchone() != (False,)


@contextmanager
def _owner_lease(login: PgLogin, run_id: UUID) -> Iterator[PostgresLease]:
    lease = PostgresLease(login, run_id=run_id, propagate_connect_error=True)
    try:
        try:
            lease.acquire()
        except LeaseError as error:
            if error.code == "already_locked":
                raise PgRestoreError("catalogue_in_use") from None
            raise
        yield lease
    finally:
        with _preserve_interrupt():
            lease.release()


def _load_budget(size: int) -> float:
    return _LOAD_BASE_S + size / _LOAD_BYTES_PER_S


def _load_archive(owner: PgLogin, run_id: UUID, archive: FileIO, size: int) -> None:
    # Only this child uses the name. The same owner can see it on a fresh
    # connection, even if the network has cut off the child's commit reply.
    name = f"{_LOAD_APP_PREFIX}{run_id.hex}"
    login = replace(owner, parameters=(*owner.parameters, ("application_name", name)))
    try:
        # The runner adds --no-password and loads from the private descriptor.
        # When the budget runs out it kills the child, and the load is
        # settled like any other failed one.
        pg_tools.restore(
            archive, login=login, options=_LOAD_OPTIONS, timeout=_load_budget(size)
        )
    except pg_tools.ToolError as error:
        if error.code not in {"tool_failed", "tool_timeout"}:
            raise
        raise PgRestoreError(_failed_load(owner)) from None
    except CancelledError:
        raise
    except Exception:
        raise PgRestoreError(_failed_load(owner)) from None


def _failed_load(owner: PgLogin) -> RestoreCode:
    try:
        if _load_rolled_back(owner):
            return "load_failed"
    except CancelledError:
        raise
    except Exception as error:
        del owner
        clear_error_frames(error)
    return "load_outcome_unknown"


def _load_rolled_back(owner: PgLogin) -> bool:
    with _control(owner) as control:
        # Read committed takes a new snapshot after all restore backends
        # have settled. An empty snapshot taken earlier proves nothing.
        return not _load_active(control) and control.execute(
            _PRESENT, {"schemas": list(SCHEMAS)}
        ).fetchone() == (0,)
