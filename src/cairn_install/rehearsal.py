"""Rehearse a restore: load a bundle into a spare database with this release.

The installation keeps serving. Its lock is held throughout, and its record,
its `cairn` database and its secrets are only read.

The spare database, the one-off container and a private directory carry the
same 16 random digits, but a name proves nothing. The directory is made first and
removed last, and holds what this command knows it made:

- `run`: the digits, written before anything else and deleted last. Without it the
  directory is not this command's, whatever its name and its files are called;
- `database`: before CREATE DATABASE is sent, the time after which the server refuses
  it; once it has answered, the database's OID. Removed when the server refuses to
  make it, or has shown that it is gone or, by its OID, is another;
- `container.tried`: written before the restore's container is asked for, with a
  random token that the container gets as a label;
- `container.lock`: locked as long as the Docker client that asks for it lives;
- `container.cid`: the container's ID, written by Docker.

Only what these show is ever removed; anything else with such a name is only named.
A database that somebody made again under the name has another OID. Without an OID its
time decides, but only for dropping it: one made at another time may still be the
run's, so its record is kept. In the directory only the entries of _ENTRIES are deleted.

What cannot be examined is unknown, and never missing: then nothing that depends on it
is removed, and the answer says what may be left. The same goes for a record that has
gone since this process wrote or read it. So the run's files are looked at only with
_stat, _names and _read, which tell a missing file from any other failure.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from .bootstrap import document
from .core import (
    MAX_OUTPUT,
    InstallError,
    _fsync_directory,
    atomic_write,
    defer_spawn_signals,
    open_context,
    read_owned,
)
from .restore import (
    ARCHIVE,
    GONE,
    archive_matches,
    installer_command,
    read_bundle,
    refuse_bundle_in_state_root,
    select_realm,
)

if TYPE_CHECKING:
    from .docker import Backend

_GUIDE = '"Rehearse the restore" in docs/operations/postgres-store.md'
_RUN = re.compile(r"[0-9a-f]{16}")
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_OWNER = "run"
_IMAGE_FILE = "image.id"
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_MARKER = "database"
_TRIED = "container.tried"
_ID_FILE = "container.cid"
_LOCK = "container.lock"
_STAGING = "staging"
# All that a run writes in its directory, with what atomic_write leaves if it is killed.
_ENTRIES = re.compile(
    r"run|image\.id|staging|manifest\.json|config\.yaml|database"
    r"|container\.(tried|lock|cid)|\.write-[a-z0-9_]{8}"
)
# What restore, and the PostgreSQL tools it runs, make in staging.
_STAGED = re.compile(r"cairn-(restore|pg)-[a-z0-9_]{8}")
_RECORD = re.compile(r"(deadline|oid) ([0-9]{1,12})")
_TOKEN = re.compile(r"[0-9a-f]{32}")
_LABEL = "cairn.rehearsal.token"
_DATABASE_LINE = re.compile(r"^  database: cairn$", re.MULTILINE)
# Arguments: database, statements, seconds. As a script, for psql's \if and because
# CREATE DATABASE cannot share a -c with another statement. Docker leaves psql at
# work in the container when its client is cut off, so its time ends in there too.
# Without --foreground, timeout kills itself as well. The killed psql then falls to
# process 1, the server, which takes it for a crashed backend and restarts them all.
_ADMIN_SHELL = (
    "printf '%s\\n' \"$2\" | "
    'PGPASSWORD="$(cat /run/secrets/postgres_password)" '
    'timeout --foreground -s KILL "$3" psql -X -q -A -t -v ON_ERROR_STOP=1 -U postgres '
    '-d "$1" -f -'
)
# Dropping a database can wait for a checkpoint of all that a restore wrote; the
# restore itself has the hour install --restore-from gives it.
_SQL_SECONDS = 600
_RESTORE_SECONDS = 3600
# How long Docker may take to end the restore's container.
_REMOVAL_SECONDS = 60
_DROP_TRIES = 3
# The limit in the container ends before the one on its Docker client.
_CLIENT_MARGIN = 10
# The server refuses a CREATE DATABASE that it gets later than this.
_CREATE_SECONDS = 120
# How far past that time the removal wants the server's clock to be.
_DEADLINE_MARGIN = 10
# How long the removal of an unanswered one waits for both that time and the server.
# Each command in it gets what is left of this, but never less than _SHORT_SECONDS,
# which has room for the wait for the lock and for _CLIENT_MARGIN.
_SETTLE_SECONDS = 300
_SHORT_SECONDS = 20
_LOCK_SECONDS = 5
# The daemon can still be making a container when its client is cut off. Without an
# ID, only this many empty listings, a second apart, mean that there is none.
_EMPTY_LISTINGS = 5
# How far a file's time may be from the server's clock, which runs beside it.
_CLOCK_SLACK = 5
# An archive is compressed, and nothing in a bundle says how large the database was.
_EXPANSION = 5
# What the restore's container leaves of the host's available memory, for the server's
# part of the work and everything else, and the least that it needs itself.
_MEMORY_MARGIN = 512 * 1024**2
_MEMORY_LEAST = 1024**3
# The rehearsal image, about 500 MB, and what its build adds to Docker's cache.
_IMAGE_ALLOWANCE = 1024**3
# What psql prints for a statement that the server itself refused.
_SERVER_ERROR = re.compile(r"^psql:<stdin>:\d+: ERROR: ", re.MULTILINE)

# Restore's codes that only the bundle, or this release's judgement of it, can cause.
# With any other, the restore may have stopped for a reason outside the bundle.
_VERDICTS = frozenset(
    {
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
)
# Refusals whose messages do not say themselves that there is no verdict.
_PLAIN = frozenset(
    {
        "installation_failed",
        "insufficient_memory",
        "insufficient_space",
        "memory_unknown",
        "postgres_not_running",
        "rehearsal_failed",
        "space_unknown",
        "unexpected_database",
    }
)
# Codes that the bundle can cause as well as the server or the host.
_EITHER = frozenset(
    {
        "data_unavailable",
        "internal_error",
        "load_failed",
        "load_outcome_unknown",
        "post_load_failed",
        "tool_failed",
        "tool_timeout",
    }
)
# Every answer but an acceptance says it: the next step is otherwise a blitz.
_KEEP = "Keep the installation."
_CORRECT = {
    "credentials_unavailable": "Check the files in {directory}/instance/postgres/secrets.",
    "stage_failed": "Check the free space and the permissions of {directory}.",
}
_CORRECT_SERVER = (
    "Check that PostgreSQL runs and what its log says, and that it and the host have "
    "free disk space and memory."
)

_CREATE = """\
CREATE DATABASE {database} TEMPLATE template0 ENCODING 'UTF8'
    LOCALE_PROVIDER libc LC_COLLATE 'C' LC_CTYPE 'C';"""
# An unanswered CREATE DATABASE and its removal read the same clock under the same
# lock. Once the removal has seen the deadline pass there, a creator that gets the
# lock later refuses; one that passed its check keeps the lock, even if its psql is
# killed, until the server has finished the statement. This assumes only that the
# server's clock is not then set back by _DEADLINE_MARGIN or more. An error after the
# CREATE must not look like a refusal of it, so there it only costs the answer.
_DEADLINE = f"""\
SELECT (extract(epoch FROM pg_catalog.clock_timestamp()) + {_CREATE_SECONDS})::bigint;"""
_ADVISORY_LOCK = """\
SELECT pg_catalog.pg_advisory_lock(('x' || '{run}')::bit(64)::bigint);"""
_CREATE_IN_TIME = f"""\
{_ADVISORY_LOCK}
SELECT extract(epoch FROM pg_catalog.clock_timestamp()) < {{deadline}} AS ok \\gset
\\if :ok
{_CREATE}
\\set ON_ERROR_STOP 0
SELECT d.oid FROM pg_catalog.pg_database d WHERE d.datname = '{{database}}';
\\else
DO $$BEGIN RAISE EXCEPTION 'too late to create this database'; END$$;
\\endif"""
_DROP_AFTER = f"""\
SET lock_timeout = '{_LOCK_SECONDS}s';
{_ADVISORY_LOCK}
RESET lock_timeout;
SELECT extract(epoch FROM pg_catalog.clock_timestamp())
       >= {{deadline}} + {_DEADLINE_MARGIN} AS passed \\gset
\\if :passed
{{drop}}
\\else
\\echo early
\\endif"""
_GRANT = """\
BEGIN;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE EXTENSION vector WITH SCHEMA public VERSION '0.8.7';
GRANT USAGE ON SCHEMA public TO cairn_owner, cairn_app, cairn_backup;
REVOKE ALL ON DATABASE {database} FROM PUBLIC;
GRANT CONNECT, CREATE ON DATABASE {database} TO cairn_owner;
GRANT CONNECT ON DATABASE {database} TO cairn_app, cairn_backup;
COMMIT;"""
_MADE = (
    "(pg_catalog.pg_stat_file('base/' || d.oid || '/PG_VERSION', true)).modification"
)
_SPARES = f"""\
SELECT d.datname, d.oid, extract(epoch FROM {_MADE})::bigint,
       {_MADE}
  FROM pg_catalog.pg_database d
 WHERE d.datname ~ '^cairn_rehearsal_[0-9a-f]{{16}}$' ORDER BY d.datname;"""
# Between the look and the DROP nothing keeps somebody else from making the database
# again: that takes no lock of ours, and DROP DATABASE cannot run in a transaction.
_DROP = """\
SELECT NOT EXISTS (
    SELECT FROM pg_catalog.pg_database d
     WHERE d.datname = '{database}' AND ({ours}) IS NOT TRUE
) AS ours \\gset
\\if :ours
DROP DATABASE IF EXISTS {database}{force};
\\echo dropped
\\else
\\echo other
\\endif"""


@dataclass
class _Run:
    """What a run recorded: as read from its directory, or as this process wrote it."""

    path: Path
    owner: bool = False
    # Its OID, or only a deadline for it.
    database: tuple[str, int] | None = None
    token: str | None = None
    identifier: str | None = None


class _Directories(NamedTuple):
    """What has the name of a run's directory, by its digits: those with their record,
    the empty ones, and with the reason those that could not be examined; and others."""

    known: dict[str, _Run]
    empty: dict[str, Path]
    unknown: dict[str, str]
    foreign: list[Path]


class _Spare(NamedTuple):
    """A spare database on the server; time and made are when it was made."""

    oid: int
    time: int | None
    made: str


def _within(until: float | None, seconds: int) -> int:
    """The time limit of a command that starts now and belongs to a longer wait."""
    if until is None:
        return seconds
    return max(_SHORT_SECONDS, min(seconds, int(until - time.monotonic())))


def _postgres(backend: Backend, until: float | None = None) -> str:
    """The running PostgreSQL container, if it is the one the record describes.

    Asked again before every step that touches it."""
    found = backend._ids(
        "container",
        [
            "--filter",
            f"label=com.docker.compose.project={backend.project}",
            "--filter",
            "label=com.docker.compose.service=postgres",
        ],
        extra=["--no-trunc"],
        timeout=_within(until, 120),
    )
    if len(found) != 1:
        raise InstallError(
            f"The PostgreSQL container of {backend.ctx.name} is not running; the "
            "rehearsal needs it",
            "postgres_not_running",
        )
    labels = backend._inspect_labels("container", found[0], timeout=_within(until, 120))
    backend._require_owned(labels, "Docker container", found[0])
    return found[0]


def _sql(
    backend: Backend,
    database: str,
    query: str,
    *,
    timeout: int = _SQL_SECONDS,
    until: float | None = None,
) -> list[str]:
    container = _postgres(backend, until)
    timeout = _within(until, timeout)
    return backend._command(
        ["docker", "exec", container, "sh", "-c", _ADMIN_SHELL, "sh", database, query]
        + [str(timeout - _CLIENT_MARGIN)],
        timeout=timeout,
    ).splitlines()


def _stat(path: Path) -> os.stat_result | None:
    """The entry itself, not what a symlink points to; None only if there is none.

    Path.is_file and its kin can answer False for any failure."""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise InstallError(f"{path} cannot be examined ({error.strerror})") from error


def _names(directory: Path) -> list[str]:
    """Path.glob would leave out what it cannot list."""
    try:
        return sorted(os.listdir(directory))
    except OSError as error:
        raise InstallError(
            f"{directory} cannot be listed ({error.strerror})"
        ) from error


def _read(path: Path) -> str | None:
    """A record; None only if there is none. read_owned makes a missing directory."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise InstallError(f"{path} is not a file of this user")
            return stream.read(4096).decode("ascii", errors="replace")
    except FileNotFoundError:
        return None
    except OSError as error:
        raise InstallError(f"{path} cannot be read ({error.strerror})") from error


def _forget(marker: Path) -> None:
    marker.unlink(missing_ok=True)
    _fsync_directory(marker.parent)


def _create(backend: Backend, made: _Run, run: str) -> None:
    """Create the run's database and record which one it is."""
    marker = made.path / _MARKER
    try:
        [answer] = _sql(backend, "postgres", _DEADLINE)
        deadline = int(answer)
    except ValueError as error:
        raise InstallError("Could not read the PostgreSQL server's clock") from error
    atomic_write(marker, f"deadline {deadline}".encode())
    made.database = "deadline", deadline
    try:
        answers = _sql(
            backend,
            "postgres",
            _CREATE_IN_TIME.format(
                run=run, database=f"cairn_rehearsal_{run}", deadline=deadline
            ),
            timeout=_CREATE_SECONDS + _CLIENT_MARGIN,
        )
    except InstallError as error:
        # Any other failure, a psql that was killed too, leaves the outcome open.
        if _SERVER_ERROR.search(error.stderr):
            _forget(marker)
            made.database = None
        raise
    try:
        # The lock's own answer, an empty line, comes first.
        [answer] = answers[-1:]
        oid = int(answer)
    except ValueError as error:
        raise InstallError(
            "PostgreSQL did not say which database it created"
        ) from error
    # Answered: there is nothing to wait for before the database is dropped.
    made.database = "oid", oid
    atomic_write(marker, f"oid {oid}".encode())


def _record(directory: Path) -> tuple[str, int] | None:
    """What the run knows of its database: its OID, or only a time for it."""
    marker = directory / _MARKER
    value = _read(marker)
    if value is None:
        return None
    found = _RECORD.fullmatch(value)
    if found is None:
        raise InstallError(f"{marker} is damaged")
    return found[1], int(found[2])


def _window(deadline: int) -> tuple[int, int]:
    """When a CREATE DATABASE with this deadline can have made its database."""
    return (
        deadline - _CREATE_SECONDS - _CLOCK_SLACK,
        deadline + _DEADLINE_MARGIN + _CLOCK_SLACK,
    )


def _is_recorded(spare: _Spare, record: tuple[str, int] | None) -> bool | None:
    """Whether the run made this database; None if that cannot be shown.

    _DROP asks the same before it drops one."""
    if record is None:
        return False
    kind, number = record
    if kind == "oid":
        return spare.oid == number
    earliest, latest = _window(number)
    if spare.time is not None and earliest <= spare.time <= latest:
        return True
    return None


_UNPROVEN = (
    "it was not made in the minutes in which this run asked for it, but a slow or "
    "restarted server can cause that, so it cannot be shown whether this run made it, "
    "and only somebody who knows that nobody needs it can drop it"
)


def _database_entry(run: str, why: str) -> str:
    """A database that is or may be left. Every message about one uses this, so that
    none lacks the way to remove it by hand."""
    name = f"cairn_rehearsal_{run}"
    return f"database {name} ({why}; DROP DATABASE {name};)"


def _container_entry(name: str, why: str, identifier: str = "") -> str:
    """As _database_entry, for a container; by its ID, if that is known."""
    return f"container {name} ({why}; docker rm --force {identifier[:12] or name})"


def _directory_entry(path: Path, why: str) -> str:
    """A directory that is kept because a record in it could not be understood."""
    return (
        f"directory {path} ({why}. Correct that and repeat. If it cannot be corrected, "
        "as with a damaged record, remove the database and the container named with it "
        f"by hand, if they are there, and then the directory: rm -r "
        f"{shlex.quote(str(path))})"
    )


def _mib(size: int) -> str:
    return f"{size / 1024**2:,.0f} MiB"


def _changed(bundle: Path) -> InstallError:
    return InstallError(
        f"The manifest or the archive of {bundle} is missing or changed since it was "
        "checked. The bundle was not judged. Put the checked bundle back and repeat "
        "this command.",
        "bundle_changed",
    )


def _unreadable(path: Path, error: OSError) -> InstallError:
    return InstallError(
        f"{path} cannot be read ({error.strerror}). The bundle was not judged. Correct "
        "the permissions or the storage, and repeat this command with the same bundle.",
        "bundle_unreadable",
    )


def _read_manifest(bundle: Path) -> bytes:
    """What is at the manifest's path; nothing, if there is no such file."""
    path = bundle / "manifest.json"
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            return stream.read(MAX_OUTPUT + 1)
    except OSError as error:
        if error.errno in GONE:
            return b""
        raise _unreadable(path, error) from error


def _manifest(recorded: dict[str, Any]) -> bytes:
    """The bytes of the manifest read at the start, if the bundle still has it."""
    bundle = Path(recorded["bundle"])
    raw = _read_manifest(bundle)
    if hashlib.sha256(raw).hexdigest() != recorded["manifest_sha256"]:
        raise _changed(bundle)
    return raw


def _archive_matches(bundle: Path, manifest: bytes) -> bool:
    try:
        return archive_matches(bundle, manifest)
    except OSError as error:
        raise _unreadable(bundle / ARCHIVE, error) from error


def _confirm_judged(recorded: dict[str, Any], refused: str | None = None) -> None:
    """Refuse a verdict about a bundle that is no longer at its path.

    refused is the code of a refusal; without one, the release accepted it."""
    bundle = Path(recorded["bundle"])
    try:
        if _archive_matches(bundle, _manifest(recorded)):
            return
        found = "now holds something else, which was not judged"
    except InstallError as error:
        found = "now holds something else, which was not judged"
        if error.code == "bundle_unreadable":
            found = "can no longer be read"
    if refused:
        raise InstallError(
            f"This release refused the bundle as it was at the start ({refused}), but "
            f"{bundle} {found}, so that verdict does not cover it. {_KEEP} {_GUIDE} "
            f"says what {refused} means. To have what is there now judged, see that it "
            "can be read, and repeat this command.",
            "bundle_changed",
        )
    raise InstallError(
        f"This release accepted the bundle as it was at the start, but {bundle} {found}, "
        "so that verdict does not cover it. Put the checked bundle back, or see that "
        "it can be read, and repeat this command.",
        "bundle_changed",
    )


def _available_memory() -> int:
    """What the host can give without swapping, by its kernel's own estimate."""
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    raise InstallError(
        "Could not read how much memory the host has available", "memory_unknown"
    )


def _memory_limit() -> int:
    """The limit for the restore's container, so that it is what ends when memory
    does, and not the installation."""
    available = _available_memory()
    limit = available - _MEMORY_MARGIN
    if limit < _MEMORY_LEAST:
        raise InstallError(
            f"The host has {_mib(available)} of memory available, and the rehearsal "
            f"needs {_mib(_MEMORY_LEAST + _MEMORY_MARGIN)}. No spare database was made.",
            "insufficient_memory",
        )
    return limit


def _note_missing_limits(backend: Backend) -> None:
    """Docker only warns when it ignores a limit, and the warning is easily missed."""
    answer = backend._command(
        ["docker", "info", "--format", "{{.MemoryLimit}} {{.SwapLimit}}"]
    ).split()
    if answer[:1] != ["true"]:
        backend.ctx.note(
            "  Docker cannot limit the memory of a container on this host. If the "
            "restore needs more than there is, the kernel may end something else, the "
            "installation too."
        )
    elif answer[1:] != ["true"]:
        backend.ctx.note(
            "  Docker cannot limit the swap of a container on this host. The restore's "
            "memory is limited, but it may use swap beyond that and slow the host down."
        )


def _needed_space(database: int, archive: int, *, building: bool) -> int:
    """How much PostgreSQL's filesystem needs free. The runbook has an example."""
    needed = 3 * max(database, _EXPANSION * archive) + 2 * archive
    return needed + _IMAGE_ALLOWANCE if building else needed


def _check_space(backend: Backend, manifest: bytes, *, building: bool) -> None:
    """Refuse rather than fill a disk, which would stop the installation too.

    Docker's storage, the staged copy of the archive and PostgreSQL's data may
    share one filesystem, and from here nobody can tell, so PostgreSQL's free
    space must hold them all: a second copy of the data and the log written
    while it loads, the archive and, before the build, the image. The bundle may
    hold more than today's database. Its size is not in the bundle, so a multiple of
    the compressed archive stands for it, which a larger one can still exceed.

    The archive's size is the manifest's: the caller has compared the two.
    """
    archive = json.loads(manifest)["members"][0]["bytes"]
    size = _sql(backend, "postgres", "SELECT pg_catalog.pg_database_size('cairn');")
    listing = backend._command(
        ["docker", "exec", _postgres(backend), "sh", "-c", 'df -Pk "$PGDATA"']
    ).splitlines()
    try:
        database = int(size[0])
        free = int(listing[-1].split()[-3]) * 1024
    except (IndexError, ValueError) as error:
        raise InstallError(
            "Could not read the database's size or PostgreSQL's free space",
            "space_unknown",
        ) from error
    needed = _needed_space(database, archive, building=building)
    backend.ctx.note(
        f"  Database: {_mib(database)}; archive: {_mib(archive)}; free for "
        f"PostgreSQL: {_mib(free)}, needed: {_mib(needed)}"
    )
    if free < needed:
        raise InstallError(
            f"PostgreSQL has {_mib(free)} free, and the rehearsal needs "
            f"{_mib(needed)}. No spare database was made.",
            "insufficient_space",
        )
    if shutil.disk_usage(backend.ctx.directory).free < 2 * archive:
        raise InstallError(
            f"{backend.ctx.directory} needs {_mib(2 * archive)} free, twice the size "
            "of the bundle's archive. No spare database was made.",
            "insufficient_space",
        )


def _is_own(directory: Path, run: str) -> bool:
    """Whether the directory holds the record that a run writes first."""
    return _read(directory / _OWNER) == run


def _directories(backend: Backend) -> _Directories:
    """What earlier runs left. An empty directory was a run's that was killed right
    before its record or after all the rest, or anybody's: rmdir loses nothing."""
    found = _Directories({}, {}, {}, [])
    for name in _names(backend.ctx.directory):
        run = name.removeprefix("rehearsal-")
        if name == run or not _RUN.fullmatch(run):
            continue
        path = backend.ctx.directory / name
        try:
            info = _stat(path)
            if info is None:
                raise InstallError(f"{path} has just gone")
            if not stat.S_ISDIR(info.st_mode):
                found.foreign.append(path)
            elif _is_own(path, run):
                found.known[run] = _Run(
                    path, True, _record(path), _token(path), _container_id(path)
                )
            elif _names(path):
                found.foreign.append(path)
            else:
                found.empty[run] = path
        except InstallError as error:
            found.unknown[run] = str(error)
    return found


def _may_be_left(backend: Backend, run: str, made: _Run | None) -> list[str]:
    """What nobody can show to be gone, by hand. made is None if nothing is known."""
    left = []
    if made is None or made.database:
        left.append(_database_entry(run, "if it was made"))
    if made is None or made.token:
        name = f"{backend.project}-rehearsal-{run}"
        left.append(_container_entry(name, "if it was made"))
    return left


def _unexamined(backend: Backend, directories: _Directories) -> list[str]:
    left = []
    for run, why in directories.unknown.items():
        path = backend.ctx.directory / f"rehearsal-{run}"
        left += [_directory_entry(path, why), *_may_be_left(backend, run, None)]
    return left


def _databases(backend: Backend) -> dict[str, _Spare]:
    """The spare databases on the server, by their digits."""
    found = {}
    try:
        for row in _sql(backend, "postgres", _SPARES):
            name, oid, made_at, made = row.split("|")
            run = name.removeprefix("cairn_rehearsal_")
            if not _RUN.fullmatch(run):
                raise ValueError(run)
            found[run] = _Spare(int(oid), int(made_at) if made_at else None, made)
    except ValueError as error:
        raise InstallError("Could not read the list of spare databases") from error
    return found


def _container_id(directory: Path) -> str | None:
    """The ID Docker gave the run's container; an empty file holds none."""
    value = (_read(directory / _ID_FILE) or "").strip()
    return value if _CONTAINER_ID.fullmatch(value) else None


def _token(directory: Path) -> str | None:
    """The label of the run's container, if it was asked for."""
    tried = directory / _TRIED
    token = _read(tried)
    if token is not None and not _TOKEN.fullmatch(token):
        raise InstallError(f"{tried} is damaged")
    return token


def _containers(backend: Backend, only: str) -> dict[str, str]:
    """Containers by ID, with their names, running or not."""
    listing = backend._command(
        ["docker", "container", "ls", "--all", "--no-trunc"]
        + ["--format", "{{.ID}} {{.Names}}", "--filter", only]
    )
    rows = [line.partition(" ") for line in listing.splitlines() if line]
    if not all(_CONTAINER_ID.fullmatch(identifier) for identifier, _, _ in rows):
        raise InstallError("Could not read the list of containers")
    return {identifier: name for identifier, _, name in rows}


def _run_containers(
    backend: Backend, token: str, identifier: str | None
) -> dict[str, str]:
    """The containers a run made: those with its token, and the one it has the ID of."""
    found = _containers(backend, f"label={_LABEL}={token}")
    if identifier:
        found |= _containers(backend, f"id={identifier}")
    return found


def _all_containers(
    backend: Backend, directories: _Directories
) -> tuple[dict[str, str], dict[str, str]]:
    """The containers this command recorded, and others with such a name.

    Those of a directory that could not be examined are neither."""
    recorded: dict[str, str] = {}
    for made in directories.known.values():
        if made.token:
            recorded |= _run_containers(backend, made.token, made.identifier)
    named = _containers(backend, f"name=^/{backend.project}-rehearsal-[0-9a-f]{{16}}$")
    others = {
        key: name
        for key, name in named.items()
        if key not in recorded and name.rpartition("-")[2] not in directories.unknown
    }
    return recorded, others


def _sorted_out(
    directories: _Directories,
    databases: dict[str, _Spare] | None,
    containers: tuple[dict[str, str], dict[str, str]],
) -> tuple[list[str], list[str]]:
    """What is recorded as this command's, and what is not and how to remove it.

    databases is None if the server could not be asked. _unexamined has the rest."""
    known = directories.known
    unproven = {
        run
        for run, spare in (databases or {}).items()
        if run in known and _is_recorded(spare, known[run].database) is None
    }
    ours = [
        f"directory {made.path}" for run, made in known.items() if run not in unproven
    ]
    ours += [f"directory {path}" for path in directories.empty.values()]
    recorded, unknown = containers
    ours += [_container_entry(name, "recorded", key) for key, name in recorded.items()]
    others = [
        _container_entry(name, "not recorded", key) for key, name in unknown.items()
    ]
    others += [
        f"directory {path} (it does not hold this command's record)"
        for path in directories.foreign
    ]
    others += [
        f"directory {known[run].path} (kept as long as that database is there)"
        for run in unproven
    ]
    if databases is None:
        ours += [
            _database_entry(run, "if it was made")
            for run, made in known.items()
            if made.database
        ]
        databases = {}
    for run, spare in databases.items():
        made_at = f"made {spare.made}"
        if run in directories.unknown:
            continue
        if run in unproven:
            others.append(_database_entry(run, f"{made_at}; {_UNPROVEN}"))
        elif run in known and _is_recorded(spare, known[run].database):
            ours.append(_database_entry(run, made_at))
        else:
            others.append(_database_entry(run, made_at))
    return ours, others


def _by_hand(others: list[str]) -> str:
    return (
        f"{'; '.join(others)}. Nothing shows that this command made it; it can be from "
        "a rehearsal by hand, such as one with the commands of the v3.5.0 guide. "
        f"Remove it only if it is yours and nobody uses it: {_GUIDE} shows how"
    )


def _refuse_leftovers(backend: Backend, remedy: str) -> None:
    directories = _directories(backend)
    ours, others = _sorted_out(
        directories, _databases(backend), _all_containers(backend, directories)
    )
    unknown = _unexamined(backend, directories)
    if not ours and not others and not unknown:
        return
    parts = ["There is something of an earlier rehearsal. Nothing was changed."]
    if ours:
        parts.append(f"{remedy} removes: {'; '.join(ours)}.")
    if others:
        parts.append(f"It does not remove: {_by_hand(others)}.")
    if unknown:
        parts.append(
            f"Nobody can tell what these are: {'; '.join(unknown)}. To repeat, run "
            f"{remedy}."
        )
    raise InstallError(
        f"{' '.join(parts)} Then repeat this command.", "rehearsal_leftovers"
    )


def remove_leftovers(backend: Backend, remedy: str) -> dict[str, Any]:
    """Remove what killed runs left. The lock is held, so none is at work."""
    try:
        directories = _directories(backend)
    except InstallError as error:
        raise InstallError(
            f"{error}. Nothing was removed, and nobody can tell what is left. Correct "
            f"that, then repeat {remedy}",
            "cleanup_failed",
        ) from error
    databases: dict[str, _Spare] | None = None
    containers: tuple[dict[str, str], dict[str, str]] = ({}, {})
    unknown = []
    try:
        containers = _all_containers(backend, directories)
    except (InstallError, OSError) as error:
        unknown.append(f"The containers could not be checked ({error}).")
    try:
        databases = _databases(backend)
    except (InstallError, OSError) as error:
        unknown.append(f"The databases could not be checked ({error}).")
    ours, others = _sorted_out(directories, databases, containers)
    unexamined = _unexamined(backend, directories)
    if unknown:
        known = "; ".join([*ours, *unexamined, *others]) or "nothing"
        raise InstallError(
            f"{' '.join(unknown)} Nothing was removed. Known to be left: {known}. "
            f"With PostgreSQL running, repeat {remedy}",
            "cleanup_failed",
        )
    left = unexamined
    stays: dict[str, str] = {}
    runs = directories.known | {
        run: _Run(path) for run, path in directories.empty.items()
    }
    with defer_spawn_signals():
        for run, made in runs.items():
            missed, alone = _remove(backend, run, made, force=False)
            left += missed
            stays |= alone
    for item, stay in stays.items():
        ours = [entry for entry in ours if not entry.startswith(item)]
        if not any(entry.startswith(item) for entry in others):
            others.append(stay)
    # Named once, with the more exact reason.
    others = [
        entry
        for entry in others
        if not any(item.startswith(entry.partition(" (")[0]) for item in left)
    ]
    if left:
        also = f". It does not remove: {_by_hand(others)}." if others else ""
        raise InstallError(
            f"The installer could not remove: {'; '.join(left)}. Repeat {remedy}{also}",
            "cleanup_failed",
        )
    result = {
        "status": "others left" if others else "clean",
        # Without the commands: these are gone.
        "removed": "; ".join(
            entry if entry.startswith("directory ") else entry.partition(" (")[0]
            for entry in ours
        )
        or "nothing was left",
    }
    if others:
        result["left_alone"] = _by_hand(others)
    return result


@contextmanager
def _locked(directory: Path) -> Iterator[int]:
    """A lock that lasts until every process that got the descriptor has ended."""
    descriptor = os.open(directory / _LOCK, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield descriptor
    finally:
        os.close(descriptor)


def _client_ended(directory: Path) -> bool:
    """Whether no Docker client is left that could still ask for the container.

    The lock file is made before container.tried, and both before the client
    starts. So if it is missing beside that one, an earlier removal, which deletes
    it only after the client has ended, was cut short."""
    try:
        descriptor = os.open(directory / _LOCK, os.O_RDWR | os.O_NOFOLLOW)
    except FileNotFoundError:
        return True
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(descriptor)
    return True


def _end_containers(backend: Backend, directory: Path, token: str) -> list[str]:
    """End the run's containers and see that no other can follow; what is left.

    The client is asked after first, so the listings that find nothing come after
    its end. A daemon that makes a container only after those, for a client that
    has gone, is beyond what can be known here: nobody starts such a container,
    and the next run names it."""
    name = f"{backend.project}-{directory.name}"
    identifier = None
    failure = ""
    # A client asks for one container, so with that known no other can follow.
    known = False
    empty = 0
    deadline = time.monotonic() + _REMOVAL_SECONDS
    while True:
        ended = _client_ended(directory)
        found: dict[str, str] | None = None
        try:
            identifier = _container_id(directory) or identifier
            found = _run_containers(backend, token, identifier)
            known = known or bool(found) or identifier is not None
            empty = empty + 1 if ended and not found else 0
            if empty and (known or empty >= _EMPTY_LISTINGS):
                return []
            for identifier in found:
                backend._command(["docker", "container", "rm", "--force", identifier])
        except (InstallError, OSError) as error:
            # Its own --rm may have won; the next listing decides.
            failure = f"; {error}"
        if time.monotonic() >= deadline:
            break
        time.sleep(1)
    if found is None:
        return [_container_entry(name, f"if it was made{failure}")]
    left = [
        _container_entry(item, f"still there{failure}", key)
        for key, item in found.items()
    ]
    if not ended:
        left.append(
            "the Docker client of the rehearsal, which is still running; repeat this "
            "when it has ended"
        )
    return left or [_container_entry(name, f"if it was made{failure}")]


def _drop_settled(backend: Backend, run: str, deadline: int, drop: str) -> str:
    """Drop a database whose CREATE was not answered; what the script printed."""
    with suppress(OSError, InstallError):
        backend.ctx.note(
            f"PostgreSQL may still be creating cairn_rehearsal_{run}; waiting, for "
            "some minutes at most, until that is settled."
        )
    script = _DROP_AFTER.format(run=run, deadline=deadline, drop=drop)
    limit = time.monotonic() + _SETTLE_SECONDS
    refused = 0
    while True:
        try:
            [answer] = _sql(backend, "postgres", script, until=limit)[-1:] or [""]
            if answer in {"dropped", "other"}:
                return answer
        except InstallError as error:
            # Other than for the lock, the server refuses only the drop itself.
            if _SERVER_ERROR.search(error.stderr) and (
                "due to lock timeout" not in error.stderr
            ):
                refused += 1
                if refused == _DROP_TRIES:
                    raise
        except OSError:
            pass
        if time.monotonic() >= limit:
            raise InstallError("it may still appear")
        time.sleep(1)


def _drop_known(backend: Backend, drop: str) -> str:
    """Drop a database whose OID is known; what the script printed."""
    # One limit for all tries: this holds the installation's lock.
    limit = time.monotonic() + _SQL_SECONDS
    failure = "PostgreSQL gave no clear answer"
    for _ in range(_DROP_TRIES):
        try:
            [answer] = _sql(backend, "postgres", drop, until=limit)[-1:] or [""]
            if answer in {"dropped", "other"}:
                return answer
        except InstallError as error:
            failure = str(error)
            if error.code == "interrupted":
                failure = "PostgreSQL or Docker gave no answer in time"
        except OSError as error:
            failure = str(error)
        if time.monotonic() >= limit:
            break
    raise InstallError(failure)


def _drop(
    backend: Backend, directory: Path, run: str, record: tuple[str, int], *, force: bool
) -> bool:
    """Drop the run's database. False if one has its name that the run did not make.

    An error says why the run's own may still be there; its record is then kept."""
    kind, number = record
    if kind == "oid":
        ours = f"d.oid = {number}"
    else:
        earliest, latest = _window(number)
        ours = (
            f"{_MADE}\n         BETWEEN pg_catalog.to_timestamp({earliest}) "
            f"AND pg_catalog.to_timestamp({latest})"
        )
    # The session of a container just ended may outlive it for a moment. FORCE
    # ends it; without, the server waits five seconds and then refuses.
    drop = _DROP.format(
        database=f"cairn_rehearsal_{run}",
        ours=ours,
        force=" WITH (FORCE)" if force else "",
    )
    if kind == "oid":
        answer = _drop_known(backend, drop)
    else:
        answer = _drop_settled(backend, run, number, drop)
        if answer == "other":
            raise InstallError(_UNPROVEN)
    # Either way none of this run's is left.
    _forget(directory / _MARKER)
    return answer == "dropped"


def _clear_staging(directory: Path) -> list[str]:
    """Delete what a restore left in staging, and it; the names of anything else."""
    staging = directory / _STAGING
    info = _stat(staging)
    if info is None:
        return []
    if not stat.S_ISDIR(info.st_mode):
        return [_STAGING]
    others = []
    for name in _names(staging):
        info = _stat(staging / name)
        if _STAGED.fullmatch(name) and info and stat.S_ISDIR(info.st_mode):
            shutil.rmtree(staging / name)
        else:
            others.append(f"{_STAGING}/{name}")
    if not others:
        staging.rmdir()
    return others


def _clear(directory: Path) -> list[str]:
    """Delete what a run wrote in its directory, and it; the names of anything else."""
    # First and durably, for a removal that is cut short: what the rest of the
    # directory says about a container means something only beside this file.
    _forget(directory / _TRIED)
    others = _clear_staging(directory)
    for name in _names(directory):
        if name in {_MARKER, _TRIED}:
            raise InstallError(f"{directory / name} was not there before")
        if not _ENTRIES.fullmatch(name):
            others.append(name)
        elif name not in {_STAGING, _OWNER}:
            (directory / name).unlink()
    # Last, when all else that the run wrote is known to be gone: until here a removal
    # that is cut short or fails can be repeated.
    _forget(directory / _OWNER)
    if not others:
        directory.rmdir()
    return others


def _remove_unrecorded(
    backend: Backend, run: str, made: _Run
) -> tuple[list[str], dict[str, str]]:
    """As _remove, for a directory without the run's record, or none at all.

    Whatever is in it, or gets there now, is not known to be the run's."""
    directory = f"directory {made.path}"
    if left := _may_be_left(backend, run, made):
        # Only the record could prove that they are the run's, or that they are gone.
        return [*left, f"{directory}, if it is there, whose record has gone"], {}
    try:
        made.path.rmdir()
    except FileNotFoundError:
        pass
    except OSError as error:
        if error.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
            return [f"{directory} ({error.strerror})"], {}
        if made.owner:
            return [f"{directory}, whose record has gone"], {}
        return [], {
            directory: f"{directory} (it does not hold this command's record, so "
            "nothing in it was deleted)"
        }
    return [], {}


def _remove(
    backend: Backend, run: str, made: _Run, *, force: bool
) -> tuple[list[str], dict[str, str]]:
    """Remove what a run's directory records and, last, it.

    made is what this process knows that the run recorded. Returns what may be left of
    the run, and what stays because it is not the run's: the entry, by its name."""
    directory = made.path
    left: list[str] = []
    stays: dict[str, str] = {}
    try:
        if not _is_own(directory, run):
            return _remove_unrecorded(backend, run, made)
    except InstallError as error:
        return [
            _directory_entry(directory, str(error)),
            *_may_be_left(backend, run, made),
        ], stays
    try:
        # Each record is read once: it could go between a look and its use.
        token = _token(directory)
        if token:
            left += _end_containers(backend, directory, token)
        elif made.token:
            raise InstallError(f"{directory / _TRIED} has gone")
        if not left:
            # The command log and the server may need the room.
            with suppress(InstallError, OSError):
                _clear_staging(directory)
    except (InstallError, OSError) as error:
        name = f"{backend.project}-rehearsal-{run}"
        left.append(_container_entry(name, f"if it was made; {error}"))
    try:
        record = _record(directory)
        if record is None and made.database:
            raise InstallError(f"{directory / _MARKER} has gone")
        if record and not _drop(backend, directory, run, record, force=force):
            stays[f"database cairn_rehearsal_{run}"] = _database_entry(
                run,
                "a database of that name exists that this run did not make; only if it "
                "is yours",
            )
    except (InstallError, OSError) as error:
        left.append(_database_entry(run, str(error)))
    if left:
        kept = f"directory {directory}, kept because it records them"
        try:
            _token(directory), _record(directory), _container_id(directory)
        except InstallError as error:
            kept = _directory_entry(directory, str(error))
        return [*left, kept], stays
    try:
        if others := _clear(directory):
            stays[f"directory {directory}"] = (
                f"directory {directory} (it holds files that this command did not "
                f"write: {', '.join(map(repr, others))})"
            )
    except (InstallError, OSError) as error:
        return [f"directory {directory} ({error})"], stays
    return [], stays


def _out_of_memory(backend: Backend, directory: Path, since: int) -> bool:
    """Whether the kernel killed something in the run's container for its memory.

    With --rm the container is gone by now, but the daemon still has its events."""
    with suppress(InstallError, OSError):
        identifier = _container_id(directory)
        if identifier is None:
            return False
        events = backend._command(
            ["docker", "events", "--since", str(since)]
            + ["--until", str(int(time.time()) + 1)]
            + ["--filter", f"container={identifier}", "--filter", "event=oom"]
            + ["--format", "{{.Action}}"],
            timeout=30,
        )
        return bool(events.strip())
    return False


def _stopped(
    backend: Backend,
    error: InstallError,
    image: str,
    recorded: dict[str, Any],
    manifest: bytes,
    oom: bool,
) -> InstallError:
    """What a restore that failed says: a verdict on the bundle, or that there is none."""
    from .docker import _closed_refusal, _unreadable_facts

    if error.code == "interrupted":
        return error
    same = "repeat this command with the same bundle"
    if oom:
        return InstallError(
            "The rehearsal ran out of memory; the bundle was not judged. Stop something "
            f"else on this host, or add memory, and {same}.",
            "out_of_memory",
        )
    refusal = _closed_refusal(error.stderr)
    code = refusal.get("code")
    if code is None:
        killed = (
            " It was killed (exit 137), perhaps because the host ran out of memory."
            if str(error).startswith("Command failed with exit 137")
            else ""
        )
        return InstallError(
            "cairn restore gave no readable answer; Docker or the container may have "
            f"failed.{killed} The bundle was not judged. {_KEEP} See the transcript, "
            f"correct what it shows, and {same}.",
            "rehearsal_failed",
        )
    if code in {"bundle_unreadable", "digest_mismatch"}:
        # The archive matched just before, so ask the host again what is there now.
        bundle = Path(recorded["bundle"])
        try:
            if not _archive_matches(bundle, manifest):
                return _changed(bundle)
        except InstallError as unreadable:
            return unreadable
        return InstallError(
            f"Restore could not read the archive of {bundle} in its container, or the "
            "copy of its manifest that the installer hands to restore, or it read "
            "something else than the installer did before and after. The bundle was "
            "not judged. Restore runs there as your user and "
            "main group, without your other groups: check that the bundle's files "
            f"can be read that way and that their storage is healthy, and {same}.",
            "bundle_unreadable",
        )
    detail = f", {refusal['detail']}" if "detail" in refusal else ""
    if code not in _VERDICTS:
        correct = _CORRECT.get(code, _CORRECT_SERVER).format(
            directory=backend.ctx.directory
        )
        again = (
            f" If {code} comes again, this release may be unable to restore this bundle."
            if code in _EITHER
            else ""
        )
        return InstallError(
            f"The restore stopped ({code}{detail}). The bundle was not judged. {_KEEP} "
            f"{correct} Then {same}.{again} {_GUIDE} says more about the code.",
            code,
        )
    texts = ""
    if code == "stored_text_unreadable":
        texts = (
            f" Texts that cannot be read: {_unreadable_facts(error.stderr)}. "
            "--accept-unreadable-texts restores them as they are."
        )
    return InstallError(
        f"This release refuses the bundle ({code}{detail}).{texts} {_KEEP} "
        f"{_GUIDE} says what the code means. The image that refused it "
        f"is {image}.",
        code,
    )


def _build(backend: Backend, source: Path, directory: Path) -> tuple[str, str]:
    """Build the release's image; its tag and its ID.

    The operator is shown the release that is built: nothing of the checkout may
    change from before its version is read until the image is there."""
    from .cli import source_fingerprint
    from .garden import source_version

    ctx = backend.ctx
    fingerprint = source_fingerprint(source)
    ctx.note(f"  Release: {source_version(source)}, from {source}")
    # Without this run's labels: blitz and the next install leave it alone.
    image = f"cairn-rehearsal:{fingerprint[:24]}"
    ctx.note(f"Building Docker image {image}; this can take minutes.")
    # The tag can be moved, so the restore runs the image by the ID the build gives.
    built = directory / _IMAGE_FILE
    backend.docker_build(
        image,
        source,
        source=source,
        fingerprint=fingerprint,
        labels={},
        iidfile=built,
    )
    image_id = (_read(built) or "").strip()
    if not _IMAGE_ID.fullmatch(image_id):
        raise InstallError(f"Docker did not say which image it built for {image}")
    try:
        same = source_fingerprint(source) == fingerprint
    except (InstallError, OSError):
        same = False
    if not same:
        raise InstallError(
            f"The checkout {source} changed while its image was built, so nobody can "
            "say which release that is. The bundle was not judged. Leave the checkout "
            "alone and repeat this command.",
            "source_changed",
        )
    return image, image_id


def rehearse(
    backend: Backend,
    source: Path,
    recorded: dict[str, Any],
    remedy: str,
    *,
    accept_unreadable: bool,
) -> dict[str, Any]:
    from .docker import _CONFIG_PATH, _RESTORE_BUNDLE, _STORE_MOUNT

    ctx = backend.ctx
    bundle = Path(recorded["bundle"])
    # Asked first, because read_owned makes a missing directory.
    if _stat(backend.config_path) is None:
        raise InstallError(f"The installation has no {backend.config_path}")
    config = read_owned(backend.config_path).decode("utf-8", errors="replace")
    if len(_DATABASE_LINE.findall(config)) != 1:
        raise InstallError(
            f"{backend.config_path} does not name the database cairn",
            "unexpected_database",
        )
    manifest = _manifest(recorded)
    if not _archive_matches(bundle, manifest):
        # Restore's own code for it.
        raise InstallError(
            f"The archive of {bundle} is not the one its manifest describes: the bundle "
            f"is damaged or incomplete. {_GUIDE} says what to do. Nothing was changed.",
            "digest_mismatch",
        )
    _refuse_leftovers(backend, remedy)
    _check_space(backend, manifest, building=True)
    _memory_limit()
    _note_missing_limits(backend)

    run = secrets.token_hex(8)
    database = f"cairn_rehearsal_{run}"
    directory = ctx.directory / f"rehearsal-{run}"
    made: _Run | None = None
    accepted = False
    refused: str | None = None
    verdict = "The rehearsal did not finish."
    try:
        with defer_spawn_signals() as received:
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                raise InstallError(
                    f"{directory} exists already. Nothing was changed.",
                    "rehearsal_failed",
                ) from None
            made = _Run(directory)
            atomic_write(directory / _OWNER, run.encode())
            made.owner = True
        if received:
            raise KeyboardInterrupt
        # What it records must outlast a power cut that the database outlasts.
        _fsync_directory(ctx.directory)
        image, image_id = _build(backend, source, directory)
        # Somebody may have replaced the bundle meanwhile. If that happens after this
        # check, restore finds it: it loads its copy of the archive only if that has
        # the digest of the manifest confirmed here.
        manifest = _manifest(recorded)
        if not _archive_matches(bundle, manifest):
            raise _changed(bundle)
        # The build may have used the same disk, and the memory.
        _check_space(backend, manifest, building=False)
        memory = _memory_limit()
        staging = directory / _STAGING
        staging.mkdir(mode=0o700)
        pinned = directory / "manifest.json"
        atomic_write(pinned, manifest)
        spare_config = directory / "config.yaml"
        spare_config.write_text(
            _DATABASE_LINE.sub(f"  database: {database}", config), encoding="utf-8"
        )
        spare_config.chmod(0o644)
        ctx.note(f"Creating the spare database {database}.")
        # An interrupt waits for the answer, unless it cuts off the client while
        # that starts; then, as after a timeout, the removal settles the outcome.
        with defer_spawn_signals() as received:
            _create(backend, made, run)
        if received:
            raise KeyboardInterrupt
        _sql(backend, database, _GRANT.format(database=database))
        ctx.note("Restoring the bundle into it; this takes as long as a real restore.")
        _postgres(backend)
        token = secrets.token_hex(16)
        since = int(time.time())
        try:
            with _locked(directory) as lock:
                atomic_write(directory / _TRIED, token.encode())
                made.token = token
                output = backend._store_command(
                    [
                        "restore",
                        "--config",
                        _CONFIG_PATH,
                        "--bundle",
                        _RESTORE_BUNDLE,
                        "--owner-password-file",
                        f"{_STORE_MOUNT}/cairn_owner",
                        "--attest-trusted-source",
                        *(["--accept-unreadable-texts"] if accept_unreadable else []),
                    ],
                    network=f"{backend.project}_default",
                    writable=False,
                    names=("ca.crt", "cairn_app", "cairn_owner"),
                    extra=[
                        "--mount",
                        f"type=bind,source={spare_config},target={_CONFIG_PATH},readonly",
                        *backend._bundle_mounts(pinned, bundle, staging),
                        # Equal, so that it does not swap either.
                        "--memory",
                        str(memory),
                        "--memory-swap",
                        str(memory),
                        "--name",
                        f"{backend.project}-rehearsal-{run}",
                        "--cidfile",
                        str(directory / _ID_FILE),
                        "--label",
                        f"{_LABEL}={token}",
                    ],
                    image=image_id,
                    timeout=_RESTORE_SECONDS,
                    pass_fds=(lock,),
                )
        except InstallError as error:
            oom = error.code != "interrupted" and _out_of_memory(
                backend, directory, since
            )
            stopped = _stopped(
                backend, error, f"{image} ({image_id})", recorded, manifest, oom
            )
            refused = stopped.code if stopped.code in _VERDICTS else None
            raise stopped from None
        answer = document((output.splitlines() or [""])[-1], "restore", ctx.instance_id)
        accepted = True
    except InstallError as error:
        if error.code != "interrupted":
            verdict = str(error)
        raise
    except OSError as error:
        raise InstallError(
            f"Could not read or write a file: {error}", "rehearsal_failed"
        ) from error
    finally:
        left: list[str] = []
        stays: dict[str, str] = {}
        if made:
            # Uninterruptible, but every command in it has a time limit.
            with defer_spawn_signals():
                if made.database:
                    with suppress(OSError, InstallError):
                        # Not even an unwritable log may skip the removal.
                        ctx.note("Removing the spare database.")
                left, stays = _remove(backend, run, made, force=True)
                if (accepted or refused) and (left or stays):
                    if accepted:
                        verdict = "This release accepted the bundle."
                    try:
                        _confirm_judged(recorded, refused)
                    except InstallError as error:
                        verdict = str(error)
        if left or stays:
            parts = [verdict] if _KEEP in verdict else [verdict, _KEEP]
            if stays:
                parts.append(f"Left alone: {'; '.join(stays.values())}.")
            if left:
                parts.append(
                    f"The installer could not remove: {'; '.join(left)}. Remove it, "
                    f"with PostgreSQL running, with {remedy}"
                )
            raise InstallError(" ".join(parts), "cleanup_failed")
        if refused:
            # Instead of the refusal, if that is no longer about what is there.
            _confirm_judged(recorded, refused)
    # Last, because the removal can take minutes.
    _confirm_judged(recorded)
    result: dict[str, Any] = {
        "status": "accepted",
        "bundle": str(bundle),
        "manifest_sha256": recorded["manifest_sha256"],
        "rehearsal_image": image,
        "rehearsal_image_id": image_id,
    }
    if "unreadable_texts" in answer:
        result["restored_from"] = {"unreadable_texts": answer["unreadable_texts"]}
    return result


def run(
    args: argparse.Namespace, state_root: Path, default_source: Path | None
) -> dict[str, Any]:
    try:
        return _run(args, state_root, default_source)
    except InstallError as error:
        if args.remove_leftovers or _KEEP in str(error):
            raise
        raise InstallError(
            f"{str(error).rstrip('.')}. {_KEEP}", error.code, recovery=error.recovery
        ) from error
    except OSError as error:
        # Nothing below may pass for an answer that it did not give.
        if args.remove_leftovers:
            raise InstallError(
                f"Could not read or write a file: {error}. Something of a rehearsal may "
                "be left. Repeat this command.",
                "cleanup_failed",
            ) from error
        raise InstallError(
            f"Could not read or write a file: {error}. {_KEEP}", "rehearsal_failed"
        ) from error


def _run(
    args: argparse.Namespace, state_root: Path, default_source: Path | None
) -> dict[str, Any]:
    from . import workflow
    from .cli import (
        _DEFAULT_STATE_ROOT,
        _absolute_safe_path,
        _required,
        validate_source,
    )

    if (args.bundle is None) is not args.remove_leftovers:
        raise InstallError(
            "rehearse-restore needs --bundle, or --remove-leftovers without it",
            "invalid_arguments",
        )
    name = _required(
        args.name, "--name", "Installation name: ", non_interactive=args.non_interactive
    )
    if args.bundle is not None:
        if not args.attest_trusted_source:
            raise InstallError(
                "rehearse-restore needs --attest-trusted-source: restore runs the "
                "bundle's SQL as the database owner, on the server that holds the "
                "installation's own database, so rehearse only this instance's own "
                "backup, kept in your custody",
                "invalid_arguments",
            )
        if not args.bundle.is_absolute():
            raise InstallError(
                f"--bundle needs an absolute path: {args.bundle}", "invalid_arguments"
            )
        try:
            bundle = _absolute_safe_path(args.bundle, purpose="Bundle")
        except OSError as error:
            raise _unreadable(args.bundle, error) from error
        # read_bundle has no code of its own for a manifest that it cannot read.
        _read_manifest(bundle)
        # What install --restore-from would refuse is refused here too.
        refuse_bundle_in_state_root(
            bundle, [state_root, _DEFAULT_STATE_ROOT.expanduser()]
        )
        recorded, realms = read_bundle(bundle)
        select_realm(realms, realms[0] if realms else None)
        checkout = args.source or default_source
        if checkout is None:
            raise InstallError(
                "--source is required when using the installed cairn-install command",
                "invalid_arguments",
            )
        source = validate_source(checkout)
        if _stat(source / "Dockerfile") is None:
            raise InstallError("Source checkout has no Dockerfile")
    # The exclusive lock keeps every other installer command out until the end.
    # The record is not saved: the release that made it is still in charge.
    with open_context(
        state_root, name, require_existing=True, purpose="change", save=False
    ) as ctx:
        ctx.verbose = args.verbose
        args.transcript_path = ctx.directory / "commands.log"
        backend = cast("Backend", workflow.backend(ctx))
        # This installer by its path: one on PATH may be older and lack the command.
        program = (
            default_source / "cairn-install" if default_source else Path(sys.argv[0])
        )
        remedy = installer_command(
            "rehearse-restore", name, state_root, program=str(program.absolute())
        )
        remedy += " --remove-leftovers"
        if args.bundle is None:
            return remove_leftovers(backend, remedy)
        if recorded["instance_id"] != ctx.instance_id:
            raise InstallError(
                f"The bundle is of instance {recorded['instance_id']}, and {name} is "
                f"instance {ctx.instance_id}. Nothing was changed.",
                "instance_mismatch",
            )
        print(f"  Installation: {name} (instance {ctx.instance_id})")
        print(f"  Bundle: {bundle} (taken {recorded['created_at']})")
        print(f"  Realms: {' '.join(realms)}")
        print("The installation stays as it is.")
        try:
            return rehearse(
                backend,
                source,
                recorded,
                remedy,
                accept_unreadable=args.accept_unreadable_texts,
            )
        except InstallError as error:
            if error.code in _PLAIN and "not judged" not in str(error):
                raise InstallError(
                    f"{str(error).rstrip('.')}. The bundle was not judged. Correct this and repeat the "
                    "command with the same bundle.",
                    error.code,
                ) from error
            if error.code != "interrupted":
                raise
            # A removal that did not get everything has its own code.
            raise InstallError(
                "The rehearsal was interrupted or took too long, and the bundle was "
                "not judged. The installation is "
                "unchanged, and nothing of the rehearsal is left but, at most, its "
                "image; if Docker still makes its container later, that is never "
                "started, and the next run names it.",
                "interrupted",
            ) from None
