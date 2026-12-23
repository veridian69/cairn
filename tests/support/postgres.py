"""A PostgreSQL for tests: one container per run, one database per test.

Loaded from ``addopts`` as ``-p support.postgres``. The run's controller
process owns the container: serially it starts one on the first request
for a database, and under xdist it starts one before the workers exist and
hands its address to them through ``workerinput``. Workers never start or
remove a container. Before any database exists the server steps run (the
Cairn roles, from ``support.pg_catalogue``). Each test gets a database
copied from a template that already holds the ``vector`` extension and
whatever the template steps add, provisioned with its own database
privileges before the test receives it, and dropped after the test;
``postgres_empty_database`` gives one built without the template instead,
holding the extension alone.

Clean-up inside the run is best effort. What guarantees that no test
container outlives its run indefinitely is the stale sweep: before a
controller creates its own container, it removes any container this user
started with this tool, from any checkout, whose owning process it can prove
gone. Those it cannot prove gone, such as one from before a reboot, are kept
and named; another user's are not looked at.

Without Docker or the pinned image the fixtures skip with a closed reason;
with ``CAIRN_REQUIRE_POSTGRES=1`` they fail with the same text instead, and
a run in which no test that was given a server passed or failed is refused.
"""

from __future__ import annotations

import contextlib
import errno
import hmac
import itertools
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Generator, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Literal, NoReturn

import pytest

if TYPE_CHECKING:
    from cairn.catalogue.pg_migration import PgLogin

# Catalogue and served-memory fixtures share this PostgreSQL test rig.
pytest_plugins = [
    "support.catalogue_fixture",
    "support.memory_catalogue",
]

IMAGE = (
    "pgvector/pgvector@sha256:"
    "b513c48566e4777cd3370451400000c78eda6a08131d68f4c31d4a76f27bd8fd"
)
# Only ever this socket: never an ambient context or DOCKER_HOST.
DOCKER_SOCKET = "unix:///var/run/docker.sock"
# The exporter rewrites the project's domain in exported text, so the tests
# import these constants rather than spelling them.
LABEL_PREFIX = "invalid.example.cairn.test-postgres"
TOOL_LABEL = f"{LABEL_PREFIX}.tool"
RUN_LABEL = f"{LABEL_PREFIX}.run"
OWNER_LABEL = f"{LABEL_PREFIX}.owner"
UID_LABEL = f"{LABEL_PREFIX}.uid"
# What the stale sweep asks for, exactly: this tool's containers, started by
# this user. Not the checkout: a worktree is removed once its change has merged,
# and nothing would then clear up after a run killed in it.
SWEEP_LABELS = (f"{TOOL_LABEL}=1", f"{UID_LABEL}={os.getuid()}")
NAME_PREFIX = "cairn-test-"
REQUIRE_ENV = "CAIRN_REQUIRE_POSTGRES"
# A test seam: an outer test names the inner run it starts.
RUN_ID_ENV = "CAIRN_TEST_POSTGRES_RUN"
MARKER = "postgres"
# One server serves every xdist worker of a run, and a worker can hold a
# store's pool, its lease and publication connections and a helper or tamper
# session at once. The server's default of 100 ran out under ``-n 12`` and
# above ("remaining connection slots are reserved"), failing tests that pass
# alone. Slots are cheap on an idle connection; this leaves room for 32
# workers.
MAX_CONNECTIONS = 400
USER = "postgres"
MAINTENANCE_DB = "postgres"
TEMPLATE = "cairn_template"
BUILDING = "cairn_template_building"
FIXTURES = frozenset(
    {
        "catalogue",
        "postgres_server",
        "postgres_database",
        "postgres_empty_database",
        "postgres_version_1_database",
        "postgres_version_2_database",
        "postgres_version_3_database",
    }
)

Reason = Literal["docker_unavailable", "image_absent", "start_failed", "not_ready"]

# Test seams, read at call time so an inner test project can patch them.
_CREATE_WAIT_SECONDS = 60.0
_READY_SECONDS = 30.0
_READY_INTERVAL = 0.1
_DOCKER_TIMEOUT = 30.0
# 'cair' as an integer: the advisory lock that serialises the template build.
_TEMPLATE_LOCK = 0x63616972
_RUN_ID = re.compile(r"[a-z0-9]{8,32}")
# Every DOCKER_* and OTEL_* setting is dropped: the client reads more of
# them than the socket's, telemetry endpoints among them.
_DOCKER_ENVIRONMENT_PREFIXES = ("DOCKER_", "OTEL_")
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
# The kernel's ceiling for pid_max.
_PID_MAX = 4194304
_HANDOVER = "cairn_postgres"


def _after_popen(child: subprocess.Popen[bytes]) -> None:
    """Runs between ``Popen`` returning and the handle being stored."""


def _after_container_started(name: str) -> None:
    """Runs once ``docker run`` has answered and the port is known."""


TemplateStep = Callable[["PostgresDatabase"], None]
_TEMPLATE_STEPS: list[TemplateStep] = []
ServerStep = Callable[[Any, "PostgresServer"], None]
_SERVER_STEPS: list[ServerStep] = []


def template_step(function: TemplateStep) -> TemplateStep:
    """Registers ``function`` to run once per run against the template,
    after its provisioning and the extension, both committed, and before
    the template is published. It receives the template's logins, opens
    and commits its own connections, and must leave no session open on
    the template when it returns."""
    _TEMPLATE_STEPS.append(function)
    return function


def server_step(function: ServerStep) -> ServerStep:
    """Registers ``function`` to run once per process, before any database
    is created, on the autocommit maintenance connection and under the
    template's advisory lock. It receives that connection and the server.
    Every worker runs it against the one server, so it must be idempotent."""
    _SERVER_STEPS.append(function)
    return function


# --- What a test receives ------------------------------------------------


_CONNINFO_MASK = "Conninfo(<password withheld>)"


class Conninfo:
    """A connection string that holds a password. Not a ``str``: its
    ``repr``, ``str`` and ``format`` are a fixed mask, so neither a
    traceback nor pytest's report of a failed comparison, which would diff
    two strings' text, can show it. libpq receives the text through an
    explicit ``reveal_conninfo()``, a name of its own so that
    ``test_only_the_helper_reveals_a_conninfo`` can find every use."""

    __slots__ = ("_text",)

    def __init__(self, text: str) -> None:
        self._text = text

    def reveal_conninfo(self) -> str:
        return self._text

    def __repr__(self) -> str:
        return _CONNINFO_MASK

    def __str__(self) -> str:
        return _CONNINFO_MASK

    def __format__(self, spec: str) -> str:
        return _CONNINFO_MASK

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Conninfo):
            return NotImplemented
        return hmac.compare_digest(self._text.encode(), other._text.encode())

    def __hash__(self) -> int:
        return hash(self._text)


@dataclass(frozen=True)
class PostgresServer:
    host: str
    port: int
    user: str
    # Left out of comparisons too: pytest prints the differing fields of
    # two dataclasses that compare unequal.
    password: str = field(repr=False, compare=False)

    def conninfo(self, dbname: str = MAINTENANCE_DB) -> Conninfo:
        from psycopg.conninfo import make_conninfo

        # libpq fills every keyword not given here from PG* variables and
        # pg_service.conf. Pinning these keeps the superuser connection on
        # loopback, with the password sent only in a SCRAM exchange.
        return Conninfo(
            make_conninfo(
                host=self.host,
                hostaddr=self.host,
                port=self.port,
                user=self.user,
                password=self.password,
                dbname=dbname,
                sslmode="disable",
                gssencmode="disable",
                require_auth="scram-sha-256",
            )
        )


@dataclass(frozen=True)
class PostgresLogin(PostgresServer):
    """One role's login to one database."""

    dbname: str

    def conninfo(self, dbname: str | None = None) -> Conninfo:
        return super().conninfo(self.dbname if dbname is None else dbname)

    def login(self) -> PgLogin:
        """The login as the catalogue's ``PgLogin``, with the same pinned
        keywords as ``conninfo``, for the runner and ``apply_privileges``,
        which take no connection string."""
        from cairn.catalogue.pg_migration import PgLogin, Secret

        return PgLogin(
            host=self.host,
            port=self.port,
            dbname=self.dbname,
            user=self.user,
            password=Secret(self.password),
            parameters=(
                ("hostaddr", self.host),
                ("sslmode", "disable"),
                ("gssencmode", "disable"),
                ("require_auth", "scram-sha-256"),
            ),
        )


@dataclass(frozen=True)
class PostgresDatabase(PostgresLogin):
    """A database, as the bootstrap superuser, with each Cairn role's
    login to it: ``owner``, ``app``, ``backup``, and ``nobody``, the role
    with no grant and no membership that stands for ``PUBLIC``."""

    owner: PostgresLogin
    app: PostgresLogin
    backup: PostgresLogin
    nobody: PostgresLogin


Arrangement = Literal["granted", "owner", "no_create"]


@dataclass(frozen=True)
class EmptyDatabase:
    """What ``postgres_empty_database`` creates, for indirect
    parametrisation: the arrangement of its owner and database privileges
    (``support.pg_catalogue.database_privileges``) and its encoding."""

    arrangement: Arrangement = "granted"
    encoding: str = "UTF8"


@dataclass(frozen=True)
class Unavailable:
    reason: Reason
    detail: str

    def text(self) -> str:
        return f"PostgreSQL for tests unavailable: {self.reason}: {self.detail}"


def refuse(unavailable: Unavailable) -> NoReturn:
    """Skips the requesting test, or fails it under ``CAIRN_REQUIRE_POSTGRES=1``."""
    if os.environ.get(REQUIRE_ENV) == "1":
        pytest.fail(unavailable.text(), pytrace=False)
    pytest.skip(unavailable.text())


# --- Docker --------------------------------------------------------------


def _docker_environment() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(_DOCKER_ENVIRONMENT_PREFIXES)
    }


def _create_environment(password: str) -> dict[str, str]:
    return {**_docker_environment(), "POSTGRES_PASSWORD": password}


def _first_line(text: bytes | str, *, scrub: str = "") -> str:
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    line = next((s.strip() for s in text.splitlines() if s.strip()), "no output")
    if scrub:
        line = line.replace(scrub, "***")
    return line[:200]


class Docker:
    """The client, through the explicit socket only."""

    def __init__(
        self, binary: str, *, environment: dict[str, str] | None = None
    ) -> None:
        self.binary = binary
        self.environment = environment

    def command(self, *arguments: str) -> list[str]:
        return [self.binary, "--host", DOCKER_SOCKET, *arguments]

    def run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self.command(*arguments),
            capture_output=True,
            text=True,
            env=_docker_environment() if self.environment is None else self.environment,
            timeout=_DOCKER_TIMEOUT,
            check=False,
        )

    def labelled(self, *labels: str) -> list[tuple[str, str, str]]:
        """Containers, running or stopped, that carry every one of
        ``labels`` (``key`` or ``key=value``): id, name and owner label.

        Read from ``docker inspect``'s JSON, never from formatted text, in
        which a label value holding a newline could forge a row. Anything
        that does not parse raises, and the caller removes nothing.
        """
        filters = [part for label in labels for part in ("--filter", f"label={label}")]
        listed = self.run("ps", "-a", "-q", "--no-trunc", *filters)
        if listed.returncode != 0:
            raise OSError(f"docker ps failed: {_first_line(listed.stderr)}")
        identifiers = listed.stdout.split()
        if not all(_CONTAINER_ID.fullmatch(each) for each in identifiers):
            raise OSError("docker ps listed a malformed identifier")
        if not identifiers:
            return []
        inspected = self.run("inspect", "--type", "container", *identifiers)
        try:
            documents = json.loads(inspected.stdout or "[]")
            rows = [_row(document, labels) for document in documents]
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            raise OSError(f"docker inspect did not parse: {error!r}") from error
        if inspected.returncode != 0:
            # A container removed since the listing makes inspect exit
            # non-zero while still printing the others. Only that is
            # accepted: anything uninspected that still exists is a failure.
            seen = {row[0] for row in rows if row is not None} | {
                document["Id"] for document in documents
            }
            if self.existing(sorted(set(identifiers) - seen)):
                raise OSError(f"docker inspect failed: {_first_line(inspected.stderr)}")
        return [row for row in rows if row is not None]

    def existing(self, identifiers: list[str]) -> list[str]:
        """Which of ``identifiers`` still name a container."""
        if not identifiers:
            return []
        listed = self.run("ps", "-a", "-q", "--no-trunc")
        if listed.returncode != 0:
            raise OSError(f"docker ps failed: {_first_line(listed.stderr)}")
        present = set(listed.stdout.split())
        return [each for each in identifiers if each in present]

    def remove(self, identifiers: list[str]) -> None:
        """Removes the containers and their anonymous volumes, and raises if
        any of them is still there afterwards."""
        if not identifiers:
            return
        removed = self.run("rm", "-fv", *identifiers)
        if removed.returncode != 0 and self.existing(identifiers):
            raise OSError(f"docker rm failed: {_first_line(removed.stderr)}")


def _row(document: Any, labels: tuple[str, ...]) -> tuple[str, str, str] | None:
    identifier = document["Id"]
    if not isinstance(identifier, str) or not _CONTAINER_ID.fullmatch(identifier):
        raise ValueError("malformed container identifier")
    found = document["Config"]["Labels"] or {}
    for label in labels:
        key, _, value = label.partition("=")
        if key not in found or ("=" in label and found[key] != value):
            return None
    owner = found.get(OWNER_LABEL, "")
    return identifier, str(document["Name"]).lstrip("/"), str(owner)


def find_docker(*, environment: dict[str, str] | None = None) -> Docker | Unavailable:
    binary = shutil.which("docker")
    if binary is None:
        return Unavailable("docker_unavailable", "no docker client on PATH")
    docker = Docker(binary, environment=environment)
    try:
        version = docker.run("version", "--format", "{{.Server.Version}}")
    except (OSError, subprocess.TimeoutExpired) as error:
        return Unavailable("docker_unavailable", type(error).__name__)
    if version.returncode != 0:
        return Unavailable("docker_unavailable", _first_line(version.stderr))
    try:
        image = docker.run("image", "inspect", "--format", "{{.Id}}", IMAGE)
    except (OSError, subprocess.TimeoutExpired) as error:
        return Unavailable("image_absent", type(error).__name__)
    if image.returncode != 0:
        return Unavailable("image_absent", f"{IMAGE} is not present locally")
    return docker


class _Given:
    """Which tests were really given a server in this process: the running
    one when a server is handed over, and every one that uses a fixture
    whose set-up was given one, though an earlier test asked for it. The
    ``postgres`` mark says only that a test may ask."""

    def __init__(self) -> None:
        self.item: pytest.Item | None = None
        self.setting_up: list[pytest.FixtureDef[Any]] = []
        self.fixtures: set[pytest.FixtureDef[Any]] = set()

    def note(self) -> None:
        if self.item is not None:
            self.item.stash[_USED] = True
        self.fixtures.update(self.setting_up)

    @contextlib.contextmanager
    def set_up(
        self, fixture: pytest.FixtureDef[Any], request: pytest.FixtureRequest
    ) -> Iterator[None]:
        self.fixtures.discard(fixture)
        self.setting_up.append(fixture)
        try:
            yield
        finally:
            self.setting_up.pop()
        # One that takes ``request`` may have asked for a fixture set up
        # before it, which pytest reports to nobody: it counts as given a
        # server if any fixture of the test was. A run that used one must not
        # be refused.
        if "request" in fixture.argnames and self._any_active(request):
            self.fixtures.add(fixture)

    def _any_active(self, request: Any) -> bool:
        # The fixtures active for the test, those asked for at run time too.
        active = getattr(request, "_fixture_defs", {}).values()
        return any(fixture in self.fixtures for fixture in active)

    def to(self, item: pytest.Item) -> bool:
        return item.stash.get(_USED, False) or self._any_active(
            getattr(item, "_request", None)
        )


_USED = pytest.StashKey[bool]()
_GIVEN = _Given()


def own_server() -> None:
    """Called by a marked test, or its fixture, that starts a server of its
    own and never asks this module for one: it counts as given a server, so
    that a run of it alone satisfies the gate. Finding Docker
    (``find_docker``) does not count."""
    _GIVEN.note()


# --- Owners and the stale sweep ------------------------------------------


@dataclass(frozen=True)
class Owner:
    boot: str
    pidns: int
    # The time namespace: /proc shows start times shifted by the reader's.
    timens: int
    pid: int
    start: int

    def label(self) -> str:
        return (
            f"boot={self.boot},pidns={self.pidns},timens={self.timens},"
            f"pid={self.pid},start={self.start}"
        )

    @classmethod
    def parse(cls, text: str) -> Owner | None:
        match = re.fullmatch(
            r"boot=([0-9a-f-]{36}),pidns=([0-9]{1,20}),timens=([0-9]{1,20}),"
            r"pid=([0-9]{1,7}),start=([0-9]{1,20})",
            text,
        )
        if match is None:
            return None
        pid = int(match[4])
        # 0 and 1 are never a test run, and os.kill(0, …) is a process group.
        if pid < 2 or pid > _PID_MAX:
            return None
        return cls(match[1], int(match[2]), int(match[3]), pid, int(match[5]))


@dataclass(frozen=True)
class ProcessState:
    """From one read of ``/proc/<pid>/stat``: fields 3, 20 and 22."""

    state: str
    threads: int
    start: int


def process_state(pid: int) -> ProcessState | None:
    """The state letter, thread count and start time in clock ticks, or
    None when the entry cannot be read."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as stat:
            text = stat.read().decode("ascii", "replace")
    except OSError:
        return None
    # The command name, field 2, is in parentheses and may hold anything.
    fields = text[text.rfind(")") + 2 :].split()
    try:
        return ProcessState(fields[0], int(fields[17]), int(fields[19]))
    except (IndexError, ValueError):
        return None


def start_time(pid: int) -> int | None:
    state = process_state(pid)
    return None if state is None else state.start


def proc_is_own(status: bytes, pid: int) -> bool:
    """Whether ``/proc`` belongs to this process's PID namespace, from the
    text of ``/proc/self/status``. ``NStgid`` lists the process's PID in
    every namespace from the one ``/proc`` was mounted in down to its own:
    one entry, equal to ``getpid()``, means they are the same. Comparing a
    single number is not enough, since two namespaces can give a process
    the same one.

    Read as bytes split on newlines only: the task name, which the process
    chooses, may hold a carriage return or bytes that are not UTF-8, and
    must not be able to forge a field."""
    for line in status.split(b"\n"):
        key, _, value = line.partition(b":")
        if key == b"NStgid":
            return value.split() == [str(pid).encode()]
    return False


def this_owner() -> Owner | None:
    """This process as an owner, or None when it cannot be identified: then
    a container it left could never be proved stale."""
    try:
        with open("/proc/self/status", "rb") as status:
            if not proc_is_own(status.read(), os.getpid()):
                return None
        if os.getpid() < 2:
            # PID 1 ends its namespace when it exits, and Owner.parse never
            # accepts it, so its container could never be proved stale.
            return None
        with open("/proc/sys/kernel/random/boot_id") as boot:
            boot_id = boot.read().strip()
        pidns = os.stat("/proc/self/ns/pid").st_ino
    except OSError:
        return None
    try:
        timens = os.stat("/proc/self/ns/time").st_ino
    except FileNotFoundError:
        # A kernel before 5.6 has no time namespaces.
        timens = 0
    except OSError:
        return None
    started = start_time(os.getpid())
    if started is None:
        return None
    return Owner(boot_id, pidns, timens, os.getpid(), started)


def verdict(
    label: str,
    me: Owner,
    *,
    kill: Callable[[int, int], None] = os.kill,
    stat: Callable[[int], ProcessState | None] = process_state,
) -> str | None:
    """None when the owner is provably gone; otherwise why it is kept."""
    owner = Owner.parse(label)
    if owner is None:
        return "malformed owner label"
    if owner.boot != me.boot:
        return "owner on another boot"
    if owner.pidns != me.pidns:
        return "owner in another PID namespace"
    if owner.timens != me.timens:
        return "owner in another time namespace"
    try:
        kill(owner.pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return "owner not visible (EPERM)"
    except (OSError, OverflowError, ValueError) as error:
        return f"owner check failed ({type(error).__name__})"
    current = stat(owner.pid)
    if current is None:
        return "owner's /proc entry unreadable"
    if current.start != owner.start:
        # The PID was recycled: the process that had it has gone.
        return None
    if current.state in ("Z", "X") and current.threads == 1:
        # It has exited and only its parent has not collected it. A leader
        # that has exited while other threads run shows Z with more than
        # one thread: that process is alive.
        return None
    return "owner alive"


def sweep(
    docker: Docker,
    me: Owner | None,
    say: Callable[[str], None],
    *,
    kill: Callable[[int, int], None] = os.kill,
    stat: Callable[[int], ProcessState | None] = process_state,
) -> None:
    """Removes this user's containers whose owner is provably gone."""
    try:
        rows = docker.labelled(*SWEEP_LABELS)
    except (OSError, subprocess.TimeoutExpired) as error:
        say(f"stale sweep skipped: {error}")
        return
    gone = []
    for identifier, name, label in rows:
        reason = (
            "this process cannot identify owners"
            if me is None
            else verdict(label, me, kill=kill, stat=stat)
        )
        if reason is None:
            gone.append((identifier, name))
        else:
            say(f"kept {name}: {reason}")
    try:
        docker.remove([identifier for identifier, _ in gone])
    except (OSError, subprocess.TimeoutExpired) as error:
        say(f"stale sweep could not remove {len(gone)} container(s): {error}")
        return
    for _, name in gone:
        say(f"removed {name}: its owner has gone")


# --- The controller -------------------------------------------------------


@contextlib.contextmanager
def _sigint_held() -> Iterator[None]:
    """Holds a SIGINT that arrives inside the block and raises it again on
    leaving. In the main thread, with a handler installed from Python, it
    swaps the handler: Python runs handlers in the main thread whichever
    thread the signal reached, so this does not depend on the threads that
    exist. Otherwise it blocks the signal in this thread."""
    current = signal.getsignal(signal.SIGINT)
    if threading.current_thread() is not threading.main_thread() or current is None:
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
        try:
            yield
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        return
    held: list[int] = []
    signal.signal(signal.SIGINT, lambda number, _frame: held.append(number))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, current)
    if held:
        signal.raise_signal(signal.SIGINT)


def _say(config: pytest.Config, text: str) -> None:
    capture = config.pluginmanager.getplugin("capturemanager")
    disabled = (
        capture.global_and_fixture_disabled()
        if capture is not None
        else contextlib.nullcontext()
    )
    with disabled:
        sys.stderr.write(f"cairn-test-postgres: {text}\n")
        sys.stderr.flush()


def free_loopback_port() -> int:
    """A port on 127.0.0.1 that nothing listens on now. Another process can
    take it before the server binds it; the server then fails to start and
    readiness reports ``not_ready``, as for any start that does not come
    up."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
    return port


@dataclass(frozen=True)
class Address:
    host: str
    port: int
    password: str = field(repr=False, compare=False)
    name: str


class Controller:
    """Owns this run's container. One per controller process."""

    def __init__(self, config: pytest.Config) -> None:
        self._config = config
        configured = os.environ.get(RUN_ID_ENV, "")
        self.run_id = (
            configured if _RUN_ID.fullmatch(configured) else secrets.token_hex(8)
        )
        self.name = f"{NAME_PREFIX}{self.run_id}"
        self._password = secrets.token_hex(24)
        self._docker: Docker | None = None
        self._child: subprocess.Popen[bytes] | None = None
        self._owner_label = "unknown"
        self._out: IO[bytes] | None = None
        self._err: IO[bytes] | None = None
        self.outcome: Address | Unavailable | None = None
        # The create's own exit status, once clean-up has seen it.
        self.answer: int | None = None
        self.ordinals = itertools.count()

    def start(self) -> Address | Unavailable:
        if self.outcome is None:
            self.outcome = self._start()
        return self.outcome

    def _start(self) -> Address | Unavailable:
        found = find_docker()
        if isinstance(found, Unavailable):
            return found
        self._docker = found
        me = this_owner()
        if me is None:
            # A container this run left could never be proved stale, so
            # none is created.
            return Unavailable(
                "start_failed", "this process cannot be identified as an owner"
            )
        sweep(found, me, lambda text: _say(self._config, text))
        # The name is chosen and the removal registered before the create,
        # so an interrupt from here on still finds the container.
        self._config.add_cleanup(self.cleanup)
        self._owner_label = me.label()
        # A port is free when it is picked, not when the server binds it.
        # A server that lost it to another process says so and stops; its
        # container is removed and the create made once more on another.
        for attempt in (1, 2):
            try:
                port = free_loopback_port()
            except OSError as error:
                return Unavailable(
                    "start_failed",
                    f"no free loopback port: {errno.errorcode.get(error.errno or 0, type(error).__name__)}",
                )
            refused = self._create(found, port)
            if refused is not None:
                return refused
            state = self._listening(found, port)
            if state == "listening":
                _after_container_started(self.name)
                return Address("127.0.0.1", port, self._password, self.name)
            if state == "collided" and attempt == 1:
                try:
                    found.remove([self._container_id()])
                except (OSError, subprocess.SubprocessError, ValueError) as error:
                    # The registered clean-up, and a later run's sweep,
                    # still remove it.
                    return Unavailable(
                        "start_failed",
                        f"removing the server that lost its port: {type(error).__name__}",
                    )
                continue
            return Unavailable(
                "start_failed", f"the server did not listen on its port: {state}"
            )
        raise AssertionError("unreachable")

    def _listening(self, found: Docker, port: int) -> str:
        """``listening`` once the server's log says it listens on
        ``port``, ``collided`` if it could not bind it, otherwise what it
        was still doing when ``_READY_SECONDS`` ran out. The bootstrap
        server initdb's script starts listens on its socket only."""
        listening = f'listening on IPv4 address "127.0.0.1", port {port}'
        deadline = time.monotonic() + _READY_SECONDS
        while True:
            try:
                logs = found.run("logs", self._container_id())
            except (OSError, subprocess.TimeoutExpired) as error:
                return f"docker logs: {type(error).__name__}"
            if logs.returncode != 0:
                return "docker logs: " + _first_line(logs.stderr, scrub=self._password)
            text = logs.stdout + logs.stderr
            if listening in text:
                return "listening"
            if "could not bind IPv4 address" in text:
                return "collided"
            if time.monotonic() >= deadline:
                return "no listening line in the server's log"
            time.sleep(_READY_INTERVAL)

    def _create(self, found: Docker, port: int) -> Unavailable | None:
        for stream in (self._out, self._err):
            if stream is not None:
                stream.close()
        self._out = tempfile.TemporaryFile()
        self._err = tempfile.TemporaryFile()
        command = found.command(
            "run",
            "-d",
            "--pull",
            "never",
            "--name",
            self.name,
            *(part for label in SWEEP_LABELS for part in ("--label", label)),
            "--label",
            f"{RUN_LABEL}={self.run_id}",
            "--label",
            f"{OWNER_LABEL}={self._owner_label}",
            "--tmpfs",
            "/var/lib/postgresql/data",
            "-e",
            "POSTGRES_PASSWORD",
            # Connections now come from 127.0.0.1, which initdb's own
            # pg_hba.conf trusts; SCRAM for every TCP connection keeps
            # require_auth's guarantee. The socket stays in the container.
            "-e",
            "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256",
            # Readable by ``docker logs`` whatever the daemon's default:
            # the controller waits for the server's listening line.
            "--log-driver",
            "json-file",
            # The host's own network, the server on loopback only. A port
            # published through docker-proxy costs two of the host's
            # ephemeral ports per connection, the second of which, to the
            # bridge, sits out TIME-WAIT unreused; under WSL's 4096 a test
            # run exhausted them, and every connect then failed.
            "--network",
            "host",
            IMAGE,
            "-c",
            "listen_addresses=127.0.0.1",
            "-c",
            f"port={port}",
            "-c",
            f"max_connections={MAX_CONNECTIONS}",
        )
        # No KeyboardInterrupt may fall between spawning the client and
        # recording it: a SIGINT in that span is raised once the handle is
        # stored. The client runs in its own session, so a terminal's SIGINT
        # does not reach it and its request to the daemon is not abandoned.
        # The password goes only into the child's environment.
        spawn_error: OSError | None = None
        with _sigint_held():
            try:
                child = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=self._out,
                    stderr=self._err,
                    env=_create_environment(self._password),
                    start_new_session=True,
                )
            except OSError as error:
                spawn_error = error
            else:
                _after_popen(child)
                self._child = child
        if spawn_error is not None:
            return Unavailable("start_failed", type(spawn_error).__name__)
        try:
            code = child.wait(timeout=_CREATE_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            return Unavailable(
                "start_failed", f"docker run did not answer in {_CREATE_WAIT_SECONDS} s"
            )
        if code != 0 or not self._container_id():
            return Unavailable(
                "start_failed", _first_line(self._read(self._err), scrub=self._password)
            )
        return None

    @staticmethod
    def _read(stream: IO[bytes] | None) -> bytes:
        if stream is None:
            return b""
        stream.seek(0)
        return stream.read()

    def _container_id(self) -> str:
        found = re.search(rb"\b[0-9a-f]{64}\b", self._read(self._out))
        return found[0].decode() if found else ""

    def cleanup(self) -> None:
        """Best effort; the stale sweep of a later run is the guarantee."""
        try:
            self._cleanup()
        except Exception as error:  # noqa: BLE001 - clean-up must not raise
            _say(self._config, f"clean-up of {self.name} failed: {error!r}")
        finally:
            for stream in (self._out, self._err):
                if stream is not None:
                    stream.close()

    def _cleanup(self) -> None:
        child = self._child
        answered = True
        state = ""
        if child is not None:
            try:
                code = child.wait(timeout=_CREATE_WAIT_SECONDS)
            except subprocess.TimeoutExpired:
                answered, state = False, "still running"
            else:
                self.answer = code
                if code != 0 or not self._container_id():
                    answered, state = False, f"exit {code} without an identifier"
        if self._docker is not None:
            # This run's and this process's: a run identifier shared by two
            # runs, through the test seam, must not remove the other's.
            rows = self._docker.labelled(
                f"{RUN_LABEL}={self.run_id}", f"{OWNER_LABEL}={self._owner_label}"
            )
            self._docker.remove([identifier for identifier, _, _ in rows])
        if not answered:
            _say(
                self._config,
                f"the create of {self.name} is indeterminate ({state}); a later "
                "run's sweep removes it once this process has gone",
            )
            # The client is left running and the sweep owns what it creates.
            # A daemon thread reaps it when it exits, so no zombie is left in
            # a long-lived runner and its finaliser sees it settled.
            if child is not None and child.returncode is None:
                threading.Thread(target=child.wait, daemon=True).start()


# --- Each process's view of the server -----------------------------------


class Server:
    """Readiness, the template and the databases, in whichever process
    needs a database: the controller serially, a worker under xdist."""

    def __init__(self, address: Address, worker: str) -> None:
        self.address = address
        self.worker = worker
        self._names = itertools.count(1)
        self._maintenance: Any = None
        self._server_ready = False
        self._template_ready = False

    def public(self) -> PostgresServer:
        return PostgresServer(
            self.address.host, self.address.port, USER, self.address.password
        )

    def ready(self) -> Unavailable | None:
        import psycopg

        deadline = time.monotonic() + _READY_SECONDS
        last = "no attempt"
        while True:
            try:
                self._maintenance = psycopg.connect(
                    self.public().conninfo().reveal_conninfo(),
                    autocommit=True,
                    connect_timeout=2,
                )
                return None
            except psycopg.OperationalError as error:
                last = _first_line(str(error), scrub=self.address.password)
            if time.monotonic() >= deadline:
                return Unavailable("not_ready", last)
            time.sleep(_READY_INTERVAL)

    def close(self) -> None:
        if self._maintenance is not None:
            self._maintenance.close()
            self._maintenance = None

    def _exists(self, name: str) -> bool:
        row = self._maintenance.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (name,)
        ).fetchone()
        return row is not None

    def database(self, name: str) -> PostgresDatabase:
        """``name`` as the superuser, with every Cairn role's login."""
        public = self.public()
        logins = {
            attribute: PostgresLogin(
                public.host,
                public.port,
                role,
                _pg_catalogue.role_password(public.password, role),
                name,
            )
            for attribute, role in _pg_catalogue.LOGINS.items()
        }
        return PostgresDatabase(
            public.host, public.port, public.user, public.password, name, **logins
        )

    def ensure_server(self) -> None:
        """Runs the server steps, the roles among them, before this process
        creates any database. Both creation paths call it first."""
        if self._server_ready:
            return
        maintenance = self._maintenance
        maintenance.execute("SELECT pg_advisory_lock(%s)", (_TEMPLATE_LOCK,))
        try:
            for step in list(_SERVER_STEPS):
                step(maintenance, self.public())
        finally:
            maintenance.execute("SELECT pg_advisory_unlock(%s)", (_TEMPLATE_LOCK,))
        self._server_ready = True

    def provision_database(self, name: str, arrangement: Arrangement) -> None:
        """The only place a database's owner and ACL are set, for the
        template, every clone and every empty database: one round trip on
        the autocommit maintenance connection, committed before any Cairn
        role connects. A clone does not inherit its template's ACL."""
        self._maintenance.execute(
            _pg_catalogue.database_privilege_statements(name, arrangement)
        )

    def ensure_template(self) -> None:
        if self._template_ready:
            return
        from psycopg import sql

        from support.tamper import connect

        self.ensure_server()
        maintenance = self._maintenance
        maintenance.execute("SELECT pg_advisory_lock(%s)", (_TEMPLATE_LOCK,))
        try:
            if not self._exists(TEMPLATE):
                if self._exists(BUILDING):
                    maintenance.execute(
                        sql.SQL("ALTER DATABASE {} WITH IS_TEMPLATE false").format(
                            sql.Identifier(BUILDING)
                        )
                    )
                    maintenance.execute(
                        sql.SQL("DROP DATABASE {} WITH (FORCE)").format(
                            sql.Identifier(BUILDING)
                        )
                    )
                maintenance.execute(
                    sql.SQL("CREATE DATABASE {}").format(sql.Identifier(BUILDING))
                )
                self.provision_database(BUILDING, "granted")
                with connect(self.public().conninfo(BUILDING)) as template:
                    template.execute("CREATE EXTENSION vector")
                building = self.database(BUILDING)
                for step in list(_TEMPLATE_STEPS):
                    step(building)
                maintenance.execute(
                    sql.SQL("ALTER DATABASE {} WITH IS_TEMPLATE true").format(
                        sql.Identifier(BUILDING)
                    )
                )
                # The rename is the completion marker: nothing clones a
                # database until it carries the template's name.
                maintenance.execute(
                    sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                        sql.Identifier(BUILDING), sql.Identifier(TEMPLATE)
                    )
                )
        finally:
            maintenance.execute("SELECT pg_advisory_unlock(%s)", (_TEMPLATE_LOCK,))
        self._template_ready = True

    def create_database(self) -> str:
        import psycopg
        from psycopg import sql

        self.ensure_template()
        name = f"t_{self.worker}_{next(self._names)}"
        deadline = time.monotonic() + _READY_SECONDS
        while True:
            try:
                self._maintenance.execute(
                    sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                        sql.Identifier(name), sql.Identifier(TEMPLATE)
                    )
                )
                break
            except psycopg.errors.ObjectInUse:
                # Another session was on the template for a moment.
                if time.monotonic() >= deadline:
                    raise
                time.sleep(_READY_INTERVAL)
        try:
            self.provision_database(name, "granted")
        except BaseException:
            self.drop_database(name)
            raise
        return name

    def create_empty_database(self, empty: EmptyDatabase) -> str:
        """A database that holds nothing of Cairn's, built from
        ``template0``, not the template, and provisioned as ``empty`` says,
        with the ``vector`` extension in ``public`` as the provisioner
        installs it before a migration (slice 6: the runner refuses a
        database without it)."""
        from psycopg import sql

        from support.tamper import connect

        self.ensure_server()
        name = f"t_{self.worker}_{next(self._names)}"
        statement = sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING {}").format(
            sql.Identifier(name), sql.Literal(empty.encoding)
        )
        if empty.encoding != "UTF8":
            statement += sql.SQL(" LC_COLLATE 'C' LC_CTYPE 'C'")
        self._maintenance.execute(statement)
        try:
            self.provision_database(name, empty.arrangement)
            with connect(self.public().conninfo(name)) as database:
                database.execute("CREATE EXTENSION vector")
        except BaseException:
            self.drop_database(name)
            raise
        return name

    def copy_database(self, source: str) -> str:
        """A new database made from ``source`` as its template, provisioned
        as a clone is: a copy does not inherit its source's ACL. No session
        may be connected to ``source`` meanwhile; a moment's one is waited
        out as ``create_database`` waits out one on the template."""
        import psycopg
        from psycopg import sql

        name = f"t_{self.worker}_{next(self._names)}"
        deadline = time.monotonic() + _READY_SECONDS
        while True:
            try:
                self._maintenance.execute(
                    sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                        sql.Identifier(name), sql.Identifier(source)
                    )
                )
                break
            except psycopg.errors.ObjectInUse:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(_READY_INTERVAL)
        try:
            self.provision_database(name, "granted")
        except BaseException:
            self.drop_database(name)
            raise
        return name

    def drop_database(self, name: str) -> None:
        from psycopg import sql

        self._maintenance.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                sql.Identifier(name)
            )
        )


# --- pytest wiring ---------------------------------------------------------

_CONTROLLER = pytest.StashKey[Controller]()
_SERVER = pytest.StashKey["Server | Unavailable"]()
_ITEM = pytest.StashKey["pytest.Item | None"]()
_REPORTS = pytest.StashKey[list[bool]]()
_CRASHED = pytest.StashKey[bool]()
_EVIDENCE = pytest.StashKey["_Evidence"]()
_SELECTED = "cairn_postgres_selected"
# Set on every report of a marked test that was given a server; xdist carries
# it to the controller.
_CASE = "cairn_postgres_case"
_ORDINAL = "cairn_postgres_ordinal"


def _is_worker(config: pytest.Config) -> bool:
    return hasattr(config, "workerinput")


def _distributes(config: pytest.Config) -> bool:
    # The same test as xdist's own, which decides whether workers exist.
    return (
        not config.getoption("collectonly")
        and config.getoption("dist", "no") != "no"
        and bool(config.getoption("tx", None))
    )


class _Evidence:
    """Whether a test that was given a server (``_Given``) ran, from the
    reports: under xdist the workers', which reach the controller through
    the same hook. One that passed or failed ran; one that skipped, or
    xfailed, proves nothing."""

    def __init__(self) -> None:
        self.started = False
        self.ran = False

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtestloop(self) -> None:
        self.started = True

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if getattr(report, _CASE, False) and (
            report.failed or (report.when == "call" and report.passed)
        ):
            self.ran = True


def pytest_addoption(parser: pytest.Parser) -> None:
    from support.pg_statements import add_generator_options

    add_generator_options(parser.getgroup("cairn statement registry"))


def pytest_configure(config: pytest.Config) -> None:
    # libpq reads every keyword a connection string omits from PG* variables
    # and from a service file named by PGSERVICE; the test process uses none
    # of them, so none may redirect or break the fixture's connections. The
    # removal holds for the whole test process and its children: a later
    # test that reaches another server must pin its own TLS settings
    # rather than rely on PGSSLMODE and its kind.
    removed = {
        key: os.environ.pop(key) for key in list(os.environ) if key.startswith("PG")
    }
    if removed:
        config.add_cleanup(lambda: os.environ.update(removed))
    if _is_worker(config):
        return
    controller = Controller(config)
    config.stash[_CONTROLLER] = controller
    config.stash[_EVIDENCE] = evidence = _Evidence()
    config.pluginmanager.register(evidence)
    if _distributes(config):
        # workerinput is the only channel to the workers, and they do not
        # exist yet.
        controller.start()


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:
    controller = node.config.stash[_CONTROLLER]
    node.workerinput[_ORDINAL] = next(controller.ordinals)
    outcome = controller.start()
    if isinstance(outcome, Unavailable):
        node.workerinput[_HANDOVER] = {
            "reason": outcome.reason,
            "detail": outcome.detail,
        }
    else:
        node.workerinput[_HANDOVER] = {
            "host": outcome.host,
            "port": outcome.port,
            "password": outcome.password,
            "name": outcome.name,
        }


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # Before -m deselects, so "not postgres" needs no marker in the tests.
    for item in items:
        if FIXTURES & set(getattr(item, "fixturenames", ())):
            item.add_marker(MARKER)


def _gate_message() -> str:
    return f"{REQUIRE_ENV}=1, but the selection holds no test marked {MARKER}"


def _not_run_message() -> str:
    return (
        f"{REQUIRE_ENV}=1, but no test marked {MARKER} ran on a server: each "
        "one selected was skipped, xfailed or never asked for one"
    )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if item.get_closest_marker(MARKER) is not None and _GIVEN.to(item):
        setattr(report, _CASE, True)
    return report


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(
    fixturedef: pytest.FixtureDef[Any], request: pytest.FixtureRequest
) -> Generator[None, object, object]:
    with _GIVEN.set_up(fixturedef, request):
        return (yield)


def pytest_collection_finish(session: pytest.Session) -> None:
    """Under ``CAIRN_REQUIRE_POSTGRES=1`` the PostgreSQL tests must run, not
    merely fail when asked: a selector inherited from PYTEST_ADDOPTS that
    deselects all of them would otherwise let the gate pass without them.
    A selection that holds some is judged again when the session ends, by
    what ran (``pytest_sessionfinish``).

    Serially this refuses the run at once. A worker reports instead, through
    ``workeroutput``: raising there breaks xdist's scheduling, so the
    controller refuses the session when it ends."""
    config = session.config
    if os.environ.get(REQUIRE_ENV) != "1" or config.getoption("collectonly"):
        return
    selected = any(item.get_closest_marker(MARKER) for item in session.items)
    if _is_worker(config):
        config.workeroutput[_SELECTED] = selected  # type: ignore[attr-defined]
    elif not selected:
        raise pytest.UsageError(_gate_message())


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: Any) -> None:
    output = getattr(node, "workeroutput", {})
    if error is not None or _SELECTED not in output:
        # A crashed worker reports nothing reliable; the gate stands down.
        node.config.stash[_CRASHED] = True
        return
    node.config.stash.setdefault(_REPORTS, []).append(bool(output[_SELECTED]))


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    """Refuses an xdist run on explicit reports that no worker had a
    PostgreSQL test, when the run otherwise completed; and any run that
    would pass although no PostgreSQL test ran (``_Evidence``). An
    interrupted or broken run keeps its own status, and so does one that
    ran no tests by design, such as ``--collect-only``."""
    config = session.config
    if _is_worker(config) or os.environ.get(REQUIRE_ENV) != "1":
        return
    reports = config.stash.get(_REPORTS, [])
    completed = session.exitstatus in (
        pytest.ExitCode.OK,
        pytest.ExitCode.TESTS_FAILED,
        pytest.ExitCode.NO_TESTS_COLLECTED,
    )
    crashed = config.stash.get(_CRASHED, False)
    if (
        _distributes(config)
        and completed
        and not crashed
        and reports
        and not any(reports)
    ):
        _say(config, _gate_message())
        session.exitstatus = pytest.ExitCode.USAGE_ERROR
        return
    evidence = config.stash[_EVIDENCE]
    if (
        session.exitstatus == pytest.ExitCode.OK
        and evidence.started
        and not evidence.ran
        and not config.getoption("collectonly")
    ):
        _say(config, _not_run_message())
        session.exitstatus = pytest.ExitCode.USAGE_ERROR


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Iterator[None]:
    item.config.stash[_ITEM] = _GIVEN.item = item
    try:
        return (yield)
    finally:
        item.config.stash[_ITEM] = _GIVEN.item = None


def _require_marker(config: pytest.Config, fixture: str) -> None:
    """pytest cannot see a fixture asked for at run time, so -m cannot
    select on it. Such a test must say so itself."""
    item = config.stash.get(_ITEM, None)
    if item is not None and item.get_closest_marker(MARKER) is None:
        pytest.fail(
            f"{item.nodeid} asks for {fixture} at run time; add @pytest.mark.{MARKER}",
            pytrace=False,
        )


def _handed_over(config: pytest.Config) -> Address | Unavailable:
    handed: Mapping[str, Any] | None = getattr(config, "workerinput", {}).get(_HANDOVER)
    if handed is None:
        return Unavailable("docker_unavailable", "the controller handed nothing over")
    if "reason" in handed:
        return Unavailable(handed["reason"], str(handed["detail"]))
    return Address(
        str(handed["host"]),
        int(handed["port"]),
        str(handed["password"]),
        str(handed["name"]),
    )


def _server(config: pytest.Config) -> Server | Unavailable:
    found = config.stash.get(_SERVER, None)
    if found is not None:
        return found
    if _is_worker(config):
        address = _handed_over(config)
        # xdist's --tx id= makes worker ids free text, so database names use
        # the ordinal the controller gave each worker instead.
        ordinal = int(config.workerinput.get(_ORDINAL, 0))  # type: ignore[attr-defined]
        worker = f"w{ordinal}"
    else:
        address = config.stash[_CONTROLLER].start()
        worker = "main"
    result: Server | Unavailable
    if isinstance(address, Unavailable):
        result = address
    else:
        server = Server(address, worker)
        config.add_cleanup(server.close)
        result = server.ready() or server
    config.stash[_SERVER] = result
    return result


def _available(config: pytest.Config) -> Server:
    server = _server(config)
    if isinstance(server, Unavailable):
        refuse(server)
    _GIVEN.note()
    return server


def server_for(config: pytest.Config, fixture: str) -> Server:
    """The server for a fixture that manages its own databases.

    The requesting test must carry the PostgreSQL marker.
    """
    _require_marker(config, fixture)
    return _available(config)


@pytest.fixture
def postgres_server(pytestconfig: pytest.Config) -> PostgresServer:
    """The server, as the bootstrap superuser.

    Function-scoped so that the marker is checked for every requesting
    test; the server itself is started once per run and cached per process.
    """
    _require_marker(pytestconfig, "postgres_server")
    return _available(pytestconfig).public()


@pytest.fixture
def postgres_database(pytestconfig: pytest.Config) -> Iterator[PostgresDatabase]:
    _require_marker(pytestconfig, "postgres_database")
    server = _available(pytestconfig)
    name = server.create_database()
    try:
        yield server.database(name)
    finally:
        server.drop_database(name)


@pytest.fixture
def postgres_empty_database(
    pytestconfig: pytest.Config, request: pytest.FixtureRequest
) -> Iterator[PostgresDatabase]:
    """A database created without the template, holding the ``vector``
    extension and nothing else, with the roles' logins. Parametrise it indirectly with an arrangement name or an
    ``EmptyDatabase``; unparametrised it is ``granted``, UTF-8."""
    _require_marker(pytestconfig, "postgres_empty_database")
    requested = getattr(request, "param", EmptyDatabase())
    empty = (
        requested
        if isinstance(requested, EmptyDatabase)
        else EmptyDatabase(arrangement=requested)
    )
    server = _available(pytestconfig)
    name = server.create_empty_database(empty)
    try:
        yield server.database(name)
    finally:
        server.drop_database(name)


def _older_database(
    pytestconfig: pytest.Config, fixture: str, root: Path
) -> Iterator[PostgresDatabase]:
    """A database as the release packaged in ``root`` leaves it: that
    version's schema and grants, with no instance. The template holds the
    packaged head, so this one is built without it."""
    from cairn.catalogue.pg_migration import apply_baseline
    from cairn.catalogue.pg_privileges import apply_privileges

    _require_marker(pytestconfig, fixture)
    server = _available(pytestconfig)
    name = server.create_empty_database(EmptyDatabase())
    try:
        database = server.database(name)
        apply_baseline(database.owner.login(), lambda: datetime.now(UTC), root=root)
        apply_privileges(database.owner.login(), root=root)
        yield database
    finally:
        server.drop_database(name)


@pytest.fixture
def postgres_version_1_database(
    pytestconfig: pytest.Config, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[PostgresDatabase]:
    """A database as a release whose head is schema version 1 leaves it."""
    root = _pg_catalogue.write_version_1(tmp_path_factory.mktemp("version-1"))
    yield from _older_database(pytestconfig, "postgres_version_1_database", root)


@pytest.fixture
def postgres_version_2_database(
    pytestconfig: pytest.Config, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[PostgresDatabase]:
    """A database as v3.2.0, whose head is schema version 2, leaves it."""
    root = _pg_catalogue.write_version_2(tmp_path_factory.mktemp("version-2"))
    yield from _older_database(pytestconfig, "postgres_version_2_database", root)


@pytest.fixture
def postgres_version_3_database(
    pytestconfig: pytest.Config, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[PostgresDatabase]:
    """A database as a release whose head is schema version 3 leaves it."""
    root = _pg_catalogue.write_version_3(tmp_path_factory.mktemp("version-3"))
    yield from _older_database(pytestconfig, "postgres_version_3_database", root)


@pytest.fixture
def postgres_leases() -> Iterator[Any]:
    """The test's ownership leases (``support.pg_catalogue.Leases``), all
    released when it ends. Dropping a database is forced, so it does not
    matter whether this or the database's fixture is torn down first."""
    leases = _pg_catalogue.Leases()
    try:
        yield leases
    finally:
        leases.close()


# Last, so that template_step and server_step exist when the module
# registers its steps.
from support import pg_catalogue as _pg_catalogue  # noqa: E402, F401
