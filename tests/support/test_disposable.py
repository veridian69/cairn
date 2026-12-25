"""The disposable PostgreSQL outside pytest (``support.disposable``), its
command and clean-up, and the password file of a ``store:`` block
(``support.served.store_block``)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from support import disposable, postgres, served

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "transports" / "memory"))

from memory_support import Instance  # noqa: E402

PASSWORD = served.PASSWORD_FILENAME


def _database(password: str = "s3cret") -> Any:
    login = SimpleNamespace(
        password=password, host="127.0.0.1", port=5432, dbname="d", user="u"
    )
    return SimpleNamespace(app=login)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


# --- The suite's password file ---------------------------------------------


def test_the_password_file_is_created_exclusively_and_0600_from_the_outset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[tuple[str, int, int]] = []
    real = os.open

    def spy(path: Any, flags: int, mode: int = 0o777, **options: Any) -> int:
        opened.append((str(path), flags, mode))
        return real(path, flags, mode, **options)

    monkeypatch.setattr(os, "open", spy)
    umask = os.umask(0o022)
    try:
        block = served.store_block(_database(), tmp_path / "credentials")
    finally:
        os.umask(umask)
    path, flags, mode = opened[0]
    assert path == str(block.password_file)
    assert flags & os.O_CREAT and flags & os.O_EXCL and flags & os.O_NOFOLLOW
    assert mode == 0o600
    assert _mode(block.password_file) == 0o600
    assert block.password_file.read_text() == "s3cret\n"


def test_the_password_file_is_never_written_through_a_link(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep\n")
    (tmp_path / "credentials").mkdir()
    (tmp_path / "credentials" / PASSWORD).symlink_to(victim)
    with pytest.raises(FileExistsError):
        served.store_block(_database(), tmp_path / "credentials")
    assert victim.read_text() == "keep\n"


def test_a_second_block_for_the_same_database_names_the_same_file(
    tmp_path: Path,
) -> None:
    first = served.store_block(_database(), tmp_path / "credentials")
    again = served.store_block(_database(), tmp_path / "credentials")
    assert again.password_file == first.password_file


def test_another_password_already_there_is_refused_not_overwritten(
    tmp_path: Path,
) -> None:
    served.store_block(_database("first"), tmp_path / "credentials")
    with pytest.raises(FileExistsError):
        served.store_block(_database("second"), tmp_path / "credentials")
    assert (tmp_path / "credentials" / PASSWORD).read_text() == "first\n"


def test_a_fifo_in_place_of_the_password_is_refused_without_hanging(
    tmp_path: Path,
) -> None:
    (tmp_path / "credentials").mkdir()
    os.mkfifo(tmp_path / "credentials" / PASSWORD, 0o600)
    with pytest.raises(FileExistsError):
        served.store_block(_database(), tmp_path / "credentials")


def test_a_longer_file_with_the_password_as_its_start_is_not_reused(
    tmp_path: Path,
) -> None:
    (tmp_path / "credentials").mkdir()
    longer = tmp_path / "credentials" / PASSWORD
    longer.write_text("s3cret\nand more\n")
    longer.chmod(0o600)
    with pytest.raises(FileExistsError):
        served.store_block(_database(), tmp_path / "credentials")


# --- The command: its directory and its port --------------------------------


def _nothing_started(monkeypatch: pytest.MonkeyPatch) -> None:
    def started(*_: object) -> None:
        raise AssertionError("the PostgreSQL was started")

    monkeypatch.setattr(disposable, "disposable_instances", started)


@pytest.mark.parametrize(
    "kind", ["private directory", "open directory", "link", "file"]
)
def test_a_directory_that_already_exists_is_refused_and_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _nothing_started(monkeypatch)
    directory = tmp_path / "demo"
    if kind == "link":
        (tmp_path / "elsewhere").mkdir(mode=0o700)
        directory.symlink_to(tmp_path / "elsewhere")
    elif kind == "file":
        directory.write_text("keep\n")
    else:
        directory.mkdir(mode=0o700 if kind == "private directory" else 0o777)
        (directory / "config.yaml").write_text("keep\n")
    before = sorted(os.listdir(tmp_path))
    with pytest.raises(FileExistsError):
        disposable.serve_config(directory, 8123, threading.Event())
    assert sorted(os.listdir(tmp_path)) == before
    if kind.endswith("directory"):
        assert os.listdir(directory) == ["config.yaml"]


@pytest.mark.parametrize("fault", ["open to the group", "open to others", "not ours"])
def test_a_parent_that_is_not_a_private_directory_of_ours_is_refused_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    _nothing_started(monkeypatch)
    parent = tmp_path / "parent"
    parent.mkdir()
    parent.chmod(
        {"open to the group": 0o750, "open to others": 0o705}.get(fault, 0o700)
    )
    if fault == "not ours":
        monkeypatch.setattr(os, "geteuid", lambda: os.stat(parent).st_uid + 1)
    with pytest.raises(PermissionError, match="private directory"):
        disposable.serve_config(parent / "demo", 8123, threading.Event())
    assert os.listdir(parent) == []


def test_a_directory_that_is_not_ours_is_not_registered_for_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(tmp_path).st_uid + 1)
    try:
        with pytest.raises(PermissionError, match="is not this user's"):
            with disposable.Teardown() as teardown:
                disposable._new_directory(teardown, "demo", parent)
    finally:
        os.close(parent)
    assert (tmp_path / "demo").is_dir()


def test_a_file_whose_descriptor_cannot_be_duplicated_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def exhausted(_: int) -> int:
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(os, "dup", exhausted)
    told: list[object] = []
    with pytest.raises(OSError, match="Too many open files"):
        served.create_private(
            tmp_path / "secret", b"x", created=lambda *args: told.append(args)
        )
    assert not told and os.listdir(tmp_path) == []


@pytest.mark.parametrize("port", ["0", "65536", "-1", "http"])
def test_a_port_outside_1_to_65535_is_refused_before_anything_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, port: str
) -> None:
    def started(*_: object) -> None:
        raise AssertionError("the command went on")

    monkeypatch.setattr(disposable, "serve_config", started)
    with pytest.raises(SystemExit) as exited:
        disposable.main([str(tmp_path / "demo"), "--port", port])
    assert exited.value.code == 2


# --- Clean-up ----------------------------------------------------------------


def _failing(text: str, ran: list[str]) -> Callable[[], None]:
    def fail() -> None:
        ran.append(text)
        raise OSError(text)

    return fail


def test_every_clean_up_runs_and_the_first_failure_is_raised_with_the_rest_noted() -> (
    None
):
    teardown = disposable.Teardown()
    ran: list[str] = []
    teardown.callback(ran.append, "container")
    teardown.callback(_failing("drop failed", ran))
    teardown.callback(_failing("unlink refused", ran))
    with pytest.raises(OSError, match="unlink refused") as raised:
        teardown.close()
    assert ran == ["unlink refused", "drop failed", "container"]
    assert raised.value.__notes__ == ["also failed in clean-up: OSError: drop failed"]


def test_the_error_leaving_the_block_stays_primary_and_clean_up_failures_are_noted() -> (
    None
):
    ran: list[str] = []
    with pytest.raises(KeyError) as raised:
        with disposable.Teardown() as teardown:
            teardown.callback(ran.append, "container")
            teardown.callback(_failing("drop failed", ran))
            raise KeyError("the run failed")
    assert ran == ["drop failed", "container"]
    assert raised.value.__notes__ == ["also failed in clean-up: OSError: drop failed"]


def test_the_runs_clean_ups_all_run_when_an_earlier_one_fails() -> None:
    run = disposable._Run()
    ran: list[str] = []
    run.add_cleanup(lambda: ran.append("container"))
    run.add_cleanup(_failing("server close failed", ran))
    with pytest.raises(OSError, match="server close failed"):
        run.close()
    assert ran == ["server close failed", "container"]


def test_pg_variables_come_back_even_when_removing_the_container_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def own_server(run: Any) -> Any:
        run.add_cleanup(_failing("container removal failed", []))
        return None

    # Outside a test: no running test's catalogue on the helper's stack.
    monkeypatch.setattr(disposable, "memory_catalogue", SimpleNamespace(_CURRENT=[]))
    monkeypatch.setattr(disposable, "_own_server", own_server)
    monkeypatch.setenv("PGSERVICE", "kept")
    with pytest.raises(OSError, match="container removal failed"):
        with disposable.disposable_instances(tmp_path / "demo"):
            assert "PGSERVICE" not in os.environ
    assert os.environ["PGSERVICE"] == "kept"


def test_a_start_up_refusal_names_its_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    class Refusing:
        def __init__(self, _: object) -> None:
            pass

        def start(self) -> postgres.Unavailable:
            return postgres.Unavailable("image_absent", "the image is not here")

    monkeypatch.setattr(postgres, "Controller", Refusing)
    with pytest.raises(RuntimeError) as refused:
        disposable._own_server(disposable._Run())
    assert "image_absent: the image is not here" in str(refused.value)
    assert "bound method" not in str(refused.value)


# --- The command, serving ----------------------------------------------------


@contextmanager
def _serving(directory: Path, failures: list[BaseException]) -> Iterator[Path]:
    """``serve_config`` on a thread until the block ends, once its
    configuration is published (``config.yaml`` there, ``.config.yaml``
    gone); what it raised is put in ``failures``."""
    stop = threading.Event()

    def work() -> None:
        try:
            disposable.serve_config(directory, 8123, stop)
        except BaseException as error:  # noqa: BLE001 - the caller asserts
            failures.append(error)

    worker = threading.Thread(target=work)
    worker.start()
    try:
        deadline = time.monotonic() + 60
        while not (
            (directory / disposable.CONFIG).exists()
            and not (directory / ".config.yaml").exists()
        ):
            assert worker.is_alive() and not failures, failures
            assert time.monotonic() < deadline, "not published within 60 s"
            time.sleep(0.05)
        yield directory
    finally:
        stop.set()
        worker.join(timeout=60)
    assert not worker.is_alive()


@pytest.mark.postgres
def test_the_command_publishes_private_files_and_removes_all_it_made(
    tmp_path: Path,
) -> None:
    failures: list[BaseException] = []
    with _serving(tmp_path / "demo", failures) as directory:
        written = json.loads((directory / disposable.CONFIG).read_text())
        password = Path(written["store"]["password_file"])
        assert password == directory / "credentials" / PASSWORD
        assert _mode(directory) == 0o700 and _mode(directory / "credentials") == 0o700
        assert _mode(directory / disposable.CONFIG) == 0o600
        assert _mode(password) == 0o600
        assert written["http"]["port"] == 8123
    assert not failures, failures
    assert not (tmp_path / "demo").exists()


@pytest.mark.postgres
def test_nothing_stays_when_the_configuration_descriptor_cannot_be_duplicated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The third descriptor taken of the partial file's inode (password
    excluded) is the configuration's: its duplication fails."""
    directory = tmp_path / "demo"
    real_dup = os.dup
    taken = 0

    def dup(descriptor: int) -> int:
        nonlocal taken
        try:
            partial = os.stat(directory / ".config.yaml")
            same = served.identity(os.fstat(descriptor)) == served.identity(partial)
        except OSError:
            same = False
        taken += same
        if same and taken == 2:
            raise OSError(24, "Too many open files")
        return real_dup(descriptor)

    monkeypatch.setattr(os, "dup", dup)
    with pytest.raises(OSError, match="Too many open files"):
        disposable.serve_config(directory, 8123, threading.Event())
    assert taken == 2
    assert not directory.exists()


@pytest.mark.postgres
def test_a_file_that_takes_the_partial_name_after_publication_is_not_removed(
    tmp_path: Path,
) -> None:
    failures: list[BaseException] = []
    with _serving(tmp_path / "demo", failures) as directory:
        (directory / ".config.yaml").write_text("someone else's\n")
    assert (tmp_path / "demo" / ".config.yaml").read_text() == "someone else's\n"
    assert not (tmp_path / "demo" / disposable.CONFIG).exists()
    # rmdir, not a recursive removal: the directory that holds it stays.
    assert [type(error) for error in failures] == [OSError]


@pytest.mark.postgres
def test_a_configuration_and_password_replaced_while_serving_are_not_removed(
    tmp_path: Path,
) -> None:
    failures: list[BaseException] = []
    with _serving(tmp_path / "demo", failures) as directory:
        for path in (
            directory / disposable.CONFIG,
            directory / "credentials" / PASSWORD,
        ):
            path.unlink()
            path.write_text("a replacement\n")
    for path in (
        tmp_path / "demo" / disposable.CONFIG,
        tmp_path / "demo" / "credentials" / PASSWORD,
    ):
        assert path.read_text() == "a replacement\n"
    assert failures and all(isinstance(error, OSError) for error in failures)


@pytest.mark.postgres
def test_a_password_written_before_the_configuration_is_refused_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(*_: object) -> None:
        raise ValueError("the store block was refused")

    monkeypatch.setattr(served, "store_config", refused)
    with pytest.raises(ValueError, match="the store block was refused"):
        disposable.serve_config(tmp_path / "demo", 8123, threading.Event())
    assert not (tmp_path / "demo").exists()


@pytest.mark.postgres
def test_a_refused_unlink_during_a_failed_drop_leaves_the_rest_attempted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_instances = disposable.disposable_instances
    real_unlink = os.unlink

    @contextmanager
    def failing_drop(directory: Path) -> Iterator[Any]:
        with real_instances(directory) as catalogue:
            yield catalogue
        raise OSError("DROP DATABASE failed")

    def refusing(name: Any, *args: Any, **kwargs: Any) -> None:
        if name == disposable.CONFIG:
            raise PermissionError("unlink refused")
        real_unlink(name, *args, **kwargs)

    monkeypatch.setattr(disposable, "disposable_instances", failing_drop)
    failures: list[BaseException] = []
    with _serving(tmp_path / "demo", failures) as directory:
        monkeypatch.setattr(os, "unlink", refusing)
    monkeypatch.setattr(os, "unlink", real_unlink)
    # The first clean-up failure is raised, every later one is noted on it.
    [raised] = failures
    assert isinstance(raised, PermissionError)
    notes = "\n".join(raised.__notes__)
    assert "DROP DATABASE failed" in notes
    # The password's removal, after the refused one, was still attempted.
    assert not (directory / "credentials" / PASSWORD).exists()
    (directory / disposable.CONFIG).unlink()


# --- Inside a test's own directory ----------------------------------------


@pytest.mark.postgres
def test_a_helper_directory_inside_the_tests_directory_stays_on_postgres(
    tmp_path: Path,
) -> None:
    Instance(tmp_path / "outer")
    with disposable.disposable_instances(tmp_path / "demo"):
        instance = Instance(tmp_path / "demo" / "cairn")
        assert instance.rows("SELECT realm_id FROM realms") == [("acme",)]
        assert not os.listdir(instance.data_path)


_CALL_AT_MODULE_LEVEL = """
import resource
resource.setrlimit(resource.RLIMIT_AS, (2**30, 2**30))
from functools import cache
from unittest.mock import call
from support.memory_catalogue import SENTINEL, reaches_instance
class Instance: pass
setattr(Instance, SENTINEL, True)
@cache
def helper(): return Instance()
def uses_call(): return call.emit()
def reaches(): return call.emit(), helper()
print(reaches_instance([uses_call]), reaches_instance([reaches]))
"""


def test_the_mark_pass_ends_for_a_module_that_imports_mock_call() -> None:
    """``call`` answers ``__wrapped__`` with a new object each time. In a
    process with a memory limit of its own, because following that chain
    fills the machine's memory."""
    found = subprocess.run(
        [sys.executable, "-c", _CALL_AT_MODULE_LEVEL],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (found.returncode, found.stdout) == (0, "False True\n"), found.stderr[-2000:]
