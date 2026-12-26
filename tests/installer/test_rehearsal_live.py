"""Opt-in rehearse-restore against real Docker, on a disposable installation.

OLD_CAIRN_CHECKOUT names an unpacked older release, v3.5.0 or later. That
release installs, backs up and later deletes the installation; this checkout
rehearses. Everything lives under pytest's temporary directory and one Compose
project with a random name, and the test removes only what it made. It builds
two images, so it takes some minutes.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from cairn_install.cli import source_fingerprint
from cairn_install.docker import Backend
from cairn_install.rehearsal import (
    _ADMIN_SHELL,
    _CREATE_IN_TIME,
    _DROP,
    _DROP_AFTER,
    _out_of_memory,
)

NEW = Path(__file__).parents[2]
INSTALLER_SECONDS = 1200
IMAGE = "cairn-rehearsal"


def _docker(*arguments: str) -> str:
    return subprocess.run(
        ["docker", *arguments], capture_output=True, text=True, check=True, timeout=120
    ).stdout.strip()


def _wait(condition: Callable[[], object], seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "nothing happened in time"
        time.sleep(0.05)


class Installation:
    def __init__(self, old: Path, root: Path) -> None:
        self.old = old
        self.name = f"rehearse-e2e-{secrets.token_hex(4)}"
        self.project = f"cairn-install-{self.name}"
        self.state = root / "state"
        self.directory = self.state / self.name

    def argv(self, checkout: Path, operation: str, *extra: str) -> list[str]:
        return [
            str(checkout / "cairn-install"),
            operation,
            "--name",
            self.name,
            "--state-root",
            str(self.state),
            "--non-interactive",
            *extra,
        ]

    def run(
        self, checkout: Path, operation: str, *extra: str
    ) -> subprocess.CompletedProcess[str]:
        started = time.monotonic()
        done = subprocess.run(
            self.argv(checkout, operation, *extra),
            capture_output=True,
            text=True,
            check=False,
            timeout=INSTALLER_SECONDS,
        )
        print(
            f"\n== {'old' if checkout == self.old else 'new'} {operation} "
            f"{' '.join(extra)} -> {done.returncode} "
            f"({time.monotonic() - started:.0f} s)\n{done.stdout[-1500:]}{done.stderr}"
        )
        return done

    def listed(self, kind: str, label: str = "") -> list[str]:
        """This project's containers, networks or volumes."""
        label = label or f"com.docker.compose.project={self.project}"
        every = ["--all"] if kind == "container" else []
        return _docker(
            kind, "ls", *every, "--quiet", "--filter", f"label={label}"
        ).split()

    def rehearsing(self) -> list[str]:
        return _docker(
            *("container", "ls", "--all", "--quiet"),
            *("--filter", f"name=^/{self.project}-rehearsal-"),
        ).split()

    def identified(self) -> bool:
        """Whether the restore's container is there and its ID recorded."""
        files = self.directory.glob("rehearsal-*/container.cid")
        return bool(self.rehearsing()) and any(path.read_text() for path in files)

    def postgres(self) -> str:
        [container] = _docker(
            *("container", "ls", "--quiet"),
            *("--filter", f"label=com.docker.compose.project={self.project}"),
            *("--filter", "label=com.docker.compose.service=postgres"),
        ).split()
        return container

    def sql(self, query: str) -> str:
        shell = (
            'PGPASSWORD="$(cat /run/secrets/postgres_password)" exec psql -X -q -A -t '
            '-v ON_ERROR_STOP=1 -U postgres -d postgres -c "$1"'
        )
        return _docker("exec", self.postgres(), "sh", "-c", shell, "sh", query)

    def crashes(self) -> list[str]:
        """What the server logged when it lost a process and restarted the rest."""
        logs = subprocess.run(
            ["docker", "logs", self.postgres()],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=True,
        ).stdout
        return [line for line in logs.splitlines() if "terminated by signal" in line]

    def databases(self) -> list[str]:
        return self.sql("SELECT datname FROM pg_database ORDER BY 1").split()

    def served(self) -> str:
        """When the serving Cairn container started: a restart would change it."""
        [container] = _docker(
            *("container", "ls", "--quiet"),
            *("--filter", f"label=com.docker.compose.project={self.project}"),
            *("--filter", "label=com.docker.compose.service=cairn"),
        ).split()
        return _docker("inspect", "--format", "{{.State.StartedAt}}", container)

    def back_up(self, backups: Path) -> Path:
        """The guide's backup command for a guided installation."""
        backups.mkdir(mode=0o700)
        instance = self.directory / "instance"
        done = _docker(
            *("compose", "--project-directory", str(instance)),
            *("--env-file", str(instance / "compose.env")),
            *("-f", str(instance / "compose.yaml"), "-p", self.project),
            *("run", "--rm", "--no-deps", "--user", f"{os.getuid()}:{os.getgid()}"),
            "-v",
            f"{instance}/postgres/secrets/cairn_backup:/run/cairn-backup-password:ro",
            "-v",
            f"{instance}/postgres/secrets/ca.crt:"
            "/var/run/secrets/cairn-store/ca.crt:ro",
            *("-v", f"{backups}:/backups"),
            *("cairn", "backup", "--config", "/etc/cairn/config.yaml"),
            *("--output", "/backups"),
            *("--backup-password-file", "/run/cairn-backup-password"),
        )
        return backups / Path(json.loads(done.splitlines()[-1])["bundle"]).name


@pytest.mark.skipif(
    not os.environ.get("OLD_CAIRN_CHECKOUT"),
    reason="explicit real Docker gate: OLD_CAIRN_CHECKOUT",
)
def test_a_new_release_rehearses_beside_an_older_installation(tmp_path: Path) -> None:
    old = Path(os.environ["OLD_CAIRN_CHECKOUT"])
    assert old.is_absolute() and (old / "cairn-install").is_file()
    installation = Installation(old, tmp_path)
    assert installation.listed("container") == []
    # The one image tag this checkout's rehearsals make.
    image = f"{IMAGE}:{source_fingerprint(NEW)[:24]}"
    present = _docker("image", "ls", "--quiet", image)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    try:
        _rehearsals(installation, tmp_path, port)
    finally:
        try:
            if installation.directory.exists():
                deleted = installation.run(old, "blitz", "--yes")
                assert deleted.returncode == 0
        finally:
            if not present and _docker("image", "ls", "--quiet", image):
                _docker("image", "rm", image)
    for kind in ("container", "network", "volume"):
        assert installation.listed(kind) == [], kind
    assert installation.rehearsing() == []
    assert _docker("image", "ls", "--quiet", installation.project) == ""
    assert not installation.directory.exists()


def _runs_out_of_memory(
    installation: Installation, tmp_path: Path, image_id: str
) -> None:
    """The daemon still tells after --rm that the kernel ended a container."""
    backend = SimpleNamespace(
        _command=lambda argv, **options: _docker(*argv[1:])  # noqa: ARG005
    )
    for megabytes, expected in ((8, False), (400, True)):
        directory = tmp_path / f"memory-{megabytes}"
        directory.mkdir()
        since = int(time.time())
        done = subprocess.run(
            ["docker", "run", "--rm", "--init", "--network", "none", "--read-only"]
            + ["--memory", "64m", "--memory-swap", "64m"]
            + ["--name", f"{installation.project}-memory-{megabytes}"]
            + ["--cidfile", str(directory / "container.cid")]
            + ["--entrypoint", "python", image_id, "-c"]
            + [f"len(bytearray(b'x') * ({megabytes} << 20))"],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert done.returncode == (137 if expected else 0), done.stderr
        told = _out_of_memory(cast("Backend", backend), directory, since)
        assert told is expected
    print("\n== a container over its memory limit was told from another")


def _rehearsals(installation: Installation, tmp_path: Path, port: int) -> None:
    old = installation.old
    assert installation.run(old, "install", "--port", str(port)).returncode == 0
    bundle = installation.back_up(tmp_path / "backups")
    usual = installation.databases()
    served = installation.served()

    def files() -> dict[str, bytes]:
        return {
            str(path.relative_to(installation.directory)): path.read_bytes()
            for path in installation.directory.rglob("*")
            if path.is_file() and path.name != "commands.log"
        }

    before = files()

    def untouched() -> None:
        assert installation.databases() == usual
        assert installation.rehearsing() == []
        assert files() == before
        assert installation.served() == served
        assert installation.crashes() == []

    flags = ("--bundle", str(bundle), "--attest-trusted-source")
    accepted = installation.run(NEW, "rehearse-restore", *flags)
    assert accepted.returncode == 0 and "Status: accepted" in accepted.stdout
    digest = hashlib.sha256((bundle / "manifest.json").read_bytes()).hexdigest()
    assert digest in accepted.stdout
    tag = f"{IMAGE}:{source_fingerprint(NEW)[:24]}"
    image_id = _docker("image", "inspect", "--format", "{{.Id}}", tag)
    assert f"Rehearsal image ID: {image_id}" in accepted.stdout
    untouched()

    damaged = tmp_path / "damaged"
    shutil.copytree(bundle, damaged)
    archive = damaged / "catalogue.pgdump"
    content = bytearray(archive.read_bytes())
    content[len(content) // 2] ^= 1
    archive.write_bytes(content)
    damage = ("--bundle", str(damaged), "--attest-trusted-source")
    refused = installation.run(NEW, "rehearse-restore", *damage)
    assert refused.returncode == 2 and "[digest_mismatch]" in refused.stderr
    untouched()

    _runs_out_of_memory(installation, tmp_path, image_id)

    # The digest is right, and the archive is none: pg_restore fails, and that alone
    # does not show whose fault it is.
    archive.write_bytes(b"no archive")
    manifest = json.loads((damaged / "manifest.json").read_text())
    [member] = manifest["members"]
    member["bytes"] = len(b"no archive")
    member["sha256"] = hashlib.sha256(b"no archive").hexdigest()
    (damaged / "manifest.json").write_text(json.dumps(manifest))
    refused = installation.run(NEW, "rehearse-restore", *damage)
    assert refused.returncode == 2 and "[tool_failed]" in refused.stderr
    assert "was not judged" in refused.stderr
    untouched()

    for number in (signal.SIGTERM, signal.SIGKILL):
        with (tmp_path / f"{number.name}.log").open("wb") as output:
            process = subprocess.Popen(
                installation.argv(NEW, "rehearse-restore", *flags),
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            _wait(installation.identified, INSTALLER_SECONDS)
            [container] = installation.rehearsing()
            memory, swap, runs = _docker(
                "inspect",
                "--format",
                "{{.HostConfig.Memory}} {{.HostConfig.MemorySwap}} {{.Config.Image}}",
                container,
            ).split()
            [private] = installation.directory.glob("rehearsal-*")
            digits = private.name.removeprefix("rehearsal-")
            assert (private / "run").read_text() == digits
            assert (private / "image.id").read_text().strip() == runs
            # By its ID, which every build changes.
            built = _docker("image", "inspect", "--format", "{{.Id}}", tag)
            assert int(memory) >= 1024**3 and swap == memory and runs == built
            process.send_signal(number)
            code = process.wait(timeout=300)
        print(f"\n== {number.name} mid-restore -> {code}")
        print((tmp_path / f"{number.name}.log").read_text()[-600:])
        if number == signal.SIGTERM:
            assert code in {2, 130}
            untouched()
    assert code == -signal.SIGKILL

    # The restore of the killed run goes on by itself, then its container goes.
    _wait(lambda: not installation.rehearsing(), 300)
    [spare] = set(installation.databases()) - set(usual)
    assert spare.startswith("cairn_rehearsal_")
    again = installation.run(NEW, "rehearse-restore", *flags)
    assert again.returncode == 2 and "[rehearsal_leftovers]" in again.stderr
    assert spare in again.stderr
    # As the blocks of the v3.5.0 guide name one: nothing records whose it is.
    by_hand = f"cairn_rehearsal_{secrets.token_hex(8)}"
    installation.sql(f"CREATE DATABASE {by_hand}")

    # A run killed as it asked for its database. The server is held at that until
    # both the psql and this run's removal have come and waited; and a container by
    # hand with that run's name.
    run = secrets.token_hex(8)
    early = installation.directory / f"rehearsal-{run}"
    early.mkdir(mode=0o700)
    postgres = installation.postgres()
    late = f"cairn_rehearsal_{run}"
    drop = _DROP.format(database=late, ours="true", force="")

    def script(text: str, seconds: int) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", "exec", postgres, "sh", "-c", _ADMIN_SHELL, "sh", "postgres"]
            + [text, str(seconds)],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )

    def locks() -> str:
        """Sessions with this run's lock; the serving Cairn has one of its own."""
        return installation.sql(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted "
            "AND objsubid = 1 AND (classid::bigint << 32) | objid::bigint "
            f"= ('x' || '{run}')::bit(64)::bigint"
        )

    deadline = int(installation.sql("SELECT extract(epoch FROM now())::bigint")) + 20
    (early / "run").write_text(run)
    (early / "database").write_text(f"deadline {deadline}")
    create = _CREATE_IN_TIME.format(run=run, database=late, deadline=deadline)
    hold = (
        "BEGIN; LOCK TABLE pg_database IN EXCLUSIVE MODE; SELECT pg_sleep(15); COMMIT"
    )
    holding = subprocess.Popen(
        ["docker", "exec", postgres, "sh", "-c", _ADMIN_SHELL, "sh", "postgres"]
        + [f"{hold};", "60"],
        stdout=subprocess.DEVNULL,
    )
    _wait(
        lambda: installation.sql(
            "SELECT 1 FROM pg_locks WHERE relation = 'pg_database'::regclass "
            "AND mode = 'ExclusiveLock' AND granted"
        ),
        10,
    )
    # psql is killed after 3 seconds. Its session still has the lock and the
    # statement, and a lock_timeout ends the wait for that lock.
    killed = script(create, 3)
    assert killed.returncode == 137 and "ERROR" not in killed.stderr
    assert installation.crashes() == []
    assert locks() == "1" and late not in installation.databases()
    started = time.monotonic()
    waited = script(
        _DROP_AFTER.format(run=run, deadline=0, drop=drop).replace("'5s'", "'2s'"), 60
    )
    assert "due to lock timeout" in waited.stderr and waited.returncode == 3
    assert 2 <= time.monotonic() - started < 6
    assert locks() == "1" and holding.poll() is None
    print("\n== killed psql: its session kept the lock; lock_timeout ended a wait")
    # The server finishes the statement for the dead client, then lets go.
    assert holding.wait(timeout=60) == 0
    _wait(lambda: late in installation.databases(), 10)
    _wait(lambda: locks() == "0", 10)
    print("== the server made the database for the killed psql, then freed the lock")
    # The killed run's own database, dropped and made again by hand.
    installation.sql(f"DROP DATABASE {spare}")
    installation.sql(f"CREATE DATABASE {spare}")
    image = _docker("inspect", "--format", "{{.Image}}", postgres)
    foreign = _docker(
        *("run", "--detach", "--rm", "--network", "none", "--entrypoint", "sleep"),
        *("--name", f"{installation.project}-rehearsal-{run}", image, "600"),
    )
    try:
        cleaned = installation.run(NEW, "rehearse-restore", "--remove-leftovers")
        assert cleaned.returncode == 0
        removed, _, left_alone = cleaned.stdout.partition("Left alone: ")
        assert late in removed and late not in left_alone
        assert by_hand not in removed and by_hand in left_alone
        assert spare not in removed and spare in left_alone
        assert not list(installation.directory.glob("rehearsal-*"))
        assert str(early) in removed and not early.exists()
        assert foreign[:12] in left_alone and foreign[:12] not in removed
        assert len(installation.rehearsing()) == 1
        assert set(installation.databases()) - set(usual) == {by_hand, spare}
        print("== a database made again under the run's name was left alone")
        # The same request once more, as from a psql that had stalled until now.
        stalled = script(create, 60)
        assert stalled.returncode == 3 and "too late to create" in stalled.stderr
        assert set(installation.databases()) - set(usual) == {by_hand, spare}
        print("== a creator after the removal was refused by the server")
        again = installation.run(NEW, "rehearse-restore", *flags)
        assert again.returncode == 2 and "[rehearsal_leftovers]" in again.stderr
        assert by_hand in again.stderr and foreign[:12] in again.stderr
    finally:
        # With the anonymous volume the PostgreSQL image declares.
        _docker("container", "rm", "--force", "--volumes", foreign)
    installation.sql(f"DROP DATABASE {by_hand}")
    installation.sql(f"DROP DATABASE {spare}")
    _wait(lambda: not installation.rehearsing(), 30)
    untouched()
    last = installation.run(NEW, "rehearse-restore", *flags)
    assert last.returncode == 0
    untouched()

    # The older release still reads and operates what it made.
    for operation in ("status", "resume"):
        assert installation.run(old, operation).returncode == 0
    assert installation.databases() == usual
