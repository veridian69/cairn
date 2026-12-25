"""A server composed on the catalogue fixture's database.

A test that serves builds its application from a configuration with a
``store:`` block, so the server owns the PostgreSQL database itself: its
own lease, its own store, every admission through the fence. Three things
are needed around that, and they are here:

* ``store_block(database, directory)``: the ``store:`` block for a fixture
  database, loopback and without TLS, its password in a file of the test's.
* ``lease_free(database)``: wait, bounded, until nobody holds the
  database's lease. A lease is released by closing its session, and the
  server ends that session after the close returns; the next owner takes
  the lease with a try-lock, so a hand-over that did not wait could find it
  still held. Called at each change of owner: before a lifespan, after it.
* ``composed(catalogue, name, build)``: build the application with a
  ``Served`` handle in the place of the composition's ``ServingStore`` and
  record it with the catalogue.
* ``configured(catalogue, name, instance_id)``: the configuration that
  names a fixture catalogue, and ``owning``,
  ``bootstrap`` and ``recover``, which run an offline owner of it (a
  verification by configuration, the bootstrap procedures) between two
  hand-overs.

**What the handle proves** (the fixture's run-time check, part (a), for a
case that serves). In such a case the server's store sends everything and
the fixture's own stores may send nothing, so the fixture cannot count
admissions as it does elsewhere. The handle, when bound, requires its
store to be exactly a ``PostgresStore`` whose login names the fixture's
database (host, port, database), and from then on counts the blocks
entered through it: all of them (``entries``), and those entered on behalf
of the test (``driven``). A block is the test's when it is entered under
``driving(handle)`` for that very handle, which ``serve`` holds for the
body of the test and a manual drain holds for itself: the transports call
the store from the request's own context, and the server's delivery
worker, started with the lifespan, does not have it. The mark names one
application, so an application started inside another's ``serve`` inherits
a mark that is not its own and counts nothing by it. The fixture fails a PostgreSQL case in which a served
application has ``driven == 0``; what its own stores were admitted for (an
offline verification, say) does not count for a served application.

Stated limits. The count is taken at the handle and not in the database:
it shows that the composed server's object graph entered blocks of its
PostgreSQL store for the test, not which statements ran. The server's store
is a plain ``PostgresStore``, so the fixture's check of ``bytea`` results
does not apply to it. The mark is a context variable: a test that entered
``driving(handle)`` and never called the server would still need a block
entered under it to pass. The admission check detects a composed server that the test never uses.
"""

from __future__ import annotations

import os
import stat
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

import psycopg
import pytest
from psycopg import generators, pq, waiting

import cairn.runtime.composition as composition
from cairn.bootstrap.procedures import (
    BootstrapResult,
    RecoveryResult,
    bootstrap_realm,
    recover_realm,
)
from cairn.catalogue.pg_migration import LEASE_KEY
from cairn.catalogue.postgres_store import PostgresStore
from cairn.catalogue.store import CatalogueStore
from cairn.runtime.config import (
    AtticConfig,
    CairnConfig,
    HttpConfig,
    PathConfig,
    StoreConfig,
)
from cairn.runtime.ownership import ServingStore
from support.tamper import connect as pg_connect

if TYPE_CHECKING:
    from support.catalogue_fixture import Catalogue
    from support.postgres import PostgresDatabase

PASSWORD_FILENAME = "store-password"
LEASE_WAIT_S = 15.0
# The bound of one connection attempt and of one read of the lease.
PROBE_S = 5

# The application the current context is driving, by its handle, or None.
_DRIVING: ContextVar[object | None] = ContextVar("cairn_test_driving", default=None)

# Sent by the simple protocol, the lease's two integers written in.
_LEASE_HELD = (
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
    "AND database = (SELECT oid FROM pg_database "
    "WHERE datname = current_database()) "
    "AND classid = %d::oid AND objid = %d::oid AND objsubid = 2"
)


@contextmanager
def driving(handle: Served | None) -> Iterator[None]:
    """Store blocks ``handle`` enters in this context, and in whatever is
    started from it, are the test's. The mark names the one application: a
    block another application enters in the same context is not counted
    for it. With no handle, nothing is marked."""
    if handle is None:
        yield
        return
    token = _DRIVING.set(handle)
    try:
        yield
    finally:
        _DRIVING.reset(token)


Identity = tuple[int, int]


def identity(status: os.stat_result) -> Identity:
    """What names one file whatever its path: device and inode."""
    return status.st_dev, status.st_ino


def unlink_if_same(
    name: str | Path, same: Identity, *, dir_fd: int | None = None
) -> None:
    """Remove the entry ``name`` (relative to ``dir_fd`` when given) only if
    it is still the file ``same`` names; an entry that is gone, or that is
    another file now, is left alone."""
    try:
        found = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if identity(found) == same:
        os.unlink(name, dir_fd=dir_fd)


def create_private(
    name: str | Path,
    data: bytes,
    *,
    dir_fd: int | None = None,
    created: Callable[[Identity, int], None] | None = None,
) -> Identity:
    """``data`` in a new file ``name`` (relative to ``dir_fd`` when given),
    0600 from the moment it exists: created exclusively
    (``FileExistsError`` for anything already there), never through a
    symbolic link, its mode given in the open call and set exactly. Its
    identity is handed to ``created`` as soon as the file exists, before
    anything is written, so that a caller can remove it whatever fails
    next, with a descriptor of it that the caller closes once it has: while
    that is open the inode cannot be reused, so a file that replaces this
    one cannot have its identity. Without ``created``, or when it was not
    reached, a failure removes the file here."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(name, flags, 0o600, dir_fd=dir_fd)
    same: Identity | None = None
    handed = False
    try:
        same = identity(os.fstat(descriptor))
        if created is not None:
            # Duplicated first: a failure here (EMFILE) leaves the file to be
            # removed below, as ``created`` has not been told of it.
            held = os.dup(descriptor)
            created(same, held)
            handed = True
        os.fchmod(descriptor, 0o600)
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view) :]
    except BaseException:
        os.close(descriptor)
        if not handed and same is not None:
            unlink_if_same(name, same, dir_fd=dir_fd)
        raise
    os.close(descriptor)
    assert same is not None
    return same


def _already_this(path: Path, data: bytes) -> bool:
    """For a suite caller that builds the same block twice: whether ``path``
    is already a regular file of this user's, open to nobody else, holding
    ``data``. Opened without blocking (a FIFO does not hang it) and never
    through a link; checked on the descriptor; at most ``len(data) + 1``
    bytes read."""
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        descriptor = os.open(path, flags)
    except OSError:
        return False
    try:
        status = os.fstat(descriptor)
        if not (
            stat.S_ISREG(status.st_mode)
            and status.st_uid == os.geteuid()
            and status.st_mode & 0o077 == 0
        ):
            return False
        found = b""
        while len(found) <= len(data):
            chunk = os.read(descriptor, len(data) + 1 - len(found))
            if not chunk:
                break
            found += chunk
        return found == data
    finally:
        os.close(descriptor)


def store_config(database: PostgresDatabase, password_file: Path) -> StoreConfig:
    """The ``store:`` block for the application role of ``database``, its
    password in ``password_file``, which this does not write."""
    login = database.app
    return StoreConfig(
        host=login.host,
        port=login.port,
        database=login.dbname,
        user=login.user,
        password_file=password_file,
        sslmode="disable",
    )


def store_block(database: PostgresDatabase, directory: Path) -> StoreConfig:
    """The ``store:`` block for the application role of ``database``, for a
    test. The password file is written under ``directory``, which is the
    test's, by ``create_private``; one already there is used only if it is
    exactly this one (``_already_this``), for a test that builds the same
    block twice. ``support.disposable``'s command does not come here."""
    directory.mkdir(parents=True, exist_ok=True)
    if directory.is_symlink():
        raise FileExistsError(f"refusing a symbolic link for {directory}")
    password = directory / PASSWORD_FILENAME
    data = (database.app.password + "\n").encode()
    try:
        create_private(password, data)
    except FileExistsError:
        if not _already_this(password, data):
            raise FileExistsError(f"refusing to overwrite {password}") from None
    return store_config(database, password)


@contextmanager
def probing(database: PostgresDatabase, what: str) -> Iterator[psycopg.Connection[Any]]:
    """The superuser's autocommit connection for ``probe``, its attempt
    bounded on the client (``PROBE_S``): a server that accepts and then
    says nothing fails the attempt, it does not hang it."""
    try:
        admin = pg_connect(
            database.conninfo(), autocommit=True, connect_timeout=PROBE_S
        )
    except (psycopg.Error, ConnectionError) as error:
        raise AssertionError(
            f"the {what} connection got no answer within {PROBE_S} s: "
            f"{type(error).__name__}"
        ) from None
    with admin:
        yield admin


def probe(admin: psycopg.Connection[Any], text: str, what: str) -> bytes | None:
    """The first value of the last result of ``text``, None when it has no
    row, by one round trip by the simple protocol that is bounded on the
    client (``PROBE_S``), as the lease's own are: a server that has stopped
    answering fails the probe, it does not hang it. A statement the server
    refuses fails the probe too, with its SQLSTATE: an error is never read
    as no row. ``text`` takes no parameters; the connection is finished
    after a transport failure."""
    pgconn = admin.pgconn
    try:
        pgconn.send_query(text.encode())
        results = waiting.wait(
            generators.execute(pgconn), pgconn.socket, interval=0.1, timeout=PROBE_S
        )
    except (psycopg.Error, OSError) as error:
        pgconn.finish()
        raise AssertionError(
            f"the {what} probe got no answer within {PROBE_S} s: {type(error).__name__}"
        ) from None
    for result in results:
        if result.status not in (pq.ExecStatus.TUPLES_OK, pq.ExecStatus.COMMAND_OK):
            state = result.error_field(pq.DiagnosticField.SQLSTATE)
            raise AssertionError(
                f"the {what} probe failed with SQLSTATE "
                f"{state.decode() if state else 'none'} "
                f"({pq.ExecStatus(result.status).name})"
            )
    if not results or results[-1].status != pq.ExecStatus.TUPLES_OK:
        raise AssertionError(f"the {what} probe returned no result set")
    if results[-1].ntuples == 0:
        return None
    value: bytes | None = results[-1].get_value(0, 0)
    return value


def _holders(admin: psycopg.Connection[Any]) -> int:
    """How many sessions hold the lease, by one bounded probe."""
    value = probe(admin, _LEASE_HELD % LEASE_KEY, "lease")
    if value is None:
        raise AssertionError("the lease probe returned no row")
    return int(value)


def lease_free(database: PostgresDatabase, *, timeout: float = LEASE_WAIT_S) -> None:
    """Return once no session holds the database's lease, or fail after
    about ``timeout`` seconds. Read by the superuser from ``pg_locks``;
    nothing is locked or taken. The connection attempt and each read are
    bounded on the client as well (``PROBE_S``), so a server that accepts
    and then says nothing fails this and does not hang it. It blocks its
    thread meanwhile: from a coroutine it is called on a worker thread."""
    deadline = time.monotonic() + timeout
    with pg_connect(
        database.conninfo(), autocommit=True, connect_timeout=PROBE_S
    ) as admin:
        while _holders(admin):
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"the lease of {database.dbname} is still held after {timeout:g} s"
                )
            time.sleep(0.01)


def configured(
    catalogue: Catalogue, name: str, instance_id: UUID, *, attic: bool = False
) -> CairnConfig:
    """Configure a test server with a fixture database and optional Attic."""
    path = catalogue.path(name)
    credentials = path.parent / f"{path.name}-credentials"
    credentials.mkdir(exist_ok=True)
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=instance_id,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=path, credentials=credentials),
        attic=AtticConfig(enabled=attic),
        store=store_block(catalogue.database(name), credentials),
    )


@contextmanager
def nothing_opened_under(directory: Path) -> Iterator[None]:
    """Prove an application did not open any file under its data directory."""
    from support.catalogue_fixture import FileOpenRefused

    with FileOpenRefused(directory) as guard:
        yield
    if guard.refused:
        raise AssertionError(f"refused under {directory}: {guard.refused}")


def owner_statement_log(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """For the rest of the test, every ``PostgresStore`` that
    ``cairn.runtime.ownership`` builds, a served owner's or an offline
    command's, writes its statement log to ``directory``: what the fixture's
    ``_owner_statement_log`` does for a run that sets its variable, for one
    test that reads the log itself. A store given a log of its own keeps
    it."""
    construct = PostgresStore.__init__

    def logged(
        self: PostgresStore,
        *arguments: Any,
        statement_log: Path | None = None,
        **options: Any,
    ) -> None:
        caller = sys._getframe(1).f_globals.get("__name__")
        if statement_log is None and caller == "cairn.runtime.ownership":
            statement_log = directory
        construct(self, *arguments, statement_log=statement_log, **options)

    monkeypatch.setattr(PostgresStore, "__init__", logged)


def owning[T](
    catalogue: Catalogue,
    name: str,
    instance_id: UUID,
    call: Callable[[CairnConfig], T],
) -> T:
    """``call(config)`` for something that owns the catalogue ``name`` by
    its configuration for the length of the call, an offline command or a
    verification: the catalogue is handed over before it and after it
    (``Catalogue.hand_over``)."""
    config = configured(catalogue, name, instance_id)
    catalogue.hand_over(name)
    try:
        return call(config)
    finally:
        catalogue.hand_over(name)


def bootstrap(
    catalogue: Catalogue, name: str, instance_id: UUID, **arguments: Any
) -> BootstrapResult:
    """Bootstrap the fixture's catalogue under its own PostgreSQL lease."""
    return owning(
        catalogue,
        name,
        instance_id,
        lambda config: bootstrap_realm(config, **arguments),
    )


def recover(
    catalogue: Catalogue, name: str, instance_id: UUID, **arguments: Any
) -> RecoveryResult:
    """``recover_realm`` on the fixture's catalogue ``name``, as
    ``bootstrap``."""
    return owning(
        catalogue,
        name,
        instance_id,
        lambda config: recover_realm(config, **arguments),
    )


class _Counted[T]:
    """A block of the handle's that counts itself once it is entered."""

    def __init__(self, handle: Served, block: AbstractContextManager[T]) -> None:
        self._handle = handle
        self._block = block

    def __enter__(self) -> T:
        value = self._block.__enter__()
        self._handle._entered()
        return value

    def __exit__(self, *exc: Any) -> bool | None:
        return self._block.__exit__(*exc)


class Served(ServingStore):
    """The composition's handle, for one application on one fixture
    database: checked when bound, counting the blocks entered after."""

    # Set by ``composed`` for the one construction it wraps.
    expected: tuple[str, int, str]

    def __init__(self) -> None:
        super().__init__()
        self.bound = False
        self.entries = 0
        self.driven = 0

    def bind(self, store: CatalogueStore) -> None:
        if type(store) is not PostgresStore:
            raise AssertionError(
                f"the server's store is a {type(store).__name__}, not a PostgresStore"
            )
        login = store.login
        found = (login.host, login.port, login.dbname)
        if found != self.expected:
            raise AssertionError(
                f"the server's store is on {found}, not the fixture's {self.expected}"
            )
        super().bind(store)
        self.bound = True

    def _entered(self) -> None:
        # Entered from several threads; the two additions need no more
        # than the interpreter's own atomicity for a count compared with 0.
        self.entries += 1
        if _DRIVING.get() is self:
            self.driven += 1

    def read(self) -> AbstractContextManager[Any]:
        return _Counted(self, super().read())

    def write(self) -> AbstractContextManager[Any]:
        return _Counted(self, super().write())

    def resolve(self) -> AbstractContextManager[Any]:
        return _Counted(self, super().resolve())


def composed[T](
    catalogue: Catalogue, name: str, build: Callable[[], T]
) -> tuple[T, Served]:
    """Build one application and record its store handle with the fixture."""
    login = catalogue.database(name).app
    built: list[Served] = []

    class Handle(Served):
        expected = (login.host, login.port, login.dbname)

        def __init__(self) -> None:
            super().__init__()
            built.append(self)

    patch = pytest.MonkeyPatch()
    patch.setattr(composition, "ServingStore", Handle)
    try:
        application = build()
    finally:
        patch.undo()
    if len(built) != 1:
        raise AssertionError(f"{len(built)} handles were built for {name!r}, not one")
    catalogue.served(name, built[0])
    return application, built[0]
