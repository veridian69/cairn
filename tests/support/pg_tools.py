"""The pinned image's ``pg_dump`` and ``pg_restore``, for tests (plan slice
8, PR 8.0).

The host need not have a PostgreSQL client: the tools run inside the run's
own test server container (``support.postgres``), which is started from
the pinned image and shares the host's network, so they reach the server
on its loopback port as any client would. Nothing is written inside the
container: an archive leaves ``pg_dump`` on stdout and reaches
``pg_restore`` on stdin, and both exit statuses are read.

The Docker client is reached as ``support.postgres`` reaches it: through
the explicit socket, with every ``DOCKER_*`` and ``OTEL_*`` variable
dropped. The role's password goes into the client's environment only,
passed on by name (``-e PGPASSWORD``), never on a command line, and is
scrubbed from any failure this module reports.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from cairn.catalogue import pg_secrets
from cairn.operations import pg_tools
from support.postgres import (
    Docker,
    PostgresLogin,
    Unavailable,
    _docker_environment,
    _first_line,
    find_docker,
    refuse,
    server_for,
)

# A dump or a restore of a test catalogue takes well under a second; the
# bound only stops a stuck tool from holding the run.
_TOOL_TIMEOUT = 120.0


class ToolFailed(AssertionError):
    """A tool did not start, timed out or exited non-zero: its name and,
    for an exit, its status and the first line of its output with the
    password scrubbed. Raised with no context and after the subprocess
    result is dropped."""


@dataclass(frozen=True)
class PgTools:
    docker: Docker
    container: str

    def _run(
        self, tool: str, login: PostgresLogin, arguments: tuple[str, ...], stdin: bytes
    ) -> bytes:
        command = self.docker.command(
            "exec",
            "-i",
            "-e",
            "PGPASSWORD",
            "-e",
            "PGCLIENTENCODING=UTF8",
            self.container,
            tool,
            "--no-password",
            "--host",
            login.host,
            "--port",
            str(login.port),
            "--username",
            login.user,
            "--dbname",
            login.dbname,
            *arguments,
        )
        # A failure is described here and raised below, once the handler and
        # the subprocess result are gone: a spawn failure or a timeout holds
        # the child's environment in its frames, and the raw result holds
        # whatever the child wrote, so neither may travel with the error
        # (``pytest --showlocals`` would print them).
        failure: str | None = None
        output = b""
        try:
            done = subprocess.run(
                command,
                input=stdin,
                capture_output=True,
                env={**_docker_environment(), "PGPASSWORD": login.password},
                timeout=_TOOL_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            failure = f"{tool} timed out after {_TOOL_TIMEOUT:g} s"
        except OSError as error:
            failure = f"{tool} could not be started: {type(error).__name__}"
        else:
            if done.returncode != 0:
                failure = f"{tool} exited {done.returncode}: " + _first_line(
                    done.stderr, scrub=login.password
                )
            output = done.stdout
            del done
        if failure is not None:
            raise ToolFailed(failure)
        return output

    def dump(self, login: PostgresLogin, *arguments: str) -> bytes:
        """A custom-format archive of ``login``'s database, as that role."""
        return self._run("pg_dump", login, ("--format=custom", *arguments), b"")

    def restore(self, login: PostgresLogin, archive: bytes, *arguments: str) -> None:
        """``archive`` loaded into ``login``'s database, as that role."""
        self._run("pg_restore", login, arguments, archive)


def postgres_tools(config: pytest.Config) -> PgTools:
    """The tools in this run's server container. The requesting test must
    carry the ``postgres`` marker; without Docker or the pinned image it
    skips, or fails under ``CAIRN_REQUIRE_POSTGRES=1``."""
    server = server_for(config, "postgres_tools")
    found = find_docker()
    if isinstance(found, Unavailable):
        refuse(found)
    return PgTools(found, server.address.name)


def use_container_runner(
    monkeypatch: pytest.MonkeyPatch,
    docker: Docker,
    container: str,
    work_directory: Path,
) -> None:
    """Run the real pinned runner's tools inside a test container."""

    def in_container(
        argv: list[str],
        *,
        env: dict[str, str],
        stdin: Any,
        pass_fds: tuple[int, ...] = (),
        **kwargs: Any,
    ) -> subprocess.Popen[bytes]:
        command = docker.command(
            "exec", "-i", "--user", f"{os.getuid()}:{os.getgid()}", container
        )
        tool = ["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in env.items()), *argv]
        docker_env = {"PATH": os.defpath}
        if not pass_fds:
            return subprocess.Popen(
                command + tool, stdin=stdin, env=docker_env, **kwargs
            )

        # docker exec cannot inherit the host descriptor. Send the single
        # passfile line before the archive and recreate the anonymous fd.
        [fd] = pass_fds
        tool = [arg.replace(f"/dev/fd/{fd}", "/dev/fd/3") for arg in tool]
        script = """
            umask 077
            passfile=$(mktemp)
            exec 3<>"$passfile"
            rm -- "$passfile"
            IFS= read -r passline
            printf '%s\\n' "$passline" >&3
            exec "$@"
        """
        with (
            open(f"/dev/fd/{fd}", "rb") as passfile,
            tempfile.TemporaryFile(dir=work_directory) as source,
        ):
            shutil.copyfileobj(passfile, source)
            if stdin != subprocess.DEVNULL:
                shutil.copyfileobj(stdin, source)
            source.seek(0)
            return subprocess.Popen(
                command + ["sh", "-euc", script, "sh", *tool],
                stdin=source,
                env=docker_env,
                **kwargs,
            )

    # The adapter runs the target in the container. The local launcher's
    # process lifetime is exercised with real child processes without Docker.
    monkeypatch.setattr(pg_tools, "_tool_argv", lambda argv: argv)
    monkeypatch.setattr(pg_tools, "Popen", in_container)


# --- A directory for store secrets, outside any checkout --------------------------

KILL_PREFIX = "cairn-store-kill-"


@contextmanager
def _locked_directory(path: Path, operation: int = fcntl.LOCK_EX) -> Iterator[None]:
    """``path`` under an ``flock``, which the kernel drops when this process
    ends, however it ends. A link is refused."""
    held = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(held, operation)
        yield
    finally:
        os.close(held)


def remove_abandoned(cache: Path) -> None:
    """Remove the kill directories a killed run left in ``cache``, keys and
    all: this user's, and not one whose lock a running test holds."""
    for found in cache.glob(f"{KILL_PREFIX}*"):
        with (
            suppress(OSError),
            _locked_directory(found, fcntl.LOCK_EX | fcntl.LOCK_NB),
        ):
            if found.lstat().st_uid == os.getuid():
                shutil.rmtree(found)


@contextmanager
def kill_directory(cache: Path) -> Iterator[Path]:
    # The cache's own lock covers the moment between making a directory and
    # locking it, when another worker would take it for an abandoned one.
    with ExitStack() as stack:
        with _locked_directory(cache):
            remove_abandoned(cache)
            made = Path(tempfile.mkdtemp(prefix=KILL_PREFIX, dir=cache))
            stack.enter_context(_locked_directory(made))
            stack.callback(shutil.rmtree, made)
        yield made


@pytest.fixture
def store_secrets_directory() -> Iterator[Path]:
    # Secrets are refused below a .git. A caller can set --basetemp below the
    # checkout, and another program can leave a .git in the shared temporary
    # directory at any moment, so the account's own cache is used where there
    # is one outside any checkout.
    cache = (Path.home() / ".cache").resolve()
    private = os.access(cache, os.W_OK | os.X_OK) and not any(
        os.path.lexists(above / ".git") for above in (cache, *cache.parents)
    )
    with (
        kill_directory(cache)
        if private
        else tempfile.TemporaryDirectory(prefix=KILL_PREFIX)
    ) as path:
        directory = Path(path)
        pg_secrets.check_directory(directory)
        yield directory
