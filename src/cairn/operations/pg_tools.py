"""The PostgreSQL 17 tools used by offline backup and restore.

The caller builds the role login with ``runtime.ownership.build_login``
and passes the control connection's ``info.server_version`` to
``check_versions`` before streaming an archive. The caller owns and closes
the archive descriptor or unbuffered binary stream.

Allowed options:
* Connected dump: ``--format=custom``, ``--snapshot SNAPSHOT``,
  ``-n SCHEMA`` and ``--exclude-table-data=PATTERN``.
* Connected restore: ``--single-transaction``, ``--no-owner``, ``--no-acl``
  and ``--exit-on-error``.
* Offline inspection: one of ``-l``, ``--list``, ``-s`` or ``--schema-only``.
  Schema-only inspection adds ``--file=-`` to send the script to stdout.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Sequence
from contextlib import ExitStack
from fcntl import F_DUPFD_CLOEXEC, fcntl
from io import RawIOBase
from pathlib import Path
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired
from tempfile import TemporaryDirectory, TemporaryFile
from typing import TYPE_CHECKING, BinaryIO, Final, Literal, TextIO

from psycopg import ProgrammingError
from psycopg.conninfo import make_conninfo

from cairn.runtime.config import store_host_literal, validate_store_tls
from cairn.runtime.ownership import LOGIN_CONNECT_TIMEOUT_S

if TYPE_CHECKING:
    from cairn.catalogue.pg_migration import PgLogin

_BIN: Final = Path("/usr/lib/postgresql/17/bin")
_MAJOR: Final = 17
_VERSION_TIMEOUT_S: Final = 5
_PASSFILE_ESCAPES: Final = str.maketrans({"\\": "\\\\", ":": "\\:"})
_EXEC_UNAVAILABLE: Final = 127
# The isolated interpreter runs after the first exec, outside the threaded
# runner's forked Python state. As in Popen, restore signals Python ignores.
_LINUX_EXEC: Final = f"""\
import ctypes
import os
import signal
import sys

PR_SET_PDEATHSIG = 1
prctl = ctypes.CDLL(None).prctl
zero = ctypes.c_ulong(0)
if prctl(PR_SET_PDEATHSIG, ctypes.c_ulong(signal.SIGKILL), zero, zero, zero):
    sys.exit(1)
# The runner may have exited before prctl armed the signal.
if os.getppid() != int(sys.argv[1]):
    sys.exit(1)
for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
    sig = getattr(signal, name, None)
    if sig is not None:
        signal.signal(sig, signal.SIG_DFL)
# Python's startup can add LC_CTYPE to the runner's explicit environment.
os.environ.pop("LC_CTYPE", None)
try:
    os.execv(sys.argv[2], sys.argv[2:])
except (FileNotFoundError, PermissionError):
    sys.exit({_EXEC_UNAVAILABLE})
"""
_RESTORE_OPTIONS: Final = frozenset(
    {"--single-transaction", "--no-owner", "--no-acl", "--exit-on-error"}
)
# The bundled driver has libpq 18. Debian's client pair can link against
# libpq 17, which has no protocol-version, key logging or OAuth options.
# The child gets no environment settings for these features, and the login
# requires SCRAM. Keep every other pin, including the configured TLS name.
_LIBPQ_18_ONLY: Final = frozenset(
    {
        "min_protocol_version",
        "max_protocol_version",
        "sslkeylogfile",
        "oauth_issuer",
        "oauth_client_id",
        "oauth_client_secret",
        "oauth_scope",
    }
)
# Startup options outrank a role or database default. Under a stored
# quote_all_identifiers = on, the server stores a loaded function's
# SET search_path with every name quoted, which moves the definition
# digest; synchronous_commit = on makes the load's commit as durable as
# the owner's own transactions; jit is off as in those. Both tools set
# their own timeouts, lock_timeout and search_path. Cairn's provisioned
# owner lacks the privilege to set session_replication_role.
_SESSION_OPTIONS: Final = (
    "-c quote_all_identifiers=off -c synchronous_commit=on -c jit=off"
)

type Tool = Literal["pg_dump", "pg_restore"]
type ToolCode = Literal[
    "postgres_version_unsupported",
    "tool_archive_stream_invalid",
    "tool_conninfo_invalid",
    "tool_failed",
    "tool_options_invalid",
    "tool_passfile_unavailable",
    "tool_password_invalid",
    "tool_timeout",
    "tool_unavailable",
]


class ToolError(Exception):
    """A closed code, with version numbers only for a version refusal."""

    def __init__(self, code: ToolCode, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def check_versions(server_version_num: int) -> None:
    """Require the server and both executables to report major version 17."""
    dump_major = _tool_major("pg_dump")
    restore_major = _tool_major("pg_restore")
    if (
        server_version_num // 10000 != _MAJOR
        or dump_major != _MAJOR
        or restore_major != _MAJOR
    ):
        raise ToolError(
            "postgres_version_unsupported",
            f"server_version_num={server_version_num}, "
            f"pg_dump={dump_major or 'unknown'}, pg_restore={restore_major or 'unknown'}",
        )


def _tool_major(tool: Tool) -> int | None:
    output = _run(tool, ["--version"], stdout=PIPE, timeout=_VERSION_TIMEOUT_S)
    match = re.fullmatch(
        rb"%s \(PostgreSQL\) ([0-9]{1,3})(?:\.[0-9]+)?(?: [^\r\n]*)?\r?\n?"
        % tool.encode("ascii"),
        output,
    )
    return None if match is None else int(match[1])


def dump(
    login: PgLogin,
    archive: BinaryIO | int,
    *,
    options: Sequence[str] = (),
    timeout: float | None = None,
) -> None:
    """Stream a UTF-8 dump to ``archive``."""
    options = tuple(options)
    _check_dump_options(options)
    _check_archive_stream(archive)
    _run_with_login(
        "pg_dump", login, ["--encoding=UTF8", *options], stdout=archive, timeout=timeout
    )


def restore(
    archive: BinaryIO | int,
    *,
    login: PgLogin | None = None,
    stdout: BinaryIO | None = None,
    options: Sequence[str] = (),
    timeout: float | None = None,
) -> bytes | None:
    """Read an archive from stdin. Offline, the output is returned as bytes,
    or written to ``stdout`` when one is given, in which case None is
    returned."""
    options = tuple(options)
    schema_only = options in {("-s",), ("--schema-only",)}
    allowed = (
        schema_only or options in {("-l",), ("--list",)}
        if login is None
        else _RESTORE_OPTIONS.issuperset(options)
    )
    if not allowed:
        raise ToolError("tool_options_invalid")
    _check_archive_stream(archive)
    if login is None:
        args = (*options, "--file=-") if schema_only else options
        output = _run(
            "pg_restore",
            args,
            stdin=archive,
            stdout=PIPE if stdout is None else stdout,
            timeout=timeout,
        )
        return output if stdout is None else None
    _run_with_login(
        "pg_restore",
        login,
        options,
        stdin=archive,
        stdout=DEVNULL if stdout is None else stdout,
        timeout=timeout,
    )
    return None


def _check_dump_options(options: Sequence[str]) -> None:
    arguments = iter(options)
    for option in arguments:
        if option == "--format=custom":
            continue
        if option in {"--snapshot", "-n"}:
            value = next(arguments, "")
        elif option.startswith("--exclude-table-data="):
            value = option.removeprefix("--exclude-table-data=")
        else:
            raise ToolError("tool_options_invalid")
        if not value or value.startswith("-") or "\x00" in value:
            raise ToolError("tool_options_invalid")


def _check_archive_stream(archive: BinaryIO | int) -> None:
    if isinstance(archive, RawIOBase):
        return
    if type(archive) is int and archive >= 0:
        try:
            os.fstat(archive)
        except (OSError, OverflowError):
            pass
        else:
            return
    raise ToolError("tool_archive_stream_invalid")


def _run_with_login(
    tool: Tool,
    login: PgLogin,
    options: Sequence[str],
    *,
    stdin: BinaryIO | int = DEVNULL,
    stdout: BinaryIO | int = DEVNULL,
    timeout: float | None,
) -> None:
    code: ToolCode | None = None
    invoked = False
    try:
        # TemporaryFile uses O_TMPFILE or unlinks the file before returning.
        with (
            TemporaryDirectory(
                prefix="cairn-pg-", ignore_cleanup_errors=True
            ) as directory,
            TemporaryFile(
                mode="w+", encoding="utf-8", newline="\n", dir=directory
            ) as passfile,
            ExitStack() as descriptors,
        ):
            fd = passfile.fileno()
            os.fchmod(fd, 0o600)
            code = _write_passfile(passfile, login)
            if code is None:
                if fd < 3:
                    fd = fcntl(fd, F_DUPFD_CLOEXEC, 3)
                    descriptors.callback(os.close, fd)
                    passfile.close()
                # On Linux /dev/fd resolves to the inherited regular file.
                # libpq's stat sees that file's 0600 mode even after unlink.
                conninfo = _conninfo(login, f"/dev/fd/{fd}")
                invoked = True
                _run(
                    tool,
                    ["--no-password", "--dbname", conninfo, *options],
                    stdin=stdin,
                    stdout=stdout,
                    timeout=timeout,
                    pass_fds=(fd,),
                )
    except OSError:
        # Cleanup can fail after the child has already reached the database.
        code = "tool_failed" if invoked else "tool_passfile_unavailable"
    if code is not None:
        raise ToolError(code)


def check_password(login: PgLogin) -> None:
    """Refuse a login whose password cannot be carried in a passfile."""
    if _invalid_password(login.password.reveal()):
        raise ToolError("tool_password_invalid")


def _invalid_password(password: str) -> bool:
    return "\n" in password or "\r" in password or "\x00" in password


def _write_passfile(file: TextIO, login: PgLogin) -> ToolCode | None:
    password = ""
    try:
        password = login.password.reveal()
        if _invalid_password(password):
            return "tool_password_invalid"
        prefix = ":".join(
            field.translate(_PASSFILE_ESCAPES)
            for field in (login.host, str(login.port), login.dbname, login.user)
        )
        file.write(prefix + ":")
        file.write(password.translate(_PASSFILE_ESCAPES))
        file.write("\n")
        file.seek(0)
    except (OSError, ValueError):
        return "tool_passfile_unavailable"
    finally:
        del password
    return None


def _conninfo(login: PgLogin, passfile: str) -> str:
    parameters = {
        key: value for key, value in login.parameters if key not in _LIBPQ_18_ONLY
    }
    hostaddr = parameters.get("hostaddr", "")
    if store_host_literal(hostaddr) is None or (
        parameters.get("require_auth") != "scram-sha-256"
        or parameters.get("gssencmode") != "disable"
        or "sslmode" not in parameters
        or "sslrootcert" not in parameters
    ):
        raise ToolError("tool_conninfo_invalid")
    parameters["passfile"] = passfile
    parameters["options"] = _SESSION_OPTIONS
    try:
        sslmode, sslrootcert = parameters["sslmode"], parameters["sslrootcert"]
        validate_store_tls(login.host, sslmode, sslrootcert)
        validate_store_tls(hostaddr, sslmode, sslrootcert)
        return make_conninfo(
            **parameters,
            host=login.host,
            port=str(login.port),
            dbname=login.dbname,
            user=login.user,
        )
    except (ProgrammingError, ValueError):
        pass
    raise ToolError("tool_conninfo_invalid")


def _tool_argv(argv: list[str]) -> list[str]:
    if sys.platform == "linux":
        return [sys.executable, "-I", "-S", "-c", _LINUX_EXEC, str(os.getpid()), *argv]
    return argv


def _run(
    tool: Tool,
    options: Sequence[str],
    *,
    stdin: BinaryIO | int = DEVNULL,
    stdout: BinaryIO | int = DEVNULL,
    timeout: float | None,
    pass_fds: tuple[int, ...] = (),
) -> bytes:
    try:
        with Popen(
            _tool_argv([str(_BIN / tool), *options]),
            stdin=stdin,
            stdout=stdout,
            stderr=DEVNULL,
            env={
                "PATH": os.defpath,
                "PGCLIENTENCODING": "UTF8",
                "PGCONNECT_TIMEOUT": str(LOGIN_CONNECT_TIMEOUT_S),
            },
            pass_fds=pass_fds,
        ) as child:
            try:
                output, _ = child.communicate(timeout=timeout)
            except BaseException:
                child.kill()
                child.wait()
                raise
        if child.returncode == 0:
            return output if output is not None else b""
        code: ToolCode = (
            "tool_unavailable"
            if sys.platform == "linux" and child.returncode == _EXEC_UNAVAILABLE
            else "tool_failed"
        )
    except (FileNotFoundError, PermissionError):
        code = "tool_unavailable"
    except TimeoutExpired:
        code = "tool_timeout"
    except (OSError, ValueError):
        code = "tool_failed"
    raise ToolError(code)
