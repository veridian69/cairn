"""rehearse-restore: a bundle tried in a spare database beside the installation.

Nothing here starts Docker or a database. RehearsalSim extends the simulated
PostgreSQL daemon with the server's databases, its free space and the restore's
one-off container.
"""

from __future__ import annotations

import ast
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cairn_install import cli, core, docker, rehearsal, restore
from cairn_install.core import Context, InstallError, open_context
from cairn_install.docker_assets import render_config

from . import test_docker_postgres_lifecycle as lifecycle
from .record_support import garden_options
from .test_docker_postgres_lifecycle import PgSim
from .test_docker_restore import MANIFEST, _refusal, _write_manifest

FACT = "11111111-2222-4333-8444-555555555555"
MIB = 1024**2
# Written out, not taken from the module: a changed command must fail here.
ADMIN_SHELL = (
    "printf '%s\\n' \"$2\" | "
    'PGPASSWORD="$(cat /run/secrets/postgres_password)" '
    'timeout --foreground -s KILL "$3" psql -X -q -A -t -v ON_ERROR_STOP=1 -U postgres '
    '-d "$1" -f -'
)
DEADLINE = """\
SELECT (extract(epoch FROM pg_catalog.clock_timestamp()) + 120)::bigint;"""
CREATE = """\
SELECT pg_catalog.pg_advisory_lock(('x' || 'RUN')::bit(64)::bigint);
SELECT extract(epoch FROM pg_catalog.clock_timestamp()) < SECONDS AS ok \\gset
\\if :ok
CREATE DATABASE cairn_rehearsal_RUN TEMPLATE template0 ENCODING 'UTF8'
    LOCALE_PROVIDER libc LC_COLLATE 'C' LC_CTYPE 'C';
\\set ON_ERROR_STOP 0
SELECT d.oid FROM pg_catalog.pg_database d WHERE d.datname = 'cairn_rehearsal_RUN';
\\else
DO $$BEGIN RAISE EXCEPTION 'too late to create this database'; END$$;
\\endif"""
DROP = """\
SELECT NOT EXISTS (
    SELECT FROM pg_catalog.pg_database d
     WHERE d.datname = 'cairn_rehearsal_RUN' AND (OURS) IS NOT TRUE
) AS ours \\gset
\\if :ours
DROP DATABASE IF EXISTS cairn_rehearsal_RUN;
\\echo dropped
\\else
\\echo other
\\endif"""
MADE = """\
(pg_catalog.pg_stat_file('base/' || d.oid || '/PG_VERSION', true)).modification"""
IN_TIME = f"""\
{MADE}
         BETWEEN pg_catalog.to_timestamp(EARLIEST) AND pg_catalog.to_timestamp(LATEST)"""
SETTLE = f"""\
SET lock_timeout = '5s';
SELECT pg_catalog.pg_advisory_lock(('x' || 'RUN')::bit(64)::bigint);
RESET lock_timeout;
SELECT extract(epoch FROM pg_catalog.clock_timestamp())
       >= SECONDS + 10 AS passed \\gset
\\if :passed
{DROP}
\\else
\\echo early
\\endif"""
SPARES = f"""\
SELECT d.datname, d.oid, extract(epoch FROM {MADE})::bigint,
       {MADE}
  FROM pg_catalog.pg_database d
 WHERE d.datname ~ '^cairn_rehearsal_[0-9a-f]{{16}}$' ORDER BY d.datname;"""
# A database that a test adds has this OID and time, if it does not say otherwise.
OID = 20000
MADE_AT = 1_800_000_000
SLEEP = time.sleep
A, B, C = ("0123456789abcdef", "123456789abcdef0", "23456789abcdef01")
TOKEN = "f" * 32
NOT_ROOT = pytest.mark.skipif(os.getuid() == 0, reason="root reads every file")
IMAGE_ID = f"sha256:{'e' * 64}"
INFO = ["docker", "info", "--format", "{{.MemoryLimit}} {{.SwapLimit}}"]
KEEP = "Keep the installation."


def _server_error(line: int, message: str) -> InstallError:
    """What psql says when the server refuses a statement of the script."""
    return InstallError(
        "Command failed with exit 3", stderr=f"psql:<stdin>:{line}: ERROR:  {message}\n"
    )


class RehearsalSim(PgSim):
    """PgSim plus databases (name -> sessions), df and `cairn restore`."""

    def __init__(self) -> None:
        super().__init__()
        self.databases = {"postgres": 0, "cairn": 2}
        self.oids: dict[str, int] = {}
        self.times: dict[str, int | None] = {}
        self.oom = False
        self.limits = "true true"
        self.size = 100 * MIB
        self.free = 1325 * MIB
        self.sql: list[tuple[str, str]] = []
        self.restores: list[list[str]] = []
        self.created: list[str] = []
        self.config = ""
        self.modes: dict[str, int] = {}
        self.restore: Callable[[], str] = self.accept
        self.on_sql: Callable[[str], None] = lambda query: None
        self.after_sql: Callable[[str], None] = lambda query: None
        # Whether another session holds the advisory lock, for a CREATE at work.
        self.creating = False
        # The server's clock. Each session that asks finds it later.
        self.time = 1_800_000_000
        self.step = 10
        self.clock: Callable[[], int] | None = None
        self.token = ""
        self.pass_fds: tuple[int, ...] = ()
        self.manifest = b""
        self.state = Path()
        self.markers: list[str] = []
        self.id_file = Path()

    def accept(self) -> str:
        answer = {
            "status": "ok",
            "operation": "restore",
            "instance_id": self.instance_id,
            "run_id": FACT,
        }
        return "a line before it\n" + json.dumps(answer) + "\n"

    @property
    def spare(self) -> list[str]:
        return [name for name in self.databases if name.startswith("cairn_reh")]

    def command(self, argv: Any, **options: Any) -> str:
        self.pass_fds = options.get("pass_fds", ())
        return super().command(argv, **options)

    def _run(self, command: list[str]) -> str:
        if command[:3] == ["docker", "container", "ls"]:
            text = " ".join(command)
            if "service=postgres" in text:
                assert "--all" not in command, "a stopped server is no server"
                return "\n".join(
                    identifier
                    for identifier, container in self.containers.items()
                    if container["service"] == "postgres" and container["running"]
                )
            if "-rehearsal-" in text or "id=" in text or "label=cairn." in text:
                assert {"--all", "--no-trunc"} <= set(command)
                assert command[command.index("--format") + 1] == "{{.ID}} {{.Names}}"
                wanted = command[-1]
                pattern = wanted.removeprefix("name=^/").removesuffix("$")
                return "\n".join(
                    f"{identifier} {container['name']}"
                    for identifier, container in self.containers.items()
                    if container.get("name")
                    and (
                        f"id={identifier}" == wanted
                        or wanted
                        == "label=cairn.rehearsal.token="
                        + container["labels"].get("cairn.rehearsal.token", "-")
                        or re.fullmatch(pattern, str(container["name"]))
                    )
                )
        if command[:4] == ["docker", "container", "rm", "--force"]:
            assert re.fullmatch("[0-9a-f]{64}", command[4]), "removed by name"
            del self.containers[command[4]]
            return ""
        if command[:2] == ["docker", "exec"]:
            assert self._container(command[2])["service"] == "postgres"
            assert command[3:5] == ["sh", "-c"]
            if command[5] == 'df -Pk "$PGDATA"':
                return (
                    "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                    f"/dev/sdd 999999 1 {self.free // 1024} 1% /var/lib/postgresql\n"
                )
            assert command[5] == ADMIN_SHELL and command[6] == "sh"
            database, query, limit = command[7:]
            if made := re.search(r"^CREATE DATABASE cairn_reh\w+_(\S+) ", query, re.M):
                [marker] = self.state.glob(f"rehearsal-{made[1]}/database")
                self.markers.append(marker.read_text())
                deadline = str(self.time + 120)
                assert self.markers[-1] == f"deadline {deadline}" and limit == "120"
                assert query == CREATE.replace("RUN", made[1]).replace(
                    "SECONDS", deadline
                )
            elif "SET lock_timeout" in query:
                # What is left of the five minutes that the removal may wait.
                assert 10 <= int(limit) <= 290
            elif "DROP DATABASE" in query:
                # What is left of the ten minutes for all tries.
                assert 10 <= int(limit) <= 590
            else:
                assert limit == "590"
            return self._psql(database, query)
        if command == INFO:
            return f"{self.limits}\n"
        if command[:2] == ["docker", "build"] and "--iidfile" in command:
            built = Path(command[command.index("--iidfile") + 1])
            run = built.parent.name.removeprefix("rehearsal-")
            assert (built.parent / "run").read_text() == run
            built.write_text(IMAGE_ID)
            return "build"
        if command[:2] == ["docker", "events"]:
            assert f"container={self.id_file.read_text()}" in command
            assert "event=oom" in command and "--until" in command
            return "oom\n" if self.oom else ""
        if command[:2] == ["docker", "run"] and "restore" in command:
            return self._load(command)
        return super()._run(command)

    def _psql(self, database: str, query: str) -> str:
        assert database in self.databases
        self.sql.append((database, query))
        self.on_sql(query)
        answer = self._answer(query)
        self.after_sql(query)
        return answer

    def _answer(self, query: str) -> str:
        if "pg_database_size('cairn')" in query:
            return f"{self.size}\n"
        if query == SPARES:
            return "".join(
                f"{name}|{self.oids.get(name, OID)}|"
                f"{self.times.get(name, MADE_AT) or ''}|2026-12-26 10:00:00+00\n"
                for name in sorted(self.spare)
            )
        if query == DEADLINE:
            return f"{self.now() + 120}\n"
        if "BEGIN;" in query:
            return ""
        return self.settle(query) if "SET lock_timeout" in query else self.change(query)

    def now(self) -> int:
        if self.clock:
            self.time = self.clock()
        return self.time

    def change(self, query: str) -> str:
        """The creator's script, or a drop without a wait."""
        if made := re.search(r"^CREATE DATABASE (\S+) ", query, re.M):
            in_time = re.search(r"< (\d+) AS ok", query)
            if in_time and self.now() >= int(in_time[1]):
                raise _server_error(7, "too late to create this database")
            self.databases[made[1]] = 0
            self.created.append(made[1])
            self.oids[made[1]] = 30000 + len(self.created)
            self.times[made[1]] = self.time
            # psql prints an empty line for the lock's void result.
            return f"\n{self.oids[made[1]]}\n"
        gone = re.search(
            r"^DROP DATABASE IF EXISTS (\w+)( WITH \(FORCE\))?;$", query, re.M
        )
        assert gone and gone[1].startswith("cairn_rehearsal_")
        lock = "\n" if "SET lock_timeout" in query else ""
        ours, condition = self._ours(gone[1], query)
        if "SET lock_timeout" not in query:
            assert query.replace(" WITH (FORCE)", "") == DROP.replace(
                "RUN", gone[1].removeprefix("cairn_rehearsal_")
            ).replace("OURS", condition)
        if gone[1] in self.databases and not ours:
            return f"{lock}other\n"
        if self.databases.get(gone[1]) and not gone[2]:
            raise _server_error(1, "database is being accessed by other users")
        self.databases.pop(gone[1], None)
        return f"{lock}dropped\n"

    def _ours(self, name: str, query: str) -> tuple[bool, str]:
        """What the drop asks of the database, and how it asks it."""
        if known := re.search(r"d\.oid = (\d+)", query):
            return self.oids.get(name, OID) == int(known[1]), known[0]
        window = re.search(r"to_timestamp\((\d+)\) AND .*to_timestamp\((\d+)\)", query)
        assert window
        condition = IN_TIME.replace("EARLIEST", window[1]).replace("LATEST", window[2])
        made = self.times.get(name, MADE_AT)
        return (
            made is not None and int(window[1]) <= made <= int(window[2]),
            condition,
        )

    def settle(self, query: str) -> str:
        found = re.search(r"'x' \|\| '(\w+)'.*>= (\d+) \+", query, re.S)
        assert found
        # Two minutes before the deadline, ten seconds after it, and five of slack.
        window = IN_TIME.replace("EARLIEST", str(int(found[2]) - 125))
        window = window.replace("LATEST", str(int(found[2]) + 15))
        assert query.replace(" WITH (FORCE)", "") == SETTLE.replace(
            "RUN", found[1]
        ).replace("SECONDS", found[2]).replace("OURS", window)
        if self.creating:
            raise _server_error(2, "canceling statement due to lock timeout")
        if self.now() < int(found[2]) + 10:
            self.time += self.step
            return "\nearly\n"
        return self.change(query)

    def add(self, name: str, token: str = "") -> str:
        """A container that is not a service of the project."""
        identifier = hashlib.sha256(f"{len(self.log)}{name}".encode()).hexdigest()
        self.containers[identifier] = {
            "id": identifier,
            "service": "",
            "labels": {"cairn.rehearsal.token": token} if token else {},
            "running": True,
            "image_id": "",
            "image_ref": "",
            "name": name,
        }
        return identifier

    def _load(self, command: list[str]) -> str:
        assert self._running("postgres")
        self.restores.append(command)
        mounts = {}
        for argument in command:
            if found := re.match(r"type=bind,source=([^,]+),target=([^,]+)", argument):
                mounts[found[2]] = Path(found[1])
        config = mounts["/etc/cairn/config.yaml"]
        self.config = config.read_text()
        self.manifest = mounts["/backup/bundle/manifest.json"].read_bytes()
        self.modes = {
            "directory": stat.S_IMODE(config.parent.stat().st_mode),
            "staging": stat.S_IMODE(mounts["/var/tmp/cairn-restore"].stat().st_mode),
        }
        self.id_file = Path(command[command.index("--cidfile") + 1])
        assert self.id_file.parent == config.parent and not self.id_file.exists()
        [label] = [
            value.removeprefix("cairn.rehearsal.token=")
            for value in command
            if value.startswith("cairn.rehearsal.token=")
        ]
        self.token = label
        tried = config.parent / "container.tried"
        assert re.fullmatch("[0-9a-f]{32}", label) and tried.read_text() == label
        assert stat.S_IMODE(tried.stat().st_mode) == 0o600
        # Locked by the descriptor that the client gets.
        [descriptor] = self.pass_fds
        lock = config.parent / "container.lock"
        assert os.path.samestat(os.fstat(descriptor), lock.stat())
        with lock.open("rb") as other, pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # As when it has run and is gone, for the tests that do not add it.
        self.id_file.write_text("0" * 64)
        return self.restore()


def _bundle(bundle: Path, instance: str, size: int = 7) -> None:
    bundle.mkdir(mode=0o700, exist_ok=True)
    archive = bundle / "catalogue.pgdump"
    with archive.open("wb") as stream:
        stream.truncate(size)
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    member = {"name": archive.name, "bytes": size, "sha256": digest}
    _write_manifest(bundle, MANIFEST | {"instance_id": instance, "members": [member]})


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setattr(docker.Backend, "_bridge_preflight", lambda self: None)
    monkeypatch.setattr(docker, "_check_loopback_port", lambda port: None)
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    monkeypatch.setattr(rehearsal, "_available_memory", lambda: 4096 * MIB)
    lifecycle._make_source(tmp_path)
    sim = RehearsalSim()
    lifecycle._prepare_and_provision(tmp_path, sim)
    command = Context.command
    monkeypatch.setattr(
        Context, "command", lambda self, argv, **options: sim.command(argv, **options)
    )
    new = tmp_path / "new"
    (new / "src" / "cairn").mkdir(parents=True)
    (new / "src" / "cairn" / "__init__.py").write_text("\n")
    (new / "Dockerfile").write_text("FROM scratch\n")
    (new / "pyproject.toml").write_text(
        '[project]\nname = "drystane-cairn"\nversion = "9.9.9"\n'
    )
    bundle = tmp_path / "bundle"
    _bundle(bundle, sim.instance_id)
    sim.log.clear()
    directory = tmp_path / "state" / "alpha"
    sim.state = directory

    def run(*extra: str) -> int:
        return cli.main(
            [
                "rehearse-restore",
                "--name",
                "alpha",
                "--non-interactive",
                "--state-root",
                str(tmp_path / "state"),
                *extra,
            ],
            default_source=new,
        )

    return SimpleNamespace(
        sim=sim,
        command=command,
        tmp_path=tmp_path,
        new=new,
        bundle=bundle,
        directory=directory,
        instance=directory / "instance",
        run=run,
        rehearse=lambda *extra: run(
            "--bundle", str(bundle), "--attest-trusted-source", *extra
        ),
    )


def _tree(directory: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file() and path.name != "commands.log"
    }


def _changes(sim: RehearsalSim) -> list[list[str]]:
    """The Docker commands that are more than a look."""
    return [
        command
        for command in sim.log
        if command[1] not in {"exec", "info"} and command[2] not in {"ls", "inspect"}
    ]


def _build(
    rig: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, act: Callable[[], object]
) -> None:
    """Let something happen while the image is built."""

    def build(*_: object, iidfile: Path, **__: object) -> None:
        act()
        iidfile.write_text(f"{IMAGE_ID}\n")

    monkeypatch.setattr(docker.Backend, "docker_build", build)


def _private(
    rig: SimpleNamespace, run: str, *, database: bool = False, container: bool = False
) -> Path:
    """The directory a killed run left, with its records."""
    path: Path = rig.directory / f"rehearsal-{run}"
    path.mkdir(mode=0o700)
    (path / "run").write_text(run)
    (path / "config.yaml").write_text("\n")
    if database:
        (path / "database").write_text(f"oid {OID}")
    if container:
        (path / "container.lock").touch(mode=0o600)
        (path / "container.tried").write_text(TOKEN)
    return path


def _remedy(rig: SimpleNamespace) -> str:
    return (
        f"{rig.new}/cairn-install rehearse-restore --name alpha --state-root "
        f"{rig.directory.parent} --remove-leftovers"
    )


def _nothing_left(rig: SimpleNamespace) -> None:
    assert rig.sim.spare == []
    assert not list(rig.directory.glob("rehearsal-*"))
    assert not [c for c in rig.sim.containers.values() if c.get("name")]


def test_an_accepted_bundle_leaves_the_installation_as_it_was(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _tree(rig.directory)
    containers = json.dumps(rig.sim.containers)
    seen: dict[str, Any] = {}

    def restore() -> str:
        [seen["database"]] = rig.sim.spare
        # The lock keeps every other installer command out meanwhile.
        with pytest.raises(InstallError, match="another installer is using"):
            open_context(rig.directory.parent, "alpha", purpose="blitz")
        seen["locked"] = True
        accepted: str = rig.sim.accept()
        return accepted

    rig.sim.restore = restore
    assert rig.rehearse() == 0
    out = capsys.readouterr().out
    assert "Restore rehearsal complete" in out and "Status: accepted" in out
    assert "Realms: local" in out and "Release: 9.9.9" in out
    digest = hashlib.sha256((rig.bundle / "manifest.json").read_bytes()).hexdigest()
    assert f"Bundle manifest SHA-256: {digest}" in out
    assert f"Rehearsal image ID: {IMAGE_ID}" in out
    assert "free for PostgreSQL: 1,325 MiB, needed: 1,324 MiB" in out
    assert seen["locked"]
    assert _tree(rig.directory) == before
    assert json.dumps(rig.sim.containers) == containers
    _nothing_left(rig)

    database = seen["database"]
    assert re.fullmatch(r"cairn_rehearsal_[0-9a-f]{16}", database)
    run = database.removeprefix("cairn_rehearsal_")
    size = ("postgres", "SELECT pg_catalog.pg_database_size('cairn');")
    assert rig.sim.sql == [
        ("postgres", SPARES),
        size,
        size,
        ("postgres", DEADLINE),
        (
            "postgres",
            CREATE.replace("RUN", run).replace("SECONDS", "1800000120"),
        ),
        (
            database,
            "BEGIN;\n"
            "REVOKE CREATE ON SCHEMA public FROM PUBLIC;\n"
            "CREATE EXTENSION vector WITH SCHEMA public VERSION '0.8.7';\n"
            "GRANT USAGE ON SCHEMA public TO cairn_owner, cairn_app, cairn_backup;\n"
            f"REVOKE ALL ON DATABASE {database} FROM PUBLIC;\n"
            f"GRANT CONNECT, CREATE ON DATABASE {database} TO cairn_owner;\n"
            f"GRANT CONNECT ON DATABASE {database} TO cairn_app, cairn_backup;\n"
            "COMMIT;",
        ),
        (
            "postgres",
            DROP.replace(
                "IF EXISTS cairn_rehearsal_RUN", f"IF EXISTS {database} WITH (FORCE)"
            )
            .replace("RUN", run)
            .replace("OURS", "d.oid = 30001"),
        ),
    ]

    build, restored = _changes(rig.sim)
    image = f"cairn-rehearsal:{cli.source_fingerprint(rig.new)[:24]}"
    assert build[:3] == ["docker", "build", "--pull=false"]
    built = f"{rig.directory}/rehearsal-{run}/image.id"
    assert build[-5:] == ["--tag", image, "--iidfile", built, str(rig.new)]
    # Without the installation's labels, its blitz never counts the image.
    assert not any("io.cairn.install" in argument for argument in build)

    [command] = rig.sim.restores
    assert command == restored
    secrets = f"{rig.instance}/postgres/secrets"
    store = "/var/run/secrets/cairn-store"
    private = f"{rig.directory}/rehearsal-{run}"
    first = command.index("--label")
    last = command.index("--mount")
    assert command[:first] + command[last:] == [
        *("docker", "run", "--rm", "--init"),
        *("--network", "cairn-install-alpha_default"),
        "--read-only",
        *("--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m"),
        *("--user", f"{os.getuid()}:{os.getgid()}"),
        *("--cap-drop", "ALL"),
        *("--security-opt", "no-new-privileges:true"),
        "--mount",
        f"type=bind,source={secrets}/ca.crt,target={store}/ca.crt,readonly",
        "--mount",
        f"type=bind,source={secrets}/cairn_app,target={store}/cairn_app,readonly",
        "--mount",
        f"type=bind,source={secrets}/cairn_owner,target={store}/cairn_owner,readonly",
        "--mount",
        f"type=bind,source={private}/config.yaml,target=/etc/cairn/config.yaml,readonly",
        "--mount",
        f"type=bind,source={private}/manifest.json,"
        "target=/backup/bundle/manifest.json,readonly",
        "--mount",
        f"type=bind,source={rig.bundle}/catalogue.pgdump,"
        "target=/backup/bundle/catalogue.pgdump,readonly",
        "--mount",
        f"type=bind,source={private}/staging,target=/var/tmp/cairn-restore",
        *("--env", "TMPDIR=/var/tmp/cairn-restore"),
        *("--memory", str(3584 * MIB), "--memory-swap", str(3584 * MIB)),
        *("--name", f"cairn-install-alpha-rehearsal-{run}"),
        *("--cidfile", f"{private}/container.cid"),
        *("--label", f"cairn.rehearsal.token={rig.sim.token}"),
        IMAGE_ID,
        "restore",
        *("--config", "/etc/cairn/config.yaml"),
        *("--bundle", "/backup/bundle"),
        *("--owner-password-file", f"{store}/cairn_owner"),
        "--attest-trusted-source",
    ]
    assert all(
        value == "--label" or value.startswith("io.cairn.install.")
        for value in command[first:last]
    )
    assert rig.sim.manifest == (rig.bundle / "manifest.json").read_bytes()
    assert rig.sim.config == (rig.instance / "config.yaml").read_text().replace(
        "  database: cairn\n", f"  database: {database}\n"
    )
    assert rig.sim.config.count(database) == 1
    assert rig.sim.modes == {"directory": 0o700, "staging": 0o700}


def _dump(state: dict[str, Any]) -> str:
    return json.dumps(state, indent=2, sort_keys=True) + "\n"


@pytest.mark.parametrize(
    "write",
    [
        pytest.param(_dump, id="as-every-v3-installer-writes-it"),
        # The guide has the operator repair a damaged record in an editor.
        pytest.param(lambda state: json.dumps(state, indent=4), id="by-hand"),
    ],
)
def test_an_older_installers_record_and_files_keep_their_bytes(
    rig: SimpleNamespace, write: Callable[[dict[str, Any]], str]
) -> None:
    """The older checkout goes on operating the installation afterwards."""
    path = rig.directory / "state.json"
    state = json.loads(path.read_text())
    # Before v3.5.0: no instructions realm, and a Garden without its stream
    # settings, source, agents or journals. A field nobody knows any more, too.
    config = rig.instance / "config.yaml"
    config.write_text(render_config(state["instance_id"], None))
    options = {k: v for k, v in garden_options().items() if k != "stream"}
    state |= {"garden": {"options": options}, "status": "verified", "old": 1}
    path.write_text(write(state))
    before = _tree(rig.directory)
    inode = path.stat().st_ino
    (rig.directory / "commands.log").unlink(missing_ok=True)

    assert rig.rehearse() == 0
    assert _tree(rig.directory) == before
    assert path.stat().st_ino == inode, "the record was written again"
    # The one file it adds; the installer that made the record has it already.
    log = rig.directory / "commands.log"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert {item.name for item in rig.directory.iterdir()} == {
        "commands.log",
        "installer.lock",
        "instance",
        "state.json",
    }
    with open_context(rig.directory.parent, "alpha", purpose="change") as ctx:
        assert ctx.state == state


def test_an_unfinished_blitz_is_refused_and_not_disturbed(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    root = rig.directory.parent
    state = json.loads((rig.directory / "state.json").read_text())
    journal = root / ".alpha.blitz.json"
    journal.write_text(
        _dump(state | {"status": "blitzing", "blitz_phase": "resources_removed"})
    )
    journal.chmod(0o600)
    shutil.rmtree(rig.directory)
    assert rig.rehearse() == 2
    assert "unfinished blitz" in capsys.readouterr().err
    assert [path.name for path in root.iterdir()] == [journal.name]


def test_unreadable_texts_are_accepted_only_on_request_and_counted(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    texts = {"bodies": 2, "reasons": 1, "facts": 3, "fact_ids": [FACT]}

    def restore() -> str:
        if "--accept-unreadable-texts" in rig.sim.restores[-1]:
            answer = json.loads(rig.sim.accept().splitlines()[-1])
            return json.dumps(answer | {"unreadable_texts": texts})
        line = {
            "status": "error",
            "code": "stored_text_unreadable",
            "unreadable_texts": texts,
        }
        raise InstallError("Command failed with exit 4", stderr=json.dumps(line))

    rig.sim.restore = restore
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "[stored_text_unreadable]" in err and "2 fact bodies" in err and FACT in err
    _nothing_left(rig)
    assert rig.rehearse("--accept-unreadable-texts") == 0
    assert "2 fact bodies, 1 invalidation reasons" in capsys.readouterr().out
    _nothing_left(rig)


def _stopped(rig: SimpleNamespace) -> None:
    for container in rig.sim.containers.values():
        container["running"] = False


def _foreign(rig: SimpleNamespace) -> None:
    for container in rig.sim.containers.values():
        container["labels"]["io.cairn.install.run"] = "another-run"


def _other_database(rig: SimpleNamespace) -> None:
    path = rig.instance / "config.yaml"
    path.write_text(path.read_text().replace("database: cairn", "database: cairn2"))


def _no_space(rig: SimpleNamespace) -> None:
    # More than three times the database, but the build needs room too.
    rig.sim.free = 1324 * MIB


def _larger_archive(rig: SimpleNamespace) -> None:
    """Before the build, a larger bundle; during it, a larger archive alone."""
    before = (rig.bundle / "manifest.json").read_bytes()
    _bundle(rig.bundle, rig.sim.instance_id, 200 * MIB)
    if not rig.sim.sql:
        rig.sim.free = 4423 * MIB
    else:
        (rig.bundle / "manifest.json").write_bytes(before)
        rig.sim.free = 999 * MIB


def _large_archive(rig: SimpleNamespace) -> None:
    # What the installation's own filesystem has free here is 2 MiB.
    _bundle(rig.bundle, rig.sim.instance_id, MIB + 1)
    rig.sim.free = 2**40


def _no_archive(rig: SimpleNamespace) -> None:
    (rig.bundle / "catalogue.pgdump").unlink()


def _damaged_archive(rig: SimpleNamespace) -> None:
    (rig.bundle / "catalogue.pgdump").write_bytes(b"damaged")


def _short_archive(rig: SimpleNamespace) -> None:
    (rig.bundle / "catalogue.pgdump").write_bytes(b"")


def _wrong_size(rig: SimpleNamespace) -> None:
    path = rig.bundle / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["members"][0]["bytes"] += 1
    path.write_text(json.dumps(manifest))


def _linked_archive(rig: SimpleNamespace) -> None:
    archive = rig.bundle / "catalogue.pgdump"
    archive.symlink_to(archive.rename(rig.tmp_path / "elsewhere"))


def _no_instance(rig: SimpleNamespace) -> None:
    rig.instance.rename(rig.tmp_path / "moved")


def _bad_manifest(rig: SimpleNamespace) -> None:
    (rig.bundle / "manifest.json").write_text("{")


def _other_instance(rig: SimpleNamespace) -> None:
    _write_manifest(rig.bundle, MANIFEST)


def _no_realm(rig: SimpleNamespace) -> None:
    _write_manifest(
        rig.bundle,
        MANIFEST | {"instance_id": rig.sim.instance_id, "audit_boundary": []},
    )


@pytest.mark.parametrize(
    ("prepare", "code", "message"),
    [
        (_stopped, "postgres_not_running", "is not running"),
        (_foreign, "installation_failed", "Refusing foreign Docker container"),
        (_other_database, "unexpected_database", "does not name the database cairn"),
        (_no_space, "insufficient_space", "needs 1,324 MiB"),
        (_larger_archive, "insufficient_space", "needs 4,424 MiB"),
        (_no_archive, "digest_mismatch", "damaged or incomplete"),
        (_damaged_archive, "digest_mismatch", "damaged or incomplete"),
        (_short_archive, "digest_mismatch", "damaged or incomplete"),
        (_wrong_size, "digest_mismatch", "damaged or incomplete"),
        (_linked_archive, "digest_mismatch", "damaged or incomplete"),
        (_no_instance, "installation_failed", "The installation has no"),
        (_large_archive, "insufficient_space", "bundle's archive"),
        (_bad_manifest, "manifest_invalid", "not a valid"),
        (_other_instance, "instance_mismatch", "The bundle is of instance"),
        (_no_realm, "restore_realm_empty", "no realms"),
    ],
)
def test_a_refusal_comes_before_anything_is_created(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prepare: Callable[[SimpleNamespace], None],
    code: str,
    message: str,
) -> None:
    monkeypatch.setattr(
        rehearsal.shutil,  # type: ignore[attr-defined]
        "disk_usage",
        lambda path: SimpleNamespace(
            free=2 * MIB if prepare is _large_archive else 2**40
        ),
    )
    prepare(rig)
    before = _tree(rig.directory)
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert f"[{code}]" in err and message in err
    assert _changes(rig.sim) == []
    assert not any("CREATE" in query for _, query in rig.sim.sql)
    assert _tree(rig.directory) == before
    assert rig.instance.exists() is (prepare is not _no_instance)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["rehearse-restore"], "needs --bundle"),
        (
            ["rehearse-restore", "--bundle", "/b", "--remove-leftovers"],
            "or --remove-leftovers without it",
        ),
        (
            ["rehearse-restore", "--bundle", "bundle", "--attest-trusted-source"],
            "needs an absolute path",
        ),
        (["rehearse-restore", "--bundle", "/b"], "needs --attest-trusted-source"),
        (
            ["rehearse-restore", "--remove-leftovers", "--attest-trusted-source"],
            "--attest-trusted-source needs",
        ),
        (["resume", "--bundle", "/b"], "only valid with rehearse-restore"),
        (["resume", "--remove-leftovers"], "only valid with rehearse-restore"),
        (
            ["rehearse-restore", "--remove-leftovers", "--accept-unreadable-texts"],
            "--accept-unreadable-texts needs",
        ),
    ],
)
def test_arguments_that_do_not_fit_are_refused(
    rig: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    message: str,
) -> None:
    state = str(rig.directory.parent)
    assert cli.main([*arguments, "--name", "alpha", "--state-root", state]) == 2
    err = capsys.readouterr().err
    assert "[invalid_arguments]" in err and message in err
    assert rig.sim.log == []


@pytest.mark.parametrize(("free", "status"), [(300, 2), (301, 0)])
def test_space_the_build_used_is_noticed_before_the_database_is_made(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    free: int,
    status: int,
) -> None:
    _build(rig, monkeypatch, lambda: setattr(rig.sim, "free", free * MIB))
    assert rig.rehearse() == status
    assert ("[insufficient_space]" in capsys.readouterr().err) is (status == 2)
    assert len(rig.sim.created) == (0 if status else 1)


def _new_manifest(rig: SimpleNamespace) -> None:
    path = rig.bundle / "manifest.json"
    changed = json.loads(path.read_text()) | {"created_at": "2020-01-01T00:00:00Z"}
    path.write_text(json.dumps(changed))


@pytest.mark.parametrize(
    "replace",
    [
        _new_manifest,
        # More than there is room for, and still a replaced bundle.
        _larger_archive,
        _damaged_archive,
        _short_archive,
        _no_archive,
        lambda rig: shutil.rmtree(rig.bundle),
    ],
)
def test_a_bundle_replaced_during_the_build_is_not_restored(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    replace: Callable[[SimpleNamespace], None],
) -> None:
    _build(rig, monkeypatch, lambda: replace(rig))
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "[bundle_changed]" in err and "resume" not in err
    assert rig.sim.created == [] and rig.sim.restores == []
    _nothing_left(rig)


def test_an_interrupted_build_gives_this_commands_advice(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def cut_off() -> None:
        raise InstallError("state retained. Use resume.", "interrupted")

    _build(rig, monkeypatch, cut_off)
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "[interrupted]" in err and "resume" not in err
    assert rig.sim.created == []
    _nothing_left(rig)


def test_a_directory_somebody_else_made_is_not_removed(
    rig: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("secrets.token_hex", lambda size: A)
    # After the look for leftovers.
    monkeypatch.setattr(
        rehearsal, "_note_missing_limits", lambda backend: _private(rig, A)
    )
    assert rig.rehearse() == 2
    assert (rig.directory / f"rehearsal-{A}" / "config.yaml").read_text() == "\n"
    assert not any(
        re.search("(CREATE|DROP) DATABASE", query) for _, query in rig.sim.sql
    )


def test_a_database_the_server_refused_to_make_is_not_dropped(
    rig: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("secrets.token_hex", lambda size: A)

    def exists(query: str) -> None:
        if "CREATE DATABASE" in query:
            rig.sim.databases[f"cairn_rehearsal_{A}"] = 0
            raise _server_error(4, f'database "cairn_rehearsal_{A}" already exists')

    rig.sim.on_sql = exists
    assert rig.rehearse() == 2
    assert rig.sim.spare == [f"cairn_rehearsal_{A}"]
    assert not any("DROP" in query for _, query in rig.sim.sql)
    assert not list(rig.directory.glob("rehearsal-*"))


def _conflict(rig: SimpleNamespace) -> str:
    """Docker refuses the restore's container: another, without its token, has
    its name."""
    command = rig.sim.restores[-1]
    name = command[command.index("--name") + 1]
    rig.sim.id_file.unlink()
    other = rig.sim.add(name)
    raise InstallError(
        "Command failed with exit 125",
        stderr="docker: Error response from daemon: Conflict. The container name "
        f'"/{name}" is already in use by container "{other}".',
    )


def _removals(rig: SimpleNamespace) -> list[str]:
    return [command[4] for command in rig.sim.log if command[2:3] == ["rm"]]


@pytest.mark.parametrize("dropped", [True, False])
def test_a_container_that_had_the_name_already_is_never_removed(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], dropped: bool
) -> None:
    def fail(query: str) -> None:
        if "DROP" in query:
            raise InstallError("the server is gone")

    rig.sim.restore = lambda: _conflict(rig)
    if not dropped:
        rig.sim.on_sql = fail
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert ("[rehearsal_failed]" if dropped else "[cleanup_failed]") in err
    assert len(list(rig.directory.glob("rehearsal-*"))) == (0 if dropped else 1)

    # Not later either, when the directory is still there for the database.
    rig.sim.on_sql = lambda query: None
    assert rig.run("--remove-leftovers") == 0
    [other] = [key for key, c in rig.sim.containers.items() if c.get("name")]
    left_alone = capsys.readouterr().out.partition("Left alone: ")[2]
    assert f"docker rm --force {other[:12]}" in left_alone
    assert _removals(rig) == [] and rig.sim.spare == []
    assert not list(rig.directory.glob("rehearsal-*"))


@pytest.mark.parametrize("content", ["", "0123", None])
def test_a_container_without_a_recorded_id_is_found_by_its_token(
    rig: SimpleNamespace, content: str | None
) -> None:
    """Docker's client was cut off after the daemon made it, before the ID."""
    made: list[str] = []

    def restore() -> str:
        rig.sim.id_file.unlink()
        if content is not None:
            rig.sim.id_file.write_text(content)
        command = rig.sim.restores[-1]
        name = command[command.index("--name") + 1]
        made.append(rig.sim.add(name, rig.sim.token))
        raise InstallError("Command interrupted or timed out", "interrupted")

    rig.sim.restore = restore
    assert rig.rehearse() == 2
    assert _removals(rig) == made
    _nothing_left(rig)


def test_a_container_whose_id_comes_late_is_removed_too(rig: SimpleNamespace) -> None:
    """It is there only after the first look at the run's records."""
    private = _private(rig, A, container=True)
    listed = rig.sim._run
    made: list[str] = []

    def late(command: list[str]) -> str:
        answer: str = listed(command)
        if "label=cairn" in command[-1] and len(made) < 1 and rig.sim.sql:
            made.append(rig.sim.add("renamed-by-somebody"))
            (private / "container.cid").write_text(made[0])
        return answer

    rig.sim._run = late
    assert rig.run("--remove-leftovers") == 0
    assert _removals(rig) == made and len(made) == 1
    _nothing_left(rig)


@pytest.mark.parametrize("age", [0, 86400])
def test_a_docker_client_that_still_runs_keeps_the_directory(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    age: int,
) -> None:
    """Its installer was killed. It has not made the container yet, but still can."""
    monkeypatch.setattr(rehearsal, "_REMOVAL_SECONDS", 0.2)
    private = _private(rig, A, container=True)
    earlier = time.time() - age
    for name in ("container.tried", "container.lock"):
        os.utime(private / name, (earlier, earlier))
    with (private / "container.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        client = subprocess.Popen(["sleep", "60"], pass_fds=[lock.fileno()])
    try:
        assert rig.run("--remove-leftovers") == 2
        err = capsys.readouterr().err
        assert "[cleanup_failed]" in err and "which is still running" in err
        assert private.exists()
        ours = rig.sim.add(f"cairn-install-alpha-rehearsal-{A}", TOKEN)
    finally:
        client.kill()
        client.wait()
    assert rig.run("--remove-leftovers") == 0
    assert _removals(rig) == [ours]
    _nothing_left(rig)


def test_a_damaged_token_removes_nothing(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    private = _private(rig, A, container=True)
    (private / "container.tried").write_text(TOKEN[1:])
    assert rig.run("--remove-leftovers") == 2
    assert "container.tried is damaged" in capsys.readouterr().err
    assert private.exists()


@pytest.mark.parametrize("listing", [3, 5])
def test_a_container_that_docker_registers_late_is_removed(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], listing: int
) -> None:
    """The client is dead, and the daemon is still at work on its request."""
    listed = rig.sim._run
    looks: list[str] = []
    made: list[str] = []

    def restore() -> str:
        rig.sim.id_file.unlink()
        raise InstallError("Command interrupted or timed out", "interrupted")

    def late(command: list[str]) -> str:
        if "label=cairn" in command[-1]:
            looks.append(command[-1])
            if len(looks) == listing:
                made.append(rig.sim.add("cairn-late", rig.sim.token))
        answer: str = listed(command)
        return answer

    rig.sim.restore = restore
    rig.sim._run = late
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert _removals(rig) == made and len(made) == 1
    assert "[interrupted]" in err and "never started, and the next run names it" in err
    _nothing_left(rig)


def test_the_listings_that_find_nothing_are_spread_over_seconds(
    rig: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _private(rig, A, container=True)
    pauses: list[float] = []
    monkeypatch.setattr("time.sleep", pauses.append)
    assert rig.run("--remove-leftovers") == 0
    assert pauses == [1, 1, 1, 1]
    _nothing_left(rig)


@pytest.mark.parametrize(
    "gone", [["container.lock"], ["container.lock", "container.tried"]]
)
def test_a_removal_that_was_cut_short_is_repeated(
    rig: SimpleNamespace, gone: list[str]
) -> None:
    private = _private(rig, A, container=True)
    for name in gone:
        (private / name).unlink()
    assert rig.run("--remove-leftovers") == 0
    _nothing_left(rig)


@pytest.mark.parametrize("steps", [0, 1, 2, 3, 4])
def test_a_removal_can_be_cut_short_after_any_file(
    rig: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, steps: int
) -> None:
    private = _private(rig, A, container=True)
    (private / "staging").mkdir()
    unlink = Path.unlink
    done: list[str] = []

    def cut_short(path: Path, **options: Any) -> None:
        if path.parent == private:
            if len(done) == steps:
                raise OSError(5, "Input/output error")
            done.append(path.name)
        unlink(path, **options)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", cut_short)
        # There are four files, so the last one is not cut short.
        assert rig.run("--remove-leftovers") == (2 if steps < 4 else 0)
    names = ["container.tried", "config.yaml", "container.lock", "run"]
    assert done == names[:steps] and private.exists() is (steps < 4)
    assert rig.run("--remove-leftovers") == 0
    _nothing_left(rig)


def test_the_client_gets_the_descriptor_through_the_real_runner(
    rig: SimpleNamespace,
) -> None:
    """The lock lasts as long as the process, whatever the installer does."""
    private = _private(rig, A)
    with open_context(rig.directory.parent, "alpha", purpose="change") as ctx:
        with rehearsal._locked(private) as lock:
            shell = f"(sleep 3) <&{lock} >/dev/null 2>&1 &"
            rig.command(ctx, ["bash", "-c", shell], pass_fds=(lock,))
            assert not rehearsal._client_ended(private)
        assert not rehearsal._client_ended(private)
        limit = time.monotonic() + 20
        while not rehearsal._client_ended(private):
            assert time.monotonic() < limit
            SLEEP(0.1)


def test_a_container_that_took_the_name_later_is_not_removed(
    rig: SimpleNamespace,
) -> None:
    """The restore's own one has gone by itself, and somebody made another."""

    def restore() -> str:
        command = rig.sim.restores[-1]
        rig.sim.add(command[command.index("--name") + 1])
        accepted: str = rig.sim.accept()
        return accepted

    rig.sim.restore = restore
    assert rig.rehearse() == 0
    assert _removals(rig) == []
    assert len([c for c in rig.sim.containers.values() if c.get("name")]) == 1


@pytest.mark.parametrize(
    "error",
    [
        InstallError("Command interrupted at completion", "interrupted"),
        InstallError("Command output exceeded limit"),
        OSError(28, "No space left on device"),
    ],
)
def test_a_database_made_without_an_answer_is_dropped(
    rig: SimpleNamespace, error: Exception
) -> None:
    def fail(query: str) -> None:
        if "CREATE DATABASE" in query:
            raise error

    rig.sim.after_sql = fail
    assert rig.rehearse() == 2
    assert len(rig.sim.created) == 1 and rig.sim.restores == []
    # The one the server was asked for by then was recorded first.
    assert rig.sim.markers == ["deadline 1800000120"]
    _nothing_left(rig)


# Docker's client is cut off, and what it started goes on by itself.
FAKE_DOCKER = """\
#!/bin/sh
setsid sh -c 'touch "$0/received"; sleep 2; touch "$0/finished"' "$FAKE_SERVER" \\
  >/dev/null 2>&1 &
exec sleep 60
"""


@pytest.mark.parametrize("cut_off", ["signal", "timeout"])
@pytest.mark.parametrize("arrives", ["in time", "after the removal"])
def test_a_create_that_outlives_its_client_leaves_nothing(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cut_off: str,
    arrives: str,
) -> None:
    """With the installer's own command runner and a client that is a process.

    in time: the server is at work on it, under the lock, when the removal comes.
    after the removal: its psql stalled before it reached the server."""
    server = rig.tmp_path / "server"
    server.mkdir()
    (server / "docker").write_text(FAKE_DOCKER)
    (server / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{server}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SERVER", str(server))
    monkeypatch.setattr("time.sleep", SLEEP)
    rig.sim.step = 65
    asked: list[list[str]] = []

    def advance(query: str) -> None:
        if rig.sim.creating and (server / "finished").exists():
            rig.sim.creating = False
            rig.sim.change(asked[0][-2])

    def command(ctx: Context, argv: list[str], **options: Any) -> str:
        if asked or "CREATE DATABASE" not in argv[-2]:
            simulated: str = rig.sim.command(argv, **options)
            return simulated
        asked.append(argv)
        rig.sim.creating = arrives == "in time"
        start = subprocess.Popen

        def spawn(*args: Any, **kwargs: Any) -> Any:
            process = start(*args, **kwargs)
            while not (server / "received").exists():
                SLEEP(0.01)
            if cut_off == "signal":
                os.kill(os.getpid(), signal.SIGTERM)
            return process

        if cut_off == "timeout":
            options["timeout"] = 1
        with monkeypatch.context() as patch:
            patch.setattr(core.subprocess, "Popen", spawn)  # type: ignore[attr-defined]
            real: str = rig.command(ctx, argv, **options)
            return real

    monkeypatch.setattr(Context, "command", command)
    rig.sim.on_sql = advance
    assert rig.rehearse() in {2, 130}
    captured = capsys.readouterr()
    assert "[cleanup_failed]" not in captured.err and "may still be" in captured.out
    _nothing_left(rig)
    if arrives == "in time":
        assert len(rig.sim.created) == 1
        return
    # Now it reaches the server, and gets the lock.
    with pytest.raises(InstallError) as refused:
        rig.sim.change(asked[0][-2])
    assert "too late" in refused.value.stderr
    _nothing_left(rig)


def test_a_create_that_reaches_the_server_too_late_was_not_made(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its client is still there to be told, so nothing has to be settled."""

    def stall(query: str) -> None:
        if "CREATE DATABASE" in query:
            rig.sim.time += 120

    rig.sim.on_sql = stall
    assert rig.rehearse() == 2
    captured = capsys.readouterr()
    assert "[cleanup_failed]" not in captured.err
    assert "may still be" not in captured.out and rig.sim.created == []
    _nothing_left(rig)


def test_the_shell_hands_psql_the_script_and_a_time_limit(tmp_path: Path) -> None:
    psql = tmp_path / "psql"
    psql.write_text(
        '#!/bin/sh\ncat > "$NOTES/script"\necho "$@" > "$NOTES/arguments"\n'
        "exec sleep 8\n"
    )
    psql.chmod(0o755)
    script = "SELECT 'a\\n%s' \\gset\n\\if :ok\n\\endif"
    began = time.monotonic()
    done = subprocess.run(
        ["sh", "-c", rehearsal._ADMIN_SHELL, "sh", "postgres", script, "2"],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "NOTES": str(tmp_path)},
        stderr=subprocess.DEVNULL,
        check=False,
    )
    assert done.returncode == 137 and time.monotonic() - began < 6
    assert (tmp_path / "script").read_text() == script + "\n"
    assert (tmp_path / "arguments").read_text().endswith("-d postgres -f -\n")


def test_a_killed_psql_is_not_left_to_process_1(tmp_path: Path) -> None:
    """In the container that is the server: it would take it for a crashed backend."""
    psql = tmp_path / "psql"
    psql.write_text("#!/bin/sh\nexec sleep 8\n")
    psql.chmod(0o755)
    # A parent that gets orphaned processes, as process 1 does.
    parent = """
import ctypes, os, subprocess, sys
assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0
shell = ["sh", "-c", sys.argv[1], "sh", "postgres", "SELECT 1;", "1"]
code = subprocess.run(shell, stderr=subprocess.DEVNULL).returncode
try:
    print(code, "orphan", os.waitpid(-1, 0)[1])
except ChildProcessError:
    print(code, "none")
"""
    done = subprocess.run(
        [sys.executable, "-c", parent, rehearsal._ADMIN_SHELL],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout == "137 none\n"


def test_leftovers_wait_for_the_recorded_deadline(rig: SimpleNamespace) -> None:
    private = _private(rig, A)
    (private / "database").write_text("deadline 1800000120")
    rig.sim.databases[f"cairn_rehearsal_{A}"] = 0
    assert rig.run("--remove-leftovers") == 0
    # The clock is read every 10 seconds, until 10 after the deadline.
    assert rig.sim.time == 1800000130
    _nothing_left(rig)


def test_a_database_in_use_after_an_unanswered_create_stays(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    private = _private(rig, A)
    (private / "database").write_text("deadline 1800000000")
    rig.sim.databases[f"cairn_rehearsal_{A}"] = 1
    assert rig.run("--remove-leftovers") == 2
    assert "[cleanup_failed]" in capsys.readouterr().err
    assert len([q for _, q in rig.sim.sql if "DROP DATABASE" in q]) == 3 + 1
    assert (private / "database").read_text() == "deadline 1800000000"


@pytest.mark.parametrize("stalled", ["ls", "inspect", "exec", "every"])
def test_the_wait_for_an_unanswered_create_ends_in_time(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stalled: str,
) -> None:
    """A command stalls until its time limit, however long that is.

    every: each of them, but only from shortly before the end."""
    private = _private(rig, A)
    (private / "database").write_text("deadline 1800000120")
    now = 1000.0
    began: list[float] = []
    given: list[tuple[float, float]] = []

    def pause(seconds: float) -> None:
        nonlocal now
        now += seconds

    def command(ctx: Context, argv: list[str], **options: Any) -> str:
        if not began:
            simulated: str = rig.sim.command(argv, **options)
            return simulated
        left = began[0] + 300 - now
        given.append((left, options["timeout"]))
        if argv[1] == "exec":
            assert int(argv[-1]) == options["timeout"] - 10
        if stalled in argv[1:3] or (stalled == "every" and left < 5):
            pause(options["timeout"])
            raise InstallError("Command interrupted or timed out", "interrupted")
        # Quick, and too early for the server.
        pause(1)
        rig.sim.time = 1800000000
        answer: str = rig.sim.command(argv, **options)
        return answer

    def note(ctx: Context, message: str, **options: Any) -> None:
        if "may still be creating" in message:
            began.append(now)

    clock = SimpleNamespace(monotonic=lambda: now, sleep=pause, time=time.time)
    monkeypatch.setattr(rehearsal, "time", clock)
    monkeypatch.setattr(Context, "command", command)
    monkeypatch.setattr(Context, "note", note)
    assert rig.run("--remove-leftovers") == 2
    err = capsys.readouterr().err
    assert "[cleanup_failed]" in err and "it may still appear" in err
    assert all(timeout <= max(20, left) for left, timeout in given)
    # The three commands of the last attempt, each with the least it can have.
    assert 300 <= now - began[0] <= 300 + 3 * 20
    assert private.exists()


def test_a_damaged_record_removes_nothing(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    private = _private(rig, A, database=True)
    (private / "database").write_text("")
    rig.sim.databases[f"cairn_rehearsal_{A}"] = 0
    assert rig.run("--remove-leftovers") == 2
    assert "is damaged" in capsys.readouterr().err
    assert private.exists() and len(rig.sim.spare) == 1


def test_a_create_nobody_can_settle_is_reported_and_can_be_cleared_later(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(rehearsal, "_SETTLE_SECONDS", 0.2)
    names: list[str] = []

    def lost(query: str) -> None:
        if made := re.search(r"CREATE DATABASE (\w+)", query):
            names.append(made[1])
            rig.sim.creating = True
            raise InstallError("Command interrupted or timed out", "interrupted")

    rig.sim.on_sql = lost
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    [name] = names
    assert (
        "[cleanup_failed]" in err
        and f"database {name} (it may still appear; DROP" in err
    )
    assert "nothing of the rehearsal is left" not in err and _remedy(rig) in err
    private = rig.directory / name.replace("cairn_rehearsal_", "rehearsal-")
    assert private.is_dir()

    rig.sim.creating = False
    rig.sim.databases[name] = 0
    assert rig.run("--remove-leftovers") == 0
    _nothing_left(rig)


def test_the_server_is_checked_again_right_before_the_restore(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.sim.after_sql = lambda query: (
        _foreign(rig) if query.startswith("BEGIN;") else None
    )
    assert rig.rehearse() == 2
    assert "Refusing foreign Docker container" in capsys.readouterr().err
    assert rig.sim.restores == []


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (
            _refusal("verification_failed", "restore_target_dirty"),
            "verification_failed",
        ),
        (_refusal("digest_mismatch", "fix_and_retry"), "bundle_unreadable"),
        (InstallError("exit 125", stderr="docker: no such image"), "rehearsal_failed"),
        (InstallError("timed out; Use resume.", "interrupted"), "interrupted"),
    ],
)
def test_a_stopped_restore_gives_its_code_and_leaves_nothing(
    rig: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    error: InstallError,
    code: str,
) -> None:
    def restore() -> str:
        assert len(rig.sim.spare) == 1
        raise error

    rig.sim.restore = restore
    before = _tree(rig.directory)
    assert rig.rehearse() == 2
    captured = capsys.readouterr()
    assert f"[{code}]" in captured.err and "resume" not in captured.err
    assert "accepted" not in captured.out
    if code == "verification_failed":
        assert "docs/operations/postgres-store.md" in captured.err
        assert "cairn-rehearsal:" in captured.err
    _nothing_left(rig)
    assert _tree(rig.directory) == before


@pytest.mark.parametrize("answer", ["", "not JSON\n", '{"status": "error"}\n'])
def test_only_a_last_line_with_status_ok_is_accepted(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], answer: str
) -> None:
    rig.sim.restore = lambda: answer
    assert rig.rehearse() == 2
    assert len(rig.sim.restores) == 1
    assert "accepted" not in capsys.readouterr().out
    _nothing_left(rig)


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("point", ["CREATE DATABASE", "BEGIN;", "restore", "DROP"])
def test_a_signal_at_any_step_leaves_nothing(
    rig: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    number: signal.Signals,
    point: str,
) -> None:
    sent = []

    def interrupt() -> None:
        sent.append(point)
        os.kill(os.getpid(), number)

    def restore() -> str:
        if point == "restore":
            # A second one, as when a terminal closes, arrives in the removal.
            rig.sim.on_sql = lambda query: interrupt() if "DROP" in query else None
            interrupt()
        accepted: str = rig.sim.accept()
        return accepted

    rig.sim.on_sql = lambda query: (
        interrupt() if re.search(f"^{point}", query, re.M) else None
    )
    rig.sim.restore = restore
    # One that arrives in the removal comes after the verdict.
    assert rig.rehearse() == (0 if point == "DROP" else 130)
    assert len(sent) == (2 if point == "restore" else 1)
    if point != "DROP":
        assert "Run rehearse-restore again" in capsys.readouterr().err
    # An interrupt waits for the server's answer: a CREATE DATABASE cut off here
    # could finish after the removal.
    assert len(rig.sim.created) == 1
    assert any("DROP" in query for _, query in rig.sim.sql)
    _nothing_left(rig)


def test_the_restores_container_is_ended_before_the_database_goes(
    rig: SimpleNamespace,
) -> None:
    def restore() -> str:
        command = rig.sim.restores[-1]
        ours = rig.sim.add(command[command.index("--name") + 1])
        rig.sim.id_file.write_text(ours)
        rig.sim.databases[rig.sim.spare[0]] = 1
        raise InstallError("Command interrupted or timed out", "interrupted")

    rig.sim.restore = restore
    assert rig.rehearse() == 2
    [removal] = [n for n, c in enumerate(rig.sim.log) if c[2:4] == ["rm", "--force"]]
    [drop] = [n for n, c in enumerate(rig.sim.log) if "DROP" in " ".join(c)]
    assert removal < drop
    _nothing_left(rig)


def test_a_container_that_does_not_go_keeps_the_directory(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(rehearsal, "_REMOVAL_SECONDS", 0)
    private = _private(rig, A, container=True)
    ours = rig.sim.add(f"cairn-install-alpha-rehearsal-{A}")
    (private / "container.cid").write_text(ours)
    run = rig.sim._run

    def stuck(command: list[str]) -> str:
        answer: str = "" if command[2:3] == ["rm"] else run(command)
        return answer

    monkeypatch.setattr(rig.sim, "_run", stuck)
    assert rig.run("--remove-leftovers") == 2
    err = capsys.readouterr().err
    assert "[cleanup_failed]" in err and f"docker rm --force {ours[:12]})" in err
    assert private.exists()


@pytest.mark.parametrize("refused", [False, True])
def test_what_could_not_be_removed_is_named_with_the_way_to_remove_it(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], refused: bool
) -> None:
    def fail(query: str) -> None:
        if "DROP" in query:
            raise InstallError("the server is gone")

    def refuse() -> str:
        raise _refusal("verification_failed")

    rig.sim.on_sql = fail
    if refused:
        rig.sim.restore = refuse
    assert rig.rehearse() == 2
    captured = capsys.readouterr()
    [name] = rig.sim.spare
    assert "[cleanup_failed]" in captured.err and name in captured.err
    assert ("verification_failed" if refused else "accepted the bundle") in captured.err
    assert captured.err.count(KEEP) == 1
    assert "Status: accepted" not in captured.out
    remedy = _remedy(rig)
    assert remedy in captured.err
    # The proof that the database is the command's, without the archive's copy.
    [private] = rig.directory.glob("rehearsal-*")
    assert private.name.removeprefix("rehearsal-") in name
    assert not (private / "staging").exists()

    # The next rehearsal refuses, and the named command clears the way.
    rig.sim.on_sql = lambda query: None
    rig.sim.log.clear()
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "[rehearsal_leftovers]" in err and name in err and "2026-12-26" in err
    assert remedy in err and _changes(rig.sim) == [] and rig.sim.spare == [name]
    assert rig.run("--remove-leftovers") == 0
    assert name in capsys.readouterr().out
    _nothing_left(rig)


def test_a_container_that_is_no_longer_the_installations_is_not_touched(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    def restore() -> str:
        _foreign(rig)
        accepted: str = rig.sim.accept()
        return accepted

    rig.sim.restore = restore
    assert rig.rehearse() == 2
    assert "[cleanup_failed]" in capsys.readouterr().err
    assert not any("DROP" in query for _, query in rig.sim.sql)


def test_only_what_a_directory_records_is_removed(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    ours, by_hand = f"cairn_rehearsal_{A}", f"cairn_rehearsal_{B}"
    unmarked = f"cairn_rehearsal_{C}"
    foreign = f"cairn-install-alpha-rehearsal-{C}"
    rig.sim.databases |= {ours: 0, by_hand: 0, unmarked: 0}
    private = _private(rig, A, database=True, container=True)
    recorded = rig.sim.add(f"cairn-install-alpha-rehearsal-{A}")
    (private / "container.cid").write_text(recorded)
    other_id = rig.sim.add(foreign)
    # This one has a directory, but nothing in it that says it made them.
    bare = _private(rig, C)
    other = rig.directory / "rehearsal-notes"
    other.mkdir()

    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    removes, _, leaves = err.partition("It does not remove: ")
    assert "[rehearsal_leftovers]" in err and _remedy(rig) in removes
    assert ours in removes and str(private) in removes and ours not in leaves
    assert f"{by_hand} (made 2026-12-26 10:00:00+00; DROP DATABASE {by_hand};)" in (
        leaves
    )
    assert f"docker rm --force {other_id[:12]}" in leaves and unmarked in leaves
    assert recorded[:12] in removes
    assert '"Rehearse the restore" in docs/operations/postgres-store.md' in leaves
    assert by_hand not in removes and foreign not in removes
    assert _changes(rig.sim) == []

    assert rig.run("--remove-leftovers") == 0
    out = capsys.readouterr().out
    assert ours in out.partition("Left alone: ")[0]
    assert by_hand in out.partition("Left alone: ")[2]
    [drop] = [query for _, query in rig.sim.sql if "DROP" in query]
    assert f"DROP DATABASE IF EXISTS {ours};" in drop
    assert rig.sim.spare == [by_hand, unmarked]
    assert _removals(rig) == [recorded] and not bare.exists()
    assert [c["name"] for c in rig.sim.containers.values() if c.get("name")] == [
        foreign
    ]
    assert not private.exists() and other.exists() and rig.sim.restores == []

    # What was left alone still stands in the way of a rehearsal.
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "[rehearsal_leftovers]" in err and " removes: " not in err


def test_remove_leftovers_with_nothing_left_says_so(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    assert rig.run("--remove-leftovers") == 0
    out = capsys.readouterr().out
    assert "nothing was left" in out and "rehearsal complete" not in out
    assert _changes(rig.sim) == []


def test_remove_leftovers_goes_on_after_a_failure_and_names_the_rest(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    names = {run: f"cairn_rehearsal_{run}" for run in (A, B, C)}
    # Somebody still uses the first; the last is not the command's.
    rig.sim.databases |= {names[A]: 1, names[B]: 0, names[C]: 0}
    first = _private(rig, A, database=True)
    second = _private(rig, B, database=True)
    assert rig.run("--remove-leftovers") == 2
    err = capsys.readouterr().err
    left, _, leaves = err.partition("It does not remove: ")
    assert "[cleanup_failed]" in err and _remedy(rig) in left
    assert names[A] in left and str(first) in left
    assert names[B] not in err and names[C] in leaves
    assert rig.sim.spare == [names[A], names[C]]
    assert first.exists() and not second.exists()


def test_remove_leftovers_lists_what_it_knows_without_postgres(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    private = _private(rig, A, database=True, container=True)
    container = f"cairn-install-alpha-rehearsal-{A}"
    (private / "container.cid").write_text(rig.sim.add(container))
    _stopped(rig)
    assert rig.run("--remove-leftovers") == 2
    err = capsys.readouterr().err
    assert "[cleanup_failed]" in err and "databases could not be checked" in err
    assert str(private) in err and container in err and _remedy(rig) in err
    assert f"database cairn_rehearsal_{A} (if it was made; DROP DATABASE " in err
    assert private.exists() and _changes(rig.sim) == []


def _recreate(rig: SimpleNamespace, name: str) -> None:
    """Somebody drops the database and makes another of that name."""
    rig.sim.databases[name] = 0
    rig.sim.oids[name] = 77777


def test_a_database_somebody_made_again_is_left_alone(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    name = f"cairn_rehearsal_{A}"
    private = _private(rig, A, database=True)
    _recreate(rig, name)
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    removes, _, leaves = err.partition("It does not remove: ")
    assert name in leaves and f"database {name}" not in removes
    assert rig.run("--remove-leftovers") == 0
    out = capsys.readouterr().out
    removed, _, left_alone = out.partition("Left alone: ")
    assert "Status: others left" in out and str(private) in removed
    assert name in left_alone and name not in removed
    assert rig.sim.spare == [name] and not private.exists()


def test_a_database_made_again_during_the_restore_is_left_alone(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    def restore() -> str:
        _recreate(rig, rig.sim.spare[0])
        accepted: str = rig.sim.accept()
        return accepted

    rig.sim.restore = restore
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    [name] = rig.sim.spare
    assert "[cleanup_failed]" in err and "accepted the bundle" in err
    assert "a database of that name exists that this run did not make" in err
    assert name in err and "could not remove" not in err


@pytest.mark.parametrize(
    ("made", "dropped"),
    [
        # The deadline is 1800000120: two minutes for the CREATE before it, ten
        # seconds after it, and five of slack on both sides.
        (1799999994, False),
        (1799999995, True),
        (1800000135, True),
        (1800000136, False),
        (None, False),
    ],
)
def test_an_unanswered_creates_database_is_known_by_its_time(
    rig: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    made: int | None,
    dropped: bool,
) -> None:
    name = f"cairn_rehearsal_{A}"
    private = _private(rig, A)
    (private / "database").write_text("deadline 1800000120")
    rig.sim.databases[name] = 0
    rig.sim.times[name] = made
    if dropped:
        assert rig.run("--remove-leftovers") == 0
        _nothing_left(rig)
        return
    # A slow CREATE or a recovery can cause that: nobody can say whose it is.
    assert rig.rehearse() == 2
    _, _, leaves = capsys.readouterr().err.partition("It does not remove: ")
    for _ in range(2):
        assert name in leaves and str(private) in leaves
        assert "cannot be shown whether this run made it" in leaves
        assert f"DROP DATABASE {name};" in leaves
        assert rig.run("--remove-leftovers") == 2
        leaves = capsys.readouterr().err
        assert "[cleanup_failed]" in leaves
        assert leaves.count("cannot be shown") == 1 and rig.sim.spare == [name]
        assert (private / "database").read_text() == "deadline 1800000120"
    # Once it is dropped by hand, the record can go.
    del rig.sim.databases[name]
    assert rig.run("--remove-leftovers") == 0
    _nothing_left(rig)


@pytest.mark.parametrize("answer", ["", "\n", "\nno number\n"])
def test_a_create_without_an_oid_in_its_answer_counts_as_unanswered(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], answer: str
) -> None:
    ask = rig.sim._answer

    def lost(query: str) -> str:
        result: str = ask(query)
        return answer if "CREATE DATABASE" in query else result

    rig.sim._answer = lost
    assert rig.rehearse() == 2
    captured = capsys.readouterr()
    assert "may still be creating" in captured.out
    assert "was not judged" in captured.err and rig.sim.restores == []
    assert len(rig.sim.created) == 1
    _nothing_left(rig)


@pytest.mark.parametrize("place", [".", "staging"])
def test_files_of_somebody_else_in_the_directory_are_kept(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], place: str
) -> None:
    private = _private(rig, A, database=True, container=True)
    staged = private / "staging" / "cairn-restore-abcd_123"
    staged.mkdir(parents=True)
    (staged / "tmpfile").touch()
    (private / ".write-abcd_123").touch()
    notes = private / place / "notes.txt"
    notes.write_text("mine")
    assert rig.run("--remove-leftovers") == 0
    out = capsys.readouterr().out
    removed, _, left_alone = out.partition("Left alone: ")
    assert str(private) in left_alone and str(private) not in removed
    assert notes.name in left_alone and "did not write" in left_alone
    assert notes.read_text() == "mine" and not staged.exists()
    kept = {path.name for path in private.iterdir()}
    assert kept == ({"notes.txt"} if place == "." else {"staging"})


def test_files_put_in_the_directory_during_the_restore_are_kept(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    def restore() -> str:
        (rig.sim.id_file.parent / "notes.txt").write_text("mine")
        accepted: str = rig.sim.accept()
        return accepted

    rig.sim.restore = restore
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "[cleanup_failed]" in err and "notes.txt" in err
    [private] = rig.directory.glob("rehearsal-*")
    assert [path.name for path in private.iterdir()] == ["notes.txt"]
    assert rig.sim.spare == []


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("notes.txt", "mine"),
        # Names that a run uses too prove nothing.
        ("config.yaml", "mine"),
        ("manifest.json", "{}"),
        ("run", B),
    ],
)
def test_a_directory_without_its_record_is_only_named(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], name: str, content: str
) -> None:
    other = rig.directory / f"rehearsal-{A}"
    other.mkdir()
    (other / name).write_text(content)
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "[rehearsal_leftovers]" in err and " removes: " not in err
    assert str(other) in err.partition("It does not remove: ")[2]
    assert rig.run("--remove-leftovers") == 0
    assert str(other) in capsys.readouterr().out.partition("Left alone: ")[2]
    assert (other / name).read_text() == content


def test_an_empty_directory_is_removed(rig: SimpleNamespace) -> None:
    """Of a run that was killed before its record, or after it was deleted."""
    (rig.directory / f"rehearsal-{A}").mkdir()
    assert rig.run("--remove-leftovers") == 0
    _nothing_left(rig)


@pytest.mark.parametrize("name", ["config.yaml", "container.tried", "database", "x"])
def test_a_file_that_appears_in_an_empty_directory_is_kept(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    """After the look at the directories, and before the removal."""
    other = rig.directory / f"rehearsal-{A}"
    other.mkdir()
    rig.sim.on_sql = lambda query: (other / name).write_text("mine")
    assert rig.run("--remove-leftovers") == 0
    out = capsys.readouterr().out
    removed, _, left_alone = out.partition("Left alone: ")
    assert str(other) in left_alone and str(other) not in removed
    assert (other / name).read_text() == "mine"
    assert not any("DROP" in query for _, query in rig.sim.sql)


class Faults:
    """Input/output errors of the filesystem calls about the runs' directories.

    Every call that names a path there goes through one of these functions of os, by
    itself or through pathlib or shutil; flock gets a descriptor."""

    NAMES = ("lstat", "stat", "open", "listdir", "scandir", "unlink", "rmdir")

    def __init__(self, rig: SimpleNamespace, patch: pytest.MonkeyPatch) -> None:
        self.state = rig.directory
        self.armed = False
        self.seen: list[tuple[str, str]] = []
        self.case: tuple[str, str] | None = None
        for name in self.NAMES:
            patch.setattr(os, name, self.wrap(name, getattr(os, name)))
        patch.setattr(fcntl, "flock", self.wrap("flock", fcntl.flock))

    def wrap(self, name: str, call: Callable[..., Any]) -> Callable[..., Any]:
        def guarded(target: Any = ".", *rest: Any, **options: Any) -> Any:
            if self.armed:
                self.check(name, target)
            return call(target, *rest, **options)

        return guarded

    def check(self, name: str, target: Any) -> None:
        if isinstance(target, int):
            target = os.readlink(f"/proc/self/fd/{target}")
        path = str(target)
        inside = path.startswith(f"{self.state}/rehearsal-")
        if not inside and (name != "listdir" or path != str(self.state)):
            return
        place = re.sub(
            "rehearsal-[0-9a-f]{16}", "RUN", path.replace(f"{self.state}", "")
        )
        self.seen.append((name, place))
        look = "look" if name in {"lstat", "stat"} else name
        if self.case in {(name, place), (look, place)}:
            raise OSError(5, "Input/output error", path)


def _leftovers(rig: SimpleNamespace) -> Path:
    """Everything that a run can leave, and the server and Docker with it."""
    for path in rig.directory.glob("rehearsal-*"):
        shutil.rmtree(path)
    for name in rig.sim.spare:
        del rig.sim.databases[name]
    for key in [key for key, c in rig.sim.containers.items() if c.get("name")]:
        del rig.sim.containers[key]
    private = _private(rig, A, database=True, container=True)
    (private / "staging" / "cairn-restore-abcd_123").mkdir(parents=True)
    for name in ("manifest.json", "image.id", ".write-abcd_123"):
        (private / name).touch()
    rig.sim.databases[f"cairn_rehearsal_{A}"] = 0
    ours = rig.sim.add(f"cairn-install-alpha-rehearsal-{A}", TOKEN)
    (private / "container.cid").write_text(ours)
    (rig.directory / f"rehearsal-{B}").mkdir()
    return private


def _by_hand_too(err: str, case: object = None) -> int:
    """Each database and container that a message names comes with its command."""
    entries = re.findall(r"\b(?:database|container) cairn[\w-]+", err)
    for entry in entries:
        kind, name = entry.split()
        found = [part for part in err.split(entry)[1:] if part.startswith(" (")]
        assert len(found) == entries.count(entry), (case, entry)
        for part in found:
            if kind == "database":
                assert f"; DROP DATABASE {name};)" in part.partition("; database ")[0]
            else:
                command = rf"; docker rm --force ({re.escape(name)}|[0-9a-f]{{12}})\)"
                assert re.search(command, part.partition("; container ")[0]), case
    return len(entries)


def _nothing_hidden(rig: SimpleNamespace, err: str, case: object) -> None:
    """What is left is named, and its record is there for the next removal."""
    _by_hand_too(err, case)
    for name in rig.sim.spare:
        path = rig.directory / name.replace("cairn_rehearsal_", "rehearsal-")
        assert name in err, case
        assert (path / "run").exists() and (path / "database").exists(), case
    for container in rig.sim.containers.values():
        if name := container.get("name"):
            path = rig.directory / f"rehearsal-{name[-16:]}"
            assert name in err, case
            assert (path / "run").exists() and (path / "container.tried").exists(), case
    for path in rig.directory.glob("rehearsal-*"):
        assert str(path) in err, case


@pytest.mark.parametrize("since", ["the listing", "the removal"])
def test_no_failed_look_passes_for_something_that_is_gone(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    since: str,
) -> None:
    """The first pass collects every call; then each of them fails in turn."""
    with monkeypatch.context() as patch:
        faults = Faults(rig, patch)
        patch.setattr(rehearsal, "_REMOVAL_SECONDS", 0.05)

        def arm(query: str) -> None:
            # The listing of databases comes after the one of directories.
            faults.armed = faults.armed or query == SPARES

        def remove() -> tuple[int, str]:
            faults.armed = since == "the listing"
            code = rig.run("--remove-leftovers")
            faults.armed = False
            return code, capsys.readouterr().err

        rig.sim.on_sql = arm
        _leftovers(rig)
        assert remove() == (0, "")
        _nothing_left(rig)
        cases = list(dict.fromkeys(faults.seen))
        looks = {place for _, place in cases}
        for name in ("run", "database", "container.tried", "container.cid"):
            assert f"/RUN/{name}" in looks
        assert {"/RUN", "/RUN/staging", "/RUN/container.lock"} <= looks
        assert (since == "the listing") is (("listdir", "") in cases)
        assert len(cases) > 20

        for case in cases:
            _leftovers(rig)
            faults.case = case
            code, err = remove()
            assert code == 2 and "[cleanup_failed]" in err, case
            if case != ("listdir", ""):
                _nothing_hidden(rig, err, case)
            # Once the fault is gone, the same command finishes.
            faults.case = None
            assert remove() == (0, ""), case
            _nothing_left(rig)


@pytest.mark.parametrize(
    ("place", "since", "code"),
    [
        ("/RUN", "the listing", 2),
        # The removal has no need to look at it again.
        ("/RUN", "the removal", 0),
        ("/RUN/staging", "the removal", 2),
    ],
)
def test_a_directory_that_cannot_be_examined_keeps_its_record(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    place: str,
    since: str,
    code: int,
) -> None:
    private = _leftovers(rig)
    with monkeypatch.context() as patch:
        faults = Faults(rig, patch)
        faults.case = ("look", place)
        faults.armed = since == "the listing"
        rig.sim.on_sql = lambda query: setattr(faults, "armed", True)
        assert rig.run("--remove-leftovers") == code
    if code:
        assert "[cleanup_failed]" in capsys.readouterr().err
        assert (private / "run").read_text() == A
        assert rig.run("--remove-leftovers") == 0
    _nothing_left(rig)


def test_no_failed_look_after_the_restore_passes_for_an_acceptance(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with monkeypatch.context() as patch:
        faults = Faults(rig, patch)
        patch.setattr(rehearsal, "_REMOVAL_SECONDS", 0.05)

        def restore() -> str:
            command = rig.sim.restores[-1]
            name = command[command.index("--name") + 1]
            rig.sim.id_file.write_text(rig.sim.add(name, rig.sim.token))
            accepted: str = rig.sim.accept()
            faults.armed = True
            return accepted

        def rehearse() -> tuple[int, str, str]:
            code = rig.rehearse()
            faults.armed = False
            captured = capsys.readouterr()
            return code, captured.out, captured.err

        rig.sim.restore = restore
        assert rehearse()[0] == 0
        _nothing_left(rig)
        cases = list(dict.fromkeys(faults.seen))
        assert len(cases) > 15
        for case in cases:
            faults.case = case
            code, out, err = rehearse()
            assert code == 2 and "[cleanup_failed]" in err, case
            assert "Status: accepted" not in out and _remedy(rig) in err, case
            assert err.count(KEEP) == 1, case
            _nothing_hidden(rig, err, case)
            faults.case = None
            assert rig.run("--remove-leftovers") == 0, case
            capsys.readouterr()
            _nothing_left(rig)


def test_the_filesystem_is_examined_only_where_a_failure_is_told_apart() -> None:
    """So that the two tests above cover each place, a new one too."""
    looks = {"access", "exists", "glob", "is_dir", "is_file", "is_mount", "is_symlink"}
    looks |= {"isdir", "isfile", "islink", "iterdir", "lexists", "listdir", "lstat"}
    looks |= {"open", "read_bytes", "read_owned", "read_text", "resolve", "rglob"}
    looks |= {"samefile", "scandir", "stat", "walk"}
    found = set()
    for definition in ast.parse(Path(rehearsal.__file__).read_text()).body:
        for node in ast.walk(definition):
            if isinstance(node, ast.Call):
                called = node.func
                name = called.attr if isinstance(called, ast.Attribute) else ""
                name = called.id if isinstance(called, ast.Name) else name
                if name in looks:
                    found.add((getattr(definition, "name", ""), name))
    assert found == {
        ("_stat", "lstat"),
        ("_names", "listdir"),
        ("_read", "open"),
        ("_locked", "open"),
        ("_client_ended", "open"),
        # Not about a run's directory.
        ("_read_manifest", "open"),
        ("_available_memory", "read_text"),
        ("rehearse", "read_owned"),
    }


@pytest.mark.parametrize("gone", ["run", "database", "container.tried", "."])
def test_a_record_that_goes_during_the_restore_hides_nothing(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], gone: str
) -> None:
    def restore() -> str:
        private = rig.sim.id_file.parent
        if gone == ".":
            shutil.rmtree(private)
        else:
            (private / gone).unlink()
        accepted: str = rig.sim.accept()
        return accepted

    rig.sim.restore = restore
    assert rig.rehearse() == 2
    captured = capsys.readouterr()
    [name] = rig.sim.created
    assert "[cleanup_failed]" in captured.err and _remedy(rig) in captured.err
    assert "Status: accepted" not in captured.out
    if gone != "container.tried":
        assert rig.sim.spare == [name]
        assert f"DROP DATABASE {name};" in captured.err
    if gone != "database":
        container = name.replace("cairn_rehearsal_", "cairn-install-alpha-rehearsal-")
        assert container in captured.err


@pytest.mark.parametrize("gone", ["run", "database", "container.tried", "."])
def test_a_record_that_goes_after_the_listing_is_not_reported_as_removed(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], gone: str
) -> None:
    private = _leftovers(rig)

    def vanish(query: str) -> None:
        if query == SPARES:
            shutil.rmtree(private) if gone == "." else (private / gone).unlink()

    rig.sim.on_sql = vanish
    assert rig.run("--remove-leftovers") == 2
    captured = capsys.readouterr()
    assert "[cleanup_failed]" in captured.err and "Removed: " not in captured.out
    if gone != "container.tried":
        assert rig.sim.spare and f"DROP DATABASE {rig.sim.spare[0]};" in captured.err
    if gone != "database":
        assert _removals(rig) == []
        assert f"cairn-install-alpha-rehearsal-{A}" in captured.err


def test_a_run_whose_first_record_fails_leaves_nothing(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write = core.atomic_write

    def full(path: Path, data: bytes, *rest: Any) -> None:
        if path.name == "run":
            raise OSError(28, "No space left on device")
        write(path, data, *rest)

    monkeypatch.setattr(rehearsal, "atomic_write", full)
    assert rig.rehearse() == 2
    assert "[rehearsal_failed]" in capsys.readouterr().err
    _nothing_left(rig)


@NOT_ROOT
@pytest.mark.parametrize("name", ["run", "database", "container.tried"])
@pytest.mark.parametrize("stopped", [False, True])
def test_an_unreadable_record_keeps_the_list_of_what_is_known(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], name: str, stopped: bool
) -> None:
    private = _leftovers(rig)
    other = _private(rig, C, database=True)
    rig.sim.databases[f"cairn_rehearsal_{C}"] = 0
    (private / name).chmod(0)
    if stopped:
        _stopped(rig)
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    if not stopped:
        assert "[rehearsal_leftovers]" in err and str(private) in err
        assert (
            f"cairn_rehearsal_{A}"
            not in err.partition(" removes: ")[2].partition("Nobody can tell")[0]
        )
    assert rig.run("--remove-leftovers") == 2
    err = capsys.readouterr().err
    assert "[cleanup_failed]" in err and "Permission denied" in err
    assert str(private) in err and f"cairn_rehearsal_{A}" in err
    assert other.exists() is stopped
    if stopped:
        assert str(other) in err and f"cairn_rehearsal_{C}" in err


def _other_oid(rig: SimpleNamespace, private: Path) -> None:
    rig.sim.oids[f"cairn_rehearsal_{A}"] = 77777


def _other_time(rig: SimpleNamespace, private: Path) -> None:
    (private / "database").write_text("deadline 1700000000")


def _unrecorded(rig: SimpleNamespace, private: Path) -> None:
    shutil.rmtree(private)


def _in_use(rig: SimpleNamespace, private: Path) -> None:
    rig.sim.databases[f"cairn_rehearsal_{A}"] = 1


def _stuck(rig: SimpleNamespace, private: Path) -> None:
    run = rig.sim._run
    rig.sim._run = lambda command: "" if command[2:3] == ["rm"] else run(command)


def _unlisted(rig: SimpleNamespace, private: Path) -> None:
    """Docker answers the look for leftovers, and then no more."""
    run = rig.sim._run

    def fail(command: list[str]) -> str:
        if "label=cairn" in command[-1] and any(q == SPARES for _, q in rig.sim.sql):
            raise InstallError("no answer")
        answer: str = run(command)
        return answer

    rig.sim._run = fail


def _damaged(name: str) -> Callable[[SimpleNamespace, Path], None]:
    def prepare(rig: SimpleNamespace, private: Path) -> None:
        (private / name).write_text("?")

    return prepare


def _vanishes(name: str) -> Callable[[SimpleNamespace, Path], None]:
    def prepare(rig: SimpleNamespace, private: Path) -> None:
        rig.sim.on_sql = lambda query: (private / name).unlink(missing_ok=True)

    return prepare


@pytest.mark.parametrize(
    "prepare",
    [
        lambda rig, private: _stopped(rig),
        _other_oid,
        _other_time,
        _unrecorded,
        _in_use,
        _stuck,
        _unlisted,
        _damaged("database"),
        _damaged("container.tried"),
        _vanishes("run"),
        _vanishes("database"),
        _vanishes("container.tried"),
    ],
)
def test_everything_named_as_left_comes_with_the_command_to_remove_it(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prepare: Callable[[SimpleNamespace, Path], None],
) -> None:
    """_nothing_hidden asks the same after each failed look at a file."""
    monkeypatch.setattr(rehearsal, "_REMOVAL_SECONDS", 0.05)
    monkeypatch.setattr(rehearsal, "_SETTLE_SECONDS", 0.05)
    private = _leftovers(rig)
    prepare(rig, private)
    assert rig.run("--remove-leftovers") in {0, 2}
    captured = capsys.readouterr()
    left = captured.err + captured.out.partition("Left alone: ")[2]
    assert _by_hand_too(left) >= 1
    # What is gone needs none.
    removed = captured.out.partition("Left alone: ")[0]
    assert "DROP DATABASE" not in removed and "docker rm" not in removed
    # A rehearsal that finds it gives them too.
    if (rig.directory / f"rehearsal-{A}").exists() or rig.sim.spare:
        rig.rehearse()
        _by_hand_too(capsys.readouterr().err)


def test_every_entry_for_something_left_is_made_in_one_place() -> None:
    source = Path(rehearsal.__file__).read_text()
    for start, command in (
        (r'"database (\{|cairn)', "; DROP DATABASE"),
        (r'"container \{', "docker rm --force"),
    ):
        places = [line for line in source.splitlines() if re.search(start, line)]
        made = [line for line in places if "return f" in line]
        assert len(made) == 1 and command in made[0]
        # Besides, only the key by which a removal's answer is compared.
        assert all("stays[" in line for line in places if line not in made)
        assert source.count(command) == 1


@pytest.mark.parametrize("name", ["database", "container.tried"])
def test_a_record_damaged_during_the_removal_is_told_the_same_way(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    monkeypatch.setattr(rehearsal, "_REMOVAL_SECONDS", 0.05)
    private = _leftovers(rig)
    rig.sim.on_sql = lambda query: (private / name).write_text("?") and None
    assert rig.run("--remove-leftovers") == 2
    err = capsys.readouterr().err
    assert _by_hand_too(err) >= 1
    assert "If it cannot be corrected, as with a damaged record" in err
    assert f"rm -r {private})" in err
    # What the other record proves is removed all the same.
    assert bool(rig.sim.spare) == (name == "database")


@pytest.mark.parametrize("name", ["database", "container.tried"])
def test_a_damaged_record_can_be_cleared_as_the_message_says(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    private = _leftovers(rig)
    (private / name).write_text("?")
    for run in (rig.rehearse, lambda: rig.run("--remove-leftovers")):
        assert run() == 2
        err = capsys.readouterr().err
        assert f"{private}/{name} is damaged" in err
        assert "If it cannot be corrected, as with a damaged record" in err
        assert f"rm -r {private})" in err
        assert f"DROP DATABASE cairn_rehearsal_{A};" in err
        assert f"docker rm --force cairn-install-alpha-rehearsal-{A}" in err
    # By hand, in that order.
    del rig.sim.databases[f"cairn_rehearsal_{A}"]
    [container] = [key for key, c in rig.sim.containers.items() if c.get("name")]
    del rig.sim.containers[container]
    shutil.rmtree(private)
    assert rig.run("--remove-leftovers") == 0
    assert rig.rehearse() == 0


def _unreadable_archive(rig: SimpleNamespace) -> None:
    (rig.bundle / "catalogue.pgdump").chmod(0)


def _unreadable_manifest(rig: SimpleNamespace) -> None:
    (rig.bundle / "manifest.json").chmod(0)


def _other_bundle(rig: SimpleNamespace) -> None:
    """A whole bundle of the same instance, consistent in itself."""
    _bundle(rig.bundle, rig.sim.instance_id, 8)


@pytest.mark.parametrize(
    ("replace", "found"),
    [
        (_other_bundle, "now holds something else"),
        (_new_manifest, "now holds something else"),
        (_damaged_archive, "now holds something else"),
        (_no_archive, "now holds something else"),
        pytest.param(_unreadable_archive, "can no longer be read", marks=NOT_ROOT),
    ],
)
def test_a_verdict_does_not_cover_a_bundle_replaced_during_the_restore(
    rig: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    replace: Callable[[SimpleNamespace], None],
    found: str,
) -> None:
    def restore() -> str:
        replace(rig)
        accepted: str = rig.sim.accept()
        return accepted

    rig.sim.restore = restore
    assert rig.rehearse() == 2
    captured = capsys.readouterr()
    assert "[bundle_changed]" in captured.err and found in captured.err
    assert "as it was at the start" in captured.err
    assert "Status: accepted" not in captured.out
    _nothing_left(rig)


def _refused_but_replaced(err: str, bundle: Path, code: str) -> None:
    assert f"refused the bundle as it was at the start ({code})" in err
    assert f"{bundle} now holds something else, which was not judged" in err
    assert "This release refuses" not in err and "accepted" not in err
    assert err.count("Keep the installation.") == 1


@pytest.mark.parametrize("cleaned", [True, False])
@pytest.mark.parametrize("code", sorted(rehearsal._VERDICTS))
def test_a_refusal_does_not_cover_a_bundle_replaced_during_the_restore(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], code: str, cleaned: bool
) -> None:
    def restore() -> str:
        _damaged_archive(rig)
        raise _refusal(code)

    def fail(query: str) -> None:
        if "DROP DATABASE" in query and not cleaned:
            raise InstallError("the server is gone")

    rig.sim.restore = restore
    rig.sim.on_sql = fail
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert ("[bundle_changed]" if cleaned else "[cleanup_failed]") in err
    _refused_but_replaced(err, rig.bundle, code)
    if cleaned:
        _nothing_left(rig)
    else:
        assert _by_hand_too(err) >= 1


def test_a_refusal_does_not_cover_a_bundle_replaced_during_the_removal(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    def replace(query: str) -> None:
        if "DROP DATABASE" in query:
            _other_bundle(rig)

    _restore_fails(_refusal("verification_failed"))(rig)
    rig.sim.on_sql = replace
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "[bundle_changed]" in err
    _refused_but_replaced(err, rig.bundle, "verification_failed")
    _nothing_left(rig)


def test_an_answer_without_a_verdict_keeps_its_code_if_the_bundle_was_replaced(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    def restore() -> str:
        _damaged_archive(rig)
        raise _refusal("tool_failed")

    rig.sim.restore = restore
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "[tool_failed]" in err and "was not judged" in err


@pytest.mark.parametrize("removed", [True, False])
def test_a_verdict_does_not_cover_a_bundle_replaced_during_the_removal(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], removed: bool
) -> None:
    def replace(query: str) -> None:
        if "DROP DATABASE" in query:
            _other_bundle(rig)
            if not removed:
                raise InstallError("the server is gone")

    rig.sim.on_sql = replace
    assert rig.rehearse() == 2
    captured = capsys.readouterr()
    assert ("[bundle_changed]" if removed else "[cleanup_failed]") in captured.err
    assert "now holds something else" in captured.err
    assert "Status: accepted" not in captured.out
    if removed:
        _nothing_left(rig)


def test_the_restore_runs_the_image_that_the_build_named(
    rig: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody moves the tag right after the build."""
    other = f"sha256:{'d' * 64}"
    monkeypatch.setattr(
        docker.Backend, "_image_details", lambda self, reference: ({}, other)
    )
    assert rig.rehearse() == 0
    assert IMAGE_ID in rig.sim.restores[-1] and other not in rig.sim.restores[-1]


@pytest.mark.parametrize("content", ["", "sha256:12", "cairn-rehearsal:latest"])
def test_a_build_that_names_no_image_is_not_rehearsed(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    content: str,
) -> None:
    monkeypatch.setattr(
        docker.Backend,
        "docker_build",
        lambda *_, iidfile, **__: iidfile.write_text(content),
    )
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "did not say which image" in err and "was not judged" in err
    assert rig.sim.created == []
    _nothing_left(rig)


def _switch(rig: SimpleNamespace, version: str) -> None:
    path = rig.new / "pyproject.toml"
    path.write_text(
        re.sub(r'version = ".+"', f'version = "{version}"', path.read_text())
    )


@pytest.mark.parametrize(
    "change",
    [
        lambda rig: _switch(rig, "8.8.8"),
        lambda rig: (rig.new / "src" / "cairn" / "__init__.py").write_text("1\n"),
        lambda rig: shutil.rmtree(rig.new / "src"),
    ],
)
def test_a_checkout_that_changes_during_the_build_is_not_rehearsed(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: Callable[[SimpleNamespace], None],
) -> None:
    _build(rig, monkeypatch, lambda: change(rig))
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "[source_changed]" in err and "was not judged" in err
    assert rig.sim.created == [] and rig.sim.restores == []
    _nothing_left(rig)


def test_the_release_shown_is_the_one_that_is_built(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The checkout is switched while the archive is checked, before the build."""
    matches = restore.archive_matches

    def switch(bundle: Path, manifest: bytes) -> bool:
        if not rig.sim.sql:
            _switch(rig, "8.8.8")
        return matches(bundle, manifest)

    monkeypatch.setattr(rehearsal, "archive_matches", switch)
    assert rig.rehearse() == 0
    out = capsys.readouterr().out
    assert "Release: 8.8.8" in out and "9.9.9" not in out


@pytest.mark.parametrize(("available", "status"), [(1535, 2), (1536, 0)])
def test_the_restore_leaves_the_host_some_memory(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    available: int,
    status: int,
) -> None:
    monkeypatch.setattr(rehearsal, "_available_memory", lambda: available * MIB)
    assert rig.rehearse() == status
    err = capsys.readouterr().err
    if status:
        assert "[insufficient_memory]" in err and "needs 1,536 MiB" in err
        assert "was not judged" in err and _changes(rig.sim) == []
    else:
        [command] = rig.sim.restores
        for flag in ("--memory", "--memory-swap"):
            assert command[command.index(flag) + 1] == str(1024 * MIB)


def test_memory_the_build_used_is_noticed_before_the_database_is_made(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    left = [4096 * MIB]
    monkeypatch.setattr(rehearsal, "_available_memory", lambda: left[0])
    _build(rig, monkeypatch, lambda: left.__setitem__(0, 1000 * MIB))
    assert rig.rehearse() == 2
    assert "[insufficient_memory]" in capsys.readouterr().err
    assert rig.sim.created == []


@pytest.mark.parametrize(
    ("limits", "message"),
    [
        ("true true", None),
        ("false false", "cannot limit the memory"),
        ("", "cannot limit the memory"),
        ("true false", "cannot limit the swap"),
    ],
)
def test_a_host_without_memory_limits_is_told_before_the_build(
    rig: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    limits: str,
    message: str | None,
) -> None:
    rig.sim.limits = limits
    assert rig.rehearse() == 0
    out = capsys.readouterr().out
    if message is None:
        assert "cannot limit" not in out
    else:
        assert message in out.partition("Building Docker image")[0]


def test_the_available_memory_is_the_kernels_figure() -> None:
    pages = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    assert 0 < rehearsal._available_memory() <= pages


@pytest.mark.parametrize(
    "error",
    [
        InstallError("Command failed with exit 137"),
        # The kernel took a child of restore, which then gave its own answer.
        _refusal("tool_failed", "fix_and_retry"),
        _refusal("verification_failed", "restore_target_dirty"),
    ],
)
def test_a_restore_that_ran_out_of_memory_did_not_judge_the_bundle(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], error: InstallError
) -> None:
    def restore() -> str:
        raise error

    rig.sim.restore = restore
    rig.sim.oom = True
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "[out_of_memory]" in err and "refuses" not in err
    assert "The rehearsal ran out of memory; the bundle was not judged" in err
    _nothing_left(rig)


@pytest.mark.parametrize("stalled", [False, True])
def test_the_removal_after_an_answered_create_ends_in_time(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stalled: bool,
) -> None:
    """Every command of the removal takes its whole time limit, or only the SQL."""
    private = _private(rig, A, database=True)
    rig.sim.databases[f"cairn_rehearsal_{A}"] = 0
    now = 1000.0
    listed = False

    def command(ctx: Context, argv: list[str], **options: Any) -> str:
        nonlocal now, listed
        if listed and (stalled or argv[1] == "exec"):
            now += options["timeout"]
            if argv[1] == "exec" or now > 1500:
                raise InstallError("timed out. Use resume.", "interrupted")
        answer: str = rig.sim.command(argv, **options)
        listed = listed or SPARES in argv
        return answer

    clock = SimpleNamespace(monotonic=lambda: now, sleep=SLEEP, time=time.time)
    monkeypatch.setattr(rehearsal, "time", clock)
    monkeypatch.setattr(Context, "command", command)
    assert rig.run("--remove-leftovers") == 2
    err = capsys.readouterr().err
    assert "[cleanup_failed]" in err and "gave no answer in time" in err
    assert "resume" not in err
    # Ten minutes, and what the last try's three commands get at least.
    assert now - 1000 <= 600 + (3 * 20 if stalled else 0)
    assert (private / "database").read_text() == f"oid {OID}"


@NOT_ROOT
@pytest.mark.parametrize("hide", [_unreadable_archive, _unreadable_manifest])
@pytest.mark.parametrize("during_the_build", [False, True])
def test_a_bundle_that_cannot_be_read_is_not_called_damaged(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    hide: Callable[[SimpleNamespace], None],
    during_the_build: bool,
) -> None:
    if during_the_build:
        _build(rig, monkeypatch, lambda: hide(rig))
    else:
        hide(rig)
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "[bundle_unreadable]" in err and "Permission denied" in err
    assert "was not judged" in err and "same bundle" in err and "damaged" not in err
    assert rig.sim.created == []


def test_an_input_error_of_the_archive_is_not_called_damage(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(*_: object) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr("hashlib.file_digest", fail)
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "[bundle_unreadable]" in err and "Input/output error" in err


@pytest.mark.parametrize(
    ("act", "code"),
    [
        (lambda rig: None, "bundle_unreadable"),
        (_other_bundle, "bundle_changed"),
        (_damaged_archive, "bundle_changed"),
        pytest.param(_unreadable_archive, "bundle_unreadable", marks=NOT_ROOT),
    ],
)
@pytest.mark.parametrize("refusal", ["bundle_unreadable", "digest_mismatch"])
def test_restores_digest_mismatch_is_no_verdict_after_the_installers_check(
    rig: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    act: Callable[[SimpleNamespace], None],
    code: str,
    refusal: str,
) -> None:
    def restore() -> str:
        act(rig)
        raise _refusal(refusal, "fix_and_retry")

    rig.sim.restore = restore
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert f"[{code}]" in err and "was not judged" in err and "refuses" not in err
    if act is _unreadable_archive:
        # The host's own error, not a guess about the container.
        assert "Permission denied" in err
    elif code == "bundle_unreadable":
        # Restore names no file, and may have failed on its copy of the manifest,
        # which is not the file in the operator's bundle.
        assert "the copy of its manifest that the installer hands to restore" in err
        assert "without your other groups" in err


# Every code of restore is in one of these, so that a new one must be sorted.
VERDICTS = {
    "archive_invalid",
    "audit_boundary_mismatch",
    "bundle_incompatible",
    "catalogue_definition_mismatch",
    "catalogue_history_mismatch",
    "catalogue_identity_mismatch",
    "instance_mismatch",
    "manifest_invalid",
    "stored_text_unreadable",
    "verification_failed",
}
NO_VERDICTS = {
    "activation_failed",
    "activation_outcome_unknown",
    "activation_receipt_conflict",
    "bundle_unreadable",
    "catalogue_in_use",
    "catalogue_not_migrated",
    "catalogue_schema_ahead",
    "catalogue_schema_behind",
    "client_encoding_not_utf8",
    "credentials_unavailable",
    "data_unavailable",
    "digest_mismatch",
    "load_failed",
    "load_outcome_unknown",
    "packaged_migrations_invalid",
    "post_load_failed",
    "post_load_outcome_unknown",
    "postgres_version_unsupported",
    "provenance_unattested",
    "restore_called_while_handling_error",
    "server_encoding_not_utf8",
    "stage_failed",
    "store_default_privileges",
    "store_durability_invalid",
    "store_environment_override",
    "store_extension_invalid",
    "store_not_activated",
    "store_public_create",
    "store_role_defaults",
    "store_role_invalid",
    "store_role_mismatch",
    "store_value_invalid",
    "target_in_use",
    "target_not_empty",
    "target_privileges_invalid",
    "tool_archive_stream_invalid",
    "tool_conninfo_invalid",
    "tool_failed",
    "tool_options_invalid",
    "tool_passfile_unavailable",
    "tool_password_invalid",
    "tool_timeout",
    "tool_unavailable",
    "verification_superseded",
}


def test_every_code_of_restore_is_a_verdict_or_none() -> None:
    from cairn.operations.pg_restore import _RESTORE_CODES

    assert VERDICTS | NO_VERDICTS == _RESTORE_CODES
    assert rehearsal._VERDICTS == VERDICTS


@pytest.mark.parametrize(
    ("code", "judged"),
    [(code, True) for code in sorted(VERDICTS)]
    + [
        (code, False)
        for code in sorted(NO_VERDICTS - {"digest_mismatch"})
        + ["restore_interrupted", "internal_error", "restore_report_failed"]
    ],
)
def test_only_a_verdict_is_reported_as_a_refusal_of_the_bundle(
    rig: SimpleNamespace, capsys: pytest.CaptureFixture[str], code: str, judged: bool
) -> None:
    def restore() -> str:
        raise _refusal(code)

    rig.sim.restore = restore
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert f"[{code}]" in err
    assert ("This release refuses the bundle" in err) is judged
    assert ("The bundle was not judged" in err) is not judged
    assert ("same bundle" in err) is not judged
    assert "another backup" not in err and "new backup" not in err
    assert err.count(KEEP) == 1
    either = {
        "data_unavailable",
        "internal_error",
        "load_failed",
        "load_outcome_unknown",
        "post_load_failed",
        "tool_failed",
        "tool_timeout",
    }
    assert ("may be unable to restore this bundle" in err) is (code in either)


def _build_fails(rig: SimpleNamespace, act: Callable[[], object]) -> None:
    rig.patch.setattr(docker.Backend, "docker_build", lambda *_, **__: act())


def _raise(error: BaseException) -> None:
    raise error


def _restore_fails(error: BaseException) -> Callable[[SimpleNamespace], None]:
    return lambda rig: setattr(rig.sim, "restore", lambda: _raise(error))


def _sql_fails(part: str, error: BaseException) -> Callable[[SimpleNamespace], None]:
    return lambda rig: setattr(
        rig.sim, "on_sql", lambda query: _raise(error) if part in query else None
    )


def _oom(rig: SimpleNamespace) -> None:
    _restore_fails(InstallError("Command failed with exit 137"))(rig)
    rig.sim.oom = True


def _memory(value: int) -> Callable[[SimpleNamespace], None]:
    return lambda rig: rig.patch.setattr(rehearsal, "_available_memory", lambda: value)


def _replaced_at_the_end(rig: SimpleNamespace) -> None:
    rig.sim.on_sql = lambda query: _other_bundle(rig) if "DROP" in query else None


def _odd_size(rig: SimpleNamespace) -> None:
    rig.sim.size = "?"


def _odd_memory(rig: SimpleNamespace) -> None:
    def unknown() -> int:
        raise InstallError("Could not read how much memory", "memory_unknown")

    rig.patch.setattr(rehearsal, "_available_memory", unknown)


def _odd_answer(rig: SimpleNamespace) -> None:
    rig.sim.restore = lambda: "not JSON"


# Every way to anything but an acceptance, with its code.
REFUSALS: list[tuple[Callable[[SimpleNamespace], object], str]] = [
    (_stopped, "postgres_not_running"),
    (_foreign, "installation_failed"),
    (_other_database, "unexpected_database"),
    (_no_space, "insufficient_space"),
    (_odd_size, "space_unknown"),
    (_memory(0), "insufficient_memory"),
    (_odd_memory, "memory_unknown"),
    (_damaged_archive, "digest_mismatch"),
    (_no_instance, "installation_failed"),
    (_bad_manifest, "manifest_invalid"),
    (lambda rig: (rig.bundle / "manifest.json").unlink(), "installation_failed"),
    (_other_instance, "instance_mismatch"),
    (_no_realm, "restore_realm_empty"),
    (lambda rig: (rig.new / "Dockerfile").unlink(), "installation_failed"),
    (lambda rig: _private(rig, A, database=True), "rehearsal_leftovers"),
    (lambda rig: _build_fails(rig, lambda: _switch(rig, "8")), "installation_failed"),
    (
        lambda rig: _build(rig, rig.patch, lambda: _switch(rig, "8")),
        "source_changed",
    ),
    (
        lambda rig: _build(rig, rig.patch, lambda: _damaged_archive(rig)),
        "bundle_changed",
    ),
    (
        lambda rig: _build_fails(rig, lambda: _raise(InstallError("exit 1"))),
        "installation_failed",
    ),
    (
        lambda rig: _build_fails(rig, lambda: _raise(InstallError("x", "interrupted"))),
        "interrupted",
    ),
    (lambda rig: _build_fails(rig, lambda: _raise(KeyboardInterrupt())), "interrupted"),
    (
        lambda rig: _build_fails(rig, lambda: _raise(OSError(28, "x"))),
        "rehearsal_failed",
    ),
    (_sql_fails("CREATE DATABASE", _server_error(4, "no")), "installation_failed"),
    (_sql_fails("BEGIN;", _server_error(4, "no")), "installation_failed"),
    (_sql_fails("DROP", InstallError("gone")), "cleanup_failed"),
    (_restore_fails(InstallError("exit 125")), "rehearsal_failed"),
    (_restore_fails(InstallError("Command failed with exit 137")), "rehearsal_failed"),
    (_restore_fails(InstallError("x", "interrupted")), "interrupted"),
    (_restore_fails(_refusal("digest_mismatch")), "bundle_unreadable"),
    (_restore_fails(_refusal("tool_failed")), "tool_failed"),
    (_restore_fails(_refusal("verification_failed")), "verification_failed"),
    (_restore_fails(_refusal("stored_text_unreadable")), "stored_text_unreadable"),
    (_odd_answer, "installation_failed"),
    (_oom, "out_of_memory"),
    (_replaced_at_the_end, "bundle_changed"),
]


@pytest.mark.parametrize(("prepare", "code"), REFUSALS)
def test_every_answer_but_an_acceptance_says_to_keep_the_installation(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prepare: Callable[[SimpleNamespace], object],
    code: str,
) -> None:
    rig.patch = monkeypatch
    prepare(rig)
    assert rig.rehearse() in {2, 130}
    err = capsys.readouterr().err
    assert f"[{code}]" in err and err.count(KEEP) == 1


def test_the_walk_over_the_refusals_misses_no_code() -> None:
    """The codes that the module itself gives, and those without a bundle to judge."""
    source = Path(rehearsal.__file__).read_text()
    codes = set(re.findall(r'^ +"([a-z]+(?:_[a-z]+)+)",?\n +\)', source, re.M))
    assert {"source_changed", "out_of_memory", "space_unknown"} <= codes
    assert codes - {code for _, code in REFUSALS} == {"invalid_arguments"}


def test_a_failure_of_docker_says_that_the_bundle_was_not_judged(
    rig: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail() -> None:
        raise InstallError("Command failed with exit 1")

    _build(rig, monkeypatch, fail)
    assert rig.rehearse() == 2
    err = capsys.readouterr().err
    assert "was not judged" in err and "same bundle" in err


def test_the_guides_commands_are_ones_the_installer_takes() -> None:
    root = Path(__file__).parents[2]
    guide = (root / "docs" / "operations" / "postgres-store.md").read_text()
    section = guide.partition("#### Rehearse the restore\n")[2].partition("\n## ")[0]
    commands = re.findall(
        r"^\./cairn-install (rehearse-restore .+)$",
        section.replace("\\\n", " "),
        re.MULTILINE,
    )
    parsed = [cli._parser().parse_args(command.split()) for command in commands]
    assert [
        (bool(args.bundle), args.attest_trusted_source, args.remove_leftovers)
        for args in parsed
    ] == [(True, True, False), (False, False, True)]
    # The command alone makes the spare database.
    assert "CREATE DATABASE" not in section
    # Its example of the space rule is what the command computes.
    text = " ".join(section.split())
    mib = [
        rehearsal._needed_space(250 * MIB, 500 * MIB, building=building) // MIB
        for building in (True, False)
    ]
    assert "a database of 250 MiB and an archive of 500 MiB" in text
    assert f"3 × 2,500 + 2 × 500 + 1,024 = {mib[0]:,} MiB" in text
    assert f"in the example, for {mib[1]:,} MiB" in text
    # Without Docker's event it cannot promise out_of_memory.
    assert "if Docker no longer has the event that shows it, `rehearsal_failed`" in text
