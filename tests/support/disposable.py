"""``memory_support.Instance`` outside a pytest test: a disposable PostgreSQL.

The real-work demo (``scripts/real_work_demo/run.py``) and the Garden
integration fixture (``garden/integration/cairn_fixture.py``) build their
instances outside pytest's fixtures. ``disposable_instances(directory)``
gives them what ``support.memory_catalogue`` gives a test: a PostgreSQL
``Catalogue`` of ``support.catalogue_fixture``, rooted under ``directory``,
whose databases are cloned from the template on one server. Every
``Instance`` built under ``directory`` while the block runs is a catalogue
of it; its rows are written and read through ``support.catalogue_rows``.

The server is the running test's when there is one (``run.main`` called
from a test), and otherwise a container of ``support.postgres``'s own,
started for the block and removed after it, with the same image, labels and
stale sweep as a test run's. Without Docker or the pinned image the block
raises ``RuntimeError`` naming the reason.

Run as a command (``python tests/support/disposable.py DIRECTORY --port
PORT``, from the repository root), it starts one such PostgreSQL, makes one
empty catalogue in it, writes ``DIRECTORY/config.yaml``, a configuration with
a ``store:`` block for that catalogue, and keeps the database until it is
sent SIGTERM, SIGINT or SIGHUP. ``DIRECTORY`` must not exist, and its parent
must be a private directory of the calling user (owned by it, no access for group or others; the command
refuses otherwise, before creating anything). The command creates
``DIRECTORY``, 0700, and works only through descriptors of the directories it
created, so nothing in them predates it and a renamed or substituted
directory cannot redirect a write or a removal. It does not defend against
the same user, or a user who can write to the parent, interfering while it
runs: a private parent, which keeps its path, is how it keeps others out. On exit it removes each
file it created, the configuration and then the password file, if that
entry is still the file it created; then the database and the container;
then its directories with ``rmdir``, which leaves a directory that holds
anything else. The fresh-session correction
walkthrough (``docs/fresh-session-correction-demo.md``) starts its instance
this way.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from types import TracebackType
from typing import Any, TypeVar

if __name__ == "__main__":
    # Run as a file: ``tests``, not this directory, holds the ``support`` package.
    sys.path[0] = str(Path(__file__).resolve().parents[1])

from support import catalogue_rows, memory_catalogue, postgres  # noqa: E402
from support.catalogue_fixture import Catalogue  # noqa: E402

_T = TypeVar("_T")
# Where ``disposable_instances`` roots its catalogue, under its directory.
CATALOGUES = ".memory-catalogues"


class Teardown:
    """Clean-ups, run last registered first, every one whether or not an
    earlier one failed. As a context manager, the exception leaving the
    block is the primary error; without one, the first clean-up failure is.
    Every other clean-up failure is attached to the primary as a note
    (``add_note``) and never replaces it."""

    def __init__(self) -> None:
        self._cleanups: list[Callable[[], object]] = []

    def callback(
        self, function: Callable[..., object], *args: Any, **kwargs: Any
    ) -> None:
        self._cleanups.append(lambda: function(*args, **kwargs))

    def enter(self, manager: AbstractContextManager[_T]) -> _T:
        """``manager`` entered now and exited with the other clean-ups."""
        value = manager.__enter__()
        self.callback(manager.__exit__, None, None, None)
        return value

    def close(self, primary: BaseException | None = None) -> None:
        """Every clean-up; then, with no ``primary``, the first failure is
        raised, the later ones noted on it. With ``primary``, the failures
        are noted on it and nothing is raised here: the caller raises it."""
        failures: list[BaseException] = []
        while self._cleanups:
            try:
                self._cleanups.pop()()
            except BaseException as error:  # noqa: BLE001 - kept below
                failures.append(error)
        head = primary if primary is not None else (failures[0] if failures else None)
        if head is None:
            return
        for later in failures:
            if later is not head:
                notes = "".join(f"; {note}" for note in getattr(later, "__notes__", ()))
                head.add_note(
                    f"also failed in clean-up: {type(later).__name__}: {later}{notes}"
                )
        if primary is None:
            raise head

    def __enter__(self) -> Teardown:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close(error)


class _Plugins:
    def getplugin(self, name: str) -> None:
        return None


class _Run:
    """What ``postgres.Controller`` asks of a pytest configuration: where to
    register its clean-up, here a ``Teardown``, and no capture to suspend
    when it speaks."""

    pluginmanager = _Plugins()

    def __init__(self, teardown: Teardown | None = None) -> None:
        self.teardown = Teardown() if teardown is None else teardown

    def add_cleanup(self, cleanup: Callable[[], None]) -> None:
        self.teardown.callback(cleanup)

    def close(self) -> None:
        self.teardown.close()


class _Outside:
    """A ``memory_catalogue`` entry for the block: its one catalogue."""

    def __init__(self, built: Catalogue) -> None:
        self.built = built

    def catalogue(self) -> Catalogue:
        return self.built


def _own_server(run: _Run) -> postgres.Server:
    controller = postgres.Controller(run)  # type: ignore[arg-type]
    address = controller.start()
    if isinstance(address, postgres.Unavailable):
        raise RuntimeError(f"no disposable PostgreSQL: {address.text()}")
    server = postgres.Server(address, "demo")
    run.add_cleanup(server.close)
    refused = server.ready()
    if refused is not None:
        raise RuntimeError(f"no disposable PostgreSQL: {refused.text()}")
    return server


@contextmanager
def disposable_instances(directory: Path) -> Iterator[Catalogue]:
    """``memory_support.Instance(root)`` on PostgreSQL for ``root`` under
    ``directory``, until the block ends; every database is dropped then.
    Each step is undone whether or not another failed (``Teardown``)."""
    inside = bool(memory_catalogue._CURRENT)
    with Teardown() as teardown:
        if not inside:
            # As ``support.postgres`` does for a run: libpq reads no PG*
            # variable. Restored last.
            removed = {
                key: os.environ.pop(key)
                for key in list(os.environ)
                if key.startswith("PG")
            }
            teardown.callback(os.environ.update, removed)
        server: Any = (
            memory_catalogue.current().server if inside else _own_server(_Run(teardown))
        )
        root = Path(directory) / CATALOGUES
        root.mkdir(parents=True, exist_ok=True)
        built = Catalogue(root, server=server)
        teardown.callback(built.close)
        catalogue_rows.enter(built)
        teardown.callback(catalogue_rows.leave, built)
        entry = _Outside(built)
        memory_catalogue._CURRENT.append(entry)  # type: ignore[arg-type]
        teardown.callback(memory_catalogue._CURRENT.remove, entry)
        yield built


CONFIG = "config.yaml"
# Written whole beside ``CONFIG``, then linked to it: once ``CONFIG`` exists
# the catalogue is ready.
_PARTIAL = ".config.yaml"


def _port(text: str) -> int:
    import argparse

    try:
        port = int(text)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"{text!r} is not a port from 1 to 65535")
    return port


def _rmdir_if_same(name: str, same: tuple[int, int], dir_fd: int) -> None:
    """``rmdir`` of ``name`` relative to ``dir_fd`` if it is still the
    directory ``same`` names; ``rmdir`` leaves one that holds anything."""
    from support.served import identity

    try:
        found = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if identity(found) == same:
        os.rmdir(name, dir_fd=dir_fd)


def _new_directory(teardown: Teardown, name: str, dir_fd: int) -> int:
    """A new directory ``name`` relative to ``dir_fd``, made here and so
    holding nothing that predates it (``FileExistsError`` for anything
    already there), 0700 exactly; removed by ``teardown`` if it is still
    that directory. Its descriptor, opened without following a link and
    checked to be that directory and this user's; closed by ``teardown``."""
    from support.served import identity

    os.mkdir(name, 0o700, dir_fd=dir_fd)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        descriptor = os.open(name, flags, dir_fd=dir_fd)
    except BaseException:
        os.rmdir(name, dir_fd=dir_fd)
        raise
    # Closed after the ``rmdir``: while it is open the inode cannot be
    # reused, so a directory that replaces this one cannot have its identity.
    teardown.callback(os.close, descriptor)
    status = os.fstat(descriptor)
    # Before the removal is registered: a directory that is not this user's
    # is not this command's to remove.
    if status.st_uid != os.geteuid():
        raise PermissionError(f"{name} is not this user's")
    teardown.callback(_rmdir_if_same, name, identity(status), dir_fd)
    os.fchmod(descriptor, 0o700)
    return descriptor


def serve_config(directory: Path, port: int, stop: threading.Event) -> None:
    """The command's work, until ``stop`` is set: ``directory`` made new
    (``_new_directory``) with ``credentials`` in it, a catalogue in a
    disposable PostgreSQL, and ``directory/config.yaml`` for it, published
    whole by a link. On the way out (``Teardown``) each file made here goes
    if its entry is still that file, the configuration and then the
    password; then the database and the container; then the directories."""
    import json
    from datetime import UTC, datetime
    from uuid import uuid4

    from support.served import (
        PASSWORD_FILENAME,
        create_private,
        store_config,
        unlink_if_same,
    )

    directory = Path(os.path.abspath(directory))
    with Teardown() as teardown:
        parent = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        teardown.callback(os.close, parent)
        found = os.fstat(parent)
        if found.st_uid != os.geteuid() or found.st_mode & 0o077:
            raise PermissionError(
                f"{directory.parent} is not a private directory of this user's "
                "(owner this user, no access for group or others)"
            )
        top = _new_directory(teardown, directory.name, parent)
        credentials = _new_directory(teardown, "credentials", top)
        _new_directory(teardown, CATALOGUES, top)
        _new_directory(teardown, "data", top)
        catalogue = teardown.enter(disposable_instances(directory))
        instance_id = uuid4()
        name = catalogue.create_at(directory / "data", instance_id, datetime.now(UTC))
        database = catalogue.database(name)

        def made(name: str, dir_fd: int) -> Callable[[tuple[int, int], int], None]:
            """Record a file as soon as it exists: removed on the way out if
            its entry is still that file, its descriptor closed after."""

            def record(same: tuple[int, int], held: int) -> None:
                teardown.callback(os.close, held)
                teardown.callback(unlink_if_same, name, same, dir_fd=dir_fd)

            return record

        create_private(
            PASSWORD_FILENAME,
            (database.app.password + "\n").encode(),
            dir_fd=credentials,
            created=made(PASSWORD_FILENAME, credentials),
        )
        store = store_config(database, directory / "credentials" / PASSWORD_FILENAME)
        config = {
            "schema_version": "cairn.config/v1",
            "instance_id": str(instance_id),
            "mode": "test",
            "http": {"host": "127.0.0.1", "port": port},
            "paths": {
                "data": str(directory / "data"),
                "credentials": str(directory / "credentials"),
            },
            "attic": {"enabled": False},
            "store": {
                **store.model_dump(mode="json", exclude_none=True),
                "password_file": str(store.password_file),
            },
        }
        # JSON is YAML. Written whole under another name, then linked into
        # place: once ``CONFIG`` exists the catalogue is ready.
        partial: list[tuple[tuple[int, int], int]] = []

        def removed_partial() -> None:
            while partial:
                same, held = partial.pop()
                try:
                    unlink_if_same(_PARTIAL, same, dir_fd=top)
                finally:
                    os.close(held)

        teardown.callback(removed_partial)
        create_private(
            _PARTIAL,
            (json.dumps(config, indent=2) + "\n").encode("utf-8"),
            dir_fd=top,
            created=lambda same, held: partial.append((same, held)),
        )
        same, held = partial[0]
        # Registered before the link: a removal of an entry that is not there
        # yet is a no-op, and a failure to duplicate leaves nothing linked.
        made(CONFIG, top)(same, os.dup(held))
        os.link(_PARTIAL, CONFIG, src_dir_fd=top, dst_dir_fd=top, follow_symlinks=False)
        # Removed and dropped: whatever takes the name from now on is not
        # this command's.
        removed_partial()
        stop.wait()


def main(argv: list[str] | None = None) -> int:
    """The command: see the module's docstring."""
    import argparse
    import signal

    parser = argparse.ArgumentParser(
        prog="tests/support/disposable.py",
        description="Start a disposable PostgreSQL with one empty Cairn catalogue, "
        "write DIRECTORY/config.yaml for it, and remove what it made on SIGTERM, "
        "SIGINT or SIGHUP. DIRECTORY must not exist; it is created 0700. "
        "Needs Docker and the pinned PostgreSQL image "
        f"({postgres.IMAGE}); nothing is pulled.",
    )
    parser.add_argument("directory", type=Path)
    parser.add_argument("--port", type=_port, required=True, help="Cairn's HTTP port")
    arguments = parser.parse_args(argv)
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, lambda *_: stop.set())
    try:
        serve_config(arguments.directory, arguments.port, stop)
    except (RuntimeError, OSError) as error:
        print(f"disposable PostgreSQL: {error}", file=sys.stderr)
        for note in getattr(error, "__notes__", ()):
            print(f"  {note}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
