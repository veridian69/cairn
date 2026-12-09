"""The installed move command, including its source and ownership boundaries."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import hashlib
import inspect
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import tomllib
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from types import FrameType, SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import anyio
import psycopg
import pytest
import yaml
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from psycopg import sql
from support.pg_relay import Mode, Relay
from support.postgres import PostgresDatabase, Unavailable, find_docker, server_for
from support.store import catalogue_store
from test_backup_cli import (
    _restore_config,
    _settled_test_session,
    _wait_for,
    _wait_for_test_app_sessions,
)
from test_restore_cli import NOW, make_config, rest_ingest, seed

from cairn.catalogue import pg_migration
from cairn.catalogue.pg_lease import READ_GATE
from cairn.catalogue.pg_privileges import PgPrivilegeError, load_privilege_manifest
from cairn.catalogue.sqlite import CATALOGUE_FILENAME
from cairn.catalogue.transactions import CatalogueTransactions
from cairn.catalogue.verification import VerificationError
from cairn.evidence.attic import ATTIC_FILENAME, SqliteAttic
from cairn.evidence.delivery import deliver_evidence_outbox
from cairn.legacy_sqlite import open_schema13
from cairn.operations import move, move_load, pg_restore
from cairn.operations.backup import MANIFEST_FILENAME, create_backup
from cairn.operations.move_inventory import TableDigest
from cairn.operations.restore import restore_bundle
from cairn.runtime import cli, composition, delivery, ownership
from cairn.runtime.config import SemanticConfig, load_config
from cairn.runtime.lease import DataDirectoryLease, LeaseError

_CANARY = "Synthetic move fixture canary for data boundaries"
_ATTIC_MARKER = "Synthetic-private-Attic-canary"
_PASSWORD_MARKER = "synthetic-PG-owner-password-canary"
_PATH_MARKER = "synthetic-private-path-canary"
type Raw = psycopg.Connection[Any]


@pytest.fixture
def source(tmp_path: Path) -> Path:
    config = make_config(tmp_path / "sqlite")
    seed(config)
    return config.paths.data


@pytest.fixture
def move_database(postgres_empty_database: PostgresDatabase) -> PostgresDatabase:
    database = postgres_empty_database
    # Same database-local logging controls as the load library tests.
    with _settled_test_session(database) as admin:
        for name, value in (
            ("log_error_verbosity", "terse"),
            ("log_min_error_statement", "panic"),
            ("log_statement", "none"),
            ("log_parameter_max_length", "0"),
            ("log_parameter_max_length_on_error", "0"),
        ):
            admin.execute(
                sql.SQL("ALTER DATABASE {} SET {} = {}").format(
                    sql.Identifier(database.dbname),
                    sql.Identifier(name),
                    sql.Literal(value),
                )
            )
    return database


class MoveCase:
    def __init__(
        self, path: Path, source: Path, database: PostgresDatabase | None = None
    ):
        self.config, self.password = _restore_config(path, database)
        self.config_file = path / "move.yaml"
        self.destination = path / "move-receipts"
        self.source = source
        self.emitted: list[str] = []

    def arguments(self, *, bundle: Path | None = None) -> list[str]:
        self.config_file.write_text(yaml.safe_dump(self.config.model_dump(mode="json")))
        return [
            "store",
            "move",
            "--config",
            str(self.config_file),
            "--owner-password-file",
            str(self.password),
            "--receipt",
            str(self.destination),
            *(
                ["--source-dir", str(self.source)]
                if bundle is None
                else ["--bundle", str(bundle)]
            ),
        ]

    def run(self, *, bundle: Path | None = None) -> None:
        move.move_store(
            self.config,
            source_dir=self.source if bundle is None else None,
            bundle=bundle,
            owner_password_file=self.password,
            receipt_dir=self.destination,
            show_receipt=self.emitted.append,
        )

    def refused(self, code: str, *, bundle: Path | None = None) -> move.MoveError:
        with pytest.raises(move.MoveError) as failure:
            self.run(bundle=bundle)
        assert failure.value.code == code
        assert failure.value.__cause__ is failure.value.__context__ is None
        return failure.value


def _child(
    args: list[str], script: str = "", *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    command = (
        [sys.executable, "-c", script]
        if script
        else [str(Path(sys.executable).with_name("cairn"))]
    )
    return subprocess.run(
        [*command, *args],
        capture_output=True,
        text=True,
        timeout=45,
        env=env,
        check=False,
    )


@pytest.fixture
def case(tmp_path: Path, source: Path) -> MoveCase:
    return MoveCase(tmp_path, source)


@pytest.fixture
def live(tmp_path: Path, source: Path, move_database: PostgresDatabase) -> MoveCase:
    return MoveCase(tmp_path, source, move_database)


@pytest.mark.parametrize("defect", ["schema", "chain", "leased", "bundle"])
def test_source_refusals_stop_before_login(
    case: MoveCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    logins = []
    monkeypatch.setattr(move, "_logins", lambda *_: logins.append(True))
    bundle = None
    lease = DataDirectoryLease(case.source, case.config.instance_id)
    try:
        if defect == "leased":
            lease.acquire()
            code = "already_locked"
        elif defect == "bundle":
            config = case.config.model_copy(
                update={
                    "store": None,
                    "paths": case.config.paths.model_copy(update={"data": case.source}),
                }
            )
            bundle = create_backup(
                config, tmp_path / "backups", clock=lambda: NOW
            ).bundle_path
            with (bundle / CATALOGUE_FILENAME).open("ab") as member:
                member.write(b"damaged")
            code = "digest_mismatch"
        else:
            if defect == "chain":
                asyncio.run(_source_with_facts(case))
            with (
                closing(
                    sqlite3.connect(case.source / CATALOGUE_FILENAME)
                ) as connection,
                connection,
            ):
                if defect == "schema":
                    connection.execute("CREATE INDEX modified ON facts (fact_id)")
                    code = "source_schema_invalid"
                else:
                    (trigger,) = connection.execute(
                        "SELECT sql FROM sqlite_schema WHERE name = 'trg_audit_events_no_update'"
                    ).fetchone()
                    connection.execute("DROP TRIGGER trg_audit_events_no_update")
                    connection.execute(
                        "UPDATE audit_events SET previous_hash = randomblob(32)"
                    )
                    connection.execute(trigger)
                    code = "audit_projection_invalid"
        assert case.refused(code, bundle=bundle).recovery == "fix_and_retry"
        assert not logins
        if defect == "leased":
            assert not case.destination.exists()
        else:
            assert list(case.destination.iterdir()) == []
    finally:
        lease.release()


@pytest.mark.parametrize("kind", ["checkout", "source", "mode", "unwritable", "alias"])
def test_receipt_is_preflighted_before_login(
    case: MoveCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    logins = []
    monkeypatch.setattr(move, "_logins", lambda *_: logins.append(True))
    if kind in {"checkout", "alias"}:
        fake = tmp_path / "checkout"
        fake.mkdir()
        (fake / ".git").touch()
        if kind == "alias":
            alias = tmp_path / "alias"
            alias.symlink_to(fake, target_is_directory=True)
            fake = alias
        case.destination = fake / "new"
        code = "move_receipt_in_checkout"
    elif kind == "source":
        case.destination = case.source / "new"
        code = "move_receipt_in_source"
    else:
        case.destination.mkdir(mode=0o755 if kind == "mode" else 0o700)
        if kind == "unwritable":
            monkeypatch.setattr(move, "_receipt_scratch", lambda *_: _no_space())
        code = "move_receipt_unavailable"
    case.refused(code)
    assert not logins


@contextmanager
def _no_space() -> Iterator[None]:
    raise OSError("private path")
    yield


def test_login_builds_from_manifest_and_resolves_endpoint_once(
    case: MoveCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    addresses: list[tuple[str, int]] = []
    store = case.config.store
    assert store is not None

    def hostaddr(host: str, port: int) -> str:
        addresses.append((host, port))
        return "127.0.0.1"

    monkeypatch.setattr(ownership, "resolve_hostaddr", hostaddr)
    monkeypatch.setenv("PGOPTIONS", "-c session_replication_role=replica")
    baseline = pg_migration.load_pg_migration_set()
    owner, app = move._logins(store, case.password, baseline)
    assert addresses == [(store.host, store.port)]
    assert owner.user == baseline.roles.owner and app.user == baseline.roles.app
    assert owner.password.reveal() == case.password.read_text().strip()
    assert dict(owner.parameters) == dict(app.parameters) | {
        "options": f"-c lock_timeout={pg_migration.LOCK_TIMEOUT}"
    }
    monkeypatch.setenv("PGSERVICE", _CANARY)
    case.refused("store_environment_override")
    assert len(addresses) == 1


def test_move_config_refusal_omits_caller_text(
    case: MoveCase, capsys: pytest.CaptureFixture[str]
) -> None:
    args = case.arguments()
    case.config_file.write_text(f"{_CANARY}: a\n{_CANARY}: b\n")
    assert cli.main(args) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert json.loads(output.err) == {"status": "error", "code": "duplicate_key"}


@pytest.mark.parametrize("spelling", [["store", "move"], ["store-move"]])
def test_move_help_names_the_effective_grants_check(
    capsys: pytest.CaptureFixture[str],
    spelling: list[str],
) -> None:
    assert cli.main([*spelling, "--source-dir", _PATH_MARKER, "--help"]) == 0
    output = capsys.readouterr()
    assert "check the effective object grants" in " ".join(output.out.split())
    assert _PATH_MARKER not in output.out and not output.err


@pytest.mark.parametrize("spelling", [["store", "move"], ["store-move"]])
def test_move_help_preserves_success_with_a_closed_stdout_pipe(
    spelling: list[str],
) -> None:
    result = _child(
        [*spelling, "--help"],
        """
import os
import sys

from cairn.runtime import cli

reader, writer = os.pipe()
os.close(reader)
os.dup2(writer, 1)
os.close(writer)
sys.exit(cli.main(sys.argv[1:]))
""",
    )
    assert result.returncode == 0 and result.stdout == result.stderr == ""


@pytest.mark.parametrize("spelling", [["store", "move"], ["store-move"]])
@pytest.mark.parametrize("fault", ["import_error", "sigint", "logging", "short_write"])
def test_cold_move_dispatch_returns_closed_error(
    spelling: list[str], fault: str
) -> None:
    result = _child(
        [fault, *spelling, "--source-dir", _PATH_MARKER],
        """
import builtins
import io
import logging
import os
import signal
import sys

from cairn.runtime import cli

name = "cairn.operations.move"
assert name not in sys.modules
fault = sys.argv[1]
attempts = []
original = builtins.__import__

if fault == "logging":
    logging.basicConfig(format="%(message)s")

    class LoggingStderr(io.StringIO):
        def write(self, line):
            logging.warning("%s", line.rstrip("\\n"), exc_info=sys.exception() is not None)
            return len(line)

    sys.stderr = LoggingStderr()
elif fault == "short_write":
    class ShortStderr(io.StringIO):
        def write(self, line):
            return super().write(line[:4])

    sys.stderr = ShortStderr()

def inject(module, *args, **kwargs):
    if module == name:
        attempts.append(module)
        if fault == "sigint":
            os.kill(os.getpid(), signal.SIGINT)
        raise ImportError(sys.argv[-1])
    return original(module, *args, **kwargs)

builtins.__import__ = inject
status = cli.main(sys.argv[2:])
assert attempts == [name]
if fault == "short_write":
    assert isinstance(status, cli._MoveExit)
    assert status.diagnostic == {
        "status": "error", "code": "move_failed", "recovery": "fix_and_retry",
    }
    assert sys.stderr.getvalue() == '{"co'
sys.exit(status)
""",
    )
    assert result.returncode == 3 and result.stdout == ""
    if fault == "short_write":
        assert result.stderr == ""
    else:
        assert json.loads(result.stderr) == {
            "status": "error",
            "code": "move_interrupted" if fault == "sigint" else "move_failed",
            "recovery": "fix_and_retry",
        }


@pytest.mark.parametrize("spelling", [["store", "move"], ["store-move"]])
@pytest.mark.parametrize("signum", ["SIGTERM", "SIGINT"])
@pytest.mark.parametrize("ignored", [False, True])
def test_signal_during_successful_cold_move_import(
    spelling: list[str], signum: str, ignored: bool, tmp_path: Path
) -> None:
    ready, resume, imported = (
        tmp_path / name for name in ("ready", "resume", "imported")
    )
    script = """
import builtins
import signal
import sys
import time
from pathlib import Path

from cairn.runtime import cli

name = "cairn.operations.move"
assert name not in sys.modules
ready, resume, imported = map(Path, sys.argv[1:4])
signum = getattr(signal, sys.argv[4])
if sys.argv[5] != "True":
    # A launcher without job control can hand down SIG_IGN: the default
    # cases start from Python's own dispositions whatever was inherited.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
assert (previous[signum] == signal.SIG_IGN) == (sys.argv[5] == "True")
original = builtins.__import__

def unexpected(*args, **kwargs):
    raise AssertionError("entered argument handling, configuration or move")

def inject(module, *args, **kwargs):
    if module != name:
        return original(module, *args, **kwargs)
    ready.touch()
    deadline = time.monotonic() + 10
    while not resume.exists():
        assert time.monotonic() < deadline, "parent did not release import"
        time.sleep(0.01)
    loaded = original(module, *args, **kwargs)
    loaded.move_store = unexpected
    imported.touch()
    return loaded

builtins.__import__ = inject
cli._MoveArgumentParser.parse_args = cli.load_config = unexpected
status = cli.main(sys.argv[6:])
assert all(signal.getsignal(sig) == handler for sig, handler in previous.items())
sys.exit(status)
"""
    command = [
        sys.executable,
        "-c",
        script,
        str(ready),
        str(resume),
        str(imported),
        signum,
        str(ignored),
        *spelling,
    ]
    if ignored:
        # exec preserves an ignored signal disposition into the new interpreter.
        command = [
            "sh",
            "-c",
            'trap "" "$1"; shift; exec "$@"',
            "sh",
            signum[3:],
            *command,
        ]
    with subprocess.Popen(
        command, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as child:
        try:
            _wait_for(ready.is_file, "move import was not started")
            child.send_signal(getattr(signal, signum))
            resume.touch()
            stdout, stderr = child.communicate(timeout=20)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)

    assert child.returncode == 3, (child.returncode, stderr)
    assert imported.is_file() and stdout == ""
    assert json.loads(stderr) == {
        "status": "error",
        "code": "move_interrupted",
        "recovery": "fix_and_retry",
    }


@pytest.mark.parametrize("spelling", [["store", "move"], ["store-move"]])
@pytest.mark.parametrize("stderr", ["broken_pipe", "absent"])
@pytest.mark.parametrize(
    ("refusal", "exit_code", "code"),
    [
        ("active_caller", 4, "move_called_while_handling_error"),
        ("cold_import", 3, "move_failed"),
        ("signal_owner", 4, "move_requires_signal_owner"),
        ("arguments", 2, "invalid_arguments"),
        ("source", 3, "data_unavailable"),
    ],
)
def test_move_refusal_preserves_status_without_stderr(
    spelling: list[str],
    stderr: str,
    refusal: str,
    exit_code: int,
    code: str,
    case: MoveCase,
) -> None:
    args = spelling
    if refusal == "source":
        args = [*spelling, *case.arguments()[2:-1], str(case.source / "absent")]
    script = """
import builtins
import signal
import sys

from cairn.runtime import cli

stderr, refusal, code, *args = sys.argv[1:]
assert (sys.stderr is None) == (stderr == "absent")
name = "cairn.operations.move"
assert name not in sys.modules
original = builtins.__import__
attempted = []

def inject(module, *args, **kwargs):
    if module == name:
        attempted.append(module)
        if refusal == "cold_import":
            raise ImportError("private import error")
    return original(module, *args, **kwargs)

builtins.__import__ = inject
if refusal == "signal_owner":
    getsignal = signal.getsignal
    signal.getsignal = lambda signum: None if signum == signal.SIGTERM else getsignal(signum)

if refusal == "active_caller":
    try:
        raise ValueError("private caller error")
    except ValueError as caller:
        status = cli.main(args)
        assert sys.exception() is caller and caller.args == ("private caller error",)
else:
    status = cli.main(args)
assert attempted == ([] if refusal in {"active_caller", "signal_owner"} else [name])
assert isinstance(status, cli._MoveExit)
expected = {"status": "error", "code": code}
if refusal != "arguments":
    expected["recovery"] = "fix_and_retry"
assert status.diagnostic == expected, status.diagnostic
sys.exit(status)
"""
    command = [sys.executable, "-c", script, stderr, refusal, code, *args]
    if stderr == "absent":
        command = ["sh", "-c", 'exec "$@" 2>&-', "sh", *command]
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=20, check=False
        )
    else:
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        try:
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=write_fd,
                text=True,
                timeout=20,
                check=False,
            )
        finally:
            os.close(write_fd)
    assert result.returncode == exit_code and result.stdout == ""


@pytest.mark.parametrize("spelling", [["store", "move"], ["store-move"]])
@pytest.mark.parametrize("refusal", ["arguments", "config"])
def test_move_preserves_callers_active_exception(
    spelling: list[str],
    refusal: str,
    case: MoveCase,
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = spelling
    if refusal == "config":
        args = [*spelling, *case.arguments()[2:]]
        case.config_file.unlink()
    caller_error = ValueError(_PATH_MARKER)
    try:
        raise caller_error
    except ValueError as active:
        traceback = active.__traceback__
        assert traceback is not None
        result = cli.main(args)
        assert sys.exception() is active is caller_error
        assert active.args == (_PATH_MARKER,) and active.__traceback__ is traceback
    assert result == 4
    assert json.loads(capsys.readouterr().err) == {
        "status": "error",
        "code": "move_called_while_handling_error",
        "recovery": "fix_and_retry",
    }


@pytest.mark.parametrize("spelling", [["store", "move"], ["store-move"]])
def test_move_parser_does_not_echo_arguments_during_a_signal(
    spelling: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parse = cli._MoveArgumentParser.parse_args

    def signal_in_parser(*args: Any, **kwargs: Any) -> Any:
        os.kill(os.getpid(), signal.SIGINT)
        return parse(*args, **kwargs)

    monkeypatch.setattr(cli._MoveArgumentParser, "parse_args", signal_in_parser)
    assert cli.main([*spelling, _PATH_MARKER]) == 2
    assert json.loads(capsys.readouterr().err) == {
        "status": "error",
        "code": "invalid_arguments",
    }


def test_startup_lock_failure_closes_private_connection_without_rollback(
    case: MoveCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = case.config.store
    assert store is not None
    owner, _ = move._logins(store, case.password, pg_migration.load_pg_migration_set())
    commands = []
    closed = []
    entered = []

    def execute(statement: str) -> None:
        commands.append(statement)
        if statement.startswith("BEGIN"):
            raise psycopg.errors.LockNotAvailable(_CANARY)

    def connect(**keywords: Any) -> SimpleNamespace:
        assert f"-c lock_timeout={pg_migration.LOCK_TIMEOUT}" in keywords["options"]
        assert "row_factory" not in keywords
        return SimpleNamespace(execute=execute, close=lambda: closed.append(True))

    monkeypatch.setattr(pg_restore._RestoreConnection, "connect", connect)
    with pytest.raises(pg_restore.PgRestoreError) as failure:
        move._commit_move_phase(
            owner,
            "test-move-",
            lambda _: entered.append("load"),
            move._MovePhase("load_failed"),
            receipt=None,
            check_state=None,
            checkpoint=lambda: entered.append("checkpoint"),
        )
    assert failure.value.code == "catalogue_in_use"
    assert commands == ["BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE"]
    assert not entered
    assert closed == [True]


def test_definite_commit_refusal_is_recorded_before_close(
    case: MoveCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = case.config.store
    assert store is not None
    owner, _ = move._logins(store, case.password, pg_migration.load_pg_migration_set())
    progress = move._Progress(move._Receipt(uuid4(), None), cli._MoveCancellation())
    progress.commits["baseline"] = move._MovePhase(
        "baseline_failed", "11", move._Verdict.COMMITTED
    )
    phase = move._MovePhase("activation_failed")
    commands = []
    closed = []
    probes = []

    def execute(statement: str) -> SimpleNamespace:
        commands.append(statement)
        if statement == "COMMIT":
            raise psycopg.errors.UniqueViolation(_CANARY)
        return SimpleNamespace(
            fetchone=lambda: (
                "123" if statement == pg_restore._WRITER_XID else "origin",
            )
        )

    def close() -> None:
        closed.append(phase.verdict)
        raw.closed = True

    def unavailable(*args: Any, **kwargs: Any) -> None:
        probes.append(True)
        raise psycopg.OperationalError(_CANARY)

    raw = SimpleNamespace(
        execute=execute,
        close=close,
        broken=False,
        closed=False,
        info=SimpleNamespace(transaction_status=psycopg.pq.TransactionStatus.IDLE),
    )
    monkeypatch.setattr(pg_migration, "pin_migration_transaction", lambda *_: None)
    monkeypatch.setattr(pg_restore._RestoreConnection, "connect", lambda **_: raw)
    monkeypatch.setattr(move, "_settle_phase", unavailable)
    with pytest.raises(move.MoveError, match="^activation_failed$") as failure:
        move._commit(
            owner, progress, "activation", phase.failed, lambda _: None, outcome=phase
        )
    assert commands[-1] == "COMMIT" and "ROLLBACK" not in commands
    assert closed == [move._Verdict.ABORTED] and probes == []
    refusal = progress.refusal(failure.value)
    assert refusal.recovery == "move_target_dirty" and refusal.transaction_id is None


def _unknown_activation(*args: Any) -> None:
    progress = args[-1]
    progress.phase = "activation"
    progress.commits["activation"] = move._MovePhase("activation_failed", "123")
    raise ValueError(_CANARY)


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_direct_move_keeps_handlers_through_scrubbing(
    case: MoveCase, monkeypatch: pytest.MonkeyPatch, signum: signal.Signals
) -> None:
    scrub = move._scrub_move_error
    delivered = []

    def signal_in_scrub(error: BaseException) -> None:
        if isinstance(error, ValueError):
            os.kill(os.getpid(), signum)
            delivered.append(signum)
        scrub(error)

    previous = signal.getsignal(signum)
    monkeypatch.setattr(move, "_move", _unknown_activation)
    monkeypatch.setattr(move, "_scrub_move_error", signal_in_scrub)
    refusal = case.refused("activation_outcome_unknown")
    assert delivered == [signum] and signal.getsignal(signum) == previous
    assert (
        refusal.transaction_id == "123" and refusal.recovery == "owner_check_required"
    )


@pytest.mark.parametrize("spelling", [["store", "move"], ["store-move"]])
@pytest.mark.parametrize("fault", [KeyboardInterrupt, SystemExit])
def test_secondary_refusal_and_stderr_faults_preserve_the_phase(
    case: MoveCase,
    monkeypatch: pytest.MonkeyPatch,
    spelling: list[str],
    fault: type[BaseException],
) -> None:
    secondary, emission = fault(_CANARY), fault(_PATH_MARKER)
    frames = []

    def fail_refusal(*args: Any) -> None:
        frames.append(sys._getframe())
        raise secondary

    def fail_write(*args: Any) -> None:
        frames.append(sys._getframe())
        raise emission

    monkeypatch.setattr(move, "_move", _unknown_activation)
    monkeypatch.setattr(move._Progress, "refusal", fail_refusal)
    monkeypatch.setattr(cli, "_write_move_line", fail_write)
    result = cli.main([*spelling, *case.arguments()[2:]])
    assert result == 3 and isinstance(result, cli._MoveExit)
    assert result.diagnostic["code"] == "activation_outcome_unknown"
    assert result.diagnostic["transaction_id"] == "123"
    assert result.diagnostic["recovery"] == "owner_check_required"
    for error in (secondary, emission):
        assert error.args == () and error.__traceback__ is None
        if isinstance(error, SystemExit):
            assert error.code is None
    assert all(not frame.f_locals for frame in frames)


def test_direct_worker_without_signal_owner_refuses_before_taking_resources(
    case: MoveCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = []
    monkeypatch.setattr(move, "_move", lambda *_: entered.append(True))
    codes = []
    worker = threading.Thread(
        target=lambda: codes.append(case.refused("move_requires_signal_owner").code)
    )
    worker.start()
    worker.join(timeout=5)
    assert codes == ["move_requires_signal_owner"] and not entered
    assert not case.destination.exists()


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("spelling", [None, ["store", "move"], ["store-move"]])
def test_native_signal_handler_refuses_before_taking_resources(
    case: MoveCase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    signum: signal.Signals,
    spelling: list[str] | None,
) -> None:
    entered = []
    getsignal = signal.getsignal
    signums = (signal.SIGINT, signal.SIGTERM)
    previous = [getsignal(item) for item in signums]
    monkeypatch.setattr(
        signal, "getsignal", lambda item: None if item == signum else getsignal(item)
    )
    monkeypatch.setattr(move, "_move", lambda *_: entered.append(True))
    if spelling is None:
        error = case.refused("move_requires_signal_owner")
        assert error.args == ("move_requires_signal_owner",)
        traceback = error.__traceback__
        frames = []
        while traceback is not None:
            frame = traceback.tb_frame
            if frame.f_globals.get("__name__") == move.__name__:
                frames.append(frame)
            traceback = traceback.tb_next
        (frame,) = frames
        assert frame.f_code is move.move_store.__code__
        assert frame.f_locals == {"refusal": error}
    else:
        assert cli.main([*spelling, *case.arguments()[2:]]) == 4
        assert json.loads(capsys.readouterr().err) == {
            "status": "error",
            "code": "move_requires_signal_owner",
            "recovery": "fix_and_retry",
        }
    assert not entered and not case.destination.exists()
    assert [getsignal(item) for item in signums] == previous


def test_move_refusal_detaches_driver_and_worker_frames(
    case: MoveCase, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    driver = psycopg.OperationalError(_CANARY)
    retained = []

    def connect(**keywords: object) -> None:
        assert keywords["password"] == case.password.read_text().strip()
        retained.append(sys._getframe())
        raise driver

    monkeypatch.setattr(pg_restore._RestoreConnection, "connect", connect)
    error = case.refused("data_unavailable")
    assert _CANARY not in str(error) and driver.__traceback__ is None
    assert retained and all(frame.f_locals == {} for frame in retained)
    traceback = error.__traceback__
    while traceback is not None:
        if traceback.tb_frame.f_code is move.move_store.__code__:
            assert set(traceback.tb_frame.f_locals) == {"refusal"}
        traceback = traceback.tb_next
    assert capsys.readouterr() == ("", "")


def _installed_hook(path: Path, script: str) -> dict[str, str]:
    hooks = path / "hooks"
    hooks.mkdir()
    (hooks / "sitecustomize.py").write_text(script)
    return os.environ | {"PYTHONPATH": str(hooks)}


_SIGNAL_HOOKS = """
import os
import signal
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from cairn.catalogue import pg_migration
from cairn.legacy_sqlite import schema13
from cairn.operations import move, move_load, pg_restore, restore
from cairn.runtime import cli, config

stage = os.environ["MOVE_TEST_STAGE"]

def deliver():
    Path(os.environ["MOVE_TEST_HIT"]).touch(exist_ok=False)
    signum = getattr(signal, os.environ["MOVE_TEST_SIGNAL"])
    for _ in range(int(os.environ["MOVE_TEST_COUNT"])):
        os.kill(os.getpid(), signum)

def signal_after(action):
    def wrapped(*args, **kwargs):
        result = action(*args, **kwargs)
        deliver()
        return result
    return wrapped

if stage == "configuration":
    config._read_config_bytes = signal_after(config._read_config_bytes)
if stage == "source_checks":
    move.verify_source_custody = signal_after(move.verify_source_custody)
if stage == "bundle_staging":
    stage_member = restore._stage_member
    def signal_during_staging(*args, **kwargs):
        result = stage_member(*args, **kwargs)
        if not Path(os.environ["MOVE_TEST_HIT"]).exists():
            deliver()
        return result
    restore._stage_member = signal_during_staging
    heads = restore._installed_heads
    def finish_staging(*args, **kwargs):
        result = heads(*args, **kwargs)
        Path(os.environ["MOVE_TEST_HIT"] + ".finished").touch()
        return result
    restore._installed_heads = finish_staging
if stage == "bundle_verification":
    restore._installed_heads = signal_after(restore._installed_heads)
if stage == "reader_copy":
    copy = schema13._copy_member
    def signal_in_copy(source, target, *, optional=False):
        if not Path(os.environ["MOVE_TEST_HIT"]).exists():
            deliver()
        return copy(source, target, optional=optional)
    schema13._copy_member = signal_in_copy
    reader = schema13._open_reader
    def finish_copy(*args, **kwargs):
        result = reader(*args, **kwargs)
        Path(os.environ["MOVE_TEST_HIT"] + ".finished").touch()
        return result
    schema13._open_reader = finish_copy

login = SimpleNamespace(keywords=lambda: {})
move._logins = lambda *a: (login, login)
move._target_preflight = lambda *a, **kw: 170000
pg_restore._owner_lease = lambda *a: nullcontext(
    SimpleNamespace(holder=None, check=lambda: None)
)
pg_restore._control = lambda *a: nullcontext(SimpleNamespace(
    execute=lambda statement, params: SimpleNamespace(
        fetchone=lambda: (False,) if statement == pg_restore._LOAD_ACTIVE else (0,)
    )
))
move._verify_target = lambda *a, **kw: ((1, "verified"), 0)
move._require_seeded_gate = lambda *a: None
move._activation_preflight = lambda *a: None
move_load.create_baseline = lambda *a, **kw: None
move_load.load_source = lambda *a: SimpleNamespace(audit_heads=None)
move.apply_privileges_held = move.require_holder = lambda *a: None
move._effective_object_grants = lambda *a: {}
move._write_verified_activation = lambda *a, **kw: None
pg_migration.pin_migration_transaction = lambda *a: None
move._settle_phase = lambda *a, **kw: nullcontext(None)
move._receipt_fields = lambda source, load, receipt, *a: {
    "run_id": str(receipt.run_id), "archive_sha256": receipt.archive_sha256,
}

def connect(**kwargs):
    phase = kwargs["application_name"].split("-")[2]
    def execute(statement):
        if statement == "COMMIT":
            if stage == "commit_" + phase:
                deliver()
            status = None if stage == "error_emission" and phase == "activation" else "COMMIT"
            return SimpleNamespace(statusmessage=status)
        if statement == pg_restore._WRITER_XID:
            if stage == "before_commit_" + phase:
                deliver()
            return SimpleNamespace(fetchone=lambda: ("12345",))
        return SimpleNamespace(fetchone=lambda: ("origin",))
    return SimpleNamespace(execute=execute, close=lambda: None)

pg_restore._RestoreConnection.connect = connect

if stage == "between_phases":
    commit = move._commit_move_phase
    def signal_after_load(owner, name, *args, **kwargs):
        commit(owner, name, *args, **kwargs)
        if name.startswith("cairn-move-load-"):
            deliver()
    move._commit_move_phase = signal_after_load
if stage == "receipt_publication":
    link = os.link
    def signal_during_link(source, target, **kwargs):
        if target.startswith("move-"):
            deliver()
        return link(source, target, **kwargs)
    os.link = signal_during_link
if stage == "error_emission":
    emit = cli._write_move_line
    def signal_during_emit(stream, document):
        if stream is sys.stderr:
            deliver()
        emit(stream, document)
    cli._write_move_line = signal_during_emit
if stage == "cleanup":
    import shutil
    import tempfile
    rmtree = shutil.rmtree
    def signal_during_cleanup(path, *args, **kwargs):
        hit = Path(os.environ["MOVE_TEST_HIT"])
        if Path(path).parent == Path(tempfile.gettempdir()) and not hit.exists():
            deliver()
        return rmtree(path, *args, **kwargs)
    shutil.rmtree = signal_during_cleanup
"""


@pytest.mark.parametrize("signum", ["SIGTERM", "SIGINT"])
@pytest.mark.parametrize(
    ("stage", "phase", "recovery"),
    [
        ("configuration", None, "fix_and_retry"),
        ("source_checks", None, "fix_and_retry"),
        ("bundle_staging", None, "fix_and_retry"),
        ("bundle_verification", None, "fix_and_retry"),
        ("reader_copy", None, "fix_and_retry"),
        ("before_commit_baseline", "baseline", "fix_and_retry"),
        ("commit_baseline", "load", "move_target_dirty"),
        ("before_commit_load", "load", "move_target_dirty"),
        ("commit_load", "grants", "move_target_dirty"),
        ("between_phases", "grants", "move_target_dirty"),
        ("before_commit_grants", "grants", "move_target_dirty"),
        ("commit_grants", "verification", "move_target_dirty"),
        ("before_commit_activation", "activation", "move_target_dirty"),
        ("commit_activation", None, None),
        ("receipt_publication", None, None),
        ("error_emission", "activation", "owner_check_required"),
        ("cleanup", None, None),
        ("burst", None, "fix_and_retry"),
    ],
)
def test_installed_move_cooperative_signals(
    case: MoveCase,
    tmp_path: Path,
    signum: str,
    stage: str,
    phase: str | None,
    recovery: str | None,
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    hit = tmp_path / "signalled"
    bundle = (
        _backup(case, tmp_path / "backups")
        if stage in {"bundle_staging", "bundle_verification", "cleanup"}
        else None
    )
    args = case.arguments(bundle=bundle)
    if signum == "SIGINT":
        args[:2] = ["store-move"]
    result = _child(
        args,
        env=_installed_hook(tmp_path, _SIGNAL_HOOKS)
        | {
            "TMPDIR": str(scratch),
            "MOVE_TEST_STAGE": "source_checks" if stage == "burst" else stage,
            "MOVE_TEST_SIGNAL": signum,
            "MOVE_TEST_COUNT": "10" if stage in {"burst", "cleanup"} else "1",
            "MOVE_TEST_HIT": str(hit),
        },
    )
    assert hit.is_file(), result
    if stage in {"reader_copy", "bundle_staging"}:
        # Frozen copy and restore have no internal checkpoint. They finish
        # before the move sees the signal and unwinds without target contact.
        assert hit.with_suffix(".finished").is_file()
    assert list(scratch.iterdir()) == []
    lease = DataDirectoryLease(case.source, case.config.instance_id)
    lease.acquire()
    lease.release()
    receipts = list(case.destination.glob("*"))
    if recovery is None:
        assert result.returncode == 0 and result.stderr == "", result
        fields = json.loads(result.stdout)
        (receipt,) = receipts
        assert receipt.name == f"move-{fields['run_id']}.json"
        assert result.stdout == receipt.read_text()
        return
    assert result.returncode == 3, result
    assert not receipts
    assert len(result.stderr.splitlines()) == 1
    expected = {"status": "error", "code": "move_interrupted", "recovery": recovery}
    if phase is not None:
        expected["phase"] = phase
    if stage == "error_emission":
        expected.update(json.loads(result.stdout))
        expected.update(code="activation_outcome_unknown", transaction_id="12345")
    elif stage == "before_commit_activation":
        assert json.loads(result.stdout)["run_id"]
    else:
        assert result.stdout == ""
    assert json.loads(result.stderr) == expected


def test_move_signal_handler_sets_one_flag_and_restores_previous_handlers() -> None:
    signums = (signal.SIGINT, signal.SIGTERM)
    previous = {signum: signal.getsignal(signum) for signum in signums}
    with cli._move_signals() as cancellation:
        assert not cancellation.pending
        for signum in signums:
            handler = signal.getsignal(signum)
            assert callable(handler)
            handler(signum, None)
            assert vars(cancellation) == {"pending": True}
        with pytest.raises(cli._MoveInterrupted):
            cancellation.checkpoint()
    assert {signum: signal.getsignal(signum) for signum in signums} == previous


@pytest.mark.parametrize("error_type", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("settled", [True, False, None])
def test_in_process_interrupt_uses_settled_phase(
    case: MoveCase,
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[BaseException],
    settled: bool | None,
) -> None:
    def activate(*args: Any) -> None:
        progress = args[-1]
        progress.commits["baseline"] = move._MovePhase(
            "baseline_failed", "123", move._Verdict.COMMITTED
        )
        store = case.config.store
        assert store is not None
        owner, _ = move._logins(
            store, case.password, pg_migration.load_pg_migration_set()
        )
        move._commit(owner, progress, "activation", "activation_failed", lambda _: None)

    def execute(statement: str) -> SimpleNamespace:
        if statement == "COMMIT":
            raise error_type(_CANARY)
        return SimpleNamespace(
            fetchone=lambda: (
                "456" if statement == pg_restore._WRITER_XID else "origin",
            )
        )

    monkeypatch.setattr(move, "_move", activate)
    monkeypatch.setattr(pg_migration, "pin_migration_transaction", lambda *_: None)
    monkeypatch.setattr(
        pg_restore._RestoreConnection,
        "connect",
        lambda **kw: SimpleNamespace(execute=execute, close=lambda: None),
    )
    monkeypatch.setattr(move, "_settle_phase", lambda *a, **kw: nullcontext(settled))
    error = case.refused(
        "activation_outcome_unknown" if settled is None else "move_interrupted"
    )
    assert error.phase == "activation"
    assert (
        error.recovery
        == {
            True: "preserve_target",
            False: "move_target_dirty",
            None: "owner_check_required",
        }[settled]
    )
    assert error.transaction_id == ("456" if settled is None else None)


@pytest.mark.parametrize("observed", [True, False])
def test_activation_check_records_conflict_or_requires_inspection(
    monkeypatch: pytest.MonkeyPatch,
    observed: bool,
) -> None:
    phase = move._MovePhase("activation_failed")
    receipt = move._Receipt(uuid4(), None)
    progress = move._Progress(receipt, cli._MoveCancellation(), phase="activation")
    progress.commits.update(
        baseline=move._MovePhase("baseline_failed", "123", move._Verdict.COMMITTED),
        activation=phase,
    )

    def execute(statement: str) -> SimpleNamespace:
        if statement == pg_restore._ACTIVATION_ROWS:
            if not observed:
                raise KeyboardInterrupt
            os.kill(os.getpid(), signal.SIGTERM)
            return SimpleNamespace(fetchall=lambda: [("earlier-activation", None)])
        if statement.startswith(READ_GATE):
            return SimpleNamespace(fetchall=lambda: [(1, "verified")])
        return SimpleNamespace()

    def observe_refusal(code: str) -> BaseException:
        assert phase.verdict is move._Verdict.CONFLICT
        assert progress.cancellation.pending
        return original_refusal(code)  # type: ignore[arg-type]

    original_refusal = pg_restore.PgRestoreError
    if observed:
        monkeypatch.setattr(pg_restore, "PgRestoreError", observe_refusal)
    for operation in (
        "_check_control",
        "_guard_relations",
        "_require_dedicated_target",
    ):
        monkeypatch.setattr(pg_restore, operation, lambda *a: None)
    for operation in ("_lock_migrations", "require_holder"):
        monkeypatch.setattr(move, operation, lambda *a: None)
    with cli._move_signals() as cancellation:
        progress.cancellation = cancellation
        with pytest.raises(
            original_refusal if observed else KeyboardInterrupt
        ) as failure:
            move._write_verified_activation(
                pg_migration.load_pg_migration_set(),
                (1, "verified"),
                receipt,
                move_load.AuditHeads(0, 0, ""),
                cast(Raw, SimpleNamespace(execute=execute)),
                holder=(1, "1/1", "00000000000000000000"),
                move_phase=phase,
            )
        monkeypatch.setattr(pg_restore, "PgRestoreError", original_refusal)
        refusal = progress.refusal(failure.value)
    assert refusal.recovery == (
        "preserve_target" if observed else "owner_check_required"
    )
    assert refusal.receipt == receipt and refusal.transaction_id is None


@pytest.mark.parametrize("fault", ["yaml", "stderr"])
def test_move_config_failures_are_closed(case: MoveCase, fault: str) -> None:
    args = case.arguments()
    case.config_file.write_text(f"paths: !!int {_PATH_MARKER}\n")
    script = ""
    if fault == "stderr":
        script = """
import os, sys
from cairn.runtime import cli

read_fd, write_fd = os.pipe()
os.close(read_fd)
os.dup2(write_fd, 2)
os.close(write_fd)
sys.exit(cli.main(sys.argv[1:]))
"""
    result = _child(args, script)
    assert result.stdout == ""
    assert result.returncode == 2
    if fault == "yaml":
        assert len(result.stderr.splitlines()) == 1
        assert json.loads(result.stderr) == {
            "status": "error",
            "code": "invalid_config",
        }
    else:
        assert result.stderr == ""
    assert _PATH_MARKER not in result.stderr


def test_closed_stdout_is_one_closed_error_and_exit_three(case: MoveCase) -> None:
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import sys
from contextlib import nullcontext
from types import SimpleNamespace
from cairn.operations import move, pg_restore
from cairn.runtime import cli

move._logins = lambda *_: (None, None)
move._target_preflight = lambda *a, **kw: 170000
move._load_target = lambda *a: SimpleNamespace(audit_heads=None)
move._verify_target = lambda *a, **kw: ((1, "verified"), 0)
move._require_seeded_gate = lambda *a: None
move._activation_preflight = lambda *a: None
move._receipt_fields = lambda *a: {"run_id": "opaque"}
pg_restore._owner_lease = lambda *a: nullcontext(SimpleNamespace(holder=(1, "1/1", "holder")))
commits = []
move._commit = lambda *a, **kw: commits.append(True)
status = cli.main(sys.argv[1:])
assert not commits, "entered activation commit"
sys.exit(status)
""",
                *case.arguments(),
            ],
            stdout=write_fd,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            timeout=45,
        )
    finally:
        os.close(write_fd)
    assert result.returncode == 3, result.stderr
    assert len(result.stderr.splitlines()) == 1
    assert json.loads(result.stderr) == {
        "status": "error",
        "code": "move_failed",
        "recovery": "fix_and_retry",
        "phase": "activation",
    }
    assert list(case.destination.iterdir()) == []


@pytest.mark.parametrize("first_lock", [False, True])
def test_sigterm_during_lease_acquisition_unwinds_and_leaves_no_temp_file(
    case: MoveCase,
    monkeypatch: pytest.MonkeyPatch,
    first_lock: bool,
) -> None:
    lock = case.source / ".cairn-instance.lock"
    if first_lock:
        lock.unlink()
    fds: list[int] = []
    receipt_calls = []
    flock = fcntl.flock
    fsync = os.fsync
    receipt_destination = move._receipt_destination

    def take(fd: int, operation: int) -> None:
        flock(fd, operation)
        if operation == fcntl.LOCK_EX | fcntl.LOCK_NB:
            fds.append(fd)
            if not first_lock:
                os.kill(os.getpid(), signal.SIGTERM)

    def sync(fd: int) -> None:
        fsync(fd)
        if first_lock and list(case.source.glob(".cairn-instance-lock-*.tmp")):
            os.kill(os.getpid(), signal.SIGTERM)

    def observe_receipt(*args: Any) -> Any:
        receipt_calls.append(True)
        return receipt_destination(*args)

    monkeypatch.setattr(fcntl, "flock", take)
    monkeypatch.setattr(os, "fsync", sync)
    with monkeypatch.context() as phase:
        phase.setattr(move, "_receipt_destination", observe_receipt)
        case.refused("move_interrupted")
    assert not receipt_calls
    assert lock.is_file()
    assert not list(case.source.glob(".cairn-instance-lock-*.tmp"))
    (fd,) = fds
    with pytest.raises(OSError) as closed:
        os.fstat(fd)
    assert closed.value.errno == errno.EBADF
    monkeypatch.undo()
    lease = DataDirectoryLease(case.source, case.config.instance_id)
    lease.acquire()
    lease.release()


async def _source_with_facts(case: MoveCase) -> None:
    config = make_config(case.source.parent)
    # Use the seeded source and its deterministic test credential.
    from test_restore_cli import CREDENTIAL_ID

    from cairn.authority.credentials import mint_token

    token = mint_token(CREDENTIAL_ID, lambda count: bytes(range(count))).text
    application = composition.build_application(config)
    async with (
        LifespanManager(application),
        AsyncClient(
            transport=ASGITransport(app=application),
            base_url="http://test",
        ) as client,
    ):
        for i in range(2):
            response = await rest_ingest(
                client, token, body=f"{_CANARY} {i}", payload=f"{_ATTIC_MARKER} {i}"
            )
            assert response.status_code == 200, response.text
    delivered = deliver_evidence_outbox(
        CatalogueTransactions(
            catalogue_store(case.source),
            writer_gate=threading.Lock(),
            clock=lambda: NOW,
            uuid_factory=uuid4,
        ),
        SqliteAttic(case.source),
        clock=lambda: NOW,
    )
    assert delivered.failed == delivered.remaining == 0


def _backup(case: MoveCase, destination: Path) -> Path:
    return create_backup(
        make_config(case.source.parent), destination, clock=lambda: NOW
    ).bundle_path


def _inventory(root: Path) -> dict[Path, str | None]:
    return {
        path.relative_to(root): hashlib.sha256(path.read_bytes()).hexdigest()
        if path.is_file()
        else None
        for path in root.rglob("*")
    }


@pytest.mark.parametrize("use_bundle", [False, True])
@pytest.mark.parametrize("placement", ["receipt", "scratch"])
@pytest.mark.parametrize("alias_kind", ["direct", "symlink", "mounted_root"])
def test_receipt_and_scratch_refusals_leave_input_unchanged(
    case: MoveCase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_bundle: bool,
    placement: str,
    alias_kind: str,
) -> None:
    bundle = _backup(case, tmp_path / "backups") if use_bundle else None
    physical = case.source if bundle is None else bundle
    alias = physical
    if alias_kind == "symlink":
        alias = tmp_path / "alias"
        alias.symlink_to(physical, target_is_directory=True)
    elif alias_kind == "mounted_root":
        # Simulate the same device/inode at a second root without a mount.
        alias = tmp_path / "second-mount"
        alias.mkdir()
        path_stat = Path.stat

        def mounted_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            return path_stat(
                physical if path == alias else path, follow_symlinks=follow_symlinks
            )

        monkeypatch.setattr(Path, "stat", mounted_stat)
        fstat = os.fstat

        def mounted_fstat(fd: int) -> os.stat_result:
            return (
                physical.stat()
                if Path(f"/proc/self/fd/{fd}").readlink() == alias
                else fstat(fd)
            )

        monkeypatch.setattr(os, "fstat", mounted_fstat)
    before = _inventory(physical)
    logins = []
    monkeypatch.setattr(move, "_logins", lambda *_: logins.append(True))
    if placement == "receipt":
        case.destination = alias / "new-receipts"
        code = "move_receipt_in_source"
    else:
        monkeypatch.setattr(tempfile, "tempdir", str(alias))
        code = "source_scratch_invalid"
    case.refused(code, bundle=bundle)
    assert not logins
    assert _inventory(physical) == before
    if alias_kind == "mounted_root":
        assert list(alias.iterdir()) == []


def test_bundle_reader_uses_the_same_safe_scratch_parent(
    case: MoveCase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _backup(case, tmp_path / "backups")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    before = _inventory(bundle)
    monkeypatch.setenv("TMPDIR", str(bundle))
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setattr(
        tempfile, "_candidate_tempdir_list", lambda: [str(bundle), str(scratch)]
    )

    def see_both(*args: Any, **kwargs: Any) -> None:
        assert len(list(scratch.iterdir())) == 2
        assert _inventory(bundle) == before
        raise move.MoveError("move_failed")

    monkeypatch.setattr(move, "verify_source_custody", see_both)
    case.refused("move_failed", bundle=bundle)
    assert _inventory(bundle) == before
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("kind", ["fifo", "symlink"])
def test_move_refuses_a_nonregular_bundle_manifest(
    case: MoveCase,
    tmp_path: Path,
    kind: str,
) -> None:
    bundle = _backup(case, tmp_path / "backup")
    manifest = bundle / MANIFEST_FILENAME
    saved = bundle / "saved-manifest"
    manifest.rename(saved)
    if kind == "fifo":
        os.mkfifo(manifest)
    else:
        manifest.symlink_to(saved)
    result = _child(case.arguments(bundle=bundle))
    assert result.returncode == 4
    assert json.loads(result.stderr) == {
        "status": "error",
        "code": "bundle_unreadable",
        "recovery": "fix_and_retry",
    }
    assert result.stdout == ""


@pytest.mark.parametrize("rotate_back", [True, False])
def test_bundle_digest_samples_cannot_detect_an_alias_switched_back_during_restore(
    case: MoveCase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rotate_back: bool,
) -> None:
    first = _backup(case, tmp_path / "first")
    asyncio.run(_source_with_facts(case))
    second = _backup(case, tmp_path / "second")
    first_digest = hashlib.sha256((first / MANIFEST_FILENAME).read_bytes()).hexdigest()
    second_digest = hashlib.sha256(
        (second / MANIFEST_FILENAME).read_bytes()
    ).hexdigest()
    saved = tmp_path / "displaced"
    scratch = tmp_path / "restored"
    scratch.mkdir()

    def swap_around_restore(*args: Any, **kwargs: Any) -> Any:
        # The command resolves the alias first. Swap the physical path
        # that the independent reads of that resolved path still share.
        first.rename(saved)
        second.rename(first)
        try:
            return restore_bundle(*args, **kwargs)
        finally:
            if rotate_back:
                first.rename(second)
                saved.rename(first)

    monkeypatch.setattr(move, "restore_bundle", swap_around_restore)
    if not rotate_back:
        with pytest.raises(move.MoveError, match="^digest_mismatch$"):
            move._restore_source(case.config, first, scratch, lambda: None)
        return
    digest = move._restore_source(case.config, first, scratch, lambda: None)
    assert digest == first_digest and digest != second_digest
    with closing(sqlite3.connect(scratch / CATALOGUE_FILENAME)) as restored:
        assert restored.execute("SELECT count(*) FROM facts").fetchone() == (2,)


@pytest.mark.parametrize("rotate_at", ["lease", "reader"])
def test_move_refuses_a_rotated_source_with_an_already_leased_replacement(
    case: MoveCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rotate_at: str
) -> None:
    original = case.source
    replacement = tmp_path / "replacement" / original.name
    shutil.copytree(original, replacement)
    current = tmp_path / "current"
    current.symlink_to(original.parent, target_is_directory=True)
    case.source = current / original.name
    rival = DataDirectoryLease(replacement, case.config.instance_id)
    rival.acquire()
    before = (_inventory(original), _inventory(replacement))

    def rotate() -> None:
        next_link = tmp_path / "next"
        next_link.symlink_to(replacement.parent, target_is_directory=True)
        next_link.replace(current)

    take_lease = move._take_source_lease
    receipt_destination = move._receipt_destination
    reader_calls = []

    def take_then_rotate(*args: Any) -> None:
        take_lease(*args)
        rotate()

    @contextmanager
    def place_then_rotate(*args: Any) -> Iterator[int]:
        with receipt_destination(*args) as fd:
            rotate()
            yield fd

    try:
        if rotate_at == "lease":
            case.destination = original / "must-not-create"
            monkeypatch.setattr(move, "_take_source_lease", take_then_rotate)
        else:
            monkeypatch.setattr(move, "_receipt_destination", place_then_rotate)
        monkeypatch.setattr(
            move, "open_schema13", lambda *a, **kw: reader_calls.append(True)
        )
        assert case.refused("source_directory_changed").recovery == "fix_and_retry"
        assert not reader_calls
        assert case.source.samefile(replacement)
        assert (_inventory(original), _inventory(replacement)) == before
        with pytest.raises(LeaseError, match="already_locked"):
            DataDirectoryLease(replacement, case.config.instance_id).acquire()
        original_lease = DataDirectoryLease(original, case.config.instance_id)
        original_lease.acquire()
        original_lease.release()
    finally:
        rival.release()


@pytest.mark.parametrize("spelling", [["store", "move"], ["store-move"]])
def test_move_scrubs_the_original_malformed_yaml_error(
    case: MoveCase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    spelling: list[str],
) -> None:
    args = [*spelling, *case.arguments()[2:]]
    case.config_file.write_text(f"paths: !!int {_PATH_MARKER}\n")
    found = []
    frames = []

    def capture(path: Path) -> Any:
        try:
            return load_config(path)
        except ValueError as error:
            assert _PATH_MARKER in str(error)
            found.append(error)
            frame = sys._getframe().f_back
            while frame is not None and frame.f_globals.get("__name__") == cli.__name__:
                frames.append(frame)
                frame = frame.f_back
            raise

    monkeypatch.setattr(cli, "load_config", capture)
    assert cli.main(args) == 2
    assert json.loads(capsys.readouterr().err) == {
        "status": "error",
        "code": "invalid_config",
    }
    (original,) = found
    assert original.args == ()
    assert original.__cause__ is original.__context__ is None
    assert original.__traceback__ is None
    assert len(frames) == 2
    assert all(
        "argv" not in frame.f_locals and "arguments" not in frame.f_locals
        for frame in frames
    )


@pytest.mark.parametrize("parser", ["manifest", "provenance"])
def test_move_scrubs_parser_documents(
    case: MoveCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parser: str
) -> None:
    retained: list[tuple[BaseException, FrameType]] = []
    if parser == "manifest":
        bundle = _backup(case, tmp_path / "backups")
        (bundle / MANIFEST_FILENAME).write_text(f'{{"{_CANARY}":')
        parse = json.loads

        def capture_json(*args: Any, **kwargs: Any) -> Any:
            try:
                return parse(*args, **kwargs)
            except json.JSONDecodeError as error:
                assert _CANARY in error.doc
                retained.append((error, sys._getframe()))
                raise

        monkeypatch.setattr(json, "loads", capture_json)
        case.refused("manifest_invalid", bundle=bundle)
    else:
        (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "{_CANARY}\n')
        package = tmp_path / "src" / "cairn"
        package.mkdir(parents=True)
        monkeypatch.setattr(move, "__file__", str(package / "operations" / "move.py"))
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **kw: SimpleNamespace(stdout=os.fsencode(tmp_path) + b"\n"),
        )
        parse_toml = tomllib.load

        def capture_toml(*args: Any, **kwargs: Any) -> Any:
            try:
                return parse_toml(*args, **kwargs)
            except tomllib.TOMLDecodeError as error:
                assert _CANARY in vars(error)["doc"]
                retained.append((error, sys._getframe()))
                raise

        monkeypatch.setattr(tomllib, "load", capture_toml)
        assert move._checkout_commit() == (None, None)
    ((error, frame),) = retained
    assert error.args == () and error.__traceback__ is None
    assert _CANARY not in getattr(error, "doc", "") and not frame.f_locals


def test_move_scrubs_failed_git_command_and_captured_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = subprocess.CalledProcessError(
        128, ["git", _PATH_MARKER], output=_CANARY, stderr=_PASSWORD_MARKER
    )
    retained = []

    def fail(*args: Any, **kwargs: Any) -> None:
        assert "env" in kwargs
        retained.append(sys._getframe())
        raise error

    monkeypatch.setattr(subprocess, "run", fail)
    assert move._checkout_commit() == (None, None)
    assert error.args == error.cmd == ()
    assert error.output is error.stderr is None
    assert error.__cause__ is error.__context__ is None
    assert error.__traceback__ is None
    assert retained and all(frame.f_locals == {} for frame in retained)


def test_checkout_provenance_uses_the_installed_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # These throwaway repositories contain only synthetic package files.
    def checkout(name: str, relative: str = "src/cairn") -> tuple[Path, str]:
        root = tmp_path / name
        package = root / relative
        package.mkdir(parents=True)
        (package / "__init__.py").write_text(f"# {name}\n")
        (root / "pyproject.toml").write_text('[project]\nname = "drystane-cairn"\n')

        def git(*args: str) -> str:
            return subprocess.check_output(
                ["git", "-C", str(root), *args],
                text=True,
                env={
                    key: val
                    for key, val in os.environ.items()
                    if not key.startswith("GIT_")
                },
                stdin=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).strip()

        git("init", "--quiet", "--template=")
        git("add", f"{relative}/__init__.py", "pyproject.toml")
        git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--quiet",
            "-m",
            name,
        )
        return package, git("rev-parse", "HEAD")

    installed, head = checkout("installed")
    alternate, alternate_head = checkout("alternate")
    assert head != alternate_head
    monkeypatch.setattr(move, "__file__", str(installed / "operations" / "move.py"))
    monkeypatch.chdir(alternate)
    monkeypatch.setenv("GIT_DIR", str(alternate.parents[1] / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(alternate.parents[1]))
    monkeypatch.setenv("GIT_INDEX_FILE", str(alternate.parents[1] / ".git" / "index"))
    assert move._checkout_commit() == (head, False)
    (installed / "__init__.py").write_text("# local change\n")
    assert move._checkout_commit() == (head, True)
    monkeypatch.setattr(move, "__file__", str(alternate / "operations" / "move.py"))
    assert move._checkout_commit() == (alternate_head, False)
    installed_wheel = alternate / "site-packages" / "cairn"
    installed_wheel.mkdir(parents=True)
    (installed_wheel / "__init__.py").touch()
    monkeypatch.setattr(
        move, "__file__", str(installed_wheel / "operations" / "move.py")
    )
    assert move._checkout_commit() == (None, None)
    vendored, _ = checkout("deployment", "vendor/site-packages/cairn")
    monkeypatch.setattr(move, "__file__", str(vendored / "operations" / "move.py"))
    assert move._checkout_commit() == (None, None)
    monkeypatch.setattr(move, "__file__", str(alternate / "operations" / "move.py"))
    (alternate.parents[1] / ".git" / "HEAD").write_text(f"{'f' * 40}\n")
    assert move._checkout_commit() == (None, None)
    monkeypatch.setattr(move, "__file__", str(installed / "operations" / "move.py"))
    monkeypatch.setenv("PATH", "")
    assert move._checkout_commit() == (None, None)


def test_receipt_creation_uses_the_validated_parent_after_a_path_replacement(
    case: MoveCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    saved = tmp_path / "pinned"
    check_ancestry = move._check_receipt_ancestry
    checked: list[bool] = []

    def replace_after_validation(fd: int, source: tuple[int, int]) -> None:
        check_ancestry(fd, source)
        if not checked:
            parent.rename(saved)
            parent.symlink_to(case.source, target_is_directory=True)
        checked.append(True)

    monkeypatch.setattr(move, "_check_receipt_ancestry", replace_after_validation)
    with (
        move._receipt_destination(parent / "receipts", case.source) as fd,
        move._publish_receipt(fd, uuid4(), "{}"),
    ):
        pass
    assert list((saved / "receipts").glob("move-*.json"))
    assert not (case.source / "receipts").exists()


@pytest.fixture
def simulated_activation(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    result = move_load.MoveLoadResult(
        {"facts": TableDigest(0, "")}, {}, move_load.AuditHeads(0, 0, "")
    )
    monkeypatch.setattr(move, "_logins", lambda *_: (None, None))
    monkeypatch.setattr(move, "_target_preflight", lambda *_: 170000)
    monkeypatch.setattr(move, "_load_target", lambda *_: result)
    monkeypatch.setattr(move, "_require_seeded_gate", lambda *_: None)
    monkeypatch.setattr(move, "_verify_target", lambda *_: ((1, "verified"), 0))
    monkeypatch.setattr(move, "_activation_preflight", lambda *_: None)
    monkeypatch.setattr(
        pg_restore, "_owner_lease", lambda *_: nullcontext(SimpleNamespace(holder=None))
    )
    activated: list[str] = []

    def activate(
        owner: Any,
        progress: move._Progress,
        phase: str,
        *args: Any,
        outcome: move._MovePhase,
    ) -> None:
        outcome.record(True)
        progress.commits[phase] = outcome
        activated.append(str(progress.receipt.run_id))

    monkeypatch.setattr(move, "_commit", activate)
    return activated


@pytest.mark.parametrize("decoy", [False, True])
def test_move_reports_receipt_missing_from_requested_path_after_activation(
    case: MoveCase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    simulated_activation: list[str],
    decoy: bool,
) -> None:
    saved = case.destination.with_name("pinned-receipts")
    link = os.link

    def replace_directory(source: str, target: str, **kwargs: Any) -> None:
        case.destination.rename(saved)
        case.destination.mkdir(mode=0o700)
        if decoy:
            (case.destination / target).write_bytes((saved / source).read_bytes())
        link(source, target, **kwargs)

    monkeypatch.setattr(os, "link", replace_directory)
    assert cli.main(case.arguments()) == 3
    output = capsys.readouterr()
    fields = json.loads(output.out)
    assert simulated_activation == [fields["run_id"]] and fields["operation"] == "move"
    assert json.loads(output.err) == {
        "status": "error",
        "code": "move_receipt_failed",
        "recovery": "preserve_target",
        "phase": "receipt",
        "run_id": fields["run_id"],
        "archive_sha256": None,
    }
    (published,) = saved.iterdir()
    requested = case.destination / published.name
    assert published.read_text() == output.out
    if decoy:
        assert requested.read_text() == output.out and not requested.samefile(published)
    else:
        assert not requested.exists()


def test_replaced_receipt_stays_open_through_requested_path_comparison(
    case: MoveCase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    simulated_activation: list[str],
) -> None:
    fsync, path_stat = os.fsync, Path.stat
    published: list[int] = []
    compared: list[int] = []

    def remember_receipt_fd(fd: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path.parent == case.destination:
            published.append(fd)
        fsync(fd)

    def replace_at_comparison(
        path: Path, *, follow_symlinks: bool = True
    ) -> os.stat_result:
        if (
            not follow_symlinks
            and path.parent == case.destination
            and path.name == f"move-{simulated_activation[0]}.json"
        ):
            original = path_stat(path, follow_symlinks=False)
            document = path.read_bytes()
            path.unlink()
            (fd,) = published
            pinned = os.fstat(fd)
            assert pinned.st_nlink == 0
            assert (pinned.st_dev, pinned.st_ino) == (original.st_dev, original.st_ino)
            path.write_bytes(document)
            compared.append(fd)
        return path_stat(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "fsync", remember_receipt_fd)
    monkeypatch.setattr(Path, "stat", replace_at_comparison)
    assert cli.main(case.arguments()) == 3
    assert compared == published and compared
    with pytest.raises(OSError) as closed:
        os.fstat(compared[0])
    assert closed.value.errno == errno.EBADF
    output = capsys.readouterr()
    assert json.loads(output.err) == {
        "status": "error",
        "code": "move_receipt_failed",
        "recovery": "preserve_target",
        "phase": "receipt",
        "run_id": simulated_activation[0],
        "archive_sha256": None,
    }
    assert (
        case.destination / f"move-{simulated_activation[0]}.json"
    ).read_text() == output.out


def test_relative_receipt_uses_entry_directory_after_output_changes_cwd(
    case: MoveCase,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    simulated_activation: list[str],
) -> None:
    entry, alternate = tmp_path / "entry", tmp_path / "alternate"
    entry.mkdir()
    alternate.mkdir()
    monkeypatch.chdir(entry)

    def show_receipt(document: str) -> None:
        case.emitted.append(document)
        monkeypatch.chdir(alternate)

    move.move_store(
        case.config,
        source_dir=case.source,
        bundle=None,
        owner_password_file=case.password,
        receipt_dir=Path("receipts"),
        show_receipt=show_receipt,
    )
    (receipt,) = (entry / "receipts").iterdir()
    assert receipt.name == f"move-{simulated_activation[0]}.json"
    assert receipt.read_text() == case.emitted[0] + "\n"
    assert not (alternate / "receipts").exists()


@pytest.mark.parametrize("rotate_back", [False, True])
def test_source_recheck_cannot_detect_a_physical_rotation_reversed_during_copy(
    case: MoveCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rotate_back: bool
) -> None:
    original = case.source
    candidate = tmp_path / "replacement"
    shutil.copytree(original, candidate)
    with closing(sqlite3.connect(candidate / CATALOGUE_FILENAME)) as raw, raw:
        raw.execute(
            "INSERT INTO principals (principal_id, kind, label, created_at) "
            "SELECT ?, kind, 'replacement', created_at FROM principals LIMIT 1",
            (str(uuid4()),),
        )
    displaced = tmp_path / "displaced"
    sampled = []

    @contextmanager
    def rotate_then_read(path: Path, **kwargs: Any) -> Iterator[Any]:
        path.rename(displaced)
        candidate.rename(path)
        with open_schema13(path, **kwargs) as copied:
            if rotate_back:
                path.rename(candidate)
                displaced.rename(path)
            yield copied

    def inspect(copied: Any, *args: Any, **kwargs: Any) -> None:
        sampled.extend(list(copied.rows("principals")))
        raise move.MoveError("move_failed")

    monkeypatch.setattr(move, "open_schema13", rotate_then_read)
    monkeypatch.setattr(move, "verify_source_custody", inspect)
    case.refused("move_failed" if rotate_back else "source_directory_changed")
    # The frozen reader reopens by path. A permanent replacement is caught
    # before verification. Reverting the name can hide the different copy.
    assert any("replacement" in row for row in sampled) is rotate_back


def test_move_uses_the_existing_sqlite_owner_without_a_publication_hook(
    case: MoveCase, tmp_path: Path
) -> None:
    assert "before_publish" not in inspect.signature(ownership.Owner.acquire).parameters
    bundle = _backup(case, tmp_path / "backups")
    scratch = tmp_path / "restore"
    scratch.mkdir()
    assert move._restore_source(case.config, bundle, scratch, lambda: None)
    assert (scratch / CATALOGUE_FILENAME).is_file()


@pytest.mark.parametrize("already_created", [False, True])
def test_receipt_fsyncs_directory_entry_before_publishing(
    case: MoveCase,
    monkeypatch: pytest.MonkeyPatch,
    already_created: bool,
) -> None:
    if already_created:
        case.destination.mkdir(mode=0o700)
    run = uuid4()
    seen: list[str] = []
    fsync = os.fsync
    link = os.link

    def sync(fd: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path == case.destination.parent:
            assert case.destination.is_dir()
            seen.append("parent")
        elif path == case.destination:
            assert (case.destination / f"move-{run}.json").is_file()
            seen.append("directory")
        else:
            assert path.parent == case.destination
            seen.append("file")
        fsync(fd)

    def publish(src: str, dst: str, **kwargs: Any) -> None:
        seen.append("link")
        link(src, dst, **kwargs)

    monkeypatch.setattr(os, "fsync", sync)
    monkeypatch.setattr(os, "link", publish)
    with (
        move._receipt_destination(case.destination, case.source) as directory,
        move._publish_receipt(directory, run, "{}"),
    ):
        pass
    assert seen == ["parent", "file", "link", "directory"]


@pytest.mark.parametrize("via_scope", [False, True])
def test_consumed_driver_exception_is_scrubbed(
    case: MoveCase, monkeypatch: pytest.MonkeyPatch, via_scope: bool
) -> None:
    original = psycopg.errors.InsufficientPrivilege(
        _CANARY,
        info={psycopg.pq.DiagnosticField.MESSAGE_PRIMARY: _PASSWORD_MARKER.encode()},
    )
    assert original.diag.message_primary == _PASSWORD_MARKER
    retained = []

    def execute(*args: Any) -> None:
        password = _PASSWORD_MARKER
        retained.append(sys._getframe())
        assert password
        raise original

    monkeypatch.setattr(move, "_schema_count", lambda _: (1,))

    def preflight(*args: Any) -> None:
        if via_scope:
            with pg_migration.discard_restore_driver_errors():
                try:
                    execute()
                except psycopg.Error as error:
                    pg_migration.discard_driver_traceback(error)
            raise move.MoveError("target_not_empty")
        move._require_empty_target(
            "unused", cast(Raw, SimpleNamespace(execute=execute))
        )

    monkeypatch.setattr(move, "_move", preflight)
    assert case.refused("target_not_empty").recovery == "fix_and_retry"
    if via_scope:
        # Slice 8 consumes the driver exception before move can see it.
        # Its shared scope detaches frames, but leaves the diagnostics intact.
        assert original.args and original.diag.message_primary == _PASSWORD_MARKER
    else:
        assert not original.args and original.diag.message_primary is None
        assert original.pgconn is None and original.pgresult is None
    assert original.__traceback__ is None
    assert original.__cause__ is original.__context__ is None
    assert retained and all(frame.f_locals == {} for frame in retained)


@pytest.mark.postgres
def test_installed_command_moves_bundle_then_server_starts(
    live: MoveCase,
    move_database: PostgresDatabase,
    tmp_path: Path,
    pytestconfig: pytest.Config,
) -> None:
    asyncio.run(_source_with_facts(live))
    sqlite = make_config(live.source.parent)
    bundle = create_backup(sqlite, tmp_path / "backups", clock=lambda: NOW).bundle_path
    assert (bundle / ATTIC_FILENAME).is_file()
    owner_password_canary = live.password.read_text().strip()
    # The test database supplies this synthetic password. Give its file a
    # distinct path marker without changing the login.
    marked_password = live.password.with_name(_PATH_MARKER)
    live.password.rename(marked_password)
    live.password = marked_password
    result = _child(live.arguments(bundle=bundle))
    assert result.returncode == 0, result.stderr
    fields = json.loads(result.stdout)
    (receipt,) = live.destination.iterdir()
    assert receipt.name == f"move-{fields['run_id']}.json"
    assert receipt.stat().st_mode & 0o777 == 0o600
    assert fields == json.loads(receipt.read_text())
    assert set(fields) == {
        "operation",
        "run_id",
        "archive_sha256",
        "instance_id",
        "source_schema_version",
        "sqlite_history",
        "tables",
        "audit_heads",
        "facts_owed",
        "facts_queued",
        "duration_seconds",
        "cairn_version",
        "cairn_commit",
        "cairn_checkout_dirty",
        "postgres_version_num",
        "pgvector_version",
        "codes",
    }
    assert set(fields["duration_seconds"]) == {
        "source",
        "preflight",
        "baseline",
        "load",
        "grants",
        "verification",
    }
    assert set(fields["audit_heads"]) == {
        "count",
        "sequence_sum",
        "sha256",
        "heads_equal",
    }
    assert all(
        set(row) == {"version", "name", "sql_sha256", "applied_at"}
        for row in fields["sqlite_history"]
    )
    assert all(
        set(table) == {"row_count", "sha256"} for table in fields["tables"].values()
    )
    assert fields["operation"] == "move" and fields["codes"] == []
    assert fields["instance_id"] == str(live.config.instance_id)
    assert len(fields["sqlite_history"]) == 13
    assert fields["source_schema_version"] == 13
    assert fields["facts_owed"] == 2 and fields["facts_queued"] == 0
    assert fields["tables"]["attic_payloads"]["row_count"] == 2
    assert fields["audit_heads"]["heads_equal"] is True
    assert (
        fields["archive_sha256"]
        == hashlib.sha256((bundle / MANIFEST_FILENAME).read_bytes()).hexdigest()
    )
    with _settled_test_session(move_database) as admin:
        assert admin.execute(pg_restore._ACTIVATION_ROWS).fetchall() == [
            (fields["run_id"], bytes.fromhex(fields["archive_sha256"]))
        ]
        assert admin.execute("SELECT count(*) FROM cairn.facts").fetchone() == (2,)
        assert admin.execute(
            "SELECT count(*) FROM cairn.projection_outbox"
        ).fetchone() == (0,)
    docker = find_docker()
    assert not isinstance(docker, Unavailable)
    server = server_for(pytestconfig, "postgres_empty_database").address.name
    logs = docker.run("logs", server)
    assert logs.returncode == 0
    for output in (
        result.stdout,
        result.stderr,
        receipt.read_text(),
        str(logs.stdout),
        str(logs.stderr),
    ):
        for marker in (_CANARY, _ATTIC_MARKER, owner_password_canary, _PATH_MARKER):
            assert marker not in output

    async def start() -> None:
        async with LifespanManager(composition.build_application(live.config)):
            pass

    asyncio.run(start())
    with _settled_test_session(move_database) as admin:
        before = admin.execute(READ_GATE).fetchone()
        assert before is not None and before[0] > 0 and before[1] is not None
    wrong = live.config.model_copy(update={"instance_id": uuid4()})
    live.config_file.write_text(yaml.safe_dump(wrong.model_dump(mode="json")))
    refused = _child(["serve", "--config", str(live.config_file)])
    assert refused.returncode == 3, refused.stderr
    event = json.loads(refused.stderr.splitlines()[-1])
    assert event["event"] == "runtime_start_failed"
    assert event["failure_code"] == "instance_mismatch"
    assert event["instance_id"] == str(wrong.instance_id)
    assert "detail" not in event
    with _settled_test_session(move_database) as admin:
        assert admin.execute(READ_GATE).fetchone() == before


@pytest.mark.postgres
@pytest.mark.parametrize("prefix", ["cairn-restore-", "cairn-move-load-"])
def test_owner_lease_rejects_empty_target_with_live_writer(
    live: MoveCase,
    move_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
) -> None:
    owner_lease = pg_restore._owner_lease
    owner = move_database.owner.login()
    name = prefix + uuid4().hex
    writers = []
    baselines = []
    schemas = (
        "SELECT nspname FROM pg_catalog.pg_namespace "
        "WHERE nspname IN ('cairn', 'cairn_index')"
    )

    @contextmanager
    def lease_with_writer(*args: Any) -> Iterator[Any]:
        with (
            owner_lease(*args) as lease,
            psycopg.connect(
                **(owner.keywords() | {"application_name": name}), autocommit=True
            ) as writer,
        ):
            writers.append(writer.info.backend_pid)
            assert writer.execute(schemas).fetchall() == []
            yield lease

    monkeypatch.setattr(pg_restore, "_owner_lease", lease_with_writer)
    monkeypatch.setattr(
        move_load, "create_baseline", lambda *a, **kw: baselines.append(True)
    )
    assert live.refused("load_outcome_unknown").recovery == "fix_and_retry"
    assert len(writers) == 1 and not baselines
    with _settled_test_session(move_database) as admin:
        assert admin.execute(schemas).fetchall() == []


@pytest.mark.postgres
def test_lease_recheck_refuses_schema_created_after_preflight(
    live: MoveCase, move_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    preflight = move._target_preflight

    def interleave(*args: Any, **kwargs: Any) -> int:
        version = preflight(*args, **kwargs)
        pg_migration.apply_baseline(move_database.owner.login(), lambda: NOW)
        return version

    monkeypatch.setattr(move, "_target_preflight", interleave)
    loads = []
    monkeypatch.setattr(move_load, "load_source", lambda *_: loads.append(True))
    failure = live.refused("target_not_empty")
    assert failure.recovery == "fix_and_retry" and failure.phase is None
    assert not loads
    with _settled_test_session(move_database) as admin:
        assert admin.execute("SELECT * FROM cairn.catalogue_metadata").fetchall() == []
        assert admin.execute(READ_GATE).fetchone() == (0, None)


@pytest.mark.postgres
def test_source_stays_leased_through_all_steps(
    live: MoveCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []
    started = []
    refusals = []

    async def try_to_start() -> None:
        application = composition.build_application(make_config(live.source.parent))
        try:
            async with LifespanManager(application):
                started.append(True)
        except LeaseError as error:
            refusals.append(error.code)

    def check(name: str) -> None:
        asyncio.run(try_to_start())
        seen.append(name)

    def surround(module: Any, operation: str) -> None:
        action = getattr(module, operation)

        def check_then_call(*args: Any, **kwargs: Any) -> Any:
            check(operation)
            return action(*args, **kwargs)

        monkeypatch.setattr(module, operation, check_then_call)

    for module, operation in (
        (move, "_receipt_destination"),
        (move, "open_schema13"),
        (move, "_commit"),
        (move, "verify_source_custody"),
        (move, "_target_preflight"),
        (pg_restore, "_owner_lease"),
        (move, "_activation_preflight"),
        (move_load, "create_baseline"),
        (move_load, "load_source"),
        (move, "apply_privileges_held"),
        (move, "_verify_target"),
        (move, "_write_verified_activation"),
        (move, "_publish_receipt"),
    ):
        surround(module, operation)
    live.run()
    assert not started
    assert refusals == ["already_locked"] * len(seen)
    assert seen == [
        "_receipt_destination",
        "open_schema13",
        "verify_source_custody",
        "_target_preflight",
        "_owner_lease",
        "_commit",
        "create_baseline",
        "_commit",
        "load_source",
        "_commit",
        "apply_privileges_held",
        "_verify_target",
        "_activation_preflight",
        "_owner_lease",
        "_commit",
        "_write_verified_activation",
        "_publish_receipt",
    ]
    lease = DataDirectoryLease(live.source, live.config.instance_id)
    lease.acquire()
    lease.release()


@pytest.mark.postgres
def test_competing_owner_refused_during_each_tenure(
    live: MoveCase, move_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks = []
    acquired = []
    refusals = []

    def check(module: Any, name: str) -> None:
        action = getattr(module, name)

        def contend(*args: Any, **kwargs: Any) -> Any:
            contender = move_database.owner.login()
            contender = replace(
                contender,
                parameters=(
                    *contender.parameters,
                    ("application_name", "move-contender"),
                ),
            )
            try:
                with pg_restore._owner_lease(contender, uuid4()):
                    acquired.append(name)
            except pg_restore.PgRestoreError as error:
                refusals.append(error.code)
            with psycopg.connect(
                move_database.conninfo("postgres").reveal(), autocommit=True
            ) as observer:
                _wait_for(
                    lambda: (
                        observer.execute(
                            "SELECT 1 FROM pg_stat_activity "
                            "WHERE datname = %s AND application_name = 'move-contender'",
                            (move_database.dbname,),
                        ).fetchone()
                        is None
                    ),
                    "contender backend did not disconnect",
                )
            checks.append(name)
            return action(*args, **kwargs)

        monkeypatch.setattr(module, name, contend)

    check(move_load, "load_source")
    check(move, "verify_store")
    check(move_load, "_audit_heads")
    live.run()
    assert not acquired
    assert refusals == ["catalogue_in_use"] * len(checks)
    # The head reader is shared by the load and activation checks.
    assert checks == ["load_source", "_audit_heads", "verify_store", "_audit_heads"]


@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["gate", "before_sample", "after_sample", "verifier"])
def test_stale_gate_or_failed_verifier_leaves_inactive(
    live: MoveCase,
    move_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    competing_gate: list[tuple[Any, ...]] = []
    if mode != "verifier":
        verify = move._verify_target

        def publish(config: Any, app: Any) -> tuple[int, str]:
            another = ownership.open_owner(
                config,
                login=app,
                hostaddr=dict(app.parameters)["hostaddr"],
                allow_unactivated=True,
            )
            try:
                generation = another.acquire().postgres_generation
                assert generation is not None
            finally:
                another.release()
            _wait_for_test_app_sessions(move_database)
            with _settled_test_session(move_database) as admin:
                competing_gate.extend(
                    admin.execute("SELECT * FROM cairn.instance_gate").fetchall()
                )
            assert competing_gate == [(1, *generation)]
            return generation

        def interleave(*args: Any, **kwargs: Any) -> tuple[tuple[int, str], int]:
            if mode == "after_sample":
                publish(*args[:2])
            prior = verify(*args, **kwargs)
            if mode == "gate":
                assert publish(*args[:2]) != prior[0]
            return prior

        if mode == "before_sample":
            sample = move._require_seeded_gate

            def before_sample(app: pg_migration.PgLogin) -> None:
                publish(live.config, app)
                sample(app)

            monkeypatch.setattr(move, "_require_seeded_gate", before_sample)
        else:
            monkeypatch.setattr(move, "_verify_target", interleave)
        code = "verification_superseded"
    else:

        def fail(*args: Any, **kwargs: Any) -> None:
            raise VerificationError("custody_payload_missing", detail=_CANARY)

        monkeypatch.setattr(move, "verify_store", fail)
        code = "verification_failed"
    assert live.refused(code).recovery == "move_target_dirty"
    with _settled_test_session(move_database) as admin:
        assert admin.execute(pg_restore._ACTIVATION_ROWS).fetchall() == []
        rows = admin.execute("SELECT * FROM cairn.instance_gate").fetchall()
        if mode == "after_sample":
            # Owner.acquire has no hook between the sample and publication.
            # The generation check refuses activation after that overwrite.
            assert len(rows) == 1 and rows[0][1] == 2 and rows != competing_gate
        elif mode != "verifier":
            assert rows == competing_gate


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("stage", "failure_code", "detail"),
    [
        ("baseline", "data_unavailable", None),
        ("load", "data_unavailable", None),
        ("grants", "store_invalid", "store_not_activated"),
        ("verification", "store_invalid", "store_not_activated"),
    ],
    ids=["baseline", "load", "grants", "verification"],
)
def test_killed_move_leaves_target_unstartable_and_cannot_reuse_it(
    live: MoveCase,
    move_database: PostgresDatabase,
    stage: str,
    failure_code: str,
    detail: str | None,
    tmp_path: Path,
) -> None:
    args = live.arguments()
    scratch = tmp_path / "killed-scratch"
    scratch.mkdir()
    with closing(sqlite3.connect(live.source / CATALOGUE_FILENAME)) as source_db:
        metadata = source_db.execute(
            "SELECT singleton, format, instance_id, created_at FROM catalogue_metadata"
        ).fetchall()
    assert len(metadata) == 1
    result = _child(
        args,
        f"""
import os, signal, sys
from cairn.operations import move, pg_restore
from cairn.runtime.cli import main
original = move._commit
verify = move._verify_target

def kill(owner, progress, phase, *args, **kwargs):
    original(owner, progress, phase, *args, **kwargs)
    if phase == {stage!r}:
        os.kill(os.getpid(), signal.SIGKILL)

def kill_after_verification(*args, **kwargs):
    verify(*args, **kwargs)
    os.kill(os.getpid(), signal.SIGKILL)

move._commit = kill
if {stage!r} == "verification":
    move._verify_target = kill_after_verification
sys.exit(main(sys.argv[1:]))
""",
        env=os.environ | {"TMPDIR": str(scratch)},
    )
    assert result.returncode == -9, result.stderr
    assert list(scratch.iterdir())
    with _settled_test_session(move_database) as admin:
        before = admin.execute("SELECT * FROM cairn.instance_gate").fetchone()
        if stage == "verification":
            assert before is not None and before[:2] == (1, 1) and before[2] is not None
        else:
            assert before == (1, 0, None)
        assert admin.execute(pg_restore._ACTIVATION_ROWS).fetchall() == []
        assert admin.execute(
            "SELECT singleton, format, instance_id, created_at FROM cairn.catalogue_metadata"
        ).fetchall() == ([] if stage == "baseline" else metadata)
        granted = stage in {"grants", "verification"}
        assert admin.execute(
            "SELECT has_schema_privilege(%s, 'cairn', 'USAGE'), "
            "has_table_privilege(%s, 'cairn.catalogue_metadata', 'SELECT')",
            (move_database.app.user, move_database.app.user),
        ).fetchone() == (granted, granted)
    refused = _child(["serve", "--config", str(live.config_file)])
    assert refused.returncode == 3, refused.stderr
    event = json.loads(refused.stderr.splitlines()[-1])
    assert event["event"] == "runtime_start_failed"
    assert event["instance_id"] == str(live.config.instance_id)
    assert event["failure_code"] == failure_code
    if detail is None:
        assert "detail" not in event
    else:
        assert event["detail"] == detail
    with _settled_test_session(move_database) as admin:
        # A published generation would leave a higher epoch even after shutdown.
        assert admin.execute("SELECT * FROM cairn.instance_gate").fetchone() == before
        assert admin.execute(pg_restore._ACTIVATION_ROWS).fetchall() == []
    live.refused("target_not_empty")


@pytest.mark.postgres
def test_no_provider_calls_and_receipt_published_only_after_activation(
    live: MoveCase,
    move_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    asyncio.run(_source_with_facts(live))
    live.config = live.config.model_copy(
        update={"semantic": SemanticConfig(enabled=True)}
    )
    provider_calls = []
    monkeypatch.setattr(
        composition,
        "build_deterministic_embedding",
        lambda *_: provider_calls.append("build"),
    )
    monkeypatch.setattr(
        composition, "open_openai_embedding", lambda *_: provider_calls.append("open")
    )
    activations = []

    def failed_publish(directory: int, run: Any, document: str) -> None:
        with _settled_test_session(move_database) as admin:
            activations.extend(admin.execute(pg_restore._ACTIVATION_ROWS).fetchall())
        assert list(live.destination.iterdir()) == []
        raise OSError(_CANARY)

    monkeypatch.setattr(move, "_publish_receipt", failed_publish)
    # Seeding the source served two requests, whose log events are already
    # on stderr: the command's own output starts here.
    capsys.readouterr()
    assert cli.main(live.arguments()) == 3
    assert not provider_calls
    output = capsys.readouterr()
    fields = json.loads(output.out)
    assert (fields["facts_owed"], fields["facts_queued"]) == (2, 0)
    assert json.loads(output.err) == {
        "status": "error",
        "code": "move_receipt_failed",
        "recovery": "preserve_target",
        "phase": "receipt",
        "run_id": fields["run_id"],
        "archive_sha256": None,
    }
    assert list(live.destination.iterdir()) == []
    assert activations == [(fields["run_id"], None)]
    assert _CANARY not in output.out + output.err


def test_receipt_publishes_atomically(
    case: MoveCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    with move._receipt_destination(case.destination, case.source) as directory:
        run = uuid4()
        link = os.link
        calls = []

        def checked_link(src: str, dst: str, **kwargs: Any) -> None:
            assert not (case.destination / dst).exists()
            assert (case.destination / src).read_text() == '{"operation":"move"}\n'
            calls.append(dst)
            link(src, dst, **kwargs)

        monkeypatch.setattr(os, "link", checked_link)
        with move._publish_receipt(directory, run, '{"operation":"move"}'):
            assert calls == [f"move-{run}.json"]
            assert sorted(path.name for path in case.destination.iterdir()) == calls


def _install_commit_pause(move_database: PostgresDatabase, lock: int) -> None:
    with _settled_test_session(move_database) as admin:
        admin.execute(f"""
            CREATE SCHEMA move_test AUTHORIZATION cairn_owner;
            CREATE TABLE move_test.pause (value int);
            GRANT INSERT ON move_test.pause TO cairn_owner;
            CREATE FUNCTION move_test.at_commit() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM pg_catalog.pg_advisory_xact_lock({lock});
                RETURN NEW;
            END;
            $$;
            CREATE CONSTRAINT TRIGGER hold_commit AFTER INSERT ON move_test.pause
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            EXECUTE FUNCTION move_test.at_commit()
        """)


@pytest.mark.postgres
@pytest.mark.parametrize("phase", ["baseline", "load", "grants", "activation"])
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_installed_move_signals_while_postgres_is_in_commit(
    live: MoveCase,
    move_database: PostgresDatabase,
    tmp_path: Path,
    phase: str,
    signum: signal.Signals,
) -> None:
    lock = 24810
    _install_commit_pause(move_database, lock)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    ready = tmp_path / "writer-ready"
    go = tmp_path / "send-commit"
    script = f"""
import time
from pathlib import Path
from cairn.operations import move

writer = move._write_move_transaction

def pause(owner, name, change, phase, checkpoint):
    if not name.startswith("cairn-move-{phase}-"):
        return writer(owner, name, change, phase, checkpoint)

    def after_change(raw):
        change(raw)
        raw.execute("SET CONSTRAINTS move_test.hold_commit DEFERRED")
        raw.execute("INSERT INTO move_test.pause VALUES (1)")
        marker = Path({str(ready)!r})
        staged = marker.with_suffix(".tmp")
        staged.write_text(str(raw.info.backend_pid))
        staged.replace(marker)
        until = time.monotonic() + 12
        while not Path({str(go)!r}).exists():
            assert time.monotonic() < until, "test did not release writer"
            time.sleep(0.01)

    writer(owner, name, after_change, phase, checkpoint)

move._write_move_transaction = pause
"""
    with subprocess.Popen(
        [str(Path(sys.executable).with_name("cairn")), *live.arguments()],
        env=_installed_hook(tmp_path, script) | {"TMPDIR": str(scratch)},
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        try:
            _wait_for(ready.is_file, "writer did not finish its changes")
            pid = int(ready.read_text())
            # Connect only after the activation writer's dedicated-target checks.
            with psycopg.connect(
                move_database.conninfo().reveal(), autocommit=True
            ) as blocker:
                blocker.execute("SELECT pg_catalog.pg_advisory_lock(%s)", (lock,))
                go.touch()
                _wait_for(
                    lambda: (
                        blocker.execute(
                            "SELECT query, wait_event_type, wait_event FROM pg_stat_activity "
                            "WHERE pid = %s",
                            (pid,),
                        ).fetchone()
                        == ("COMMIT", "Lock", "advisory")
                    ),
                    "writer did not block inside COMMIT",
                )
                child.send_signal(signum)
            out, err = child.communicate(timeout=45)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)

    assert list(scratch.iterdir()) == []
    lease = DataDirectoryLease(live.source, live.config.instance_id)
    lease.acquire()
    lease.release()
    with _settled_test_session(move_database) as admin:
        assert admin.execute("SELECT count(*) FROM move_test.pause").fetchone() == (1,)
        rows = admin.execute(pg_restore._ACTIVATION_ROWS).fetchall()
    if phase == "activation":
        assert child.returncode == 0 and not err, err
        (receipt,) = live.destination.iterdir()
        assert out == receipt.read_text()
        assert rows == [(json.loads(out)["run_id"], None)]
    else:
        assert child.returncode == 3 and not out, err
        assert json.loads(err) == {
            "status": "error",
            "code": "move_interrupted",
            "phase": {"baseline": "load", "load": "grants", "grants": "verification"}[
                phase
            ],
            "recovery": "move_target_dirty",
        }
        assert rows == [] and not list(live.destination.iterdir())


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("phase", "mode", "defect"),
    [
        (phase, mode, "normal")
        for phase in ("baseline", "load", "grants", "activation")
        for mode in ("closed", "discarded", "running")
    ]
    + [
        (phase, mode, "unavailable")
        for phase in ("load", "grants", "activation")
        for mode in ("closed", "discarded")
    ]
    + [
        ("baseline", "discarded", "schema"),
        ("load", "discarded", "instance"),
        ("activation", "discarded", "digest"),
        ("grants", "closed", "inventory_unreadable"),
        ("grants", "closed", "inventory_incompatible"),
        ("grants", "closed", "acl_changed"),
        ("grants", "discarded", "acl_mismatch"),
    ],
)
def test_lost_commit_reply_requires_settlement_and_matching_state(
    live: MoveCase,
    move_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    mode: Mode,
    defect: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    writer = move._write_move_transaction
    control = pg_restore._control
    lock = 24810
    wrong_instance = str(uuid4())
    wrong_digest = bytes(32)
    switched = threading.Event()

    def privilege_manifest() -> Any:
        if switched.is_set():
            raise PgPrivilegeError("invalid_privilege_manifest", _CANARY)
        return load_privilege_manifest()

    if defect == "inventory_unreadable":
        monkeypatch.setattr(move, "load_privilege_manifest", privilege_manifest)
    xid: list[str] = []
    blockers: list[Raw] = []
    bundle = None
    digest = None
    if phase == "activation" and mode == "discarded":
        sqlite = make_config(live.source.parent)
        bundle = create_backup(
            sqlite, tmp_path / "backups", clock=lambda: NOW
        ).bundle_path
        digest = hashlib.sha256((bundle / MANIFEST_FILENAME).read_bytes()).digest()
    if mode == "running":
        _install_commit_pause(move_database, lock)

    if defect == "unavailable":

        @contextmanager
        def no_probe(
            login: pg_migration.PgLogin, *, settlement: bool = False
        ) -> Iterator[Raw]:
            if settlement:
                raise psycopg.OperationalError(_CANARY)
            with control(login) as raw:
                yield raw

        monkeypatch.setattr(pg_restore, "_control", no_probe)

    with (
        Relay(move_database.host, move_database.port) as relay,
        psycopg.connect(
            move_database.conninfo("postgres").reveal(), autocommit=True
        ) as observer,
    ):

        def status() -> object:
            return observer.execute(pg_restore._XACT_STATUS, (xid[0],)).fetchone()

        def relay_writer(
            owner: pg_migration.PgLogin,
            name: str,
            change: Callable[[Raw], None],
            commit: move._MovePhase,
            checkpoint: Callable[[], None],
        ) -> None:
            if not name.startswith(f"cairn-move-{phase}-"):
                writer(owner, name, change, commit, checkpoint)
                return

            def change_then_arm(raw: Raw) -> None:
                change(raw)
                if mode == "running":
                    blocker = psycopg.connect(
                        move_database.conninfo().reveal(), autocommit=True
                    )
                    blockers.append(blocker)
                    blocker.execute("SELECT pg_catalog.pg_advisory_lock(%s)", (lock,))
                    # The load makes all constraints immediate before returning.
                    raw.execute("SET CONSTRAINTS move_test.hold_commit DEFERRED")
                    raw.execute("INSERT INTO move_test.pause VALUES (1)")
                row = raw.execute(pg_restore._WRITER_XID).fetchone()
                assert row is not None
                xid.append(row[0])
                pid = raw.info.backend_pid

                def assert_cut() -> None:
                    if mode == "running":
                        _wait_for(
                            lambda: (
                                observer.execute(
                                    "SELECT query, wait_event_type, wait_event "
                                    "FROM pg_stat_activity WHERE pid = %s",
                                    (pid,),
                                ).fetchone()
                                == ("COMMIT", "Lock", "advisory")
                            ),
                            "writer did not reach the deferred trigger in COMMIT",
                        )
                        assert status() == ("in progress",)
                    else:
                        target = "aborted" if mode == "closed" else "committed"
                        _wait_for(
                            lambda: status() == (target,), "writer did not settle"
                        )
                    if defect == "inventory_unreadable":
                        switched.set()
                    mutations = {
                        "schema": ("ALTER SCHEMA cairn_index RENAME TO move_other", ()),
                        "instance": (
                            "UPDATE cairn.catalogue_metadata SET instance_id = %s",
                            (wrong_instance,),
                        ),
                        "digest": (
                            "UPDATE cairn.store_activation SET archive_sha256 = %s",
                            (wrong_digest,),
                        ),
                        "inventory_incompatible": (
                            "ALTER TABLE cairn_index.attic_search RENAME TO move_other",
                            (),
                        ),
                        "acl_changed": ("GRANT USAGE ON SCHEMA cairn TO cairn_app", ()),
                        "acl_mismatch": (
                            "REVOKE SELECT ON cairn.catalogue_metadata FROM cairn_app",
                            (),
                        ),
                    }
                    if defect in mutations:
                        statement, parameters = mutations[defect]
                        with _settled_test_session(move_database) as admin:
                            if defect in {"instance", "digest"}:
                                # The fixture's administrator introduces deliberately
                                # invalid states behind the immutable-row triggers.
                                admin.execute("SET session_replication_role = replica")
                            admin.execute(statement, parameters)

                relay.arm(mode, on_fire=assert_cut)

            writer(relay.login(owner), name, change_then_arm, commit, checkpoint)

        monkeypatch.setattr(move, "_write_move_transaction", relay_writer)
        try:
            if mode == "running" or defect != "normal":
                conflict = defect == "digest"
                code = (
                    "activation_receipt_conflict"
                    if conflict
                    else "activation_outcome_unknown"
                    if phase == "activation"
                    else "move_outcome_unknown"
                )
                run = move.move_store
                errors = []

                def observe_refusal(*args: Any, **kwargs: Any) -> None:
                    show = kwargs["show_receipt"]

                    def capture(document: str) -> None:
                        live.emitted.append(document)
                        show(document)

                    kwargs["show_receipt"] = capture
                    try:
                        run(*args, **kwargs)
                    except move.MoveError as error:
                        errors.append(error)
                        raise

                monkeypatch.setattr(move, "move_store", observe_refusal)
                assert cli.main(live.arguments(bundle=bundle)) == (4 if conflict else 3)
                (error,) = errors
                assert error.__cause__ is error.__context__ is None
                assert error.receipt is not None
                assert error.receipt.archive_sha256 == (
                    None if digest is None else digest.hex()
                )
                expected: dict[str, object] = {
                    "status": "error",
                    "code": code,
                    "phase": phase,
                    "recovery": "preserve_target"
                    if conflict
                    else "owner_check_required",
                    "run_id": str(error.receipt.run_id),
                    "archive_sha256": None if digest is None else digest.hex(),
                }
                assert error.transaction_id == (None if conflict else xid[0])
                if not conflict:
                    expected["transaction_id"] = xid[0]
                if phase == "grants":
                    expected["owner_check"] = "effective_object_grants"
                output = capsys.readouterr()
                assert len(output.err.splitlines()) == 1
                assert json.loads(output.err) == expected
                if phase == "activation":
                    assert json.loads(live.emitted[0])["run_id"] == str(
                        error.receipt.run_id
                    )
                    assert output.out == live.emitted[0] + "\n"
                else:
                    assert output.out == ""
                assert list(live.destination.iterdir()) == []
            elif mode == "closed":
                failed = {
                    "baseline": "baseline_failed",
                    "load": "load_failed",
                    "grants": "target_privileges_invalid",
                    "activation": "activation_failed",
                }
                assert live.refused(failed[phase]).recovery == (
                    "fix_and_retry" if phase == "baseline" else "move_target_dirty"
                )
            else:
                live.run(bundle=bundle)
                assert len(list(live.destination.iterdir())) == 1
            assert relay.fired == [mode]
            if mode == "running":
                assert status() == ("in progress",)
        finally:
            for blocker in blockers:
                blocker.close()
        outcome = "aborted" if mode == "closed" else "committed"
        _wait_for(
            lambda: status() == (outcome,), "writer did not settle after the probe"
        )
        with _settled_test_session(move_database) as admin:
            if defect == "schema":
                assert admin.execute(
                    "SELECT to_regnamespace('cairn_index')"
                ).fetchone() == (None,)
                assert admin.execute(
                    "SELECT to_regnamespace('move_other') IS NOT NULL"
                ).fetchone() == (True,)
                assert admin.execute(pg_restore._ACTIVATION_ROWS).fetchall() == []
            elif phase == "baseline" and mode == "closed":
                assert admin.execute("SELECT to_regnamespace('cairn')").fetchone() == (
                    None,
                )
            else:
                rows = admin.execute(pg_restore._ACTIVATION_ROWS).fetchall()
                if (
                    phase == "activation"
                    and outcome == "committed"
                    or (mode == "discarded" and defect == "normal")
                ):
                    assert rows == [
                        (
                            json.loads(live.emitted[0])["run_id"],
                            wrong_digest if defect == "digest" else digest,
                        )
                    ]
                else:
                    assert rows == []
                instances = admin.execute(move._METADATA).fetchall()
                loaded = phase in {"grants", "activation"} or (
                    phase == "load" and outcome == "committed"
                )
                loaded |= mode == "discarded" and defect == "normal"
                instance = (
                    wrong_instance
                    if defect == "instance"
                    else str(live.config.instance_id)
                )
                assert instances == ([(instance,)] if loaded else [])
                if phase == "grants":
                    has_schema, has_table = admin.execute(
                        "SELECT has_schema_privilege(%s, 'cairn', 'USAGE'), "
                        "has_table_privilege(%s, 'cairn.catalogue_metadata', 'SELECT')",
                        (move_database.app.user, move_database.app.user),
                    ).fetchone() or (None, None)
                    assert has_schema is (
                        outcome == "committed" or defect == "acl_changed"
                    )
                    assert has_table is (
                        outcome == "committed" and defect != "acl_mismatch"
                    )


@pytest.mark.postgres
@pytest.mark.parametrize("repair_cap", [1, 2])
def test_no_move_spend_and_startup_repair_respects_cap(
    live: MoveCase,
    move_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    repair_cap: int,
) -> None:
    asyncio.run(_source_with_facts(live))
    live.config = live.config.model_copy(
        update={
            "semantic": SemanticConfig(enabled=True),
            "delivery": live.config.delivery.model_copy(
                update={"repair_cap": repair_cap}
            ),
        }
    )
    live.run()
    receipt = json.loads(live.emitted[0])
    assert (receipt["facts_owed"], receipt["facts_queued"]) == (2, 0)
    with _settled_test_session(move_database) as admin:
        assert admin.execute(
            "SELECT count(*) FROM cairn.projection_outbox"
        ).fetchone() == (0,)

    async def start() -> None:
        ready = anyio.Event()

        async def hold_drain(*args: Any, **kwargs: Any) -> tuple[int, int]:
            ready.set()
            await anyio.sleep_forever()
            raise AssertionError("delivery drain resumed")

        monkeypatch.setattr(delivery, "_drain_once", hold_drain)
        async with LifespanManager(composition.build_application(live.config)):
            with anyio.fail_after(10):
                await ready.wait()
            with _settled_test_session(move_database) as admin:
                assert admin.execute(
                    "SELECT kind, count(*) FROM cairn.projection_outbox GROUP BY kind"
                ).fetchall() == ([("fact-rebuild", 2)] if repair_cap == 2 else [])

    capfd.readouterr()
    asyncio.run(start())
    events = [
        json.loads(line)
        for line in capfd.readouterr().err.splitlines()
        if line.startswith("{")
    ]
    assert [
        event["remaining"]
        for event in events
        if event.get("event") == "projection_repair_over_cap"
    ] == ([2] if repair_cap == 1 else [])
