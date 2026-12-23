"""The PostgreSQL test fixture: lifecycle, isolation, clean-up and the gate.

Lifecycle tests run an inner pytest in a subprocess, in a ``tmp_path``
project that loads only the plugin. Each inner run is named by a run
identifier passed in its environment, so these tests look only at their
own containers.

Two kinds of test reach a client. Those against real Docker ask for
``postgres_server`` themselves, so they skip or fail exactly as any
PostgreSQL test would when Docker or the image is missing, and every
container they make carries the plugin's own labels, so a later run's
stale sweep removes it if the test is killed outright. The orderings of
signals, creates and clean-up are proved instead against a fake client
that the test holds and releases, which changes nothing outside the
test's own directory.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import select
import signal
import subprocess
import sys
import textwrap
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
import psycopg_pool
import pytest
import yaml
from psycopg import sql

from support import pg_catalogue
from support import postgres as pg
from support.tamper import connect as pg_connect

REPOSITORY = Path(__file__).resolve().parents[2]
TESTS = REPOSITORY / "tests"
INNER_TIMEOUT = 180


# --- Helpers ---------------------------------------------------------------


@dataclass(frozen=True)
class Inner:
    root: Path
    run_id: str
    out: Path

    @property
    def name(self) -> str:
        return f"{pg.NAME_PREFIX}{self.run_id}"


def _project(tmp_path: Path, tests: str, conftest: str = "") -> Inner:
    root = tmp_path / "inner"
    out = tmp_path / "out"
    root.mkdir(parents=True)
    out.mkdir()
    (root / "pyproject.toml").write_text(
        textwrap.dedent(
            """\
            [tool.pytest.ini_options]
            addopts = "-p support.postgres -p no:cacheprovider"
            markers = ["postgres: needs the test PostgreSQL"]
            """
        )
    )
    (root / "conftest.py").write_text(textwrap.dedent(conftest))
    (root / "test_inner.py").write_text(textwrap.dedent(tests))
    return Inner(root, secrets.token_hex(8), out)


def _environment(inner: Inner, extra: dict[str, str] | None = None) -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PYTEST_", "COV_CORE_")) and key != pg.REQUIRE_ENV
    }
    environment["PYTHONPATH"] = str(TESTS)
    environment[pg.RUN_ID_ENV] = inner.run_id
    environment["INNER_OUT"] = str(inner.out)
    environment.update(extra or {})
    return environment


def _command(*arguments: str) -> list[str]:
    return [sys.executable, "-m", "pytest", "-q", "-p", "no:randomly", *arguments]


def _run(
    inner: Inner, *arguments: str, extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _command(*arguments),
        cwd=inner.root,
        env=_environment(inner, extra),
        capture_output=True,
        text=True,
        timeout=INNER_TIMEOUT,
        check=False,
    )


def _output(result: subprocess.CompletedProcess[str]) -> str:
    return f"exit {result.returncode}\n{result.stdout}\n{result.stderr}"


def _labelled(docker: pg.Docker, run_id: str) -> list[str]:
    return [row[0] for row in docker.labelled(f"{pg.RUN_LABEL}={run_id}")]


def _volumes(docker: pg.Docker, run_id: str) -> list[str]:
    result = docker.run(
        "volume", "ls", "-q", "--filter", f"label={pg.RUN_LABEL}={run_id}"
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.split()


def _write_executable(path: Path, text: str) -> Path:
    path.write_text(textwrap.dedent(text))
    path.chmod(0o755)
    return path


def _alive(pid: int) -> bool:
    """Running: an exited process awaiting its parent (a zombie) is not."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return True
    return state != "Z"


def _wait_until(condition: Callable[[], bool], seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


@pytest.fixture
def docker(postgres_server: pg.PostgresServer) -> pg.Docker:
    """The real client. Asking for the server first gates these tests on
    the same availability, with the same skip or failure."""
    found = pg.find_docker()
    assert isinstance(found, pg.Docker), found
    return found


# A stand-in for the client, for the orderings real Docker cannot hold
# still. Its calls and creates are logged in order, so a test can tell
# what the plugin did and when.
_FAKE_DOCKER = r'''#!@PYTHON@ -I
"""A fake Docker client. Containers are JSON files under FAKE_STATE, and
nothing outside FAKE_STATE and FAKE_PIPE changes. With FAKE_HOLD set, run
says so through FAKE_PIPE, if given, and creates only once FAKE_STATE/go
exists, then after FAKE_DELAY seconds. It gives up uncreated when
FAKE_STATE/cancel appears or after two minutes, so a client a failed test
left behind ends on its own and nothing need be killed. Every run holds a
shared lock on FAKE_STATE/alive until it exits, which the kernel releases
whatever way it ends: the test waits on that lock, so no run outlives it."""
import fcntl, json, os, pathlib, re, secrets, sys, time

STATE = pathlib.Path(os.environ["FAKE_STATE"])
CONTAINERS = STATE / "containers"
CONTAINERS.mkdir(exist_ok=True)


def log(line):
    with open(STATE / "log", "a") as stream:
        stream.write(line + "\n")


def load():
    return [json.loads(path.read_text()) for path in sorted(CONTAINERS.glob("*.json"))]


def identifier_of(text):
    if not re.fullmatch(r"[0-9a-f]{64}", text):
        sys.exit("fake docker: not a container identifier: " + text)
    return text


def carries(container, label):
    key, has_value, value = label.partition("=")
    labels = container["Config"]["Labels"]
    return key in labels and (not has_value or labels[key] == value)


arguments = sys.argv[1:]
log(" ".join(arguments))
if arguments[:2] != ["--host", "unix:///var/run/docker.sock"]:
    sys.exit("fake docker: not the pinned socket")
command, rest = arguments[2], arguments[3:]
if command == "version":
    print("27.0.0")
elif command == "image":
    print("sha256:" + "0" * 64)
elif command == "ps":
    assert rest[:3] == ["-a", "-q", "--no-trunc"], rest
    labels = [
        rest[index + 1].removeprefix("label=")
        for index, each in enumerate(rest)
        if each == "--filter"
    ]
    for container in load():
        if all(carries(container, label) for label in labels):
            print(container["Id"])
elif command == "inspect":
    assert rest[:2] == ["--type", "container"], rest
    found = {container["Id"]: container for container in load()}
    print(json.dumps([found[each] for each in rest[2:] if each in found]))
    if any(each not in found for each in rest[2:]):
        sys.exit("Error: No such object")
elif command == "logs":
    if os.environ.get("FAKE_LOGS_FAIL"):
        sys.exit("Error response from daemon: configured logging driver does not support reading")
    (path,) = [CONTAINERS / f"{identifier_of(rest[0])}.json"]
    if not path.exists():
        sys.exit("fake docker: No such container")
    container = json.loads(path.read_text())
    port = container["Port"]
    if container["Collided"]:
        print('LOG:  could not bind IPv4 address "127.0.0.1": Address already in use')
    else:
        print(f'LOG:  listening on IPv4 address "127.0.0.1", port {port}')
elif command == "rm":
    assert rest[0] == "-fv", rest
    if os.environ.get("FAKE_RM_FAILS"):
        sys.exit("fake docker: rm refused")
    for identifier in rest[1:]:
        (CONTAINERS / f"{identifier_of(identifier)}.json").unlink(missing_ok=True)
elif command == "run":
    image = next(index for index, each in enumerate(rest) if "@sha256:" in each)
    options = list(zip(rest[1:image:2], rest[2:image:2]))
    assert rest[0] == "-d" and image % 2 == 1, rest
    keys = [key for key, _ in options]
    assert [value for key, value in options if key == "--network"] == ["host"], rest
    assert not {"-p", "--publish", "-P", "--publish-all", "--net"} & set(keys), rest
    assert ("-e", "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256") in options
    assert [value for key, value in options if key == "--log-driver"] == ["json-file"]
    server = rest[image + 1 :]
    assert server[:3] == ["-c", "listen_addresses=127.0.0.1", "-c"], server
    assert len(server) == 6 and server[3].startswith("port="), server
    assert server[4] == "-c" and server[5].startswith("max_connections="), server
    # Independent of the constant: eight slots a worker, thirty-two workers.
    assert int(server[5].removeprefix("max_connections=")) >= 256, server
    port = int(server[3].removeprefix("port="))
    assert 1024 <= port <= 65535, port
    name = dict(options)["--name"]
    labels = dict(value.split("=", 1) for key, value in options if key == "--label")
    alive = open(STATE / "alive", "a")
    fcntl.flock(alive, fcntl.LOCK_SH)
    password = os.environ.get("POSTGRES_PASSWORD", "")
    if not password or any(password in each for each in arguments):
        sys.exit("fake docker: the password belongs in the environment only")
    if os.environ.get("FAKE_HOLD"):
        if os.environ.get("FAKE_PIPE"):
            # Never blocks: with no reader left, the test has gone.
            try:
                pipe = os.open(os.environ["FAKE_PIPE"], os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                sys.exit("fake docker: nobody is listening")
            os.write(pipe, b"x")
            os.close(pipe)
        deadline = time.monotonic() + 120
        while not (STATE / "go").exists():
            if (STATE / "cancel").exists() or time.monotonic() > deadline:
                sys.exit("fake docker: never released")
            time.sleep(0.05)
        delay = time.monotonic() + float(os.environ.get("FAKE_DELAY", "0"))
        while time.monotonic() < delay:
            time.sleep(0.05)
        # Checked last, after every wait: a cancel that arrived during one
        # is seen here.
        if (STATE / "cancel").exists():
            sys.exit("fake docker: cancelled")
    if os.environ.get("FAKE_RUN_FAILS"):
        sys.exit("fake docker: run refused")
    if any(container["Name"] == "/" + name for container in load()):
        sys.exit("fake docker: Conflict")
    identifier = secrets.token_hex(32)
    collisions = STATE / "collisions"
    collide = int(os.environ.get("FAKE_COLLIDE", "0")) > len(
        collisions.read_text().split() if collisions.exists() else []
    )
    if collide:
        with collisions.open("a") as record:
            record.write(f"{port}\n")
    document = {
        "Id": identifier,
        "Name": "/" + name,
        "Config": {"Labels": labels},
        "Port": port,
        "Collided": collide,
    }
    partial = CONTAINERS / f".{identifier}"
    partial.write_text(json.dumps(document))
    partial.rename(CONTAINERS / f"{identifier}.json")
    log("created " + identifier)
    print(identifier, flush=True)
    # Written once the answer is out: the client answered, and exits 0.
    (STATE / "run.status").write_text("0")
else:
    sys.exit("fake docker: unexpected " + command)
'''


@dataclass(frozen=True)
class FakeClient:
    state: Path
    environment: dict[str, str]

    def containers(self) -> list[dict[str, Any]]:
        folder = self.state / "containers"
        return [json.loads(path.read_text()) for path in sorted(folder.glob("*.json"))]

    def log(self) -> list[str]:
        path = self.state / "log"
        return path.read_text().splitlines() if path.exists() else []

    def created(self) -> list[str]:
        return [line.split()[1] for line in self.log() if line.startswith("created ")]

    def removed_after_creation(self, identifier: str) -> bool:
        lines = self.log()
        created = lines.index(f"created {identifier}")
        return any(
            " rm -fv " in line and identifier in line.split()
            for line in lines[created + 1 :]
        )

    def listed_by_run_after_creation(self, identifier: str, run_id: str) -> bool:
        """Clean-up's listing by run label came only after the create."""
        lines = self.log()
        created = lines.index(f"created {identifier}")
        listing = [
            index
            for index, line in enumerate(lines)
            if " ps " in line and f"label={pg.RUN_LABEL}={run_id}" in line
        ]
        return bool(listing) and min(listing) > created

    def answered(self) -> bool:
        path = self.state / "run.status"
        return path.exists() and path.read_text() == "0"

    def release(self) -> None:
        """Tells a held client to give up, then waits until every run has
        exited, so none acts after the test. Nothing is signalled, and the
        wait is on a lock the kernel drops when a run ends, not on a PID."""
        (self.state / "cancel").touch()
        with open(self.state / "alive", "a") as alive:

            def all_exited() -> bool:
                try:
                    fcntl.flock(alive, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
                return True

            assert _wait_until(all_exited, 30), "a fake client is still running"


def _fake_client(tmp_path: Path) -> FakeClient:
    bin_dir = tmp_path / "fake-client-bin"
    bin_dir.mkdir()
    _write_executable(
        bin_dir / "docker", _FAKE_DOCKER.replace("@PYTHON@", sys.executable)
    )
    state = tmp_path / "fake-client"
    (state / "containers").mkdir(parents=True)
    return FakeClient(
        state,
        {
            "FAKE_STATE": str(state),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        },
    )


_ONE_TEST = """\
def test_one(postgres_database):
    pass
"""


# --- Task 1: the driver ---------------------------------------------------


def test_psycopg_imports_in_the_locked_environment() -> None:
    assert psycopg.pq.version() >= 170000
    assert psycopg_pool.ConnectionPool is not None


# --- Databases ---------------------------------------------------------------


def test_database_has_the_pinned_server_and_extension(
    postgres_database: pg.PostgresDatabase,
) -> None:
    with pg_connect(postgres_database.conninfo()) as connection:
        version = connection.execute("SHOW server_version").fetchone()
        extension = connection.execute(
            "SELECT extversion FROM pg_extension WHERE extname = 'vector'"
        ).fetchone()
    assert version is not None and version[0].split(" ")[0] == "17.12"
    assert extension == ("0.8.7",)


def test_two_tests_get_two_databases_and_each_is_dropped(
    tmp_path: Path, docker: pg.Docker
) -> None:
    inner = _project(
        tmp_path,
        """\
        import os, pathlib
        from support.tamper import connect
        OUT = pathlib.Path(os.environ["INNER_OUT"])

        def names(server):
            with connect(server.conninfo()) as connection:
                return {row[0] for row in connection.execute(
                    "SELECT datname FROM pg_database")}

        def test_a(postgres_database, postgres_server):
            assert postgres_database.dbname in names(postgres_server)
            (OUT / "a").write_text(postgres_database.dbname)

        def test_b(postgres_database, postgres_server):
            first = (OUT / "a").read_text()
            present = names(postgres_server)
            assert postgres_database.dbname in present
            assert first not in present
            (OUT / "b").write_text(postgres_database.dbname)

        def test_c(postgres_server):
            assert not [key for key in os.environ if key.startswith("PG")]
            (OUT / "c").write_text(" ".join(sorted(names(postgres_server))))
        """,
    )
    # Inherited libpq settings that would break or redirect a connection.
    result = _run(
        inner,
        extra={"PGSERVICE": "cairn-missing-service", "PGHOSTADDR": "127.0.0.2"},
    )
    assert result.returncode == 0, _output(result)
    first, second = (inner.out / "a").read_text(), (inner.out / "b").read_text()
    assert first.startswith("t_main_") and second.startswith("t_main_")
    assert first != second
    remaining = set((inner.out / "c").read_text().split())
    assert first not in remaining and second not in remaining
    assert pg.TEMPLATE in remaining


def test_four_workers_share_one_container_and_build_the_template_once(
    tmp_path: Path, docker: pg.Docker
) -> None:
    inner = _project(
        tmp_path,
        """\
        import json, os, pathlib, subprocess, time
        import pytest
        from support import postgres as pg
        from support.tamper import connect
        OUT = pathlib.Path(os.environ["INNER_OUT"])

        @pytest.mark.parametrize("n", range(16))
        def test_database(postgres_database, n):
            time.sleep(0.3)
            with connect(postgres_database.conninfo()) as connection:
                identifier = connection.execute(
                    "SELECT system_identifier FROM pg_control_system()"
                ).fetchone()[0]
            with connect(postgres_database.conninfo("postgres")) as connection:
                calls = connection.execute("SELECT count(*) FROM step_calls").fetchone()[0]
            docker = pg.find_docker()
            containers = len(docker.labelled(
                f"{pg.RUN_LABEL}={os.environ[pg.RUN_ID_ENV]}"))
            (OUT / f"{n}.json").write_text(json.dumps({
                "worker": os.environ["PYTEST_XDIST_WORKER"],
                "dbname": postgres_database.dbname,
                "system": identifier,
                "calls": calls,
                "containers": containers,
            }))
        """,
        conftest="""\
        from support import postgres as pg
        from support.tamper import connect

        @pg.template_step
        def count(template):
            with connect(
                template.conninfo("postgres"), autocommit=True
            ) as connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS step_calls (at timestamptz)")
                connection.execute("INSERT INTO step_calls VALUES (now())")
        """,
    )
    result = _run(inner, "-n", "4", "--dist", "load")
    assert result.returncode == 0, _output(result)
    records = [json.loads(path.read_text()) for path in inner.out.glob("*.json")]
    assert len(records) == 16
    assert len({record["system"] for record in records}) == 1
    assert {record["worker"] for record in records} == {"gw0", "gw1", "gw2", "gw3"}
    assert len({record["dbname"] for record in records}) == 16
    assert {record["containers"] for record in records} == {1}
    assert {record["calls"] for record in records} == {1}
    assert _labelled(docker, inner.run_id) == []


def test_a_failed_template_build_is_never_cloned(
    tmp_path: Path, docker: pg.Docker
) -> None:
    inner = _project(
        tmp_path,
        """\
        from support.tamper import connect

        def test_first(postgres_database):
            pass

        def test_second(postgres_database):
            with connect(postgres_database.conninfo()) as connection:
                tables = {row[0] for row in connection.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}
            assert tables == {"complete"}
        """,
        conftest="""\
        import os, pathlib
        from support import postgres as pg
        from support.tamper import connect
        CALLS = pathlib.Path(os.environ["INNER_OUT"]) / "calls"

        @pg.template_step
        def fail_once(template):
            calls = int(CALLS.read_text()) if CALLS.exists() else 0
            CALLS.write_text(str(calls + 1))
            with connect(template.conninfo()) as connection:
                if calls == 0:
                    connection.execute("CREATE TABLE incomplete (id int)")
                    connection.commit()
                    raise RuntimeError("the first build fails")
                connection.execute("CREATE TABLE complete (id int)")
        """,
    )
    result = _run(inner, "-rA")
    assert result.returncode == 1, _output(result)
    assert "ERROR test_inner.py::test_first" in result.stdout, _output(result)
    assert "PASSED test_inner.py::test_second" in result.stdout, _output(result)
    assert (inner.out / "calls").read_text() == "2"


# --- Roles and provisioning ------------------------------------------------------

_ROLES_QUERY = (
    "SELECT rolname::text, rolsuper, rolinherit, rolcreaterole, rolcreatedb, "
    "rolcanlogin, rolreplication, rolbypassrls FROM pg_roles "
    "WHERE rolname = ANY(%s) ORDER BY 1"
)
_ROLE_ATTRIBUTES = (False, False, False, False, True, False, False)


def _role_rows(connection: psycopg.Connection[Any]) -> list[tuple[Any, ...]]:
    return connection.execute(
        _ROLES_QUERY, (list(pg_catalogue.LOGINS.values()),)
    ).fetchall()


@pytest.mark.parametrize("first", ["postgres_empty_database", "postgres_database"])
def test_the_roles_exist_whichever_creation_path_runs_first(
    tmp_path: Path, docker: pg.Docker, first: str
) -> None:
    """A fresh run whose first database comes from ``first``. The template
    step registered here also sees the template's provisioning and its
    extension committed, through a fresh login of the owner role."""
    inner = _project(
        tmp_path,
        f"""\
        import json, os, pathlib
        from support import pg_catalogue
        from support import postgres as pg
        from support.tamper import connect
        OUT = pathlib.Path(os.environ["INNER_OUT"])

        def test_first({first}, postgres_server):
            with connect(postgres_server.conninfo()) as connection:
                roles = connection.execute(
                    {_ROLES_QUERY!r}, (list(pg_catalogue.LOGINS.values()),)
                ).fetchall()
                members = connection.execute(
                    "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r "
                    "ON r.oid IN (m.roleid, m.member) WHERE r.rolname = ANY(%s)",
                    (list(pg_catalogue.LOGINS.values()),),
                ).fetchone()[0]
                template = connection.execute(
                    "SELECT count(*) FROM pg_database WHERE datname = %s",
                    (pg.TEMPLATE,),
                ).fetchone()[0]
            (OUT / "roles.json").write_text(json.dumps(
                {{"roles": roles, "members": members, "template": template}}
            ))
        """,
        conftest="""\
        import json, os, pathlib
        from support import postgres as pg
        from support.tamper import connect
        OUT = pathlib.Path(os.environ["INNER_OUT"])

        @pg.template_step
        def record(template):
            with connect(template.owner.conninfo()) as connection:
                seen = connection.execute(
                    "SELECT session_user::text, "
                    "(SELECT extname::text FROM pg_extension WHERE extname = 'vector'), "
                    "has_database_privilege('public', current_database(), 'CONNECT')"
                ).fetchone()
            (OUT / "template.json").write_text(json.dumps(seen))
        """,
    )
    result = _run(inner)
    assert result.returncode == 0, _output(result)
    seen = json.loads((inner.out / "roles.json").read_text())
    assert seen["roles"] == [
        [role, *_ROLE_ATTRIBUTES] for role in sorted(pg_catalogue.LOGINS.values())
    ]
    assert seen["members"] == 0
    if first == "postgres_empty_database":
        assert seen["template"] == 0, "the template was built first"
        assert not (inner.out / "template.json").exists()
    else:
        template = json.loads((inner.out / "template.json").read_text())
        assert template == [pg_catalogue.OWNER, "vector", False]
    assert _labelled(docker, inner.run_id) == []


def test_each_role_is_created_once_from_a_scram_verifier(
    postgres_empty_database: pg.PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fixture ran the role step (ensure_server) before it created this
    database, so every role exists with a SCRAM verifier. The step itself
    is then run again, under the template lock as ensure_server runs it,
    with the manifest's three roles replaced by scratch roles (the step
    creates them through ``pg_privileges.create_manifest_roles``, which
    reads them from the manifest), through a wrapper that records each
    statement's text: the statement logs are off before the first CREATE
    ROLE, each CREATE ROLE carries a verifier the client computed, and no
    statement carries a derived password. Only booleans are asserted, so a
    failure prints no credential material."""
    from cairn.catalogue import pg_privileges
    from cairn.catalogue.pg_migration import Roles, load_pg_migration_set

    server = postgres_empty_database
    with pg_connect(server.conninfo(pg.MAINTENANCE_DB), autocommit=True) as c:
        verifiers = c.execute(
            "SELECT rolname::text, rolpassword FROM pg_authid "
            "WHERE rolname = ANY(%s) ORDER BY 1",
            (list(pg_catalogue.LOGINS.values()),),
        ).fetchall()
        names = [role for role, _ in verifiers]
        assert names == sorted(pg_catalogue.LOGINS.values())
        for role, verifier in verifiers:
            scram = verifier.startswith("SCRAM-SHA-256$4096:")
            derived = pg_catalogue.role_password(server.password, role) in verifier
            assert (scram, derived) == (True, False), role

        suffix = uuid.uuid4().hex[:12]
        scratch = tuple(f"cairn_test_scram_{kind}_{suffix}" for kind in "oab")
        real = load_pg_migration_set()

        class Scratch:
            roles = Roles(*scratch)
            definition_digest = real.definition_digest

        sent: list[str] = []

        class Recording:
            def __init__(self, connection: Any) -> None:
                self._connection = connection
                self.pgconn = connection.pgconn

            def transaction(self) -> Any:
                return self._connection.transaction()

            def execute(self, query: Any, parameters: Any = None) -> Any:
                text = (
                    query.as_string(self._connection)
                    if isinstance(query, sql.Composable)
                    else str(query)
                )
                sent.append(text)
                return self._connection.execute(query, parameters)

        monkeypatch.setattr(pg_privileges, "load_pg_migration_set", lambda: Scratch)
        c.execute("SELECT pg_advisory_lock(%s)", (pg._TEMPLATE_LOCK,))
        try:
            pg_catalogue.create_roles(Recording(c), server)
            created = len(sent)
            # Idempotent: the second run sends only its reads.
            pg_catalogue.create_roles(Recording(c), server)
        finally:
            for role in scratch:
                c.execute(
                    sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role))
                )
            c.execute("SELECT pg_advisory_unlock(%s)", (pg._TEMPLATE_LOCK,))
    passwords = [pg_catalogue.role_password(server.password, role) for role in scratch]
    creates = [text for text in sent if text.startswith("CREATE ROLE")]
    # The log settings, the role read, three creates and cairn_nobody's read;
    # then the same without the creates.
    assert (created, len(sent), len(creates)) == (6, 9, 3)
    quiet_first = sent[0].startswith("SET LOCAL log_statement = 'none'")
    carries_verifier = all("PASSWORD 'SCRAM-SHA-256$4096:" in t for t in creates)
    leaked = any(password in text for text in sent for password in passwords)
    assert (quiet_first, carries_verifier, leaked) == (True, True, False)


def test_no_login_repr_holds_its_password(
    postgres_database: pg.PostgresDatabase,
) -> None:
    """The superuser's and each role's login, as the fixture's dataclass,
    as the catalogue's PgLogin and as a connection string: no repr (nor a
    PgLogin's str) holds the password."""
    logins: list[pg.PostgresLogin] = [
        postgres_database,
        *(getattr(postgres_database, a) for a in ("owner", "app", "backup", "nobody")),
    ]
    for login in logins:
        texts = [
            repr(login),
            repr(login.login()),
            str(login.login()),
            repr(login.conninfo()),
        ]
        leaked = any(login.password in text for text in texts)
        assert leaked is False, login.user


def test_a_failed_runner_login_prints_no_password_in_a_long_traceback(
    tmp_path: Path, postgres_database: pg.PostgresDatabase
) -> None:
    """cairn_nobody has no CONNECT here, so the runner's own connect fails
    with its real password; pytest's long traceback, which shows every
    frame's arguments, run in a subprocess, must not hold that password."""
    nobody = postgres_database.nobody
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "test_inner.py").write_text(
        "import os\n"
        "from datetime import UTC, datetime\n"
        "from cairn.catalogue.pg_migration import PgLogin, Secret, apply_baseline\n"
        "def test_login():\n"
        "    login = PgLogin(host=os.environ['INNER_HOST'],\n"
        "        port=int(os.environ['INNER_PORT']), dbname=os.environ['INNER_DB'],\n"
        "        user=os.environ['INNER_USER'], password=Secret(os.environ.pop('INNER_PW')),\n"
        "        parameters=(('sslmode', 'disable'),))\n"
        "    apply_baseline(login, lambda: datetime.now(UTC))\n"
    )
    environment = {
        **os.environ,
        "INNER_HOST": nobody.host,
        "INNER_PORT": str(nobody.port),
        "INNER_DB": nobody.dbname,
        "INNER_USER": nobody.user,
        "INNER_PW": nobody.password,
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "--tb=long",
            "-c",
            str(tmp_path / "pytest.ini"),
            "--rootdir",
            str(tmp_path),
            str(tmp_path / "test_inner.py"),
        ],
        capture_output=True,
        text=True,
        env=environment,
        timeout=120,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "migration_connection_failed" in output
    leaked = nobody.password in output
    assert leaked is False


_COMPARISONS = """
import os

from psycopg.conninfo import make_conninfo
from support.postgres import Conninfo

from cairn.catalogue.pg_migration import PgLogin, Secret


def _login(name):
    return PgLogin("127.0.0.1", 5432, "d", "u", Secret(os.environ[name]))


def _conninfo(name):
    return Conninfo(make_conninfo(host="127.0.0.1", password=os.environ[name]))


def test_two_logins():
    first, second = _login("INNER_A"), _login("INNER_B")
    assert first == second


def test_a_login_in_a_list():
    first, others = _login("INNER_A"), [_login("INNER_B")]
    assert first in others


def test_two_conninfos():
    first, second = _conninfo("INNER_A"), _conninfo("INNER_B")
    assert first == second


def test_a_conninfo_and_text():
    first = _conninfo("INNER_A")
    assert first == "host=127.0.0.1"
"""


def test_a_failed_comparison_prints_no_password(tmp_path: Path) -> None:
    """pytest's assertion rewriting prints the differing fields of two
    dataclasses and diffs two strings' text: each failing comparison here,
    of logins and of connection strings, run in a subprocess with
    ``--tb=long``, must print neither password. Only counts are asserted,
    so a failure prints neither either."""
    first, second = secrets.token_hex(16), secrets.token_hex(16)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "test_inner.py").write_text(_COMPARISONS)
    tests = str(Path(pg.__file__).resolve().parents[1])
    environment = {
        **os.environ,
        "INNER_A": first,
        "INNER_B": second,
        "PYTHONPATH": os.pathsep.join(
            [tests, *filter(None, [os.environ.get("PYTHONPATH")])]
        ),
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "--tb=long",
            "-vv",
            "-c",
            str(tmp_path / "pytest.ini"),
            "--rootdir",
            str(tmp_path),
            str(tmp_path / "test_inner.py"),
        ],
        capture_output=True,
        text=True,
        env=environment,
        timeout=120,
        check=False,
    )
    output = result.stdout + result.stderr
    failed = (result.returncode, output.count(" FAILED"))
    leaks = (output.count(first), output.count(second))
    masked = "withheld" in output
    assert (failed, leaks, masked) == ((1, 4), (0, 0), True)


def test_a_clone_is_provisioned_before_the_test_receives_it(
    postgres_database: pg.PostgresDatabase,
) -> None:
    privileges = ("CONNECT", "TEMPORARY", "CREATE")
    expected = {
        "public": (False, False, False),
        pg_catalogue.OWNER: (True, False, True),
        pg_catalogue.APP: (True, False, False),
        pg_catalogue.BACKUP: (True, False, False),
        pg_catalogue.NOBODY: (False, False, False),
    }
    with pg_connect(postgres_database.conninfo()) as connection:
        held = {
            role: tuple(
                connection.execute(
                    "SELECT has_database_privilege(%s, current_database(), %s)",
                    (role, privilege),
                ).fetchone()[0]  # type: ignore[index]
                for privilege in privileges
            )
            for role in expected
        }
        owner = connection.execute(
            "SELECT pg_get_userbyid(datdba)::text FROM pg_database "
            "WHERE datname = current_database()"
        ).fetchone()
    assert held == expected
    assert owner == (postgres_database.user,)
    for login in (
        postgres_database.owner,
        postgres_database.app,
        postgres_database.backup,
    ):
        with pg_connect(login.conninfo()) as connection:
            assert connection.execute("SELECT session_user::text").fetchone() == (
                login.user,
            )
    with pytest.raises(ConnectionError, match="permission denied for database"):
        pg_connect(postgres_database.nobody.conninfo()).close()


def test_the_template_is_built_by_the_runner_as_the_owner_role(
    postgres_database: pg.PostgresDatabase,
) -> None:
    with pg_connect(postgres_database.conninfo()) as connection:
        owners = connection.execute(
            "SELECT DISTINCT pg_get_userbyid(c.relowner)::text FROM pg_class c "
            "WHERE c.relnamespace::regnamespace::text IN ('cairn', 'cairn_index') "
            "UNION SELECT pg_get_userbyid(nspowner)::text FROM pg_namespace "
            "WHERE nspname IN ('cairn', 'cairn_index')"
        ).fetchall()
        recorded = connection.execute(
            "SELECT version, name FROM cairn.schema_migrations ORDER BY version"
        ).fetchall()
        metadata = connection.execute(
            "SELECT count(*) FROM cairn.catalogue_metadata"
        ).fetchone()
    assert owners == [(pg_catalogue.OWNER,)]
    assert recorded == [
        (1, "baseline"),
        (2, "drop_projection_caches"),
        (3, "text_hashes"),
        (4, "activation_guard"),
    ]
    assert metadata == (0,)


@pytest.mark.parametrize(
    ("postgres_empty_database", "owned", "create"),
    [
        ("granted", False, True),
        ("owner", True, True),
        ("no_create", False, False),
        (pg.EmptyDatabase(), False, True),
    ],
    ids=["granted", "owner", "no_create", "default"],
    indirect=["postgres_empty_database"],
)
def test_an_empty_database_holds_nothing_and_takes_its_arrangement(
    postgres_empty_database: pg.PostgresDatabase, owned: bool, create: bool
) -> None:
    with pg_connect(postgres_empty_database.conninfo()) as connection:
        row = connection.execute(
            "SELECT pg_get_userbyid(datdba)::text, "
            "has_database_privilege(%s, current_database(), 'CREATE'), "
            "has_database_privilege(%s, current_database(), 'CONNECT'), "
            "has_database_privilege('public', current_database(), 'CONNECT'), "
            "has_database_privilege('public', current_database(), 'TEMPORARY'), "
            "(SELECT count(*) FROM pg_namespace WHERE nspname NOT LIKE 'pg\\_%%' "
            " AND nspname NOT IN ('public', 'information_schema')), "
            "(SELECT count(*) FROM pg_class "
            " WHERE relnamespace = 'public'::regnamespace), "
            "(SELECT count(*) FROM pg_extension WHERE extname = 'vector') "
            "FROM pg_database WHERE datname = current_database()",
            (pg_catalogue.OWNER, pg_catalogue.APP),
        ).fetchone()
    owner = pg_catalogue.OWNER if owned else postgres_empty_database.user
    assert row == (owner, create, True, False, False, 0, 0, 1)


# --- Removal -------------------------------------------------------------------

_RECORD_MOUNTS = """\
import json, os, pathlib, signal, subprocess
from support import postgres as pg
OUT = pathlib.Path(os.environ["INNER_OUT"])

def record_mounts():
    docker = pg.find_docker()
    run = os.environ[pg.RUN_ID_ENV]
    (identifier,) = [row[0] for row in docker.labelled(f"{pg.RUN_LABEL}={run}")]
    mounts = docker.run("inspect", "--format", "{{json .Mounts}}", identifier)
    (OUT / "mounts").write_text(mounts.stdout)
"""


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ("pass", 0),
        ("assert False", 1),
        ("os.kill(os.getpid(), signal.SIGINT)", 2),
    ],
    ids=["pass", "fail", "interrupted"],
)
def test_the_container_is_removed_with_no_volume(
    tmp_path: Path, docker: pg.Docker, body: str, code: int
) -> None:
    inner = _project(
        tmp_path,
        _RECORD_MOUNTS
        + f"""
def test_one(postgres_database):
    record_mounts()
    {body}
""",
    )
    result = _run(inner)
    assert result.returncode == code, _output(result)
    assert json.loads((inner.out / "mounts").read_text()) == []
    assert _labelled(docker, inner.run_id) == []
    assert _volumes(docker, inner.run_id) == []


@pytest.mark.parametrize("workers", [(), ("-n", "2")], ids=["serial", "xdist"])
def test_an_interrupt_after_the_create_removes_the_container(
    tmp_path: Path, docker: pg.Docker, workers: tuple[str, ...]
) -> None:
    inner = _project(
        tmp_path,
        """\
        def test_one(postgres_database):
            pass
        """,
        conftest="""\
        import os, pathlib
        from support import postgres as pg

        def interrupt(name):
            (pathlib.Path(os.environ["INNER_OUT"]) / "started").write_text(name)
            raise KeyboardInterrupt

        pg._after_container_started = interrupt
        """,
    )
    result = _run(inner, *workers)
    assert result.returncode == 2, _output(result)
    assert (inner.out / "started").read_text() == inner.name
    assert _labelled(docker, inner.run_id) == []


# Clean-up's view of the create: says when its wait begins and how it ended,
# so a test releases the create only once clean-up is waiting for it.
_WAIT_WATCHED = """\
import os, pathlib, subprocess
from support import postgres as pg
OUT = pathlib.Path(os.environ["INNER_OUT"])
cleanup = pg.Controller.cleanup


class Watched:
    def __init__(self, child):
        self._watched = child

    def __getattr__(self, name):
        return getattr(self._watched, name)

    def wait(self, timeout=None):
        # Only the first wait is clean-up's own; a background reaper that
        # waits later must not overwrite what clean-up saw.
        first = not (OUT / "waiting").exists()
        (OUT / "waiting").write_text("")
        try:
            code = self._watched.wait(timeout)
        except subprocess.TimeoutExpired:
            if first:
                (OUT / "waited").write_text("timeout")
            raise
        if first:
            (OUT / "waited").write_text(str(code))
        return code


def watched(self):
    if self._child is not None:
        self._child = Watched(self._child)
    cleanup(self)


pg.Controller.cleanup = watched
"""

# The create is held until clean-up waits, then takes this long: a clean-up
# that waits for less, or not at all, finds nothing to remove.
_CREATE_DELAY = "0.5"


def _release_once_waiting(inner: Inner, fake: FakeClient) -> None:
    assert _wait_until(lambda: (inner.out / "waiting").exists(), 60), (
        "clean-up never waited for the create"
    )
    assert fake.created() == []
    (fake.state / "go").touch()


def _assert_waited_then_removed(inner: Inner, fake: FakeClient, output: str) -> None:
    assert (inner.out / "waited").read_text() == "0", output
    (identifier,) = fake.created()
    assert fake.listed_by_run_after_creation(identifier, inner.run_id), fake.log()
    assert fake.removed_after_creation(identifier), fake.log()
    assert fake.containers() == [], output


def _spawn(inner: Inner, environment: dict[str, str], *arguments: str) -> Any:
    return subprocess.Popen(
        _command(*arguments),
        cwd=inner.root,
        env=_environment(inner, environment),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )


def _stop(child: Any) -> None:
    if child.poll() is None:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()


@pytest.mark.parametrize("workers", [(), ("-n", "2")], ids=["serial", "xdist"])
def test_a_create_that_lands_after_the_interrupt_is_removed(
    tmp_path: Path, workers: tuple[str, ...]
) -> None:
    inner = _project(tmp_path, _ONE_TEST, conftest=_WAIT_WATCHED)
    fake = _fake_client(tmp_path)
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    reader = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
    held = {
        **fake.environment,
        "FAKE_HOLD": "1",
        "FAKE_PIPE": str(pipe),
        "FAKE_DELAY": _CREATE_DELAY,
    }
    child = _spawn(inner, held, *workers)
    try:
        ready, _, _ = select.select([reader], [], [], 60)
        assert ready, "the client never reached run"
        assert os.read(reader, 1) == b"x"
        os.killpg(child.pid, signal.SIGINT)
        _release_once_waiting(inner, fake)
        output, _ = child.communicate(timeout=INNER_TIMEOUT)
    finally:
        os.close(reader)
        _stop(child)
        fake.release()
    assert child.returncode == 2, output
    _assert_waited_then_removed(inner, fake, output)


_GAP = """\
import signal

def gap(child):
    os.kill(os.getpid(), signal.SIGINT)
    (OUT / "gap").write_text("signalled")

recording = pg.Controller.cleanup

def recorded(self):
    (OUT / "recorded").write_text(str(self._child is not None))
    recording(self)
    (OUT / "answered").write_text(str(self.answer))

pg._after_popen = gap
pg.Controller.cleanup = recorded
"""


def test_a_sigint_while_the_handle_is_unrecorded_waits_for_it(tmp_path: Path) -> None:
    inner = _project(tmp_path, _ONE_TEST, conftest=_WAIT_WATCHED + _GAP)
    fake = _fake_client(tmp_path)
    held = {**fake.environment, "FAKE_HOLD": "1", "FAKE_DELAY": _CREATE_DELAY}
    child = _spawn(inner, held)
    try:
        _release_once_waiting(inner, fake)
        output, _ = child.communicate(timeout=INNER_TIMEOUT)
    finally:
        _stop(child)
        fake.release()
    assert child.returncode == 2, output
    assert "KeyboardInterrupt" in output, output
    # The seam ran to its end: the signal was held, not raised inside it.
    assert (inner.out / "gap").read_text() == "signalled"
    assert (inner.out / "recorded").read_text() == "True"
    # Clean-up waited for the create's own answer, then removed what it made.
    assert (inner.out / "answered").read_text() == "0"
    _assert_waited_then_removed(inner, fake, output)


# Clean-up gives up on the create after a second. Only then is the create
# released: it must finish on its own and be reaped while this run lives.
_GIVE_UP = """\
import os, pathlib, time
from support import postgres as pg
pg._CREATE_WAIT_SECONDS = 1.0
OUT = pathlib.Path(os.environ["INNER_OUT"])
STATE = pathlib.Path(os.environ["FAKE_STATE"])
cleanup = pg.Controller.cleanup

def then_released(self):
    cleanup(self)
    (OUT / "gave-up").write_text(str(self._child.returncode))
    (STATE / "go").touch()
    deadline = time.monotonic() + 30
    while self._child.returncode is None and time.monotonic() < deadline:
        time.sleep(0.05)
    (OUT / "reaped").write_text(str(self._child.returncode))

pg.Controller.cleanup = then_released
"""


def test_an_unanswered_create_is_reported_and_swept_by_a_later_run(
    tmp_path: Path,
) -> None:
    fake = _fake_client(tmp_path)
    inner = _project(tmp_path / "first", _ONE_TEST, conftest=_GIVE_UP)
    try:
        result = _run(inner, "-rs", extra={**fake.environment, "FAKE_HOLD": "1"})
    finally:
        fake.release()
    assert result.returncode == 0, _output(result)
    assert "start_failed" in result.stdout, _output(result)
    assert f"the create of {inner.name} is indeterminate" in result.stderr, _output(
        result
    )
    # Still running when clean-up gave up; then it answered, was not killed,
    # and was reaped in the background while the run went on.
    assert (inner.out / "gave-up").read_text() == "None"
    assert fake.answered(), fake.log()
    assert (inner.out / "reaped").read_text() == "0"
    # Its container landed after clean-up had listed, owned by a process
    # that has now gone.
    (left,) = fake.containers()
    assert left["Name"] == f"/{inner.name}"
    later = _project(tmp_path / "later", _ONE_TEST)
    swept = _run(later, "-rs", extra={**fake.environment, "FAKE_RUN_FAILS": "1"})
    assert swept.returncode == 0, _output(swept)
    assert f"removed {inner.name}: its owner has gone" in swept.stderr, _output(swept)
    assert fake.containers() == []


_RECORD_ADDRESS = """\
import os, pathlib
from support import postgres as pg
pg._READY_SECONDS = 0.5
OUT = pathlib.Path(os.environ["INNER_OUT"])
start = pg.Controller._start
# Two fixed picks, so that the kernel cannot hand the lost port out again.
picks = iter((40001, 40002))
pg.free_loopback_port = lambda: next(picks)
# Offline: nothing listens on those ports, and a server that did must not
# be sent a login.
pg.Server.ready = lambda self: pg.Unavailable("not_ready", "offline test")

def recorded(self):
    outcome = start(self)
    (OUT / "outcome").write_text(repr(outcome))
    return outcome

pg.Controller._start = recorded
"""


@pytest.mark.parametrize("collisions", [1, 2])
def test_a_server_that_lost_its_port_is_removed_and_made_once_more(
    tmp_path: Path, collisions: int
) -> None:
    """Another process takes the port between the pick and the
    server's bind, and the server stops. Its container is removed and one
    more is made on a fresh port; a second loss is a start failure, not an
    address handed to workers that wait for a server that is not there."""
    fake = _fake_client(tmp_path)
    inner = _project(tmp_path, _ONE_TEST, conftest=_RECORD_ADDRESS)
    result = _run(
        inner, "-rs", extra={**fake.environment, "FAKE_COLLIDE": str(collisions)}
    )
    assert result.returncode == 0, _output(result)
    created = fake.created()
    assert len(created) == 2, fake.log()
    assert fake.removed_after_creation(created[0]), fake.log()
    outcome = (inner.out / "outcome").read_text()
    lost = (tmp_path / "fake-client" / "collisions").read_text().split()
    assert lost[0] == "40001", lost
    if collisions == 1:
        assert outcome.startswith("Address(host='127.0.0.1', port=40002,"), outcome
    else:
        assert "start_failed" in outcome and "collided" in outcome, outcome
        assert "start_failed: the server did not listen on its port: collided" in (
            result.stdout
        ), _output(result)


def test_a_lost_server_that_cannot_be_removed_is_a_start_failure(
    tmp_path: Path,
) -> None:
    """The removal before the second create fails. The run
    reports a start failure instead of raising out of configuration, and
    makes no second container beside the first."""
    fake = _fake_client(tmp_path)
    inner = _project(tmp_path, _ONE_TEST, conftest=_RECORD_ADDRESS)
    result = _run(
        inner,
        "-rs",
        extra={**fake.environment, "FAKE_COLLIDE": "1", "FAKE_RM_FAILS": "1"},
    )
    assert result.returncode == 0, _output(result)
    assert len(fake.created()) == 1, fake.log()
    assert "start_failed: removing the server that lost its port: OSError" in (
        result.stdout
    ), _output(result)


def test_a_log_that_cannot_be_read_is_reported_as_such(tmp_path: Path) -> None:
    """``docker logs`` fails. The start failure says why, at
    once, instead of waiting out readiness for a line it cannot see."""
    fake = _fake_client(tmp_path)
    inner = _project(tmp_path, _ONE_TEST, conftest=_RECORD_ADDRESS)
    result = _run(inner, "-rs", extra={**fake.environment, "FAKE_LOGS_FAIL": "1"})
    assert result.returncode == 0, _output(result)
    assert (
        "start_failed: the server did not listen on its port: docker logs: "
        "Error response from daemon: configured logging driver"
    ) in result.stdout, _output(result)


def test_no_free_loopback_port_is_a_start_failure(
    tmp_path: Path,
) -> None:
    """With every port taken the pick itself fails; the run
    reports a start failure instead of raising out of configuration."""
    fake = _fake_client(tmp_path)
    inner = _project(
        tmp_path,
        _ONE_TEST,
        conftest="""\
import errno
from support import postgres as pg

def taken():
    raise OSError(errno.EADDRINUSE, "Address already in use")

pg.free_loopback_port = taken
""",
    )
    result = _run(inner, "-rs", extra=fake.environment)
    assert result.returncode == 0, _output(result)
    assert "start_failed: no free loopback port: EADDRINUSE" in result.stdout, _output(
        result
    )
    assert fake.created() == [], fake.log()


def test_a_process_that_cannot_identify_itself_creates_nothing(
    tmp_path: Path,
) -> None:
    inner = _project(
        tmp_path,
        _ONE_TEST,
        conftest="from support import postgres as pg\npg.this_owner = lambda: None\n",
    )
    fake = _fake_client(tmp_path)
    result = _run(inner, "-rs", extra=fake.environment)
    assert result.returncode == 0, _output(result)
    assert "start_failed: this process cannot be identified" in result.stdout, _output(
        result
    )
    assert not [line for line in fake.log() if " run " in f" {line} "], fake.log()


# --- The stale sweep -------------------------------------------------------------

ME = pg.Owner(
    "0f4d7a52-1c7e-4bde-9d51-2f0b8f3c6a11", 4026531836, 4026531834, 4000, 9000
)
OTHER_BOOT = "6c2e1b7d-8a43-4f0e-b1a5-93d2c4e7f800"


class FakeDocker(pg.Docker):
    def __init__(self, rows: list[tuple[str, str, str]]) -> None:
        super().__init__("docker")
        self.rows = rows
        self.removed: list[str] = []

    def labelled(self, *labels: str) -> list[tuple[str, str, str]]:
        assert labels == pg.SWEEP_LABELS
        return self.rows

    def remove(self, identifiers: list[str]) -> None:
        self.removed.extend(identifiers)


def _owner(**changes: Any) -> str:
    fields: dict[str, Any] = {
        "boot": ME.boot,
        "pidns": ME.pidns,
        "timens": ME.timens,
        "pid": 5000,
        "start": 7000,
    }
    fields.update(changes)
    return pg.Owner(**fields).label()


def _kill_for(outcomes: dict[int, type[OSError] | None]) -> Callable[[int, int], None]:
    def kill(pid: int, signal_number: int) -> None:
        assert signal_number == 0
        error = outcomes[pid]
        if error is not None:
            raise error()

    return kill


def test_the_sweep_removes_only_containers_whose_owner_is_provably_gone() -> None:
    rows = [
        ("dead", "cairn-test-dead", _owner(pid=5001)),
        ("alive", "cairn-test-alive", _owner(pid=5002, start=7002)),
        ("recycled", "cairn-test-recycled", _owner(pid=5003, start=7003)),
        ("hidden", "cairn-test-hidden", _owner(pid=5004)),
        ("zombie", "cairn-test-zombie", _owner(pid=5005, start=7005)),
        ("leader", "cairn-test-leader", _owner(pid=5006, start=7006)),
        ("namespace", "cairn-test-namespace", _owner(pid=5001, pidns=1)),
        ("time", "cairn-test-time", _owner(pid=5001, timens=1)),
        ("boot", "cairn-test-boot", _owner(pid=5001, boot=OTHER_BOOT)),
        ("malformed", "cairn-test-malformed", "pid=5001"),
        ("pid-zero", "cairn-test-pid-zero", _owner(pid=0)),
    ]
    kill = _kill_for(
        {
            5001: ProcessLookupError,
            5002: None,
            5003: None,
            5004: PermissionError,
            5005: None,
            5006: None,
        }
    )
    # A zombie answers kill(pid, 0) but has exited; a leader that has
    # exited while another thread runs shows Z too, and is alive.
    states = {
        5002: pg.ProcessState("S", 1, 7002),
        5003: pg.ProcessState("S", 1, 1),
        5005: pg.ProcessState("Z", 1, 7005),
        5006: pg.ProcessState("Z", 2, 7006),
    }
    said: list[str] = []
    fake = FakeDocker(rows)
    pg.sweep(fake, ME, said.append, kill=kill, stat=states.get)
    assert sorted(fake.removed) == ["dead", "recycled", "zombie"]
    kept = {line.split(":")[0] for line in said if line.startswith("kept ")}
    assert {line.split(":")[0] for line in said if line.startswith("removed ")} == {
        "removed cairn-test-dead",
        "removed cairn-test-recycled",
        "removed cairn-test-zombie",
    }
    assert kept == {
        "kept cairn-test-alive",
        "kept cairn-test-leader",
        "kept cairn-test-hidden",
        "kept cairn-test-namespace",
        "kept cairn-test-time",
        "kept cairn-test-boot",
        "kept cairn-test-malformed",
        "kept cairn-test-pid-zero",
    }


class InspectingDocker(pg.Docker):
    """Answers ps and inspect from canned output, and records removals."""

    def __init__(self, listed: str, inspected: str) -> None:
        super().__init__("docker")
        self.listed, self.inspected = listed, inspected
        self.removed: list[str] = []

    def run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        output = self.listed if arguments[0] == "ps" else self.inspected
        return subprocess.CompletedProcess(list(arguments), 0, output, "")

    def remove(self, identifiers: list[str]) -> None:
        self.removed.extend(identifiers)


def _swept() -> dict[str, str]:
    """The labels of a container this user started with this tool."""
    return dict(label.split("=", 1) for label in pg.SWEEP_LABELS)


def test_the_sweep_takes_only_this_users_containers_of_this_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Against a fake inventory in which every owner is gone: another tool
    value or user, or a container without one of the labels, is never
    removed."""
    fake = _fake_client(tmp_path)
    for name, value in fake.environment.items():
        monkeypatch.setenv(name, value)
    ours = {**_swept(), pg.OWNER_LABEL: _owner(pid=5001)}
    inventory = {"ours": ours}
    for key in (pg.TOOL_LABEL, pg.UID_LABEL):
        inventory[f"other-{key}"] = {**ours, key: ours[key] + "0"}
        inventory[f"without-{key}"] = {k: v for k, v in ours.items() if k != key}
    for name, labels in inventory.items():
        identifier = secrets.token_hex(32)
        (fake.state / "containers" / f"{identifier}.json").write_text(
            json.dumps(
                {"Id": identifier, "Name": f"/{name}", "Config": {"Labels": labels}}
            )
        )
    docker = pg.find_docker()
    assert isinstance(docker, pg.Docker), docker
    assert Path(docker.binary).is_relative_to(tmp_path)
    said: list[str] = []
    no_state: dict[int, pg.ProcessState] = {}
    pg.sweep(
        docker,
        ME,
        said.append,
        kill=_kill_for({5001: ProcessLookupError}),
        stat=no_state.get,
    )
    left = {container["Name"].removeprefix("/") for container in fake.containers()}
    assert left == set(inventory) - {"ours"}
    assert said == ["removed ours: its owner has gone"]


def test_a_label_cannot_forge_a_container_for_the_sweep() -> None:
    stale, victim = "a" * 64, "b" * 64
    forged = f"x\n{victim}\tvictim\t{_owner(pid=5001)}"
    document = {
        "Id": stale,
        "Name": "/cairn-test-forged",
        "Config": {"Labels": {**_swept(), pg.OWNER_LABEL: forged}},
    }
    fake = InspectingDocker(stale + "\n", json.dumps([document]))
    said: list[str] = []
    no_state: dict[int, pg.ProcessState] = {}
    pg.sweep(
        fake,
        ME,
        said.append,
        kill=_kill_for({5001: ProcessLookupError}),
        stat=no_state.get,
    )
    assert fake.removed == []
    assert said == ["kept cairn-test-forged: malformed owner label"]


def test_output_that_does_not_parse_stops_the_sweep() -> None:
    for listed, inspected in [
        ("not-an-identifier\n", "[]"),
        ("a" * 64 + "\n", "this is not json"),
        ("a" * 64 + "\n", json.dumps([{"Id": "short", "Name": "/x", "Config": {}}])),
    ]:
        fake = InspectingDocker(listed, inspected)
        said: list[str] = []
        pg.sweep(fake, ME, said.append)
        assert fake.removed == []
        assert len(said) == 1 and said[0].startswith("stale sweep skipped"), said


def test_an_out_of_range_pid_is_kept() -> None:
    assert pg.verdict(_owner(pid=2**40), ME) == "malformed owner label"


def test_a_live_owner_whose_proc_entry_is_unreadable_is_kept() -> None:
    assert (
        pg.verdict(
            _owner(pid=5002),
            ME,
            kill=_kill_for({5002: None}),
            stat=lambda pid: None,
        )
        == "owner's /proc entry unreadable"
    )


def test_an_owner_is_identified_only_through_its_own_proc() -> None:
    assert pg.proc_is_own(b"Name:\tpytest\nNStgid:\t10\nNSpid:\t10\n", 10)
    # /proc of an ancestor namespace: the process is 10 there and here.
    assert not pg.proc_is_own(b"NStgid:\t10\t10\n", 10)
    assert not pg.proc_is_own(b"NStgid:\t11\t10\n", 10)
    assert not pg.proc_is_own(b"Name:\tpytest\n", 10)
    # The task name is the process's to choose: a carriage return in it
    # cannot forge the field, and bytes that are not UTF-8 do not break it.
    forged = b"Name:\tx\rNStgid:\t10\nNStgid:\t10\t10\n"
    assert not pg.proc_is_own(forged, 10)
    assert pg.proc_is_own(b"Name:\t\xff\xfe\nNStgid:\t10\n", 10)
    assert pg.this_owner() is not None


def _owner_label_of(pid: int) -> str:
    me = pg.this_owner()
    assert me is not None
    started = pg.start_time(pid)
    assert started is not None
    return pg.Owner(me.boot, me.pidns, me.timens, pid, started).label()


def _end(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is None:
        child.kill()
    child.wait(timeout=10)


def test_a_zombie_owner_is_gone() -> None:
    exited = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        assert _wait_until(
            lambda: getattr(pg.process_state(exited.pid), "state", "") == "Z", 10
        )
        me = pg.this_owner()
        assert me is not None
        assert pg.verdict(_owner_label_of(exited.pid), me) is None
    finally:
        _end(exited)


def test_an_exited_leader_with_a_live_thread_is_alive() -> None:
    code = (
        "import ctypes, threading, time\n"
        "threading.Thread(target=time.sleep, args=(30,)).start()\n"
        "ctypes.CDLL(None).pthread_exit(None)\n"
    )
    leader = subprocess.Popen([sys.executable, "-c", code])
    try:
        assert _wait_until(
            lambda: getattr(pg.process_state(leader.pid), "state", "") == "Z", 10
        )
        assert leader.poll() is None
        me = pg.this_owner()
        assert me is not None
        assert pg.verdict(_owner_label_of(leader.pid), me) == "owner alive"
    finally:
        _end(leader)


def test_the_sweep_keeps_a_container_while_its_owner_lives_then_removes_it(
    docker: pg.Docker,
) -> None:
    me = pg.this_owner()
    assert me is not None
    # The owner is a process this test holds. If the test is killed outright,
    # the process ends within five minutes and a later run's sweep removes
    # the container, which carries the plugin's own tool label.
    owner = subprocess.Popen(["sleep", "300"])
    stale = f"{pg.NAME_PREFIX}stale{secrets.token_hex(6)}"
    try:
        started = pg.start_time(owner.pid)
        assert started is not None
        label = pg.Owner(me.boot, me.pidns, me.timens, owner.pid, started).label()
        created = docker.run(
            "create",
            "--pull",
            "never",
            "--name",
            stale,
            *(part for each in pg.SWEEP_LABELS for part in ("--label", each)),
            "--label",
            f"{pg.OWNER_LABEL}={label}",
            pg.IMAGE,
        )
        assert created.returncode == 0, created.stderr
        said: list[str] = []
        pg.sweep(docker, me, said.append)
        assert f"kept {stale}: owner alive" in said, said
        owner.kill()
        owner.wait()
        said.clear()
        pg.sweep(docker, me, said.append)
        # Any run's sweep may now take it; that it is gone is what counts.
        assert stale not in {row[1] for row in docker.labelled(pg.TOOL_LABEL)}, said
    finally:
        owner.kill()
        owner.wait()
        # Also covers a create the daemon made but whose answer was lost.
        docker.run("rm", "-fv", stale)


# --- When Docker is called, and the marker ----------------------------------------

# The recorder's variable must survive the plugin's scrub of DOCKER_* names.
_RECORDING = """\
#!/bin/sh
echo "$@" >> "$RECORD_CALLS"
exit 1
"""

# The marked run-time request comes first, so nothing else has started
# PostgreSQL for it; the server is asked for unmarked after marked users.
_MARKER_TESTS = """\
import pytest

def test_plain():
    pass

@pytest.mark.postgres
def test_dynamic_marked(request):
    assert request.getfixturevalue("postgres_database").dbname

def test_static(postgres_database):
    pass

def test_server_static(postgres_server):
    pass

def test_dynamic_unmarked(request):
    request.getfixturevalue("postgres_database")

def test_server_dynamic_unmarked(request):
    request.getfixturevalue("postgres_server")
"""


@pytest.fixture
def recording(tmp_path: Path) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "recording-bin"
    bin_dir.mkdir()
    _write_executable(bin_dir / "docker", _RECORDING)
    calls = tmp_path / "docker-calls"
    return (
        {
            "RECORD_CALLS": str(calls),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        },
        calls,
    )


def test_collect_only_and_a_run_without_postgres_tests_call_no_docker(
    tmp_path: Path, recording: tuple[dict[str, str], Path]
) -> None:
    extra, calls = recording
    inner = _project(tmp_path, _MARKER_TESTS)
    collected = _run(inner, "--collect-only", extra=extra)
    assert collected.returncode == 0, _output(collected)
    plain = _run(inner, "-k", "plain", extra=extra)
    assert plain.returncode == 0, _output(plain)
    deselected = _run(inner, "-m", "not postgres", "-rA", extra=extra)
    # The unmarked run-time requests are not deselected; they fail on the
    # marker before any Docker call.
    assert deselected.returncode == 1, _output(deselected)
    assert "PASSED test_inner.py::test_plain" in deselected.stdout
    assert "test_static" not in deselected.stdout
    assert "test_dynamic_marked" not in deselected.stdout
    assert "test_server_static" not in deselected.stdout
    assert "FAILED test_inner.py::test_dynamic_unmarked" in deselected.stdout
    assert "FAILED test_inner.py::test_server_dynamic_unmarked" in deselected.stdout
    assert deselected.stdout.count("add @pytest.mark.postgres") >= 2
    assert not calls.exists(), calls.read_text()
    # The recorder records: a run that needs PostgreSQL leaves calls behind.
    static = _run(inner, "-k", "test_static", extra=extra)
    assert static.returncode == 0, _output(static)
    assert "version" in calls.read_text()


def test_marked_run_time_requests_get_postgres_and_unmarked_ones_fail(
    tmp_path: Path, docker: pg.Docker
) -> None:
    inner = _project(tmp_path, _MARKER_TESTS)
    result = _run(inner, "-rA")
    assert result.returncode == 1, _output(result)
    assert "PASSED test_inner.py::test_dynamic_marked" in result.stdout
    assert "PASSED test_inner.py::test_static" in result.stdout
    assert "PASSED test_inner.py::test_server_static" in result.stdout
    assert "FAILED test_inner.py::test_dynamic_unmarked" in result.stdout
    # After a marked test has used postgres_server itself, an unmarked
    # run-time request for it still fails.
    assert "FAILED test_inner.py::test_server_dynamic_unmarked" in result.stdout
    assert result.stdout.count("add @pytest.mark.postgres") >= 2


# --- Without PostgreSQL, and the release gate --------------------------------------

_SECRET = "s3cr3t" * 8

_REASONS = {
    "docker_unavailable": (
        """\
        #!/bin/sh
        exit 1
        """,
        "",
    ),
    "image_absent": (
        """\
        #!/bin/sh
        [ "$3" = "version" ] && exit 0
        exit 1
        """,
        "",
    ),
    "start_failed": (
        """\
        #!/bin/sh
        [ "$3" = "run" ] && { echo "refused: $POSTGRES_PASSWORD" >&2; exit 125; }
        exit 0
        """,
        "",
    ),
    "not_ready": (
        """\
        #!/bin/sh
        exit 0
        """,
        f"""\
        import psycopg
        from support import postgres as pg
        pg._READY_SECONDS = 0.3
        pg.Controller.start = lambda self: pg.Address("127.0.0.1", 1, {_SECRET!r}, "x")

        def refused(*arguments, **keywords):
            raise psycopg.OperationalError("password {_SECRET} was rejected")

        psycopg.connect = refused
        """,
    ),
}


@pytest.mark.parametrize("reason", sorted(_REASONS))
def test_without_postgres_a_test_skips_and_under_the_gate_fails(
    reason: str, tmp_path: Path
) -> None:
    script, conftest = _REASONS[reason]
    inner = _project(
        tmp_path,
        """\
        def test_one(postgres_database):
            pass
        """,
        conftest=conftest,
    )
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    _write_executable(bin_dir / "docker", script)
    extra = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    skipped = _run(inner, "-rs", extra=extra)
    assert skipped.returncode == 0, _output(skipped)
    assert "1 skipped" in skipped.stdout, _output(skipped)
    assert f"unavailable: {reason}" in skipped.stdout, _output(skipped)
    failed = _run(inner, extra={**extra, pg.REQUIRE_ENV: "1"})
    assert failed.returncode == 1, _output(failed)
    assert f"unavailable: {reason}" in failed.stdout, _output(failed)
    for result in (skipped, failed):
        assert _SECRET not in _output(result)
        # The plugin's own per-run password is 48 hex digits.
        assert re.search(r"refused: [0-9a-f]{48}", _output(result)) is None
    if reason == "start_failed":
        assert "refused: ***" in skipped.stdout, _output(skipped)


@pytest.mark.parametrize("workers", [(), ("-n", "2")], ids=["serial", "xdist"])
def test_the_gate_refuses_a_selection_without_postgres_tests(
    tmp_path: Path, workers: tuple[str, ...]
) -> None:
    inner = _project(tmp_path, _MARKER_TESTS)
    result = _run(
        inner,
        "-m",
        "not postgres",
        "-k",
        "plain",
        *workers,
        extra={pg.REQUIRE_ENV: "1"},
    )
    assert result.returncode == 4, _output(result)
    assert "the selection holds no test marked postgres" in _output(result)
    if workers:
        assert "1 passed" in result.stdout, _output(result)


# Docker is unavailable to the inner runs below unless they fake it.
_GATE_TESTS = """\
import pytest
from support import postgres as pg

def test_plain():
    pass

@pytest.mark.postgres
def test_marked_only():
    pass

@pytest.mark.postgres
def test_marked_only_fails():
    assert False

@pytest.mark.postgres
def test_skips_itself():
    pytest.skip("not here")

@pytest.mark.postgres
@pytest.mark.skipif(True, reason="not here")
def test_skipped_by_mark():
    pass

def test_served(postgres_server):
    pass

def test_served_then_fails(postgres_server):
    assert False

def test_served_then_skips(postgres_server):
    pytest.skip("not here")

def test_served_then_xfails(postgres_server):
    pytest.xfail("known")

@pytest.mark.postgres
def test_served_at_run_time(request):
    request.getfixturevalue("postgres_server")

@pytest.fixture(scope="session")
def for_session(pytestconfig):
    return pg.server_for(pytestconfig, "for_session")

@pytest.fixture(scope="module")
def for_module(for_session):
    return for_session

@pytest.fixture(scope="module")
def asks_at_run_time(request):
    return request.getfixturevalue("for_session")

@pytest.fixture(scope="module")
def innocent():
    return None

@pytest.mark.postgres
def test_earlier_skips(for_module, innocent):
    pytest.skip("not here")

@pytest.mark.postgres
def test_dynamic_skips(asks_at_run_time):
    pytest.skip("not here")

@pytest.mark.postgres
def test_dynamic_passes(asks_at_run_time):
    pass

@pytest.mark.postgres
def test_later_passes(for_module):
    pass

@pytest.mark.postgres
def test_later_asks_at_run_time(request):
    request.getfixturevalue("for_module")

@pytest.mark.postgres
def test_later_innocent(innocent):
    pass

@pytest.mark.postgres
def test_finds_docker():
    assert isinstance(pg.find_docker(), pg.Docker)

@pytest.mark.postgres
def test_announces_its_own_server():
    pg.own_server()
"""

# A server that is there to be handed out, though nothing answers on it.
_FAKE_SERVER = """\
from support import postgres as pg

pg.Controller.start = lambda self: pg.Address("127.0.0.1", 1, "p" * 48, "x")
pg.Server.ready = lambda self: None
"""

_NOT_RUN = "no test marked postgres ran on a server"
# One worker gets a whole file, so that its tests share their scoped fixtures.
_BOTH_WAYS = pytest.mark.parametrize(
    "workers", [(), ("-n", "2", "--dist", "loadfile")], ids=["serial", "xdist"]
)


def _exactly(*names: str) -> tuple[str, ...]:
    return tuple(f"test_inner.py::test_{name}" for name in names)


@_BOTH_WAYS
@pytest.mark.parametrize(
    ("selected", "status", "refused"),
    [
        (["skips_itself"], 4, True),
        (["skipped_by_mark"], 4, True),
        (["plain", "skips_itself", "skipped_by_mark"], 4, True),
        # The mark alone is no evidence, not beside a served test that skipped
        # and not beside one that shares a fixture with it.
        (["marked_only"], 4, True),
        (["served_then_skips"], 4, True),
        (["served_then_xfails"], 4, True),
        (["marked_only", "served_then_skips"], 4, True),
        (["earlier_skips", "later_innocent"], 4, True),
        (["served"], 0, False),
        (["served_at_run_time"], 0, False),
        (["announces_its_own_server"], 0, False),
        (["marked_only", "served", "skips_itself"], 0, False),
        # The module's and the session's fixtures were given the server for
        # the first test, which skips.
        (["earlier_skips"], 4, True),
        (["earlier_skips", "later_passes"], 0, False),
        (["earlier_skips", "later_asks_at_run_time"], 0, False),
        # Nothing in the test that passes names the fixture that was given the
        # server, whether that one was set up inside its own or before it.
        (["dynamic_skips", "dynamic_passes"], 0, False),
        (["earlier_skips", "dynamic_skips", "dynamic_passes"], 0, False),
        # A failure is a run, and the exit status is the failure's own.
        (["served_then_fails", "skips_itself"], 1, False),
        (["marked_only_fails"], 1, False),
    ],
    ids=lambda value: "+".join(value) if isinstance(value, list) else None,
)
def test_the_gate_requires_a_test_that_ran_on_a_server(
    tmp_path: Path,
    recording: tuple[dict[str, str], Path],
    workers: tuple[str, ...],
    selected: list[str],
    status: int,
    refused: bool,
) -> None:
    """Without the variable the same selections pass, but for a test that
    itself fails."""
    extra, _ = recording
    inner = _project(tmp_path, _GATE_TESTS, conftest=_FAKE_SERVER)
    nodes = _exactly(*selected)
    gated = _run(inner, *nodes, *workers, extra={**extra, pg.REQUIRE_ENV: "1"})
    assert gated.returncode == status, _output(gated)
    assert (_NOT_RUN in _output(gated)) == refused, _output(gated)
    free = _run(inner, *nodes, *workers, extra=extra)
    assert free.returncode == (1 if status == 1 else 0), _output(free)
    assert _NOT_RUN not in _output(free), _output(free)


@_BOTH_WAYS
@pytest.mark.parametrize("available", [False, True], ids=["no docker", "docker"])
def test_finding_docker_alone_does_not_satisfy_the_gate(
    tmp_path: Path, workers: tuple[str, ...], available: bool
) -> None:
    """As a test that only renders the Compose files does: one that starts a
    server of its own says so (``own_server``)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(bin_dir / "docker", f"#!/bin/sh\nexit {int(not available)}\n")
    extra = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        pg.REQUIRE_ENV: "1",
    }
    inner = _project(tmp_path, _GATE_TESTS, conftest=_FAKE_SERVER)
    result = _run(inner, *_exactly("finds_docker"), *workers, extra=extra)
    # Without Docker the inner test fails, and the status is its own.
    assert result.returncode == (4 if available else 1), _output(result)
    assert (_NOT_RUN in _output(result)) == available, _output(result)


@_BOTH_WAYS
def test_the_gate_leaves_a_run_that_ran_no_tests_its_own_status(
    tmp_path: Path, recording: tuple[dict[str, str], Path], workers: tuple[str, ...]
) -> None:
    """Listing tests or fixtures runs none, and a collection error stops the
    run: the gate judges neither."""
    extra = {**recording[0], pg.REQUIRE_ENV: "1"}
    inner = _project(tmp_path, _GATE_TESTS)
    for listing in ("--collect-only", "--fixtures"):
        listed = _run(inner, listing, "-k", "skips_itself", *workers, extra=extra)
        assert listed.returncode == 0, _output(listed)
        assert _NOT_RUN not in _output(listed), _output(listed)
    (inner.root / "test_broken.py").write_text("raise RuntimeError('broken')\n")
    broken = _run(inner, "-k", "skips_itself", *workers, extra=extra)
    assert broken.returncode in (1, 2), _output(broken)
    assert "RuntimeError: broken" in _output(broken)
    assert _NOT_RUN not in _output(broken), _output(broken)


def test_no_password_in_the_server_repr_or_any_refusal() -> None:
    secret = "p" * 48
    server = pg.PostgresServer("127.0.0.1", 5432, "postgres", secret)
    logins = {
        attribute: pg.PostgresLogin(
            "127.0.0.1", 5432, role, f"{attribute}-{secret}", "t_main_1"
        )
        for attribute, role in pg_catalogue.LOGINS.items()
    }
    database = pg.PostgresDatabase(
        "127.0.0.1", 5432, "postgres", secret, "t_main_1", **logins
    )
    assert secret not in repr(server) and secret not in repr(database)
    for attribute, login in logins.items():
        assert getattr(database, attribute) is login
        assert login.user in repr(database)
        assert secret not in repr(login)
    assert secret not in repr(pg.Address("127.0.0.1", 5432, secret, "x"))
    line = pg._first_line(f"failed for {secret}", scrub=secret)
    assert secret not in line


def test_the_connection_ignores_ambient_libpq_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PGHOSTADDR", "127.0.0.2")
    monkeypatch.setenv("PGSSLMODE", "require")
    server = pg.PostgresServer("127.0.0.1", 5432, "postgres", "p" * 48)
    settings = psycopg.conninfo.conninfo_to_dict(server.conninfo().reveal_conninfo())
    assert settings["hostaddr"] == "127.0.0.1"
    assert settings["sslmode"] == "disable"
    assert settings["gssencmode"] == "disable"
    assert settings["require_auth"] == "scram-sha-256"


@pytest.mark.postgres
def test_the_server_listens_on_loopback_only_and_asks_every_login_for_its_password(
    postgres_server: pg.PostgresServer,
) -> None:
    """On the host's network the server listens on 127.0.0.1 alone, and a
    TCP login from there must authenticate: initdb's pg_hba.conf would
    trust loopback. A wrong password is refused by the server itself, with
    no ``require_auth`` on the client to do it."""
    with pg_connect(postgres_server.conninfo()) as connection:
        assert connection.execute("SHOW listen_addresses").fetchone() == ("127.0.0.1",)
        row = connection.execute("SHOW max_connections").fetchone()
        assert row is not None
        (shown,) = row
        assert shown == str(pg.MAX_CONNECTIONS)
        # Independent of the constant: eight slots a worker, thirty-two workers.
        assert int(shown) >= 256
        assert connection.execute("SHOW port").fetchone() == (
            str(postgres_server.port),
        )
        # Every TCP rule, of whichever kind (host, hostssl, hostnossl,
        # hostgssenc, hostnogssenc), replication included.
        rules = connection.execute(
            "SELECT DISTINCT auth_method FROM pg_catalog.pg_hba_file_rules "
            "WHERE type LIKE 'host%'"
        ).fetchall()
        assert rules == [("scram-sha-256",)]
    wrong = psycopg.conninfo.make_conninfo(
        host=postgres_server.host,
        hostaddr=postgres_server.host,
        port=postgres_server.port,
        user=postgres_server.user,
        password="not-the-password",
        dbname="postgres",
        sslmode="disable",
        gssencmode="disable",
    )
    with pytest.raises(psycopg.OperationalError) as caught:
        psycopg.connect(wrong).close()
    assert "password authentication failed" in str(caught.value)


def test_the_hosted_check_pulls_the_image_the_plugin_pins() -> None:
    workflow = yaml.safe_load(
        (REPOSITORY / ".github" / "workflows" / "check.yml").read_text()
    )
    steps = workflow["jobs"]["full_check"]["steps"]
    runs = [str(step.get("run", "")) for step in steps]
    pulls = [run for run in runs if " pull " in f" {run} "]
    assert pulls == [f"docker --host {pg.DOCKER_SOCKET} pull {pg.IMAGE}"]
    assert runs.index(pulls[0]) < next(
        index for index, run in enumerate(runs) if "make check" in run
    )


def test_the_release_gate_requires_postgres() -> None:
    makefile = (REPOSITORY / "Makefile").read_text()
    assert (
        f"{pg.REQUIRE_ENV}=1 uv run --locked pytest -n auto tests/conformance tests"
        in makefile
    )
