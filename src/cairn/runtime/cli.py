import argparse
import json
import os
import re
import secrets
import signal
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from datetime import UTC, datetime
from io import UnsupportedOperation
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any, NoReturn, cast, get_args
from uuid import UUID, uuid4

import uvicorn

from cairn.bootstrap.procedures import (
    BootstrapError,
    BootstrapResult,
    RecoveryResult,
    bootstrap_realm,
    recover_realm,
)
from cairn.catalogue.migration import (
    Advanced,
    Created,
    Current,
    MigrationError,
    migrate_catalogue,
)
from cairn.catalogue.sqlite import CatalogueStorageError
from cairn.catalogue.transactions import (
    CatalogueContention,
    CatalogueTransactionError,
    CatalogueTransactions,
)
from cairn.catalogue.verification import (
    VerificationError,
    VerificationReport,
    verify_catalogue,
)
from cairn.operations.backup import BackupError, BackupResult, create_backup
from cairn.operations.restore import RestoreError, RestoreResult, restore_bundle
from cairn.projection.delivery import deliver_projection_outbox
from cairn.projection.embedding import EmbeddingCode, EmbeddingError
from cairn.projection.models import resolve_embedding_recipe
from cairn.projection.pg_index import (
    REBUILD_REQUIRED,
    PostgresIndexError,
    offline_index,
)
from cairn.projection.rebuild import rebuild_index, stage_rebuild
from cairn.projection.repair import coverage_auditor, repair_index
from cairn.runtime.composition import (
    AdapterCredentialError,
    StartRefusal,
    _default_index,
    build_application,
)
from cairn.runtime.config import (
    CairnConfig,
    ConfigError,
    load_config,
    resolve_config_path,
)
from cairn.runtime.lease import LeaseError, shown_detail
from cairn.runtime.logging import configure_logging, quiet_postgres_driver
from cairn.runtime.ownership import PackagingError, open_owner

if TYPE_CHECKING:
    from _typeshed import SupportsWrite

UVICORN_LOGGING_CONFIG: dict[str, object] = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "discard": {
            "class": "logging.NullHandler",
        },
    },
    "loggers": {
        "uvicorn": {
            "handlers": ["discard"],
            "level": "CRITICAL",
            "propagate": False,
        },
        "uvicorn.error": {
            "handlers": ["discard"],
            "level": "CRITICAL",
            "propagate": False,
        },
        "uvicorn.access": {
            "handlers": ["discard"],
            "level": "CRITICAL",
            "propagate": False,
        },
    },
}


# uvicorn's exit status for a server whose start-up failed (uvicorn.main).
_UVICORN_STARTUP_FAILURE = 3

# Commands with no PostgreSQL implementation (plan slice 4, PR D, Step 5):
# with ``store:`` set each is refused before dispatch, so none opens or
# creates anything under ``paths.data``. ``backup`` and ``restore`` route
# to the PostgreSQL engines since slice 8, PR 8.7.
_NOT_ON_POSTGRES = frozenset({"migrate"})


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        print(
            json.dumps(
                {"status": "error", "code": "invalid_arguments"},
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        raise SystemExit(2)


def _parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(prog="cairn", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("check-config", "migrate", "verify", "serve"):
        command_parser = commands.add_parser(command, allow_abbrev=False)
        command_parser.add_argument("--config", type=Path)

    rebuild_parser = commands.add_parser("rebuild-index", allow_abbrev=False)
    rebuild_parser.add_argument("--config", type=Path)

    repair_parser = commands.add_parser("repair-index", allow_abbrev=False)
    repair_parser.add_argument("--config", type=Path)
    repair_parser.add_argument("--dry-run", action="store_true")

    backup_parser = commands.add_parser("backup", allow_abbrev=False)
    backup_parser.add_argument("--config", type=Path)
    backup_parser.add_argument("--output", type=Path, required=True)
    # PostgreSQL only: the cairn_backup role's password file.
    backup_parser.add_argument("--backup-password-file", type=Path)

    restore_parser = commands.add_parser("restore", allow_abbrev=False)
    restore_parser.add_argument("--config", type=Path)
    restore_parser.add_argument("--bundle", type=Path, required=True)
    # PostgreSQL only: the cairn_owner role's password file, and the
    # operator's statement that the bundle comes from this instance's own
    # backup chain and stayed in their custody (D10).
    restore_parser.add_argument("--owner-password-file", type=Path)
    restore_parser.add_argument("--attest-trusted-source", action="store_true")

    bootstrap_parser = commands.add_parser("bootstrap", allow_abbrev=False)
    bootstrap_parser.add_argument("--config", type=Path)
    bootstrap_parser.add_argument("--realm", required=True)
    bootstrap_parser.add_argument("--label", required=True)

    recover_parser = commands.add_parser("recover", allow_abbrev=False)
    recover_parser.add_argument("--config", type=Path)
    recover_parser.add_argument("--realm", required=True)
    selector = recover_parser.add_mutually_exclusive_group(required=True)
    selector.add_argument("--principal", type=UUID)
    selector.add_argument("--label")

    store_parser = commands.add_parser("store", allow_abbrev=False)
    store_commands = store_parser.add_subparsers(dest="store_command", required=True)
    secrets_parser = store_commands.add_parser("secrets", allow_abbrev=False)
    secrets_parser.add_argument(
        "--dir",
        type=Path,
        required=True,
        help="For a manual run in the image, bind-mount this directory. "
        "The host source directory must be outside any Git work tree.",
    )
    secrets_parser.add_argument(
        "--tls-name",
        action="append",
        help="DNS name or IP address for the server certificate (repeatable; "
        "defaults to postgres and 127.0.0.1). A renewal must repeat every --tls-name.",
    )
    secrets_parser.add_argument(
        "--database", help="Pre-stage database.json with --instance-id"
    )
    secrets_parser.add_argument("--instance-id", type=UUID)

    bootstrap_store = store_commands.add_parser("bootstrap", allow_abbrev=False)
    bootstrap_store.add_argument("--dir", type=Path, required=True)
    bootstrap_store.add_argument("--host", required=True)
    bootstrap_store.add_argument("--port", type=int, default=5432)
    bootstrap_store.add_argument("--database", required=True)
    bootstrap_store.add_argument("--instance-id", type=UUID, required=True)
    bootstrap_store.add_argument("--marker", type=Path, help="Read-only database.json")

    migrate_store = store_commands.add_parser("migrate", allow_abbrev=False)
    migrate_store.add_argument("--config", type=Path)
    migrate_store.add_argument("--owner-password-file", type=Path, required=True)
    _move_arguments(store_commands.add_parser("move", allow_abbrev=False))
    _move_arguments(commands.add_parser("store-move", allow_abbrev=False))
    return parser


def _move_arguments(parser: argparse.ArgumentParser) -> None:
    parser.description = (
        "Move a stopped SQLite installation into a dedicated empty PostgreSQL database."
    )
    parser.epilog = (
        "If the result is unknown, keep the target out of service. As the owner, "
        "check that the original transaction has settled, then inspect the schema "
        "and loaded instance, check the effective object grants, or compare the exact "
        "activation run ID and archive digest. "
        "Keep an activated target. Recreate a disposable target only after confirming "
        "a failure before activation. Save the receipt fields from stdout if activated "
        "and the receipt file could not be written."
    )
    parser.add_argument("--config", type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--source-dir", type=Path, help="Stopped SQLite data directory")
    source.add_argument("--bundle", type=Path, help="v0.11 SQLite backup directory")
    parser.add_argument("--owner-password-file", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True, metavar="DIR")


def main(argv: Sequence[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if list(argv[:1]) == ["store-move"] or list(argv[:2]) == ["store", "move"]:
        try:
            return _run_store_move(argv)
        finally:
            del argv
    arguments = _parser().parse_args(argv)
    if arguments.command == "store":
        if arguments.store_command == "secrets":
            return _run_store_secrets(arguments)
        return _run_store_provisioning(arguments)
    config_path = resolve_config_path(
        cast(Path | None, arguments.config),
        os.environ,
    )
    try:
        config = load_config(config_path)
    except ConfigError as error:
        return _emit_config_error(error)

    command = cast(str, arguments.command)
    if config.store is not None and command in _NOT_ON_POSTGRES:
        return _emit_error("not_supported_on_postgres", 4)
    if command in {"migrate", "verify"}:
        return _run_catalogue_command(command, config)
    if command == "rebuild-index" and config.store is not None:
        return _stage_postgres_index(config, rebuild=True, dry_run=False)
    if command == "repair-index" and config.store is not None:
        return _stage_postgres_index(
            config, rebuild=False, dry_run=cast(bool, arguments.dry_run)
        )
    if command == "rebuild-index":
        return _run_rebuild_index(config)
    if command == "repair-index":
        return _run_repair_index(config, dry_run=cast(bool, arguments.dry_run))
    if command == "backup":
        password = cast(Path | None, arguments.backup_password_file)
        if config.store is not None:
            return _run_pg_backup(config, cast(Path, arguments.output), password)
        if password is not None:
            return _emit_error("invalid_arguments", 2)
        return _run_backup(config, cast(Path, arguments.output))
    if command == "restore":
        password = cast(Path | None, arguments.owner_password_file)
        attested = cast(bool, arguments.attest_trusted_source)
        if config.store is not None:
            return _run_pg_restore(
                config, cast(Path, arguments.bundle), password, attested=attested
            )
        if password is not None or attested:
            return _emit_error("invalid_arguments", 2)
        return _run_restore(config, cast(Path, arguments.bundle))
    if command in {"bootstrap", "recover"}:
        return _run_bootstrap_command(command, config, arguments)
    if command == "serve":
        return _serve(config)

    print(
        json.dumps(
            {
                "status": "ok",
                "instance_id": str(config.instance_id),
                "mode": config.mode,
                "schema_version": config.schema_version,
            },
            sort_keys=True,
        )
    )
    return 0


class _InvalidMoveArguments(Exception):
    pass


class _MoveArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _InvalidMoveArguments

    def print_help(self, file: "SupportsWrite[str] | None" = None) -> None:
        document = self.format_help().removesuffix("\n")
        with suppress(BaseException):
            _write_move_line(sys.stdout if file is None else file, document)


class _MoveInterrupted(BaseException):
    """Checkpoint unwind, including through reader error translation."""


class _MoveSignalOwnerRequired(Exception):
    pass


class _MoveCancellation:
    pending = False

    def _record(self, signum: int, frame: object) -> None:
        self.pending = True

    def checkpoint(self) -> None:
        if self.pending:
            raise _MoveInterrupted("move_interrupted")


@contextmanager
def _move_signals() -> Iterator[_MoveCancellation]:
    if threading.current_thread() is not threading.main_thread():
        raise _MoveSignalOwnerRequired
    interrupt = signal.getsignal(signal.SIGINT)
    terminate = signal.getsignal(signal.SIGTERM)
    if interrupt is None or terminate is None:
        raise _MoveSignalOwnerRequired

    cancellation = _MoveCancellation()
    with ExitStack() as handlers:
        for signum, previous in (
            (signal.SIGINT, interrupt),
            (signal.SIGTERM, terminate),
        ):
            handlers.callback(signal.signal, signum, previous)
            signal.signal(signum, cancellation._record)
        yield cancellation


class _MoveExit(int):
    """Expose the closed diagnostic to embedded callers if stderr fails."""

    diagnostic: dict[str, object]

    def __new__(cls, code: int, diagnostic: dict[str, object]) -> "_MoveExit":
        result = super().__new__(cls, code)
        result.diagnostic = diagnostic
        return result


def _write_move_line(stream: "SupportsWrite[str] | None", document: str) -> None:
    if stream is None:
        raise OSError("move output unavailable")
    line = document + "\n"
    fileno = getattr(stream, "fileno", None)
    try:
        fd = fileno() if fileno is not None else None
    except UnsupportedOperation:
        fd = None

    if fd is None:
        # Embedded callers can supply a stream without an OS descriptor.
        if stream.write(line) != len(line):
            raise OSError("incomplete move output")
        flush = getattr(stream, "flush", None)
        if flush is not None:
            flush()
        return

    # A failed write cannot leave Python retrying a buffered line at exit.
    remaining = memoryview(line.encode("utf-8"))
    while remaining:
        count = os.write(fd, remaining)
        if count == 0:
            raise OSError("incomplete move output")
        remaining = remaining[count:]


def _emit_move_error(
    payload: dict[str, object],
    exit_code: int,
    *,
    scrub: Callable[[BaseException], None] | None = None,
) -> int:
    try:
        _write_move_line(sys.stderr, json.dumps(payload, sort_keys=True))
    except BaseException as error:
        if scrub is not None:
            with suppress(BaseException):
                scrub(error)
        return _MoveExit(exit_code, payload)
    return exit_code


def _move_entry_error(code: str, exit_code: int) -> int:
    return _emit_move_error(
        {"status": "error", "code": code, "recovery": "fix_and_retry"}, exit_code
    )


def _run_store_move(argv: Sequence[str]) -> int:
    if sys.exception() is not None:
        return _move_entry_error("move_called_while_handling_error", 4)

    with ExitStack() as handlers:
        cancellation = None
        entry_error = None
        try:
            cancellation = handlers.enter_context(_move_signals())
            from cairn.operations.move import MoveError, _scrub_move_error, move_store
        except _MoveSignalOwnerRequired:
            entry_error = ("move_requires_signal_owner", 4)
        except BaseException as error:
            interrupted = not isinstance(error, Exception) or (
                cancellation is not None and cancellation.pending
            )
            entry_error = ("move_interrupted" if interrupted else "move_failed", 3)
        if entry_error is not None:
            del argv
            return _move_entry_error(*entry_error)

        assert cancellation is not None
        failure: MoveError | None = None
        arguments = None
        try:
            cancellation.checkpoint()
            offset = 2 if argv[0] == "store" else 1
            parser = _MoveArgumentParser(
                prog="cairn " + " ".join(argv[:offset]), allow_abbrev=False
            )
            _move_arguments(parser)
            arguments = parser.parse_args(argv[offset:])
            cancellation.checkpoint()
            try:
                config = load_config(resolve_config_path(arguments.config, os.environ))
            finally:
                cancellation.checkpoint()
        except BaseException as error:
            if arguments is None and isinstance(error, SystemExit) and error.code == 0:
                return 0
            if isinstance(error, _InvalidMoveArguments):
                code, exit_code = "invalid_arguments", 2
            elif isinstance(error, ConfigError):
                # The configuration reader owns the code. Its field may be caller text.
                code, exit_code = error.code, 2
            elif isinstance(error, Exception):
                code, exit_code = "invalid_config", 2
            else:
                code, exit_code = "move_interrupted", 3
            _scrub_move_error(error)
        else:
            try:
                move_store(
                    config,
                    source_dir=arguments.source_dir,
                    bundle=arguments.bundle,
                    owner_password_file=arguments.owner_password_file,
                    receipt_dir=arguments.receipt,
                    _cancellation=cancellation,
                    show_receipt=lambda document: _write_move_line(
                        sys.stdout, document
                    ),
                )
                return 0
            except MoveError as error:
                code = error.code
                exit_code = (
                    3
                    if code
                    in {
                        "activation_outcome_unknown",
                        "catalogue_unavailable",
                        "data_unavailable",
                        "move_failed",
                        "move_interrupted",
                        "move_outcome_unknown",
                        "move_receipt_failed",
                    }
                    else 4
                )
                failure = error
                _scrub_move_error(error)
            finally:
                del config
        finally:
            del argv, arguments

        payload: dict[str, object] = {"status": "error", "code": code}
        if failure is not None:
            payload["recovery"] = failure.recovery
            if failure.phase is not None:
                payload["phase"] = failure.phase
            if failure.table:
                payload["table"] = failure.table
            if failure.constraint:
                payload["constraint"] = failure.constraint
            if failure.receipt is not None:
                payload["run_id"] = str(failure.receipt.run_id)
                payload["archive_sha256"] = failure.receipt.archive_sha256
            if failure.transaction_id is not None:
                payload["transaction_id"] = failure.transaction_id
                if failure.phase == "grants":
                    payload["owner_check"] = "effective_object_grants"
        elif code == "move_interrupted":
            payload["recovery"] = "fix_and_retry"
        return _emit_move_error(payload, exit_code, scrub=_scrub_move_error)


def _run_store_secrets(arguments: argparse.Namespace) -> int:
    from cairn.catalogue import pg_secrets
    from cairn.catalogue.pg_migration import PgMigrationError

    names = (
        tuple(arguments.tls_name)
        if arguments.tls_name is not None
        else pg_secrets.DEFAULT_TLS_NAMES
    )
    try:
        payload = pg_secrets.prepare_store_secrets(
            arguments.dir,
            tls_names=names,
            database=arguments.database,
            instance_id=arguments.instance_id,
        )
    except pg_secrets.ProvisionError as error:
        return _emit_error(error.code, error.exit_code)
    except PgMigrationError as error:
        return _emit_error(error.code, 4)
    except OSError:
        return _emit_error("filesystem_error", 3)
    except KeyboardInterrupt:
        return _emit_error("secrets_interrupted", 3)
    print(json.dumps(payload, sort_keys=True))
    return 0


@quiet_postgres_driver()
def _run_store_provisioning(arguments: argparse.Namespace) -> int:
    from cairn.catalogue import pg_provisioning
    from cairn.catalogue.pg_migration import _RECREATE, _RECREATE_DEFINITION

    operation = arguments.store_command
    try:
        if operation == "bootstrap":
            outcome = pg_provisioning.bootstrap_store(
                arguments.dir,
                host=arguments.host,
                port=arguments.port,
                database=arguments.database,
                instance_id=arguments.instance_id,
                marker_file=arguments.marker,
            )
        else:
            config = load_config(resolve_config_path(arguments.config, os.environ))
            if config.store is None:
                return _emit_error("postgres_store_required", 4)
            outcome = pg_provisioning.migrate_store(
                config.store, config.instance_id, arguments.owner_password_file
            )
    except ConfigError as error:
        return _emit_config_error(error)
    except pg_provisioning.PgProvisionError as error:
        payload: dict[str, object] = {"status": "error", "code": error.code}
        if error.missing_usage is not None:
            payload["role"], payload["schema"] = error.missing_usage
        if error.code == "catalogue_history_mismatch":
            payload["hint"] = _RECREATE
        if error.code == "catalogue_definition_mismatch":
            payload["hint"] = _RECREATE_DEFINITION
        print(json.dumps(payload, sort_keys=True), file=sys.stderr)
        return error.exit_code
    except KeyboardInterrupt:
        return _emit_error("provisioning_interrupted", 3)
    print(
        json.dumps(
            {"status": "ok", "operation": operation, "outcome": outcome}, sort_keys=True
        )
    )
    return 0


def _run_catalogue_command(command: str, config: CairnConfig) -> int:
    try:
        if command == "migrate":
            result = migrate_catalogue(config, lambda: datetime.now(UTC))
            payload = _migration_payload(result, config.instance_id)
        else:
            report = verify_catalogue(config)
            payload = _verification_payload(report)
    except VerificationError as error:
        exit_code = 3 if error.code == "catalogue_unavailable" else 4
        return _emit_error(error.code, exit_code, detail=error.detail)
    except MigrationError as error:
        return _emit_error(error.code, 4)
    except ConfigError as error:
        return _emit_config_error(error)
    except PackagingError as error:
        return _emit_error(error.code, 4)
    except LeaseError as error:
        return _emit_error("catalogue_unavailable", 3, detail=error.detail)
    except CatalogueStorageError:
        return _emit_error("catalogue_unavailable", 3)
    except Exception:
        return _emit_error("internal_error", 3)
    print(json.dumps(payload, sort_keys=True))
    return 0


def _run_rebuild_index(config: CairnConfig) -> int:
    """P-45: clear the retrieval index and re-project every fact from the
    catalogue, under the instance lease so it cannot run beneath a serving
    instance.

    Exits non-zero on any projection failure. A partial rebuild that
    reported success would be the worst outcome available: the index would
    be quietly missing facts with nothing to say so, and retrieval's
    silent-discard discipline means a caller could never tell.
    """
    if not config.graphiti.enabled:
        return _emit_error("retrieval_index_disabled", 4)

    owner = open_owner(config)
    try:
        owned = owner.acquire()
    except LeaseError as error:
        return _emit_error(error.code, 3 if error.code == "data_unavailable" else 4)
    # Graphiti may query FalkorDB while constructing the adapter. Install the
    # dependency-log quarantine before that boundary so a failed setup query
    # cannot emit its full parameters (I-32).
    logger = configure_logging(sys.stderr)
    owned_index = None
    # R5/I-25: one in-process writer gate for the whole rebuild — the
    # extraction-cache store inside ``_default_index`` and
    # ``CatalogueTransactions`` must serialise on the same lock, not two.
    writer_gate = threading.Lock()
    try:
        store = owned.store
        index, owned_index = _default_index(
            config, store=store, writer_gate=writer_gate, safe_logger=logger
        )
        if index is None:
            return _emit_error("retrieval_index_disabled", 4)
        report = rebuild_index(
            store,
            CatalogueTransactions(
                store,
                writer_gate=writer_gate,
                clock=lambda: datetime.now(UTC),
                uuid_factory=uuid4,
            ),
            index,
            uuid_factory=uuid4,
            chunk_size=config.delivery.chunk_size,
            # Safe events to stderr, the JSON report to stdout: a chunked
            # rebuild that demotes must say so (P-82 gate-4 ruling,
            # 25 August 2026), and only ``projection_bulk_demoted`` and
            # its fellow safe events travel this way.
            logger=logger,
        )
    except AdapterCredentialError as error:
        # Caught ahead of the blanket handler below, which would otherwise
        # turn a nameable credential refusal into "internal_error". This
        # command builds the real adapter too, so I-92 governs it as much
        # as it governs ``serve``.
        return _emit_credential_error(error)
    except (CatalogueStorageError, CatalogueTransactionError):
        return _emit_error("catalogue_unavailable", 3)
    except Exception:
        return _emit_error("internal_error", 3)
    finally:
        # This command builds the real adapter too, so it owns the same
        # driver and event-loop thread the server does and closes it on
        # every exit path it can reach. The process is about to end either
        # way, but a command that leaves a daemon thread and an open
        # connection for interpreter shutdown to deal with is relying on
        # luck rather than releasing what it took.
        #
        # The one path this cannot cover: if ``_default_index`` raises
        # after constructing the adapter internally — the compatibility
        # guards in ``_construct_graphiti`` do exactly that on a
        # graphiti-core version drift — the assignment above never
        # completed, so there is no handle here to close and the driver
        # and its daemon loop thread are left to interpreter shutdown.
        # Bounded, because that raise ends the command (and the process)
        # rather than being retried; closing it properly would mean
        # giving the constructor its own cleanup, not widening this.
        if owned_index is not None:
            owned_index.close()
        owner.release()

    complete = report.failed == 0 and report.unreadable == 0
    # "ok" beside exit 4 told the operator the opposite of what the exit
    # code did, on the one path where the index is left incomplete and
    # believing the wrong one of the two matters most. The counts stay on
    # stdout either way — a partial rebuild is a reportable outcome, not an
    # error with nothing to say.
    print(
        json.dumps(
            {
                "status": "ok" if complete else "partial",
                "instance_id": str(config.instance_id),
                "projected": report.projected,
                "failed": report.failed,
                "unreadable": report.unreadable,
                "superseded_rows": report.superseded_rows,
            },
            sort_keys=True,
        )
    )
    return 0 if complete else 4


def _run_repair_index(config: CairnConfig, *, dry_run: bool) -> int:
    """I-99: re-project only the facts the index owes, uncapped,
    under the instance lease like ``rebuild-index``.

    Enqueues a row per torn or absent fact, then drains the whole outbox
    as a serving instance would on start, until it empties or a pass
    delivers nothing. ``--dry-run`` audits and reports without writing.
    Exits non-zero while anything is still owed, including refused
    episodes no fact explains, which only ``rebuild-index`` clears.
    """
    if not config.graphiti.enabled:
        return _emit_error("retrieval_index_disabled", 4)

    owner = open_owner(config)
    try:
        owned = owner.acquire()
    except LeaseError as error:
        return _emit_error(error.code, 3 if error.code == "data_unavailable" else 4)
    logger = configure_logging(sys.stderr)
    owned_index = None
    writer_gate = threading.Lock()
    delivered = 0
    remaining = 0
    try:
        store = owned.store
        index, owned_index = _default_index(
            config, store=store, writer_gate=writer_gate, safe_logger=logger
        )
        if index is None:
            return _emit_error("retrieval_index_disabled", 4)
        auditor = coverage_auditor(index)
        if auditor is None:
            return _emit_error("repair_unsupported", 4)
        transactions = CatalogueTransactions(
            store,
            writer_gate=writer_gate,
            clock=lambda: datetime.now(UTC),
            uuid_factory=uuid4,
        )
        report = repair_index(
            transactions,
            auditor,
            uuid_factory=uuid4,
            cap=None,
            dry_run=dry_run,
            logger=logger,
        )
        while not dry_run:
            drained = deliver_projection_outbox(
                transactions,
                index,
                clock=lambda: datetime.now(UTC),
                limit=max(100, config.delivery.chunk_size),
                chunk_size=config.delivery.chunk_size,
                logger=logger,
            )
            delivered += drained.delivered
            remaining = drained.remaining
            if remaining == 0 or drained.delivered == 0:
                break
    except AdapterCredentialError as error:
        return _emit_credential_error(error)
    except (CatalogueStorageError, CatalogueTransactionError):
        return _emit_error("catalogue_unavailable", 3)
    except Exception:
        return _emit_error("internal_error", 3)
    finally:
        # The same ownership, and the same uncovered constructor path, as
        # ``_run_rebuild_index``.
        if owned_index is not None:
            owned_index.close()
        owner.release()

    # A dry run drains nothing, so a fact the audit found torn or missing is
    # still owed when a row already covers it (an interrupted repair): only
    # its new rows are in ``targets``.
    owed = len(report.affected) if dry_run else remaining
    complete = owed == 0 and report.unrepairable == 0
    print(
        json.dumps(
            {
                "status": "ok" if complete else "partial",
                "instance_id": str(config.instance_id),
                "dry_run": dry_run,
                "affected": len(report.affected),
                "targets": report.targets,
                "enqueued": report.enqueued,
                "unrepairable": report.unrepairable,
                "delivered": delivered,
                "remaining": remaining,
            },
            sort_keys=True,
        )
    )
    return 0 if complete else 4


def _stage_postgres_index(config: CairnConfig, *, rebuild: bool, dry_run: bool) -> int:
    """``rebuild-index`` and ``repair-index`` on PostgreSQL (plan slice 6,
    decision 11): under the instance lease they only stage durable work,
    then release it, and the serving instance's delivery worker embeds.
    ``rebuild-index`` queues a ``fact-rebuild`` row for every fact and
    clears the index; ``repair-index`` audits and queues what the index
    owes, uncapped, or with ``--dry-run`` only reports it. Neither reads
    the provider key or calls the provider. Taking the lease still needs
    the server stopped."""
    if not config.semantic_enabled:
        return _emit_error("retrieval_index_disabled", 4)
    try:
        owner = open_owner(config)
    except ConfigError as error:
        return _emit_config_error(error)
    except PackagingError as error:
        return _emit_error(error.code, 4)
    except LeaseError as error:
        return _emit_error(error.code, 3, detail=error.detail)
    try:
        owned = owner.acquire()
    except LeaseError as error:
        return _emit_error(
            error.code,
            3 if error.code == "data_unavailable" else 4,
            detail=error.detail,
        )
    logger = configure_logging(sys.stderr)
    payload: dict[str, object] = {
        "status": "ok",
        "instance_id": str(config.instance_id),
    }
    index = None
    try:
        # The owner compared the stored identity before it published,
        # and refused a mismatch above. Asked again of the store itself:
        # a configuration pointed at another instance's database must not
        # stage work in it or clear its index.
        if owned.store.describe().instance_id != str(config.instance_id):
            return _emit_error("instance_mismatch", 4)
        transactions = CatalogueTransactions(
            owned.store,
            writer_gate=threading.Lock(),
            clock=lambda: datetime.now(UTC),
            uuid_factory=uuid4,
        )
        assert config.semantic is not None
        index = offline_index(
            transactions,
            config.mode,
            recipe=resolve_embedding_recipe(config),
            question_vectors=config.semantic.question_vectors,
        )
        if rebuild:
            superseded, queued = stage_rebuild(
                owned.store, transactions, index, uuid_factory=uuid4
            )
            payload |= {"queued": queued, "superseded_rows": superseded}
        else:
            if not dry_run:
                index.check_space()
            report = repair_index(
                transactions,
                index,
                uuid_factory=uuid4,
                cap=None,
                dry_run=dry_run,
                logger=logger,
            )
            payload |= {
                "dry_run": dry_run,
                "affected": len(report.affected),
                "targets": report.targets,
                "queued": report.enqueued,
                "unrepairable": report.unrepairable,
            }
            if dry_run and report.affected:
                payload["status"] = "partial"
    except PostgresIndexError as error:
        if error.code == REBUILD_REQUIRED:
            return _emit_error(REBUILD_REQUIRED, 4)
        return _emit_error("catalogue_unavailable", 3)
    except (CatalogueStorageError, CatalogueTransactionError):
        return _emit_error("catalogue_unavailable", 3)
    except Exception:
        return _emit_error("internal_error", 3)
    finally:
        if index is not None:
            index.close()
        owner.release()
    print(json.dumps(payload, sort_keys=True))
    return 0 if payload["status"] == "ok" else 4


def _run_backup(config: CairnConfig, output: Path) -> int:
    """P-65: the coordinated backup bundle, as a local command that never
    becomes an HTTP route (I-35). Runs beside a live ``serve`` without the
    data-directory lease; the ``BEGIN IMMEDIATE`` barrier inside
    ``create_backup`` is what fixes the audit boundary."""
    try:
        result = create_backup(config, output, clock=lambda: datetime.now(UTC))
    except BackupError as error:
        return _emit_error(error.code, 4)
    except CatalogueContention:
        # Another writer outlasted the busy timeout while the barrier was
        # being taken — the I-49 retryable failure, surfaced by its code.
        return _emit_error("dependency_unavailable", 3)
    except CatalogueStorageError:
        return _emit_error("catalogue_unavailable", 3)
    except Exception:
        return _emit_error("internal_error", 3)
    print(json.dumps(_backup_payload(result), sort_keys=True))
    return 0


def _backup_payload(result: BackupResult) -> dict[str, object]:
    return {
        "status": "ok",
        "operation": "backup",
        "instance_id": str(result.instance_id),
        "bundle": str(result.bundle_path),
        # The measured barrier window P-65 requires the acceptance run to
        # record; the command is where the measurement exists.
        "barrier_ms": round(result.barrier_ms, 3),
        "members": [
            {
                "name": member.name,
                "bytes": member.byte_count,
                "sha256": member.sha256,
            }
            for member in result.members
        ],
    }


# Every restore refusal raised after the lease is taken leaves the target
# dirty and so carries P-66's recovery instruction. Four are post-install
# and leave the members in place for diagnosis — including a boundary
# read the installed catalogue refuses, and a lease release that fails
# after a restore that otherwise succeeded; ``install_failed`` can leave
# a partly written member, and even ``digest_mismatch`` — which installs
# nothing — leaves the lease file, which is enough to make the next
# attempt refuse the directory as non-empty. The target is a disposable
# empty volume, so the answer is the same in every case: delete it and
# retry (P-66's failure posture). Refusals before the lease leave the
# directory untouched and carry no recovery.
_DIRTY_TARGET_RESTORE_CODES = frozenset(
    {
        "digest_mismatch",
        "install_failed",
        "attic_integrity_failed",
        "audit_boundary_mismatch",
        "audit_boundary_unreadable",
        "lease_release_failed",
    }
)


def _run_restore(config: CairnConfig, bundle: Path) -> int:
    """P-66: the inverse local command (I-35), targeting a replacement
    deployment. Refusals before install leave the data directory holding
    at most the lease file; failures after install leave the members for
    diagnosis."""
    try:
        result = restore_bundle(config, bundle)
    except RestoreError as error:
        payload: dict[str, object] = {"status": "error", "code": error.code}
        if error.member is not None:
            payload["member"] = error.member
        if error.recovery_required or error.code in _DIRTY_TARGET_RESTORE_CODES:
            payload["recovery"] = "delete_data_directory_and_retry"
        print(json.dumps(payload, sort_keys=True), file=sys.stderr)
        return 4
    except VerificationError as error:
        # Reachable only after the members are installed; the files stay.
        print(
            json.dumps(
                {
                    "status": "error",
                    "code": error.code,
                    "recovery": "delete_data_directory_and_retry",
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 3 if error.code == "catalogue_unavailable" else 4
    except LeaseError as error:
        return _emit_error(error.code, 3 if error.code == "data_unavailable" else 4)
    except CatalogueStorageError:
        return _emit_error("catalogue_unavailable", 3)
    except Exception:
        return _emit_error("internal_error", 3)
    print(json.dumps(_restore_payload(result), sort_keys=True))
    return 0


def _restore_payload(result: RestoreResult) -> dict[str, object]:
    return {
        "status": "ok",
        "operation": "restore",
        "instance_id": str(result.instance_id),
        "bundle": str(result.bundle_path),
        "members": [
            {
                "name": member.name,
                "bytes": member.byte_count,
                "sha256": member.sha256,
            }
            for member in result.members
        ],
        # The verified boundary (P-66 step 7): the installed catalogue's
        # heads, proven equal to the manifest's declaration.
        "audit_boundary": [
            {
                "chain_kind": head.chain_kind,
                "chain_identity": head.chain_identity,
                "sequence": head.sequence,
                "head_digest": head.head_digest,
            }
            for head in result.audit_boundary
        ],
    }


# PostgreSQL backup and restore (plan slice 8, PR 8.7). Exit 3 for an
# unavailable dependency, a timeout, an interrupt or an unknown outcome;
# exit 4 for every other closed refusal, as ``_run_store_move`` splits them.
_PG_BACKUP_EXIT_3 = frozenset({"data_unavailable", "tool_failed", "tool_timeout"})
_PG_RESTORE_EXIT_3 = _PG_BACKUP_EXIT_3 | {
    "restore_interrupted",
    "load_outcome_unknown",
    "post_load_outcome_unknown",
    "activation_outcome_unknown",
}

# What restore guarantees about its target for each code, as ``recovery``
# (the vocabulary of ``store move``). ``restore_pg_bundle`` does not say
# which step refused, so a code raised both before and after the load
# carries the weaker guarantee, ``owner_check_required``, the default.
# Refused before the load started: no Cairn schema was created by this run,
# and the same target can be used again once the cause is fixed. Every
# ``tool_`` code is here too: a tool failure during the load itself is
# reported as ``load_failed`` or ``load_outcome_unknown``.
_RESTORE_TARGET_UNTOUCHED = frozenset(
    {
        "archive_invalid",
        "bundle_incompatible",
        "bundle_unreadable",
        "credentials_unavailable",
        "digest_mismatch",
        # A known rollback: no Cairn schema and no load session remain.
        "load_failed",
        "manifest_invalid",
        "postgres_version_unsupported",
        "provenance_unattested",
        "restore_called_while_handling_error",
        "stage_failed",
    }
)
# Raised only after the load committed: the target holds this run's data,
# has no activation receipt, and start-up refuses it (store_not_activated).
# Restore cannot continue on it; recreate it empty and restore again.
_RESTORE_TARGET_LOADED = frozenset(
    {
        "activation_failed",
        "audit_boundary_mismatch",
        "catalogue_definition_mismatch",
        "catalogue_history_mismatch",
        "catalogue_identity_mismatch",
        "catalogue_not_migrated",
        "post_load_failed",
        "post_load_outcome_unknown",
        "store_default_privileges",
        "store_durability_invalid",
        "store_not_activated",
        "store_public_create",
        "store_role_defaults",
        "target_in_use",
        "verification_failed",
        "verification_superseded",
    }
)
# The verdict restore records for its last commit reaches the caller as the
# refusal's only note when it differs from the refusal (Operator's ruling 5 for
# PR 8.5). It decides the recovery over the code.
_RESTORE_SETTLEMENT_RECOVERY = {
    "post_load_committed": "restore_target_dirty",
    "post_load_failed": "restore_target_dirty",
    "post_load_outcome_unknown": "restore_target_dirty",
    "activation_failed": "restore_target_dirty",
    "target is activated": "preserve_target",
    "activation_receipt_conflict": "preserve_target",
}
_ACTIVATION_UNKNOWN_NOTE = "activation_outcome_unknown: "


def _emit_pg_error(code: str, exit_code: int, **fields: str) -> int:
    """One closed line on stderr. If stderr itself fails, the line stays
    with the exit status (``_MoveExit``) and no traceback is printed."""
    return _emit_move_error({"status": "error", "code": code, **fields}, exit_code)


def _sigint_handler() -> object | None:
    """SIGINT's handler, or None where this thread cannot change it."""
    if threading.current_thread() is not threading.main_thread():
        return None
    return signal.getsignal(signal.SIGINT)


def _ignore_sigint(previous: object | None) -> None:
    """Once the engine has finished, Ctrl-C is ignored until the one
    report line is written: a reader that stopped reading is ended by
    SIGTERM, which is left alone."""
    if previous is not None:
        signal.signal(signal.SIGINT, signal.SIG_IGN)


def _restore_sigint(previous: object | None) -> None:
    if previous is not None:
        signal.signal(signal.SIGINT, cast(Any, previous))


def _report_pg_success(payload: dict[str, object], failure: dict[str, str]) -> int:
    """The success line on stdout, written once. The operation has already
    succeeded, so if the stream is closed or broken, ``failure``'s closed
    fields say so on stderr with exit 3 (as ``store move`` does)."""
    try:
        _write_move_line(sys.stdout, json.dumps(payload, sort_keys=True))
    except (OSError, ValueError):
        return _emit_move_error({"status": "error", **failure}, 3)
    return 0


def _run_pg_backup(config: CairnConfig, output: Path, password: Path | None) -> int:
    """A PostgreSQL bundle from one exported snapshot, beside a live
    ``serve`` (I-17 as amended for PostgreSQL): no lease and no barrier.
    Nothing is read or created before the password file is known. The
    driver's own log lines (a failed query cancellation on Ctrl-C names
    the server's address) are filtered as restore filters them."""
    if password is None:
        return _emit_error("invalid_arguments", 2)
    try:
        from cairn.operations.pg_backup import PgBackupError, create_pg_backup
    except KeyboardInterrupt:
        return _emit_pg_error("backup_interrupted", 3)
    except Exception:
        return _emit_pg_error("internal_error", 3)
    previous = _sigint_handler()
    try:
        try:
            with quiet_postgres_driver():
                result = create_pg_backup(
                    config,
                    output,
                    backup_password_file=password,
                    clock=lambda: datetime.now(UTC),
                )
                _ignore_sigint(previous)
        except PgBackupError as error:
            _ignore_sigint(previous)
            exit_code = 3 if error.code in _PG_BACKUP_EXIT_3 else 4
            if error.detail:
                return _emit_pg_error(error.code, exit_code, detail=error.detail)
            return _emit_pg_error(error.code, exit_code)
        except KeyboardInterrupt:
            _ignore_sigint(previous)
            return _emit_pg_error("backup_interrupted", 3)
        except Exception:
            _ignore_sigint(previous)
            return _emit_pg_error("internal_error", 3)
        bundle = str(result.bundle_path)
        return _report_pg_success(
            {
                "status": "ok",
                "operation": "backup",
                "store": "postgres",
                "instance_id": str(result.instance_id),
                "bundle": bundle,
                "members": [
                    {
                        "name": member.name,
                        "bytes": member.byte_count,
                        "sha256": member.sha256,
                    }
                    for member in result.members
                ],
                "audit_boundary": [
                    {
                        "chain_kind": head.chain_kind,
                        "chain_identity": head.chain_identity,
                        "sequence": head.sequence,
                        "head_digest": head.head_digest,
                    }
                    for head in result.audit_boundary
                ],
            },
            {"code": "backup_report_failed", "bundle": bundle},
        )
    finally:
        _restore_sigint(previous)


def _restore_recovery(
    code: str, notes: object, evidence_pattern: re.Pattern[str]
) -> tuple[str, str | None]:
    """The recovery for a refusal or an interrupt, and the activation
    evidence (run ID and staged archive digest) when the verdict of the
    activation commit is unknown. Only closed notes are read."""
    if isinstance(notes, list) and len(notes) == 1 and type(notes[0]) is str:
        note: str = notes[0]
        if note in _RESTORE_SETTLEMENT_RECOVERY:
            return _RESTORE_SETTLEMENT_RECOVERY[note], None
        evidence = note.removeprefix(_ACTIVATION_UNKNOWN_NOTE)
        if evidence != note and evidence_pattern.fullmatch(evidence):
            return "owner_check_required", evidence
    if code == "activation_receipt_conflict":
        return "preserve_target", None
    if code in _RESTORE_TARGET_UNTOUCHED or code.startswith("tool_"):
        return "fix_and_retry", None
    if code in _RESTORE_TARGET_LOADED:
        return "restore_target_dirty", None
    return "owner_check_required", None


def _emit_restore_refusal(
    code: str, notes: object, detail: str, evidence_pattern: re.Pattern[str]
) -> int:
    recovery, evidence = _restore_recovery(code, notes, evidence_pattern)
    fields = {"recovery": recovery}
    if detail:
        fields["detail"] = detail
    elif evidence is not None:
        fields["detail"] = evidence
    return _emit_pg_error(code, 3 if code in _PG_RESTORE_EXIT_3 else 4, **fields)


def _run_pg_restore(
    config: CairnConfig, bundle: Path, password: Path | None, *, attested: bool
) -> int:
    """Load an attested PostgreSQL bundle into a dedicated empty database,
    verify it and activate it. Nothing is read or opened before the owner's
    password file is known; a missing ``--attest-trusted-source`` is the
    engine's own refusal, in its own order."""
    if password is None:
        return _emit_error("invalid_arguments", 2)
    try:
        from cairn.operations.pg_restore import (
            _ACTIVATION_EVIDENCE,
            PgRestoreError,
            restore_pg_bundle,
        )
    except KeyboardInterrupt:
        # The engine never ran: the target is untouched.
        return _emit_pg_error("restore_interrupted", 3, recovery="fix_and_retry")
    except Exception:
        return _emit_pg_error("internal_error", 3, recovery="fix_and_retry")
    previous = _sigint_handler()
    try:
        try:
            result = restore_pg_bundle(
                config,
                bundle,
                owner_password_file=password,
                attest_trusted_source=attested,
            )
            _ignore_sigint(previous)
        except PgRestoreError as error:
            _ignore_sigint(previous)
            notes = getattr(error, "__notes__", None)
            return _emit_restore_refusal(
                error.code, notes, error.detail, _ACTIVATION_EVIDENCE
            )
        except KeyboardInterrupt as error:
            _ignore_sigint(previous)
            notes = getattr(error, "__notes__", None)
            return _emit_restore_refusal(
                "restore_interrupted", notes, "", _ACTIVATION_EVIDENCE
            )
        except Exception:
            _ignore_sigint(previous)
            return _emit_pg_error("internal_error", 3, recovery="owner_check_required")
        run_id = str(result.run_id)
        return _report_pg_success(
            {
                "status": "ok",
                "operation": "restore",
                "store": "postgres",
                "instance_id": str(config.instance_id),
                "bundle": str(bundle),
                "run_id": run_id,
                "pending_projection": result.pending_projection,
            },
            # The target is activated; only this report was lost.
            {
                "code": "restore_report_failed",
                "recovery": "preserve_target",
                "run_id": run_id,
            },
        )
    finally:
        _restore_sigint(previous)


def _run_bootstrap_command(
    command: str,
    config: CairnConfig,
    arguments: argparse.Namespace,
) -> int:
    try:
        if command == "bootstrap":
            bootstrap_result = bootstrap_realm(
                config,
                realm_id=cast(str, arguments.realm),
                label=cast(str, arguments.label),
                clock=lambda: datetime.now(UTC),
                uuid_factory=uuid4,
                entropy=secrets.token_bytes,
            )
            payload = _bootstrap_payload(bootstrap_result, config.instance_id)
        else:
            recovery_result = recover_realm(
                config,
                realm_id=cast(str, arguments.realm),
                principal_id=cast(UUID | None, arguments.principal),
                label=cast(str | None, arguments.label),
                clock=lambda: datetime.now(UTC),
                uuid_factory=uuid4,
                entropy=secrets.token_bytes,
            )
            payload = _recovery_payload(recovery_result, config.instance_id)
    except BootstrapError as error:
        return _emit_error(error.code, 4)
    except CatalogueTransactionError as error:
        return _emit_error(error.code, 3)
    except ConfigError as error:
        return _emit_config_error(error)
    except PackagingError as error:
        return _emit_error(error.code, 4)
    except LeaseError as error:
        return _emit_error("catalogue_unavailable", 3, detail=error.detail)
    except CatalogueStorageError:
        return _emit_error("catalogue_unavailable", 3)
    except Exception:
        return _emit_error("internal_error", 3)
    print(json.dumps(payload, sort_keys=True))
    return 0


def _bootstrap_payload(
    result: BootstrapResult,
    instance_id: UUID,
) -> dict[str, object]:
    return {
        "status": "ok",
        "operation": "bootstrap",
        "instance_id": str(instance_id),
        "realm_id": result.realm_id,
        "principal_id": str(result.principal_id),
        "credential_id": str(result.credential_id),
        "grant_ids": [str(grant_id) for grant_id in result.grant_ids],
        "token": result.token,
    }


def _recovery_payload(
    result: RecoveryResult,
    instance_id: UUID,
) -> dict[str, object]:
    return {
        "status": "ok",
        "operation": "recover",
        "instance_id": str(instance_id),
        "realm_id": result.realm_id,
        "principal_id": str(result.principal_id),
        "grant_id": str(result.grant_id),
        "credential_id": (
            None if result.credential_id is None else str(result.credential_id)
        ),
        "token": result.token,
    }


def _migration_payload(
    result: Created | Advanced | Current,
    instance_id: UUID,
) -> dict[str, object]:
    if isinstance(result, Created):
        starting_version = 0
    elif isinstance(result, Advanced):
        starting_version = result.previous_version
    else:
        starting_version = result.version
    return {
        "status": "ok",
        "operation": "migrate",
        "instance_id": str(instance_id),
        "starting_version": starting_version,
        "ending_version": result.version,
        "applied_versions": list(range(starting_version + 1, result.version + 1)),
    }


def _verification_payload(report: VerificationReport) -> dict[str, object]:
    """The inventory of a verification that found nothing. On PostgreSQL it
    also carries the Attic's search check, apart from custody, which has
    passed: its outcome (``search_consistent``, ``search_drift`` or
    ``search_check_incomplete``) and its counts, never a finding and never
    another exit status. With ``semantic:`` the semantic index's counts
    follow in the same way (``index_consistent``, ``index_behind`` or
    ``index_check_incomplete``)."""
    payload: dict[str, object] = {
        "status": "ok",
        "operation": "verify",
        "schema_version": report.schema_version,
        "instance_id": str(report.instance_id),
        "realm_count": report.realm_count,
        "event_count": report.event_count,
        "idempotency_count": report.idempotency_count,
        "principal_count": report.principal_count,
        "credential_count": report.credential_count,
        "grant_count": report.grant_count,
        "assertion_count": report.assertion_count,
        "fact_count": report.fact_count,
        "invalidation_count": report.invalidation_count,
        "evidence_count": report.evidence_count,
        "evidence_outbox_depth": report.evidence_outbox_depth,
        "projection_outbox_depth": report.projection_outbox_depth,
    }
    loops = report.supersession
    if loops is not None:
        # Never a finding and never another exit status: the rows are
        # append-only, and correct refuses to write new ones (v2.0.2).
        payload["supersession"] = {
            "outcome": loops.outcome,
            "self_superseded": loops.self_superseded,
            "looped": loops.looped,
            "fact_ids": list(loops.fact_ids),
        }
    search = report.attic_search
    if search is not None:
        payload["attic_search"] = {
            "outcome": search.outcome,
            "searchable": search.searchable,
            "unsearchable": search.unsearchable,
            "missing": search.missing,
            "mismatched": search.mismatched,
        }
    coverage = report.index_coverage
    if coverage is not None:
        payload["semantic_index"] = {
            "outcome": coverage.outcome,
            "indexed": coverage.indexed,
            "missing": coverage.missing,
            "defective": coverage.defective,
        }
    return payload


def _emit_credential_error(error: AdapterCredentialError) -> int:
    """I-92's startup refusal, as the operator sees it: the code, the
    convention file name that is wrong, and nothing read out of the file.
    Exit 3 — the dependency-unavailable class the catalogue and data
    directory already use, because a broken Secret mount is an absent
    dependency and not a malformed request."""
    print(
        json.dumps(
            {"status": "error", "code": error.code, "credential": error.credential},
            sort_keys=True,
        ),
        file=sys.stderr,
    )
    return 3


# The exit status of a server that stopped because its lease was lost.
_LEASE_LOST_EXIT = 3


class _Server(uvicorn.Server):
    """uvicorn's server, which tells the application as soon as exit is
    asked for, by a signal or by ``request_exit``, so that the semantic
    index starts no further provider call while requests drain (ruling 7;
    design note 2b, decision 1). uvicorn's own handling, ``should_exit``
    and ``force_exit`` on a second SIGINT, is unchanged."""

    def __init__(
        self, config: uvicorn.Config, begin_shutdown: Callable[[], None]
    ) -> None:
        super().__init__(config)
        self._begin_shutdown = begin_shutdown

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        # Safe in a signal handler: ``begin_shutdown`` acts once and never
        # waits for an earlier call of itself.
        self._begin_shutdown()
        super().handle_exit(sig, frame)

    def request_exit(self) -> None:
        self._begin_shutdown()
        self.should_exit = True


def _serve(config: CairnConfig) -> int:
    """What ``uvicorn.run`` did, with the server built here so that the
    application can ask it to exit: on a lost lease the lifespan's
    heartbeat calls ``request_exit``, which, as a signal does, first calls
    the application's ``begin_shutdown``, then sets ``should_exit`` and lets
    uvicorn shut down through the lifespan as on a signal. No signal is
    raised, and the command then exits with ``_LEASE_LOST_EXIT``. The
    application is built before the server, so the callback reaches the
    server through a holder. Serving one application, it alone has the
    lifespan freeze the garbage collector once started.

    A refusal while the application is built (a host that resolves to
    nothing, an unreadable packaged migration set) and a refusal of
    ownership in the lifespan are printed as the closed refusal, with the
    store's closed start-up code as ``detail`` where there is one, and
    exit 3, as every start failure does."""
    servers: list[_Server] = []
    asked: list[bool] = []

    def request_exit() -> None:
        asked.append(True)
        for server in servers:
            server.request_exit()

    try:
        application = build_application(
            config, request_exit=request_exit, freeze_after_start=True
        )
    except AdapterCredentialError as error:
        return _emit_credential_error(error)
    except EmbeddingError as error:
        # The provider key or the environment refused by the embedder: its
        # closed code only, never the key.
        return _emit_error(error.code, _UVICORN_STARTUP_FAILURE)
    except ConfigError as error:
        return _emit_config_error(error)
    except LeaseError as error:
        return _emit_error(error.code, _UVICORN_STARTUP_FAILURE, detail=error.detail)
    except PackagingError as error:
        return _emit_error(error.code, _UVICORN_STARTUP_FAILURE)
    server = _Server(
        uvicorn.Config(
            application,
            host=config.http.host,
            port=config.http.port,
            workers=1,
            access_log=False,
            lifespan="on",
            log_config=UVICORN_LOGGING_CONFIG,
            proxy_headers=False,
        ),
        application.state.begin_shutdown,
    )
    servers.append(server)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        # As uvicorn.run ends a server that did not start; uvicorn's own
        # log of the failure is not shown (UVICORN_LOGGING_CONFIG).
        state = getattr(application, "state", None)
        refusal = getattr(state, "start_refusal", None)
        if isinstance(refusal, StartRefusal):
            if refusal.credential is not None:
                return _emit_credential_error(
                    AdapterCredentialError(refusal.code, refusal.credential)
                )
            if refusal.code in get_args(EmbeddingCode):
                return _emit_error(refusal.code, _UVICORN_STARTUP_FAILURE)
            _emit_error(refusal.code, _UVICORN_STARTUP_FAILURE, detail=refusal.detail)
        sys.exit(_UVICORN_STARTUP_FAILURE)
    # The application asks to exit only when it lost ownership of its
    # catalogue: not a clean stop, so a supervisor that restarts on failure
    # starts a new process, which takes the lease again or is refused.
    if asked:
        return _emit_error("lease_lost", _LEASE_LOST_EXIT)
    return 0


def _emit_config_error(error: ConfigError) -> int:
    """A configuration refusal: its code, the field it is about when known
    and the refused environment variable's name, and nothing of a value."""
    payload = {"status": "error", "code": error.code}
    if error.field is not None:
        payload["field"] = error.field
    if error.variable is not None:
        payload["variable"] = error.variable
    print(json.dumps(payload, sort_keys=True), file=sys.stderr)
    return 2


def _emit_error(code: str, exit_code: int, *, detail: object = None) -> int:
    """A closed refusal. ``detail`` is shown only when it is one of the
    store's closed start-up refusal codes (``shown_detail``)."""
    payload = {"status": "error", "code": code}
    shown = shown_detail(detail)
    if shown is not None:
        payload["detail"] = shown
    print(json.dumps(payload, sort_keys=True), file=sys.stderr)
    return exit_code


def run() -> NoReturn:
    raise SystemExit(main())
