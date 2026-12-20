#!/usr/bin/env python3
"""The checks of scripts/smoke-image that must fail closed.

Each answers "yes" only on positive evidence and exits 0 only then; any other
outcome, including one this module did not foresee, is a non-zero exit that
the script turns into a failure without reading the status.

``selfcheck``
    The script's preflight, run before it creates anything: this interpreter
    is new enough, Docker answers, and (with ``--directory``) the scratch
    directory the script just made is one ``cleanup`` will agree to remove.

``scan``
    Proves that a secret component, read from standard input, is absent from
    the regular files under a directory inside a container. One fixed scanner
    runs there. It checks that its scratch directory is on tmpfs, writes two
    canary files from its arguments, and stores its standard input (a first
    canary, the component, a last canary, one per line) as grep's pattern
    file there, reporting that file's SHA-256. One GNU ``grep -r -c`` then
    reads the two canary files and walks the directory, and a sentinel line
    reports grep's status. "Absent" needs all of: exit status 0, the
    sentinel reporting status 0, the pattern file's digest equal to the
    digest of exactly what was sent (so the component reached grep intact),
    each canary file counted exactly once (so grep matched with those
    patterns), at least one file of the directory listed, a named file
    expected there listed, and every file of the directory counted zero.

    What a pass proves, and no more: no plain-text, contiguous, uncompressed
    copy of the component is present in the regular files the walk read. It
    does not exclude the component in another encoding, compressed, split
    across lines or records, or in data reached only through a symbolic link
    (``grep -r`` does not follow links below the directory).

    The component is never an argument or in the environment of any process,
    and this helper never writes it to a file on the host (a bash older than
    5.1 passes the caller's here-string through a temporary file of its own,
    mode 0600, removed at once). In the container it exists in
    the scanner's pattern file, in a mode 0700 directory the scanner has
    proved is tmpfs and removes before it reports completion.

``cleanup``
    Removes each named Docker container, volume and network, then confirms
    each is gone by a listing every record of which is a well-formed name,
    compared literally. Each is removed, left behind, or not confirmed (the
    listing failed or was malformed). Then, and only then, it removes the
    scratch directory, and only one it can prove is this smoke's: canonical,
    named ``cairn-smoke.XXXXXXXXXX``, at least two levels below the root, a
    real directory owned by the caller. Anything not removed is reported in
    the script's words and exits 1. INT, TERM and HUP are ignored while it
    runs; every Docker command is bounded, so the whole is bounded.

The image gate runs this with the host's python3 before any project
environment exists, so it uses the standard library alone. It needs Python
3.12; older interpreters from 3.7 on read it far enough to say so.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import BinaryIO, TextIO

MINIMUM_PYTHON = (3, 12)


def python_refusal(version: Sequence[int]) -> str | None:
    """Why this interpreter cannot run the helper, or None."""
    if tuple(version[:2]) >= MINIMUM_PYTHON:
        return None
    found = ".".join(str(part) for part in version[:3])
    wanted = ".".join(str(part) for part in MINIMUM_PYTHON)
    return f"smoke_image_checks.py needs Python {wanted} or later; python3 is {found}"


if __name__ == "__main__":
    # Before anything below that an older interpreter cannot evaluate.
    _REFUSAL = python_refusal(sys.version_info[:3])
    if _REFUSAL is not None:
        print(_REFUSAL, file=sys.stderr)
        sys.exit(2)

DOCKER = "docker"

SCAN_SECONDS = 60.0
REMOVE_SECONDS = 15.0
LIST_SECONDS = 10.0
PROBE_SECONDS = 10.0
KILL_GRACE_SECONDS = 5.0

# The real component is 43 characters; anything far longer is not one.
MAX_COMPONENT_BYTES = 1024

ABSENT = 0
FOUND = 1
NOT_PROVEN = 2

REMOVED = 0
INCOMPLETE = 1

# Runs in the container as ``sh -c SCANNER cairn-scan DIRECTORY FIRST LAST``.
# The canaries are no secret, so they may be arguments. Standard input goes
# to the pattern file by one command, with no producer that could fail
# unseen, and grep reads that file itself.
SCANNER = r"""set -u
umask 077
LC_ALL=C
export LC_ALL
directory=$1
first=$2
last=$3
scratch=$(mktemp -d /tmp/cairn-scan.XXXXXXXXXX) || exit 3
finish() {
	rm -rf -- "$scratch"
	exit "$1"
}
if [ "$(stat -f -c %T -- "$scratch")" != tmpfs ]; then
	printf 'cairn-scan: %s is not on tmpfs\n' "$scratch" >&2
	finish 3
fi
printf '%s\n' "$first" >"$scratch/canary-first" || finish 3
printf '%s\n' "$last" >"$scratch/canary-last" || finish 3
cat >"$scratch/patterns" || finish 3
digest=$(sha256sum <"$scratch/patterns") || finish 3
printf 'cairn-scan scratch %s\n' "$scratch"
printf 'cairn-scan patterns %s\n' "${digest%% *}"
grep -r -a -F -c -Z -f "$scratch/patterns" -- \
	"$scratch/canary-first" "$scratch/canary-last" "$directory"
status=$?
rm -rf -- "$scratch" || status=3
printf 'cairn-scan complete %s\n' "$status"
exit "$status"
"""

_SCRATCH_LINE = re.compile(
    rb"cairn-scan scratch (/[^\x00]+/cairn-scan\.[A-Za-z0-9]{10})"
)
_PATTERNS_LINE = re.compile(rb"cairn-scan patterns ([0-9a-f]{64})")
_COMPLETE_LINE = re.compile(rb"cairn-scan complete ([0-9]+)")
_COUNT = re.compile(rb"[0-9]+")
_DOCKER_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
_SCRATCH_NAME = re.compile(r"cairn-smoke\.[A-Za-z0-9]{10}")
_MARKER_BODY = b"cairn smoke scan marker\n"


@dataclass(frozen=True)
class Outcome:
    """What one bounded command did. ``status`` is None when it did not
    finish: it could not start, or it was killed at its deadline."""

    status: int | None
    stdout: bytes = b""
    stderr: bytes = b""


Runner = Callable[[Sequence[str], "bytes | None", float], Outcome]


def run_bounded(argv: Sequence[str], stdin: bytes | None, seconds: float) -> Outcome:
    """Run ``argv`` with ``stdin`` (or none), killing it at ``seconds``."""
    try:
        process = subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as error:
        return Outcome(None, b"", f"could not start {argv[0]}: {error}".encode())
    try:
        stdout, stderr = process.communicate(stdin, timeout=seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        # Closed by hand: Popen's own exit would wait without a bound.
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        return Outcome(None, b"", f"timed out after {seconds:g}s".encode())
    return Outcome(process.returncode, stdout, stderr)


def canonical_absolute(value: str) -> bool:
    """An absolute path in its one normal spelling, other than the root."""
    return (
        value.startswith("/")
        and not value.startswith("//")
        and value != "/"
        and os.path.normpath(value) == value
    )


# ---------------------------------------------------------------- scan


@dataclass(frozen=True)
class Verdict:
    code: int
    message: str


def read_component(stream: BinaryIO) -> bytes:
    """The one secret component on ``stream``: one line ending in a
    newline, as a here-string supplies it. Refuses anything else."""
    raw = stream.read(MAX_COMPONENT_BYTES + 2)
    if len(raw) > MAX_COMPONENT_BYTES + 1:
        raise ValueError(f"the secret component is over {MAX_COMPONENT_BYTES} bytes")
    if not raw.endswith(b"\n") or raw.count(b"\n") != 1:
        raise ValueError("standard input must hold the component as one line")
    component = raw[:-1]
    if not component.strip():
        raise ValueError("the secret component is empty or only white space")
    if any(byte < 0x20 or byte == 0x7F for byte in component):
        raise ValueError("the secret component holds a control character")
    return component


def _redact(text: str, component: bytes) -> str:
    secret = component.decode("utf-8", "replace")
    return text.replace(secret, "<secret component>") if secret else text


def _tail(stderr: bytes, component: bytes) -> str:
    lines = stderr.decode("utf-8", "replace").strip().splitlines()[-5:]
    return _redact("; ".join(lines), component) if lines else "no diagnostics"


def _normal_relative(path: bytes) -> bool:
    return all(part not in (b"", b".", b"..") for part in path.split(b"/"))


def _within(inner: bytes, outer: bytes) -> bool:
    return inner == outer or inner.startswith(outer + b"/")


def scan_stdin(component: bytes, first: str, last: str) -> bytes:
    """What the scanner reads: the component framed by the two canaries."""
    return first.encode() + b"\n" + component + b"\n" + last.encode() + b"\n"


def judge_scan(
    outcome: Outcome,
    *,
    component: bytes,
    sent: bytes,
    directory: str,
    expected: str,
    where: str,
) -> Verdict:
    """Read one scanner run that was sent ``sent``. Absent only on the full
    positive evidence the module docstring lists; a match in the directory
    is found; all else not proven."""

    def not_proven(reason: str) -> Verdict:
        return Verdict(
            NOT_PROVEN,
            f"the secret scan of {where} did not run: {reason} "
            f"({_tail(outcome.stderr, component)})",
        )

    if outcome.status is None:
        return not_proven("the scanner did not finish")
    if not outcome.stdout.endswith(b"\n"):
        return not_proven("the scanner's report is missing or truncated")
    lines = outcome.stdout[:-1].split(b"\n")
    if len(lines) < 3:
        return not_proven("the scanner's report is incomplete")
    scratch_line = _SCRATCH_LINE.fullmatch(lines[0])
    patterns_line = _PATTERNS_LINE.fullmatch(lines[1])
    complete_line = _COMPLETE_LINE.fullmatch(lines[-1])
    if scratch_line is None or patterns_line is None or complete_line is None:
        return not_proven("the scanner's report lacks its fixed lines")
    scratch = scratch_line.group(1)
    root = directory.encode()
    prefix = root + b"/"
    if (
        not _normal_relative(scratch[1:])
        or _within(scratch, root)
        or _within(root, scratch)
    ):
        return not_proven("the scanner's scratch directory overlaps its scope")
    canaries: dict[bytes, list[int]] = {
        scratch + b"/canary-first": [],
        scratch + b"/canary-last": [],
    }
    scanned: dict[bytes, int] = {}
    for line in lines[2:-1]:
        path, separator, count = line.partition(b"\x00")
        if not separator or _COUNT.fullmatch(count) is None:
            return not_proven("the scanner's report has a malformed line")
        if path in canaries:
            canaries[path].append(int(count))
        elif not path.startswith(prefix) or not _normal_relative(path[len(prefix) :]):
            return not_proven("the scanner reported a file outside its scope")
        elif path in scanned:
            return not_proven("the scanner reported one file twice")
        else:
            scanned[path] = int(count)

    found = sorted(
        path[len(prefix) :].decode("utf-8", "replace")
        for path, count in scanned.items()
        if count > 0 or component in path
    )
    if found:
        listed = ", ".join(_redact(name, component) for name in found[:10])
        more = f" and {len(found) - 10} more" if len(found) > 10 else ""
        return Verdict(
            FOUND,
            f"secret component was found in {where}: {listed}{more}",
        )

    digest = hashlib.sha256(sent).hexdigest().encode()
    if not hmac.compare_digest(patterns_line.group(1), digest):
        return not_proven("the patterns grep read are not the ones sent")
    if any(counts != [1] for counts in canaries.values()):
        return not_proven("a canary was not detected exactly once")
    if outcome.status != 0 or complete_line.group(1) != b"0":
        return not_proven(
            f"exit status {outcome.status}, grep status "
            f"{complete_line.group(1).decode()}"
        )
    if not scanned:
        return not_proven("no file of the directory was scanned")
    if prefix + expected.encode() not in scanned:
        return not_proven(f"{expected} was not among the files scanned")
    return Verdict(
        ABSENT,
        f"secret component absent from {where} ({len(scanned)} files scanned)",
    )


def scan_argv(
    *,
    directory: str,
    first: str,
    last: str,
    container: str | None = None,
    image: str | None = None,
    name: str | None = None,
    bind: str | None = None,
) -> list[str]:
    """The Docker command: an exec into a running container, or a fresh
    named container of ``image`` with ``bind`` mounted read-only."""
    scanner = ["-c", SCANNER, "cairn-scan", directory, first, last]
    if container is not None:
        return [
            DOCKER,
            "exec",
            "--interactive",
            "--user",
            "0:0",
            container,
            "sh",
            *scanner,
        ]
    assert image is not None and name is not None and bind is not None
    return [
        DOCKER,
        "run",
        "--rm",
        "--interactive",
        "--pull=never",
        "--name",
        name,
        "--user",
        "0:0",
        "--read-only",
        "--network",
        "none",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid",
        "--entrypoint",
        "sh",
        "--mount",
        f"type=bind,src={bind},dst={directory},readonly",
        image,
        *scanner,
    ]


def scan(
    component: bytes,
    *,
    where: str,
    directory: str,
    runner: Runner,
    container: str | None = None,
    expected: str | None = None,
    image: str | None = None,
    name: str | None = None,
    bind: str | None = None,
) -> Verdict:
    """One scan. With ``container``, ``expected`` names a file known to be
    in ``directory``; with ``image``, a marker this function writes into
    ``bind`` (and removes) is the expected file."""
    first = f"cairn-scan-canary-{secrets.token_hex(16)}"
    last = f"cairn-scan-canary-{secrets.token_hex(16)}"
    sent = scan_stdin(component, first, last)

    def judge(outcome: Outcome, expected: str) -> Verdict:
        return judge_scan(
            outcome,
            component=component,
            sent=sent,
            directory=directory,
            expected=expected,
            where=where,
        )

    if container is not None:
        assert expected is not None
        argv = scan_argv(
            directory=directory, first=first, last=last, container=container
        )
        return judge(runner(argv, sent, SCAN_SECONDS), expected)

    assert bind is not None
    marker = f".cairn-smoke-scan-marker-{secrets.token_hex(8)}"
    marker_path = os.path.join(bind, marker)
    try:
        descriptor = os.open(
            marker_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644
        )
    except OSError as error:
        return Verdict(
            NOT_PROVEN,
            f"the secret scan of {where} did not run: could not write its marker "
            f"({error.strerror})",
        )
    try:
        # On the descriptor, never by path: the directory is world-writable.
        os.fchmod(descriptor, 0o644)
        with os.fdopen(descriptor, "wb") as marker_file:
            marker_file.write(_MARKER_BODY)
        argv = scan_argv(
            directory=directory,
            first=first,
            last=last,
            image=image,
            name=name,
            bind=bind,
        )
        verdict = judge(runner(argv, sent, SCAN_SECONDS), marker)
    finally:
        try:
            os.unlink(marker_path)
            removed = True
        except FileNotFoundError:
            removed = True
        except OSError:
            removed = False
    if not removed and verdict.code == ABSENT:
        return Verdict(
            NOT_PROVEN,
            f"the secret scan of {where} could not remove its marker {marker_path}",
        )
    return verdict


# ------------------------------------------------------------- cleanup

KINDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "container": (
        ("container", "rm", "--force"),
        ("container", "ls", "--all", "--format", "{{.Names}}"),
    ),
    "volume": (
        ("volume", "rm", "--force"),
        ("volume", "ls", "--format", "{{.Name}}"),
    ),
    "network": (
        ("network", "rm"),
        ("network", "ls", "--format", "{{.Name}}"),
    ),
}

REPORT_HEADER = "image smoke clean-up incomplete; remove by hand:"


def listed_names(outcome: Outcome, kind: str) -> set[str] | None:
    """The names a listing returned, or None when it failed or any record
    is not a newline-terminated well-formed name: such a listing is never
    read as one without the resource. A successful empty listing is empty."""
    if outcome.status != 0:
        return None
    if outcome.stdout == b"":
        return set()
    if not outcome.stdout.endswith(b"\n"):
        return None
    names: set[str] = set()
    for record in outcome.stdout[:-1].split(b"\n"):
        try:
            text = record.decode("ascii")
        except UnicodeDecodeError:
            return None
        # A container with several names lists them joined by commas, which
        # no Docker name contains.
        for name in text.split(",") if kind == "container" else [text]:
            if not _DOCKER_NAME.fullmatch(name):
                return None
            names.add(name)
    return names


def scratch_refusal(path: str, *, uid: int | None = None) -> str | None:
    """Why ``path`` is not provably this smoke's scratch directory, or None.

    It must be its own canonical path (no symbolic link, no other spelling),
    at least two levels below the root, named as the script's mktemp names
    it, and a directory, not a link to one, owned by ``uid`` (the caller)."""
    if not canonical_absolute(path):
        return "not a canonical absolute path"
    try:
        resolved = os.path.realpath(path, strict=True)
    except OSError as error:
        return f"cannot be resolved ({error.strerror})"
    if resolved != path:
        return f"resolves elsewhere ({resolved})"
    parts = PurePosixPath(resolved).parts
    if len(parts) < 3:
        return "too near the root"
    if not _SCRATCH_NAME.fullmatch(parts[-1]):
        return "not named cairn-smoke.XXXXXXXXXX"
    try:
        status = os.lstat(path)
    except OSError as error:
        return f"cannot be read ({error.strerror})"
    if not stat.S_ISDIR(status.st_mode):
        return "not a directory"
    if status.st_uid != (os.getuid() if uid is None else uid):
        return "not owned by this user"
    return None


def _shown(path: str) -> str:
    return path if path.isprintable() else repr(path)


def _remove_tree(path: str) -> None:
    # Errors are not hidden: whatever stays is found by the check after.
    shutil.rmtree(path, ignore_errors=True)


def _remove_directory(path: str, remove_tree: Callable[[str], None]) -> str | None:
    """Remove ``path`` if it is provably the smoke's scratch directory;
    return the report entry if it is not proven gone."""
    if not canonical_absolute(path):
        return f"directory {_shown(path)} (not removed: not a canonical absolute path)"
    try:
        os.lstat(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return f"directory {_shown(path)} (removal not confirmed)"
    refusal = scratch_refusal(path)
    if refusal is not None:
        return f"directory {_shown(path)} (not removed: {refusal})"
    remove_tree(path)
    try:
        os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return f"directory {_shown(path)} (removal not confirmed)"
    return f"directory {_shown(path)}"


def clean_up(
    resources: Sequence[tuple[str, str]],
    *,
    runner: Runner,
    directory: str | None = None,
    remove_tree: Callable[[str], None] = _remove_tree,
) -> list[str]:
    """Remove each resource, containers first, then volumes, then networks,
    and only then the directory, whatever it is; return one report entry
    per resource not removed."""
    left: list[str] = []
    for kind, (remove, listing) in KINDS.items():
        names = [name for resource, name in resources if resource == kind]
        if not names:
            continue
        for name in names:
            if _DOCKER_NAME.fullmatch(name):
                runner([DOCKER, *remove, name], None, REMOVE_SECONDS)
        present = listed_names(runner([DOCKER, *listing], None, LIST_SECONDS), kind)
        for name in names:
            if not _DOCKER_NAME.fullmatch(name):
                left.append(
                    f"{kind} {name!r} (not a Docker name; removal not confirmed)"
                )
            elif present is None:
                left.append(f"{kind} {name} (removal not confirmed)")
            elif name in present:
                left.append(f"{kind} {name}")
    if directory is not None:
        entry = _remove_directory(directory, remove_tree)
        if entry is not None:
            left.append(entry)
    return left


def report(left: Sequence[str]) -> str:
    """The script's report of what clean-up left, or nothing."""
    if not left:
        return ""
    return REPORT_HEADER + "\n" + "".join(f"  {entry}\n" for entry in left)


def ignore_interrupts() -> None:
    """A second Ctrl-C, or a TERM or HUP, must not cut clean-up short."""
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)


# ------------------------------------------------------------ selfcheck


def selfcheck(
    *,
    runner: Runner,
    directory: str | None = None,
    version: Sequence[int] = sys.version_info[:3],
) -> list[str]:
    """Each reason the smoke must not start, or none."""
    refusal = python_refusal(version)
    if refusal is not None:
        return [refusal]
    problems: list[str] = []
    probe = runner(
        [DOCKER, "version", "--format", "{{.Server.Version}}"], None, PROBE_SECONDS
    )
    if probe.status != 0 or not probe.stdout.strip():
        problems.append("docker does not answer here")
    if directory is not None:
        refusal = scratch_refusal(directory)
        if refusal is not None:
            problems.append(
                f"clean-up would refuse the scratch directory {_shown(directory)}: "
                f"{refusal}"
            )
    return problems


# ----------------------------------------------------------------- CLI


def _absolute(value: str) -> str:
    if not canonical_absolute(value):
        raise argparse.ArgumentTypeError(f"not a canonical absolute path: {value!r}")
    return value


def _relative(value: str) -> str:
    if not value or value.startswith("/") or not _normal_relative(value.encode()):
        raise argparse.ArgumentTypeError(f"not a normal relative path: {value!r}")
    return value


def _host_directory(value: str) -> str:
    _absolute(value)
    if "," in value:
        raise argparse.ArgumentTypeError(
            f"a mount source cannot hold a comma: {value!r}"
        )
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="smoke_image_checks.py")
    commands = parser.add_subparsers(dest="command", required=True)

    scan_command = commands.add_parser(
        "scan",
        help="prove a secret component on standard input absent from a directory",
    )
    scan_command.add_argument("--where", required=True, help="the directory, in words")
    scan_command.add_argument("--dir", required=True, type=_absolute, dest="directory")
    target = scan_command.add_mutually_exclusive_group(required=True)
    target.add_argument("--container", help="exec into this running container")
    target.add_argument("--image", help="run a fresh container of this image")
    scan_command.add_argument(
        "--expect-file",
        type=_relative,
        help="with --container: a file known to be in --dir",
    )
    scan_command.add_argument("--name", help="with --image: the container's name")
    scan_command.add_argument(
        "--bind",
        type=_host_directory,
        help="with --image: the host directory mounted read-only at --dir",
    )

    cleanup_command = commands.add_parser(
        "cleanup", help="remove the run's Docker resources and confirm each gone"
    )
    for kind in KINDS:
        cleanup_command.add_argument(
            f"--{kind}", action="append", default=[], dest=f"{kind}s", metavar="NAME"
        )
    # Checked by clean_up itself, after every Docker resource: a refused
    # directory must not keep the containers, volumes and network.
    cleanup_command.add_argument("--directory")

    selfcheck_command = commands.add_parser(
        "selfcheck", help="the smoke's preflight: interpreter, Docker, scratch"
    )
    selfcheck_command.add_argument("--directory")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner = run_bounded,
    stdin: BinaryIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["cleanup"]:
        # Before anything else, so that no signal can land between the
        # start and the report.
        ignore_interrupts()
    parser = _parser()
    try:
        options = parser.parse_args(arguments)
    except SystemExit as error:
        return NOT_PROVEN if error.code else 0

    if options.command == "selfcheck":
        problems = selfcheck(runner=runner, directory=options.directory)
        for problem in problems:
            print(f"smoke preflight: {problem}", file=err)
        return NOT_PROVEN if problems else 0

    if options.command == "cleanup":
        resources = [
            (kind, name) for kind in KINDS for name in getattr(options, f"{kind}s")
        ]
        if not resources and options.directory is None:
            print("cleanup: nothing to remove was named", file=err)
            return NOT_PROVEN
        left = clean_up(resources, runner=runner, directory=options.directory)
        err.write(report(left))
        err.flush()
        return INCOMPLETE if left else REMOVED

    if options.container is not None:
        if options.expect_file is None or options.name or options.bind:
            print(
                "scan: --container takes --expect-file and no --name or --bind",
                file=err,
            )
            return NOT_PROVEN
    elif options.name is None or options.bind is None or options.expect_file:
        print("scan: --image takes --name and --bind and no --expect-file", file=err)
        return NOT_PROVEN
    elif not _DOCKER_NAME.fullmatch(options.name):
        print(f"scan: not a Docker name: {options.name!r}", file=err)
        return NOT_PROVEN
    elif bind_refusal(options.bind) is not None:
        print(f"scan: {bind_refusal(options.bind)}", file=err)
        return NOT_PROVEN
    try:
        component = read_component(sys.stdin.buffer if stdin is None else stdin)
    except ValueError as error:
        print(f"the secret scan of {options.where} was refused: {error}", file=err)
        return NOT_PROVEN
    verdict = scan(
        component,
        where=options.where,
        directory=options.directory,
        runner=runner,
        container=options.container,
        expected=options.expect_file,
        image=options.image,
        name=options.name,
        bind=options.bind,
    )
    print(verdict.message, file=out if verdict.code == ABSENT else err)
    return verdict.code


def bind_refusal(bind: str) -> str | None:
    """Why ``bind`` cannot be mounted as given: it must be its own
    canonical path, so that the mount is the directory named."""
    try:
        resolved = os.path.realpath(bind, strict=True)
    except OSError as error:
        return f"the bind source {bind} cannot be resolved ({error.strerror})"
    if resolved != bind:
        return f"the bind source {bind} resolves elsewhere ({resolved})"
    return None


if __name__ == "__main__":
    sys.exit(main())
