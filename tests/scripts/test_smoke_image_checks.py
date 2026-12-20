"""scripts/smoke_image_checks.py and its call sites in scripts/smoke-image:
the image smoke's secret scan, clean-up confirmation and preflight answer
"yes" only on positive evidence.

Most cases inject a runner in place of Docker. The scanner itself runs for
real, on the host's sh and GNU grep, through ``local_runner``; one test runs
it in the pinned PostgreSQL image when Docker and that image are present.
The script's own functions and preflight run under bash against a stub
helper, so that a change to the script, not to an imitation of it, fails.
"""

import ast
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "smoke_image_checks.py"
SMOKE = ROOT / "scripts" / "smoke-image"
spec = importlib.util.spec_from_file_location("smoke_image_checks", SCRIPT)
assert spec is not None and spec.loader is not None
checks: Any = importlib.util.module_from_spec(spec)
# Its dataclasses resolve their postponed annotations through sys.modules.
sys.modules[spec.name] = checks
spec.loader.exec_module(checks)

SECRET = b"Zq3-secret_component-of-a-token-0123456789ab"
PG_DIR = "/var/lib/postgresql/data"
SCRATCH = b"/tmp/cairn-scan.Sim0000000"


@dataclass
class Call:
    argv: list[str]
    stdin: bytes | None
    seconds: float
    scratch: str | None = None


def _lines(body: bytes) -> list[bytes]:
    lines = body.split(b"\n")
    return lines[:-1] if lines and lines[-1] == b"" else lines


class Container:
    """The scanner as it behaves in a container whose ``directory`` holds
    ``files``: its pattern file is what reached it (``transform`` damages
    that on the way), its digest is that file's, and grep -F counts lines
    of each canary file and each file. Knobs break it in the ways the
    review rounds found."""

    def __init__(
        self,
        files: dict[str, bytes] | None = None,
        *,
        transform: Callable[[bytes], bytes] | None = None,
        grep_status: int | None = None,
        docker_status: int | None = None,
        stdout: bytes | None = None,
        stderr: bytes = b"",
        scratch: bytes = SCRATCH,
    ) -> None:
        self.files = {"PG_VERSION": b"17\n", "base/1/1259": b"\x00\x01rel\n"}
        if files is not None:
            self.files = files
        self.transform = transform
        self.grep_status = grep_status
        self.docker_status = docker_status
        self.stdout = stdout
        self.stderr = stderr
        self.scratch = scratch
        self.calls: list[Call] = []
        self.bound: dict[str, int] = {}

    def __call__(self, argv: Sequence[str], stdin: bytes | None, seconds: float) -> Any:
        self.calls.append(Call(list(argv), stdin, seconds))
        if self.stdout is not None:
            return checks.Outcome(self.docker_status, self.stdout, self.stderr)
        directory, first, last = argv[-3:]
        files = dict(self.files)
        if "run" in argv:
            source = argv[argv.index("--mount") + 1].split(",")[1].removeprefix("src=")
            for name in sorted(os.listdir(source)):
                path = Path(source) / name
                self.bound[name] = path.stat().st_mode & 0o777
                files[name] = path.read_bytes()
        received = stdin or b""
        if self.transform is not None:
            received = self.transform(received)
        patterns = _lines(received)

        def count(body: bytes) -> int:
            return sum(1 for line in _lines(body) if any(p in line for p in patterns))

        report = [
            b"cairn-scan scratch " + self.scratch,
            b"cairn-scan patterns " + hashlib.sha256(received).hexdigest().encode(),
        ]
        total = 0
        for name, body in [
            ("canary-first", first.encode() + b"\n"),
            ("canary-last", last.encode() + b"\n"),
        ]:
            total += count(body)
            report.append(self.scratch + f"/{name}".encode() + b"\x00%d" % count(body))
        for name, body in sorted(files.items()):
            total += count(body)
            report.append(f"{directory}/{name}".encode() + b"\x00%d" % count(body))
        status = (0 if total else 1) if self.grep_status is None else self.grep_status
        report.append(b"cairn-scan complete %d" % status)
        returncode = status if self.docker_status is None else self.docker_status
        return checks.Outcome(returncode, b"\n".join(report) + b"\n", self.stderr)


def exec_scan(runner: Any, component: bytes = SECRET, directory: str = PG_DIR) -> Any:
    return checks.scan(
        component,
        where="the PostgreSQL data directory",
        directory=directory,
        runner=runner,
        container="cairn-smoke-Ab3dE5fG7h-postgres",
        expected="PG_VERSION",
    )


def report_runner(directory_lines: Sequence[bytes]) -> Any:
    """A scanner report with correct fixed lines and canaries around the
    given lines of the directory."""

    def run(argv: Sequence[str], stdin: bytes | None, seconds: float) -> Any:
        lines = [
            b"cairn-scan scratch " + SCRATCH,
            b"cairn-scan patterns " + hashlib.sha256(stdin or b"").hexdigest().encode(),
            SCRATCH + b"/canary-first\x001",
            SCRATCH + b"/canary-last\x001",
            *directory_lines,
            b"cairn-scan complete 0",
        ]
        return checks.Outcome(0, b"\n".join(lines) + b"\n")

    return run


# ------------------------------------------------------------- the scan


def test_absent_needs_every_piece_of_positive_evidence() -> None:
    container = Container()
    verdict = exec_scan(container)
    assert verdict.code == checks.ABSENT
    assert verdict.message == (
        "secret component absent from the PostgreSQL data directory (2 files scanned)"
    )


def test_a_present_secret_is_found_and_named_without_the_secret() -> None:
    container = Container(
        {"PG_VERSION": b"17\n", "pg_wal/000000010000000000000001": b"x" + SECRET}
    )
    verdict = exec_scan(container)
    assert verdict.code == checks.FOUND
    assert "pg_wal/000000010000000000000001" in verdict.message
    assert SECRET.decode() not in verdict.message


def test_a_secret_in_a_file_name_is_found_and_redacted() -> None:
    container = Container({"PG_VERSION": b"17\n", f"t/{SECRET.decode()}": b"-\n"})
    verdict = exec_scan(container)
    assert verdict.code == checks.FOUND
    assert SECRET.decode() not in verdict.message
    assert "<secret component>" in verdict.message


@pytest.mark.parametrize("status", [0, 1])
def test_an_exit_status_without_the_sentinel_proves_nothing(status: int) -> None:
    for stdout in (b"", b"\n", b"cairn-scan complete 0\n"):
        verdict = exec_scan(Container(stdout=stdout, docker_status=status))
        assert verdict.code == checks.NOT_PROVEN


def test_a_report_without_its_last_newline_is_truncated() -> None:
    container = Container()
    whole = container(["docker", PG_DIR, "a", "b"], b"a\n" + SECRET + b"\nb\n", 1)
    verdict = exec_scan(Container(stdout=whole.stdout[:-1], docker_status=0))
    assert verdict.code == checks.NOT_PROVEN
    assert "truncated" in verdict.message


def test_zero_files_scanned_proves_nothing() -> None:
    verdict = exec_scan(Container({}))
    assert verdict.code == checks.NOT_PROVEN


def test_a_walk_that_missed_the_expected_file_proves_nothing() -> None:
    verdict = exec_scan(Container({"base/1/1259": b"rel\n"}))
    assert verdict.code == checks.NOT_PROVEN
    assert "PG_VERSION was not among the files scanned" in verdict.message


def test_docker_exit_125_proves_nothing() -> None:
    verdict = exec_scan(
        Container(
            stdout=b"",
            docker_status=125,
            stderr=b"Error response from daemon: No such container\n",
        )
    )
    assert verdict.code == checks.NOT_PROVEN
    assert "No such container" in verdict.message


def test_grep_status_2_proves_nothing_even_with_every_count_zero() -> None:
    verdict = exec_scan(Container(grep_status=2))
    assert verdict.code == checks.NOT_PROVEN
    assert "grep status 2" in verdict.message
    # A container whose exit and report disagree is not believed either.
    verdict = exec_scan(Container(grep_status=2, docker_status=0))
    assert verdict.code == checks.NOT_PROVEN


def test_a_timeout_proves_nothing() -> None:
    verdict = exec_scan(Container(stdout=b"", docker_status=None))
    assert verdict.code == checks.NOT_PROVEN
    assert "did not finish" in verdict.message


def test_a_tool_that_does_not_consume_stdin_proves_nothing() -> None:
    """A Docker or grep that never reads the patterns matches nothing and
    exits 1: the very answer an exit-status scan read as absent."""
    verdict = exec_scan(Container(transform=lambda _: b""))
    assert verdict.code == checks.NOT_PROVEN


def _first_line_lost(data: bytes) -> bytes:
    return data.split(b"\n", 1)[1]


def _last_line_lost(data: bytes) -> bytes:
    return b"".join(line + b"\n" for line in _lines(data)[:-1])


def _component_first_byte_replaced(data: bytes) -> bytes:
    first, component, last = _lines(data)
    return first + b"\n" + b"#" + component[1:] + b"\n" + last + b"\n"


def _reordered(data: bytes) -> bytes:
    return b"".join(line + b"\n" for line in reversed(_lines(data)))


def _canary_duplicated(data: bytes) -> bytes:
    return data + _lines(data)[-1] + b"\n"


def _only_the_last_canary(data: bytes) -> bytes:
    return _lines(data)[-1] + b"\n"


def _component_lost(data: bytes) -> bytes:
    first, _, last = _lines(data)
    return first + b"\n" + last + b"\n"


@pytest.mark.parametrize(
    "damage",
    [
        _first_line_lost,
        _last_line_lost,
        _component_first_byte_replaced,
        _reordered,
        _canary_duplicated,
        _only_the_last_canary,
        _component_lost,
    ],
)
def test_patterns_damaged_on_the_way_prove_nothing(
    damage: Callable[[bytes], bytes],
) -> None:
    """Whatever reaches grep must be exactly what was sent: the digest of
    its pattern file catches what the canaries alone cannot, a component
    corrupted or dropped between two canaries that both still match."""
    verdict = exec_scan(Container(transform=damage))
    assert verdict.code == checks.NOT_PROVEN
    assert "the patterns grep read are not the ones sent" in verdict.message


@pytest.mark.parametrize("keep", [0, 10, 40, 80])
def test_patterns_cut_short_on_the_way_prove_nothing(keep: int) -> None:
    """The failed producer: patterns cut anywhere."""
    verdict = exec_scan(Container(transform=lambda data: data[:keep]))
    assert verdict.code == checks.NOT_PROVEN


def test_a_canary_missed_or_counted_twice_proves_nothing() -> None:
    good = f"{PG_DIR}/PG_VERSION".encode() + b"\x000"
    for first, last in [(b"0", b"1"), (b"1", b"0"), (b"2", b"1"), (b"1", b"2")]:
        lines = [
            b"cairn-scan scratch " + SCRATCH,
            b"",  # digest, filled in below
            SCRATCH + b"/canary-first\x00" + first,
            SCRATCH + b"/canary-last\x00" + last,
            good,
            b"cairn-scan complete 0",
        ]

        def run(
            argv: Sequence[str], stdin: bytes | None, _: float, lines: Any = lines
        ) -> Any:
            digest = hashlib.sha256(stdin or b"").hexdigest().encode()
            lines[1] = b"cairn-scan patterns " + digest
            return checks.Outcome(0, b"\n".join(lines) + b"\n")

        verdict = exec_scan(run)
        assert verdict.code == checks.NOT_PROVEN
        assert "a canary was not detected exactly once" in verdict.message
    assert exec_scan(report_runner([good])).code == checks.ABSENT


@pytest.mark.parametrize(
    "line",
    [
        f"{PG_DIR}/../other",
        f"{PG_DIR}/",
        f"{PG_DIR}//PG_VERSION",
        f"{PG_DIR}/./PG_VERSION",
        f"{PG_DIR}/base/../PG_VERSION",
        f"{PG_DIR}/base/",
        f"{PG_DIR}x/PG_VERSION",
        "/etc/passwd",
    ],
)
def test_a_report_line_out_of_scope_or_not_normal_is_malformed(line: str) -> None:
    good = f"{PG_DIR}/PG_VERSION".encode() + b"\x000"
    verdict = exec_scan(report_runner([good, line.encode() + b"\x000"]))
    assert verdict.code == checks.NOT_PROVEN
    assert "outside its scope" in verdict.message


@pytest.mark.parametrize(
    "lines",
    [
        [f"{PG_DIR}/PG_VERSION:0".encode()],
        [f"{PG_DIR}/PG_VERSION\x00x".encode()],
        [f"{PG_DIR}/PG_VERSION\x000".encode()] * 2,
    ],
)
def test_a_malformed_or_repeated_report_line_proves_nothing(lines: list[bytes]) -> None:
    assert exec_scan(report_runner(lines)).code == checks.NOT_PROVEN


@pytest.mark.parametrize("directory", ["/tmp", "/tmp/cairn-scan.Sim0000000/inner"])
def test_a_scratch_directory_overlapping_the_scope_proves_nothing(
    directory: str,
) -> None:
    files = {"PG_VERSION": b"17\n"}
    verdict = exec_scan(Container(files), directory=directory)
    assert verdict.code == checks.NOT_PROVEN
    assert "overlaps its scope" in verdict.message


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\n",
        b"   \n",
        b" \t \n",
        SECRET,
        SECRET + b"\n\n",
        b"a\nb\n",
        b"a\x00b\n",
        b"x" * 1025 + b"\n",
        b"x" * 100_000 + b"\n",
    ],
)
def test_an_empty_blank_long_or_malformed_component_is_refused(raw: bytes) -> None:
    container = Container()
    errors = io.StringIO()
    status = checks.main(
        ["scan", "--where", "w", "--container", "c", "--dir", PG_DIR]
        + ["--expect-file", "PG_VERSION"],
        runner=container,
        stdin=io.BytesIO(raw),
        stdout=io.StringIO(),
        stderr=errors,
    )
    assert status == checks.NOT_PROVEN
    assert container.calls == []
    assert "was refused" in errors.getvalue()


def test_a_component_at_the_length_bound_is_read() -> None:
    assert checks.read_component(io.BytesIO(b"x" * 1024 + b"\n")) == b"x" * 1024


def test_the_secret_never_reaches_an_argument_and_is_framed_by_canaries() -> None:
    container = Container()
    assert exec_scan(container).code == checks.ABSENT
    (call,) = container.calls
    assert not any(SECRET in argument.encode() for argument in call.argv)
    first, last = call.argv[-2:]
    assert re.fullmatch(r"cairn-scan-canary-[0-9a-f]{32}", first)
    assert re.fullmatch(r"cairn-scan-canary-[0-9a-f]{32}", last)
    assert first != last
    assert call.stdin == first.encode() + b"\n" + SECRET + b"\n" + last.encode() + b"\n"
    assert call.argv[:7] == [
        "docker",
        "exec",
        "--interactive",
        "--user",
        "0:0",
        "cairn-smoke-Ab3dE5fG7h-postgres",
        "sh",
    ]
    assert call.argv[7:9] == ["-c", checks.SCANNER]
    assert call.argv[-3] == PG_DIR
    assert SECRET.decode() not in checks.SCANNER


def test_each_scan_has_fresh_canaries() -> None:
    container = Container()
    exec_scan(container)
    exec_scan(container)
    assert container.calls[0].argv[-2:] != container.calls[1].argv[-2:]


def test_the_image_mode_plants_a_marker_reads_it_and_removes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    container = Container({})

    def no_chmod_by_path(*_: Any) -> None:
        raise AssertionError("the marker's mode is set by path")

    monkeypatch.setattr(checks.os, "chmod", no_chmod_by_path)
    umask = os.umask(0o077)
    try:
        verdict = checks.scan(
            SECRET,
            where="on-disk catalogue state",
            directory="/var/lib/cairn",
            runner=container,
            image="cairn:test",
            name="cairn-smoke-Ab3dE5fG7h-secret-scan",
            bind=str(data),
        )
    finally:
        os.umask(umask)
    assert verdict.code == checks.ABSENT, verdict.message
    assert verdict.message.endswith("(1 files scanned)")
    ((marker, mode),) = container.bound.items()
    assert marker.startswith(".cairn-smoke-scan-marker-")
    assert mode == 0o644
    assert list(data.iterdir()) == []
    (call,) = container.calls
    assert not any(SECRET in argument.encode() for argument in call.argv)
    assert call.argv[:16] == [
        "docker",
        "run",
        "--rm",
        "--interactive",
        "--pull=never",
        "--name",
        "cairn-smoke-Ab3dE5fG7h-secret-scan",
        "--user",
        "0:0",
        "--read-only",
        "--network",
        "none",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid",
        "--entrypoint",
        "sh",
    ]
    assert call.argv[16:19] == [
        "--mount",
        f"type=bind,src={data},dst=/var/lib/cairn,readonly",
        "cairn:test",
    ]


def test_the_image_mode_finds_a_secret_in_the_bound_directory(tmp_path: Path) -> None:
    (tmp_path / "leak").write_bytes(b"prefix " + SECRET + b" suffix\n")
    verdict = checks.scan(
        SECRET,
        where="on-disk catalogue state",
        directory="/var/lib/cairn",
        runner=Container({}),
        image="cairn:test",
        name="n",
        bind=str(tmp_path),
    )
    assert verdict.code == checks.FOUND
    assert verdict.message.endswith(": leak")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["leak"]


def test_the_image_mode_without_its_marker_proves_nothing(tmp_path: Path) -> None:
    verdict = checks.scan(
        SECRET,
        where="on-disk catalogue state",
        directory="/var/lib/cairn",
        runner=Container({}),
        image="cairn:test",
        name="n",
        bind=str(tmp_path / "missing"),
    )
    assert verdict.code == checks.NOT_PROVEN
    assert "could not write its marker" in verdict.message


def scan_cli(
    arguments: Sequence[str], runner: Any, raw: bytes = SECRET + b"\n"
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    status = checks.main(
        ["scan", *arguments],
        runner=runner,
        stdin=io.BytesIO(raw),
        stdout=out,
        stderr=err,
    )
    return status, out.getvalue(), err.getvalue()


EXEC_ARGUMENTS = [
    "--where",
    "the PostgreSQL data directory",
    "--container",
    "c",
    "--dir",
    PG_DIR,
    "--expect-file",
    "PG_VERSION",
]


def test_the_scan_command_exits_0_1_2() -> None:
    assert scan_cli(EXEC_ARGUMENTS, Container())[0] == 0
    status, out, err = scan_cli(
        EXEC_ARGUMENTS, Container({"PG_VERSION": b"17\n", "f": SECRET})
    )
    assert (status, out) == (1, "")
    assert err == "secret component was found in the PostgreSQL data directory: f\n"
    status, _, err = scan_cli(EXEC_ARGUMENTS, Container(transform=lambda _: b""))
    assert status == 2
    assert err.startswith(
        "the secret scan of the PostgreSQL data directory did not run"
    )


@pytest.mark.parametrize(
    "arguments",
    [
        ["--where", "w", "--container", "c", "--dir", PG_DIR],
        ["--where", "w", "--container", "c", "--dir", "rel", "--expect-file", "f"],
        ["--where", "w", "--container", "c", "--dir", PG_DIR + "/"]
        + ["--expect-file", "f"],
        ["--where", "w", "--container", "c", "--dir", "//var/lib"]
        + ["--expect-file", "f"],
        ["--where", "w", "--container", "c", "--dir", "/var/./lib"]
        + ["--expect-file", "f"],
        ["--where", "w", "--container", "c", "--dir", PG_DIR, "--expect-file", "../f"],
        ["--where", "w", "--container", "c", "--dir", PG_DIR, "--expect-file", "a//f"],
        ["--where", "w", "--container", "c", "--dir", PG_DIR, "--expect-file", "f"]
        + ["--name", "n"],
        ["--where", "w", "--image", "i", "--dir", PG_DIR, "--bind", "/tmp/x"],
        ["--where", "w", "--image", "i", "--dir", PG_DIR, "--name", "n"],
        ["--where", "w", "--image", "i", "--dir", PG_DIR, "--name", "n"]
        + ["--bind", "/tmp/a,b"],
        ["--where", "w", "--image", "i", "--dir", PG_DIR, "--name", "n"]
        + ["--bind", "/nonexistent-cairn-smoke-bind"],
        ["--where", "w", "--image", "i", "--dir", PG_DIR, "--name", "bad name"]
        + ["--bind", "/tmp/x"],
        ["--where", "w", "--image", "i", "--container", "c", "--dir", PG_DIR],
    ],
)
def test_a_malformed_scan_command_is_refused_before_docker(
    arguments: list[str],
) -> None:
    container = Container()
    assert scan_cli(arguments, container)[0] == 2
    assert container.calls == []


def test_a_bind_source_that_is_a_link_is_refused(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    arguments = ["--where", "w", "--image", "i", "--dir", PG_DIR, "--name", "n"]
    container = Container()
    status, _, err = scan_cli([*arguments, "--bind", str(tmp_path / "link")], container)
    assert status == 2
    assert "resolves elsewhere" in err
    assert container.calls == []


# ------------------------------------------- the scanner, run for real


def _filesystem(path: str) -> str:
    completed = subprocess.run(
        ["stat", "-f", "-c", "%T", path], capture_output=True, text=True
    )
    return completed.stdout.strip()


SHM = "/dev/shm"
needs_real_scanner = pytest.mark.skipif(
    shutil.which("grep") is None
    or b"GNU grep"
    not in subprocess.run(["grep", "--version"], capture_output=True).stdout
    or not os.path.isdir(SHM)
    or _filesystem(SHM) != "tmpfs",
    reason="the scanner needs GNU grep and a tmpfs at /dev/shm",
)


def local_runner(
    calls: list[Call],
    *,
    scratch_base: str = SHM,
    edit: Callable[[str], str] = lambda scanner: scanner,
    damage: Callable[[bytes], bytes] = lambda data: data,
) -> Any:
    """Runs the scanner on this host's sh and grep in place of the
    container: everything from ``-c`` on is the container's command. Its
    scratch moves from the container's tmpfs /tmp to ``scratch_base``."""

    def run(argv: Sequence[str], stdin: bytes | None, seconds: float) -> Any:
        calls.append(Call(list(argv), stdin, seconds))
        command = list(argv[list(argv).index("-c") :])
        assert command[1] == checks.SCANNER
        command[1] = edit(
            checks.SCANNER.replace("/tmp/cairn-scan.", f"{scratch_base}/cairn-scan.")
        )
        outcome = checks.run_bounded(["sh", *command], damage(stdin or b""), 30)
        first = outcome.stdout.split(b"\n", 1)[0]
        if first.startswith(b"cairn-scan scratch "):
            calls[-1].scratch = first.removeprefix(b"cairn-scan scratch ").decode()
        return outcome

    return run


def _real_data(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    (data / "base" / "1").mkdir(parents=True)
    (data / "PG_VERSION").write_bytes(b"17\n")
    (data / "base" / "1" / "1259").write_bytes(b"\x00\xff binary \x00 page\n" * 50)
    return data


def _real_scan(data: Path, runner: Any, component: bytes = SECRET) -> Any:
    return checks.scan(
        component,
        where="w",
        directory=str(data),
        runner=runner,
        container="c",
        expected="PG_VERSION",
    )


@needs_real_scanner
def test_the_scanner_proves_absence_and_finds_a_literal_component(
    tmp_path: Path,
) -> None:
    data = _real_data(tmp_path)
    # A component that is a regular expression and an option, read literally.
    component = b"-e.*[a-z]+\\(x)$"
    (data / "near-miss").write_bytes(b"-eXXXa)\n-e.*[a-z]+\\(x\n")
    calls: list[Call] = []

    verdict = _real_scan(data, local_runner(calls), component)
    assert verdict.code == checks.ABSENT, verdict.message
    assert verdict.message == "secret component absent from w (3 files scanned)"

    (data / "base" / "1" / "2619").write_bytes(b"\x00junk" + component + b"\x00\n")
    verdict = _real_scan(data, local_runner(calls), component)
    assert verdict.code == checks.FOUND, verdict.message
    assert verdict.message == "secret component was found in w: base/1/2619"
    assert all(component.decode() not in " ".join(call.argv) for call in calls)
    for call in calls:
        assert call.scratch is not None and not os.path.lexists(call.scratch)


@needs_real_scanner
def test_the_real_scanner_with_its_first_line_read_away_proves_nothing(
    tmp_path: Path,
) -> None:
    """Val's probe: a shell ``read`` before the pattern file is written
    swallows the first line. The digest, and the first canary, see it."""
    data = _real_data(tmp_path)
    marker = 'cat >"$scratch/patterns"'
    assert checks.SCANNER.count(marker) == 1

    def read_first(scanner: str) -> str:
        return scanner.replace(marker, "IFS= read -r lost\n" + marker)

    verdict = _real_scan(data, local_runner([], edit=read_first))
    assert verdict.code == checks.NOT_PROVEN, verdict.message
    assert "the patterns grep read are not the ones sent" in verdict.message


@needs_real_scanner
@pytest.mark.parametrize(
    "damage",
    [
        lambda _: b"",
        _first_line_lost,
        _last_line_lost,
        _component_first_byte_replaced,
        _component_lost,
        _only_the_last_canary,
    ],
)
def test_the_real_scanner_with_damaged_patterns_proves_nothing(
    tmp_path: Path, damage: Callable[[bytes], bytes]
) -> None:
    verdict = _real_scan(_real_data(tmp_path), local_runner([], damage=damage))
    assert verdict.code == checks.NOT_PROVEN, verdict.message


@needs_real_scanner
def test_the_real_scanner_refuses_scratch_off_tmpfs(tmp_path: Path) -> None:
    if _filesystem(str(tmp_path)) == "tmpfs":
        pytest.skip("this host's temporary directory is itself a tmpfs")
    verdict = _real_scan(
        _real_data(tmp_path), local_runner([], scratch_base=str(tmp_path))
    )
    assert verdict.code == checks.NOT_PROVEN
    assert "is not on tmpfs" in verdict.message
    assert not list(tmp_path.glob("cairn-scan.*"))


@needs_real_scanner
def test_the_real_scanner_on_an_unreadable_directory_proves_nothing(
    tmp_path: Path,
) -> None:
    verdict = _real_scan(tmp_path / "absent", local_runner([]))
    assert verdict.code == checks.NOT_PROVEN
    assert "grep status 2" in verdict.message


def _docker_image(reference: str) -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        probe = subprocess.run(
            ["docker", "image", "inspect", reference],
            capture_output=True,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        return False
    return probe.returncode == 0


def _postgres_image() -> str:
    for line in (ROOT / "deploy" / "images.lock").read_text().splitlines():
        if line.startswith("POSTGRES_IMAGE="):
            return line.removeprefix("POSTGRES_IMAGE=")
    raise AssertionError("deploy/images.lock pins no POSTGRES_IMAGE")


def test_the_scanner_in_the_pinned_postgresql_image(tmp_path: Path) -> None:
    """Optional: runs only where Docker has the pinned image already."""
    image = _postgres_image()
    if not _docker_image(image):
        pytest.skip("needs Docker and the pinned PostgreSQL image loaded")
    tmp_path.chmod(0o755)
    bind = os.path.realpath(tmp_path)
    name = f"cairn-smoke-test-{uuid.uuid4().hex[:12]}"
    try:
        arguments = dict(
            where="w",
            directory="/var/lib/cairn",
            runner=checks.run_bounded,
            image=image,
            name=name,
            bind=bind,
        )
        verdict = checks.scan(SECRET, **arguments)
        assert verdict.code == checks.ABSENT, verdict.message
        leak = tmp_path / "leak"
        leak.write_bytes(b"\x00" + SECRET + b"\x00")
        leak.chmod(0o644)
        verdict = checks.scan(SECRET, **arguments)
        assert verdict.code == checks.FOUND, verdict.message
        assert verdict.message == "secret component was found in w: leak"
    finally:
        assert checks.clean_up([("container", name)], runner=checks.run_bounded) == []


# ---------------------------------------------------------- the clean-up


class Docker:
    """Docker's resources by kind, with removals and listings that can be
    made to fail, hang or leave the resource behind."""

    def __init__(self, **present: list[str]) -> None:
        self.present = {kind: set(present.get(f"{kind}s", [])) for kind in checks.KINDS}
        self.stuck: set[str] = set()
        self.rm_status: int | None = 0
        self.ls_status: dict[str, int | None] = {}
        self.ls_stdout: dict[str, bytes] = {}
        self.version: Any = checks.Outcome(0, b"27.3.1\n")
        self.calls: list[Call] = []

    def __call__(self, argv: Sequence[str], stdin: bytes | None, seconds: float) -> Any:
        self.calls.append(Call(list(argv), stdin, seconds))
        assert argv[0] == "docker"
        if argv[1] == "version":
            return self.version
        kind, verb = argv[1], argv[2]
        if verb == "rm":
            name = argv[-1]
            if name not in self.stuck:
                self.present[kind].discard(name)
            return checks.Outcome(self.rm_status, b"", b"No such object\n")
        assert verb == "ls"
        status = self.ls_status.get(kind, 0)
        if status != 0:
            return checks.Outcome(status, b"", b"")
        listing = self.ls_stdout.get(
            kind, "".join(f"{name}\n" for name in sorted(self.present[kind])).encode()
        )
        return checks.Outcome(0, listing, b"")


SUFFIX = "tmp.Ab3dE5"
CONTAINER = f"cairn-smoke-{SUFFIX}-postgres"
VOLUME = f"cairn-smoke-{SUFFIX}-secrets"
NETWORK = f"cairn-smoke-{SUFFIX}"
RESOURCES = [("container", CONTAINER), ("volume", VOLUME), ("network", NETWORK)]


def test_everything_removed_reports_nothing() -> None:
    docker = Docker(containers=[CONTAINER], volumes=[VOLUME], networks=[NETWORK])
    assert checks.clean_up(RESOURCES, runner=docker) == []
    assert all(not names for names in docker.present.values())
    assert [call.argv for call in docker.calls] == [
        ["docker", "container", "rm", "--force", CONTAINER],
        ["docker", "container", "ls", "--all", "--format", "{{.Names}}"],
        ["docker", "volume", "rm", "--force", VOLUME],
        ["docker", "volume", "ls", "--format", "{{.Name}}"],
        ["docker", "network", "rm", NETWORK],
        ["docker", "network", "ls", "--format", "{{.Name}}"],
    ]
    assert all(call.stdin is None for call in docker.calls)
    assert [call.seconds for call in docker.calls] == [15, 10] * 3


def test_a_resource_left_behind_is_reported() -> None:
    docker = Docker(containers=[CONTAINER], volumes=[VOLUME], networks=[NETWORK])
    docker.stuck.add(VOLUME)
    assert checks.clean_up(RESOURCES, runner=docker) == [f"volume {VOLUME}"]


@pytest.mark.parametrize("status", [1, 125, None])
def test_a_failed_listing_is_not_confirmed_not_absent(status: int | None) -> None:
    docker = Docker()
    docker.ls_status["container"] = status
    assert checks.clean_up(RESOURCES, runner=docker) == [
        f"container {CONTAINER} (removal not confirmed)"
    ]


@pytest.mark.parametrize(
    "listing",
    [
        b"\xff\xfe\n",
        # The last record without its newline: the name, a character short.
        b"bridge\n" + VOLUME[:-1].encode(),
        b"bridge\n" + VOLUME.encode(),
        VOLUME[:5].encode() + b"\x00" + VOLUME[5:].encode() + b"\n",
        b"bridge\n\nhost\n",
        b" bridge\n",
        b"bridge \n",
        b"br idge\n",
        b"\n",
    ],
)
def test_a_damaged_successful_listing_is_not_confirmed(listing: bytes) -> None:
    docker = Docker(volumes=[VOLUME])
    docker.stuck.add(VOLUME)
    docker.ls_stdout["volume"] = listing
    assert checks.clean_up([("volume", VOLUME)], runner=docker) == [
        f"volume {VOLUME} (removal not confirmed)"
    ]


@pytest.mark.parametrize(
    "listing", [b"a,\n", b",a\n", b"a,,b\n", b"a, b\n", b"other/alias\n"]
)
def test_a_damaged_container_record_is_not_confirmed(listing: bytes) -> None:
    docker = Docker()
    docker.ls_stdout["container"] = listing
    assert checks.clean_up([("container", CONTAINER)], runner=docker) == [
        f"container {CONTAINER} (removal not confirmed)"
    ]


def test_an_empty_successful_listing_is_empty() -> None:
    """The one accepted assumption: Docker that answers 0 with no records
    has no such resource."""
    docker = Docker()
    assert checks.listed_names(checks.Outcome(0, b""), "volume") == set()
    assert checks.clean_up(RESOURCES, runner=docker) == []


def test_names_are_compared_literally_not_as_patterns_or_prefixes() -> None:
    """The mktemp name's dot is no wildcard, and a longer or shorter name
    is another resource, whichever side of the comparison it is on."""
    others = [
        "cairn-smoke-tmpXAb3dE5-postgres",
        f"{CONTAINER}-old",
        f"x{CONTAINER}",
        CONTAINER[:-1],
    ]
    docker = Docker(containers=[CONTAINER, *others])
    assert checks.clean_up([("container", CONTAINER)], runner=docker) == []
    assert docker.present["container"] == set(others)

    docker = Docker(containers=others)
    docker.ls_stdout["container"] = (
        "\n".join(others).encode() + b"\n" + f"a,{CONTAINER}\n".encode()
    )
    assert checks.clean_up([("container", CONTAINER)], runner=docker) == [
        f"container {CONTAINER}"
    ]


@pytest.mark.parametrize("status", [1, 125, None])
def test_a_failed_removal_of_a_resource_that_is_gone_is_removed(
    status: int | None,
) -> None:
    docker = Docker()
    docker.rm_status = status
    assert checks.clean_up(RESOURCES, runner=docker) == []


def test_a_name_docker_cannot_hold_is_not_confirmed() -> None:
    docker = Docker()
    assert checks.clean_up(
        [("volume", ""), ("container", "--all"), ("network", "a b")], runner=docker
    ) == [
        "container '--all' (not a Docker name; removal not confirmed)",
        "volume '' (not a Docker name; removal not confirmed)",
        "network 'a b' (not a Docker name; removal not confirmed)",
    ]
    assert not any(call.argv[2] == "rm" for call in docker.calls)


SCRATCH_NAME = "cairn-smoke.Ab3dE5fG7h"


def _refused_paths(tmp_path: Path) -> list[str]:
    real = tmp_path / SCRATCH_NAME
    real.mkdir()
    (tmp_path / "cairn-smoke.root-link1").symlink_to("/")
    (tmp_path / "cairn-smoke.link0link0").symlink_to(real)
    (tmp_path / "cairn-smoke.short").mkdir()
    (tmp_path / "cairn-smoke.File000000").write_text("")
    return [
        "/",
        "//",
        "///",
        "/.",
        "/..",
        "/tmp/..",
        "/tmp",
        str(Path.home()),
        str(tmp_path / "cairn-smoke.root-link1"),
        str(tmp_path / "cairn-smoke.link0link0"),
        f"{tmp_path}/./{SCRATCH_NAME}",
        f"{tmp_path}//{SCRATCH_NAME}",
        f"{tmp_path}/{SCRATCH_NAME}/",
        f"{tmp_path}/x/../{SCRATCH_NAME}",
        str(tmp_path / "cairn-smoke.short"),
        str(tmp_path / "cairn-smoke.File000000"),
        str(tmp_path),
        "relative/" + SCRATCH_NAME,
    ]


def test_clean_up_removes_no_directory_it_cannot_prove_is_the_scratch(
    tmp_path: Path,
) -> None:
    removed: list[str] = []
    for path in _refused_paths(tmp_path):
        entry = checks.clean_up(
            [], runner=Docker(), directory=path, remove_tree=removed.append
        )
        assert len(entry) == 1, path
        assert entry[0].startswith(f"directory {path} (not removed: "), entry
    assert removed == []


def test_clean_up_removes_the_scratch_directory_it_can_prove(tmp_path: Path) -> None:
    scratch = tmp_path / SCRATCH_NAME
    (scratch / "instance-one" / "data").mkdir(parents=True)
    removed: list[str] = []
    entry = checks.clean_up(
        [], runner=Docker(), directory=str(scratch), remove_tree=removed.append
    )
    assert removed == [str(scratch)]
    assert entry == [f"directory {scratch}"]  # the mocked removal removed nothing
    assert checks.clean_up([], runner=Docker(), directory=str(scratch)) == []
    assert not scratch.exists()
    assert checks.clean_up([], runner=Docker(), directory=str(scratch)) == []


def test_a_scratch_directory_behind_a_linked_parent_is_refused(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / SCRATCH_NAME).mkdir()
    (tmp_path / "linked").symlink_to(tmp_path / "real")
    path = str(tmp_path / "linked" / SCRATCH_NAME)
    assert checks.scratch_refusal(path) == (
        f"resolves elsewhere ({tmp_path / 'real' / SCRATCH_NAME})"
    )


def test_a_scratch_directory_just_below_the_root_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No such directory can be made here, so the file system is faked:
    a canonical, well-named directory of this user, one level down."""
    monkeypatch.setattr(checks.os.path, "realpath", lambda path, strict: path)
    assert checks.scratch_refusal(f"/{SCRATCH_NAME}") == "too near the root"


def test_a_scratch_directory_of_another_owner_is_refused(tmp_path: Path) -> None:
    scratch = tmp_path / SCRATCH_NAME
    scratch.mkdir()
    assert checks.scratch_refusal(str(scratch)) is None
    assert checks.scratch_refusal(str(scratch), uid=os.getuid() + 1) == (
        "not owned by this user"
    )


def test_a_refused_directory_does_not_keep_any_docker_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checks, "ignore_interrupts", lambda: None)
    docker = Docker(containers=[CONTAINER], volumes=[VOLUME], networks=[NETWORK])
    errors = io.StringIO()
    status = checks.main(
        ["cleanup", "--container", CONTAINER, "--volume", VOLUME]
        + ["--network", NETWORK, "--directory", "//"],
        runner=docker,
        stderr=errors,
    )
    assert status == 1
    assert all(not names for names in docker.present.values())
    assert errors.getvalue() == (
        "image smoke clean-up incomplete; remove by hand:\n"
        "  directory // (not removed: not a canonical absolute path)\n"
    )


def test_the_report_is_the_scripts_text_in_the_scripts_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checks, "ignore_interrupts", lambda: None)
    monkeypatch.setattr(checks.shutil, "rmtree", lambda *_, **__: None)
    scratch = tmp_path / SCRATCH_NAME
    scratch.mkdir()
    docker = Docker(containers=["a", "b"], volumes=[VOLUME])
    docker.stuck.update({"b", VOLUME})
    docker.ls_status["network"] = 1
    errors = io.StringIO()
    status = checks.main(
        ["cleanup", "--network", NETWORK, "--volume", VOLUME, "--container", "a"]
        + ["--container", "b", "--directory", str(scratch)],
        runner=docker,
        stdout=io.StringIO(),
        stderr=errors,
    )
    assert status == 1
    assert errors.getvalue() == (
        "image smoke clean-up incomplete; remove by hand:\n"
        "  container b\n"
        f"  volume {VOLUME}\n"
        f"  network {NETWORK} (removal not confirmed)\n"
        f"  directory {scratch}\n"
    )


def test_the_cleanup_command_exits_0_when_all_is_gone_and_2_when_misused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ignored: list[bool] = []
    monkeypatch.setattr(checks, "ignore_interrupts", lambda: ignored.append(True))
    errors = io.StringIO()
    assert (
        checks.main(
            ["cleanup", "--container", CONTAINER],
            runner=Docker(containers=[CONTAINER]),
            stderr=errors,
        )
        == 0
    )
    assert errors.getvalue() == ""
    assert ignored == [True]
    assert checks.main(["cleanup"], runner=Docker(), stderr=io.StringIO()) == 2


FAKE_DOCKER = """#!/bin/sh
printf '%s\\n' "$*" >>"$FAKE_DOCKER_LOG"
case "$2" in
	rm) sleep 0.4 ;;
esac
exit 0
"""


def test_signals_during_cleanup_neither_stop_nor_silence_it(tmp_path: Path) -> None:
    """INT, TERM and HUP, sent while it runs, are ignored: every removal
    and listing still happens and the run ends with its own answer."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(FAKE_DOCKER)
    fake.chmod(0o755)
    log = tmp_path / "docker.log"
    environment = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "FAKE_DOCKER_LOG": str(log),
    }
    names = [f"cairn-smoke-{SUFFIX}-{n}" for n in ("one", "two", "three")]
    process = subprocess.Popen(
        [sys.executable, "-I", str(SCRIPT), "cleanup"]
        + [argument for name in names for argument in ("--container", name)]
        + ["--volume", VOLUME],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10
        while not log.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert log.exists()
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            process.send_signal(number)
            time.sleep(0.05)
        stdout, stderr = process.communicate(timeout=20)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert process.returncode == 0, stderr
    assert (stdout, stderr) == (b"", b"")
    assert log.read_text().splitlines() == [
        *(f"container rm --force {name}" for name in names),
        "container ls --all --format {{.Names}}",
        f"volume rm --force {VOLUME}",
        "volume ls --format {{.Name}}",
    ]


def test_a_docker_stub_that_ignores_stdin_fails_the_scan_command(
    tmp_path: Path,
) -> None:
    """The whole command, as the script runs it, against a docker that
    reads nothing, exits 1 or 0, and records its arguments and environment."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    record = tmp_path / "record"
    for status in (0, 1):
        fake = bin_dir / "docker"
        fake.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "$@" >"{record}"\n'
            f'cat /proc/$$/environ >>"{record}"\nexit {status}\n'
        )
        fake.chmod(0o755)
        completed = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "scan", *EXEC_ARGUMENTS],
            input=SECRET + b"\n",
            env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
            capture_output=True,
            timeout=30,
        )
        assert completed.returncode == 2
        assert b"did not run" in completed.stderr
        assert SECRET not in record.read_bytes()
        assert SECRET not in completed.stdout + completed.stderr


# ------------------------------------------------------------ selfcheck


def test_an_old_interpreter_is_refused_with_a_message() -> None:
    assert checks.python_refusal((3, 9, 18)) == (
        "smoke_image_checks.py needs Python 3.12 or later; python3 is 3.9.18"
    )
    assert checks.python_refusal((3, 11, 9)) is not None
    assert checks.python_refusal((3, 12, 0)) is None
    assert checks.python_refusal((3, 14, 7)) is None
    docker = Docker()
    assert checks.selfcheck(runner=docker, version=(3, 9, 18)) == [
        "smoke_image_checks.py needs Python 3.12 or later; python3 is 3.9.18"
    ]
    assert docker.calls == []


def test_an_old_interpreter_reads_far_enough_to_say_so() -> None:
    """The module parses as Python 3.7 and refuses, as its own main, before
    anything 3.7 to 3.11 could not run."""
    source = SCRIPT.read_text(encoding="utf-8")
    ast.parse(source, feature_version=(3, 7))
    program = (
        "import sys\n"
        "sys.version_info = (3, 9, 18, 'final', 0)\n"
        f"source = open({str(SCRIPT)!r}).read()\n"
        "exec(compile(source, 'smoke_image_checks.py', 'exec'), {'__name__': '__main__'})\n"
        "print('not refused')\n"
    )
    completed = subprocess.run(
        [sys.executable, "-I", "-c", program],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 2
    assert completed.stdout == ""
    assert completed.stderr == (
        "smoke_image_checks.py needs Python 3.12 or later; python3 is 3.9.18\n"
    )


def test_selfcheck_needs_a_docker_that_answers(tmp_path: Path) -> None:
    docker = Docker()
    assert checks.selfcheck(runner=docker) == []
    assert docker.calls[0].argv == [
        "docker",
        "version",
        "--format",
        "{{.Server.Version}}",
    ]
    for outcome in (
        checks.Outcome(1, b"", b"Cannot connect"),
        checks.Outcome(None),
        checks.Outcome(0, b"\n"),
    ):
        docker.version = outcome
        assert checks.selfcheck(runner=docker) == ["docker does not answer here"]


def test_selfcheck_refuses_a_scratch_directory_clean_up_would_refuse(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / SCRATCH_NAME
    scratch.mkdir()
    assert checks.selfcheck(runner=Docker(), directory=str(scratch)) == []
    (problem,) = checks.selfcheck(
        runner=Docker(), directory=f"{tmp_path}/./{SCRATCH_NAME}"
    )
    assert problem.startswith("clean-up would refuse the scratch directory ")
    errors = io.StringIO()
    status = checks.main(
        ["selfcheck", "--directory", "/tmp/."], runner=Docker(), stderr=errors
    )
    assert status == 2
    assert errors.getvalue().startswith("smoke preflight: clean-up would refuse")


# --------------------------------------------------------- bounded runs


def test_run_bounded_feeds_stdin_and_reports_status() -> None:
    outcome = checks.run_bounded(["sh", "-c", "cat; exit 3"], b"in\n", 10)
    assert outcome == checks.Outcome(3, b"in\n", b"")


def test_run_bounded_kills_at_its_deadline() -> None:
    started = time.monotonic()
    outcome = checks.run_bounded(["sleep", "30"], None, 0.3)
    assert outcome.status is None
    assert time.monotonic() - started < 10


def test_run_bounded_reports_a_command_that_cannot_start(tmp_path: Path) -> None:
    outcome = checks.run_bounded([str(tmp_path / "no-docker")], None, 1)
    assert outcome.status is None
    assert b"could not start" in outcome.stderr


# --------------------------------------- the script's own code, under bash


SMOKE_TEXT = SMOKE.read_text(encoding="utf-8")


def _function(name: str) -> str:
    """One function of scripts/smoke-image, as written there."""
    match = re.search(
        rf"^{name}\(\) {{\n.*?^}}\n", SMOKE_TEXT, re.MULTILINE | re.DOTALL
    )
    assert match is not None, name
    return match.group(0)


def _statement(start: str) -> str:
    """The top-level statement of scripts/smoke-image that begins with
    ``start``, its continuation lines included."""
    lines = SMOKE_TEXT.splitlines()
    (index,) = [i for i, line in enumerate(lines) if line.startswith(start)]
    statement = [lines[index]]
    while statement[-1].endswith(("\\", "||")):
        index += 1
        statement.append(lines[index])
    return "\n".join(statement) + "\n"


STUB = """import json, os, sys
record = {
    "argv": sys.argv[1:],
    "stdin": sys.stdin.buffer.read().decode("latin-1") if sys.argv[1] == "scan" else "",
    "component_in_environment": "component" in os.environ,
    "secret_in_environment": any(
        SECRET in value for value in os.environb.values()
    ),
}
with open(os.environ["STUB_RECORD"], "a") as out:
    out.write(json.dumps(record) + "\\n")
status = os.environ.get("STUB_STATUS", "0")
if sys.argv[1] == "selfcheck" and "--directory" in sys.argv:
    status = os.environ.get("STUB_DIRECTORY_STATUS", status)
sys.exit(int(status))
"""


@pytest.fixture
def stub_repo(tmp_path: Path) -> Path:
    """A repository whose helper is a stub that records each call."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "smoke_image_checks.py").write_text(
        f"SECRET = {SECRET!r}\n" + STUB
    )
    shutil.copy(SMOKE, repo / "scripts" / "smoke-image")
    return repo


def _records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _harness(repo: Path, body: str, *, override: str = "") -> str:
    return (
        "set -euo pipefail\n"
        f"repo_root={repo}\n"
        + _statement("unset -v component")
        + _statement("smoke_checks=(")
        + override
        + _function("fail")
        + _function("require_secret_absent_from_data")
        + _function("cleanup")
        + body
    )


def _bash(
    script: str, tmp_path: Path, arguments: Sequence[str] = (), **environment: str
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["bash", "-c", script, "harness", *arguments],
        env={
            "PATH": os.environ["PATH"],
            "STUB_RECORD": str(tmp_path / "record"),
            **environment,
        },
        capture_output=True,
        timeout=60,
    )


SCAN_BODY = (
    "postgres_container=pg\n"
    "secret_scan_container=scan\n"
    "IMAGE=img\n"
    'require_secret_absent_from_data /data "$1"\n'
    "echo reached\n"
)


def test_the_scan_call_sites_pass_only_on_the_helpers_proof(
    stub_repo: Path, tmp_path: Path
) -> None:
    script = _harness(stub_repo, SCAN_BODY)
    completed = _bash(script, tmp_path, [SECRET.decode()], STUB_STATUS="0")
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == b"reached\n"
    records = _records(tmp_path / "record")
    assert [record["argv"][:2] for record in records] == [
        ["scan", "--where"],
        ["scan", "--where"],
    ]
    assert all(record["stdin"] == SECRET.decode() + "\n" for record in records)
    assert all(SECRET.decode() not in " ".join(r["argv"]) for r in records)

    for status in ("1", "2", "126"):
        (tmp_path / "record").unlink()
        completed = _bash(script, tmp_path, [SECRET.decode()], STUB_STATUS=status)
        assert completed.returncode == 1
        assert b"reached" not in completed.stdout
        assert completed.stderr.startswith(
            b"image smoke failed: the secret scan did not prove the component absent"
        )
        assert len(_records(tmp_path / "record")) == 1


def test_a_here_string_that_cannot_be_set_up_fails_the_call_site(
    stub_repo: Path, tmp_path: Path
) -> None:
    """With no descriptor left for the here-string, bash runs nothing and
    answers 1: the script's own call site must take it as a failure."""
    body = SCAN_BODY.replace("require_secret", "ulimit -n 3\nrequire_secret", 1)
    completed = _bash(_harness(stub_repo, body), tmp_path, [SECRET.decode()])
    assert completed.returncode == 1
    assert b"reached" not in completed.stdout
    assert _records(tmp_path / "record") == []


@pytest.mark.parametrize("layer", ["unset", "declare", "env", None])
def test_each_guard_alone_keeps_an_exported_component_from_the_helper(
    stub_repo: Path, tmp_path: Path, layer: str | None
) -> None:
    """Exported by whoever ran the script, ``component`` would carry the
    function's assignment to every child. Each of the script's three guards
    holds on its own: the top-level ``unset``, the function's ``declare +x``
    and the invocation's ``env -u``. With none (the last case), the stub
    does see the secret, so the test can tell."""
    function = _function("require_secret_absent_from_data")
    if layer != "declare":
        assert function.count("\tdeclare +x component\n") == 1
        function = function.replace("\tdeclare +x component\n", "")
    plain = f'smoke_checks=(python3 -I "{stub_repo}/scripts/smoke_image_checks.py")\n'
    script = (
        "set -euo pipefail\n"
        f"repo_root={stub_repo}\n"
        + (_statement("unset -v component") if layer == "unset" else "")
        + (_statement("smoke_checks=(") if layer == "env" else plain)
        + _function("fail")
        + function
        + SCAN_BODY
    )
    completed = _bash(
        script, tmp_path, [SECRET.decode()], component="the caller's own value"
    )
    assert completed.returncode == 0, completed.stderr
    records = _records(tmp_path / "record")
    assert len(records) == 2
    leaked = [record["secret_in_environment"] for record in records]
    assert leaked == ([True, True] if layer is None else [False, False])


def test_the_script_unsets_every_name_it_puts_a_secret_in(
    stub_repo: Path, tmp_path: Path
) -> None:
    names = [
        "component",
        "token",
        "bootstrap_output",
        "bootstrap_token",
        "bootstrap_secret",
        "recovery_output",
        "recovery_token",
        "recovery_secret",
    ]
    assignments = "".join(f'{name}="$1"\n' for name in names)
    script = (
        "set -euo pipefail\n"
        + _statement("unset -v component")
        + assignments
        + f'"{sys.executable}" -I "{stub_repo}/scripts/smoke_image_checks.py" probe\n'
    )
    completed = _bash(
        script,
        tmp_path,
        [SECRET.decode()],
        **{name: "exported by the caller" for name in names},
    )
    assert completed.returncode == 0, completed.stderr
    (record,) = _records(tmp_path / "record")
    assert record["secret_in_environment"] is False
    # Every variable the script assigns from a token or its output is listed.
    assigned = set(re.findall(r"^\s*(?:local )?(\w+)=\"\$\(", SMOKE_TEXT, re.M))
    assigned |= set(re.findall(r"^(\w+)=\"\$\{\w+_token", SMOKE_TEXT, re.M))
    secretive = {
        n
        for n in assigned
        if re.search(r"token|secret|bootstrap_output|recovery_output", n)
    }
    assert secretive <= set(names), secretive - set(names)


@pytest.mark.parametrize("guarded", [True, False])
@pytest.mark.parametrize("option", ["allexport", "xtrace"])
def test_a_callers_shell_options_neither_export_nor_trace_a_secret(
    stub_repo: Path, tmp_path: Path, option: str, guarded: bool
) -> None:
    """Bash takes ``SHELLOPTS`` from its environment: ``allexport`` would
    export every later assignment to each child whatever the three guards
    do, and ``xtrace`` would print the assignments. The script's own
    ``set +ax`` comes first; without it (the unguarded case) the secret does
    leak, so the test can tell."""
    head = _statement("set +ax")
    assert SMOKE_TEXT.index("set +ax") < SMOKE_TEXT.index("unset -v component")
    script = (
        "set -euo pipefail\n"
        + (head if guarded else "")
        + 'bootstrap_secret="$1"\n'
        + f'"{sys.executable}" -I "{stub_repo}/scripts/smoke_image_checks.py" probe\n'
    )
    completed = _bash(script, tmp_path, [SECRET.decode()], SHELLOPTS=option)
    assert completed.returncode == 0, completed.stderr
    (record,) = _records(tmp_path / "record")
    exported = record["secret_in_environment"]
    traced = SECRET in completed.stderr
    assert (exported, traced) == (
        (False, False) if guarded else (option == "allexport", option == "xtrace")
    )


CLEANUP_BODY_VARIABLES = sorted(
    set(re.findall(r'"\$\{?([a-z_]+)', _function("cleanup")))
    - {"status", "credentials_one", "smoke_checks"}
)


@pytest.mark.parametrize(
    ("smoke_status", "helper_status", "expected"),
    [("0", "0", 0), ("0", "1", 1), ("0", "2", 1), ("3", "0", 3), ("3", "1", 3)],
)
def test_the_exit_trap_keeps_the_smokes_status_and_fails_an_incomplete_clean_up(
    stub_repo: Path,
    tmp_path: Path,
    smoke_status: str,
    helper_status: str,
    expected: int,
) -> None:
    body = (
        "".join(f"{name}=x-{name}\n" for name in CLEANUP_BODY_VARIABLES)
        + "trap cleanup EXIT\n"
        + f"exit {smoke_status}\n"
    )
    completed = _bash(_harness(stub_repo, body), tmp_path, STUB_STATUS=helper_status)
    assert completed.returncode == expected, completed.stderr
    (record,) = _records(tmp_path / "record")
    argv = record["argv"]
    assert argv[0] == "cleanup"
    assert argv.count("--container") == 13
    assert argv.count("--volume") == 3
    assert argv.count("--network") == 1
    assert argv[-2:] == ["--directory", "x-smoke_root"]


def _preflight_environment(
    tmp_path: Path, bin_dir: Path, tmpdir: Path
) -> dict[str, str]:
    return {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "IMAGE": "cairn:never-used",
        "TMPDIR": str(tmpdir),
        "STUB_RECORD": str(tmp_path / "record"),
        "FAKE_DOCKER_LOG": str(tmp_path / "docker.log"),
    }


def _fake_docker(bin_dir: Path) -> None:
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "docker"
    fake.write_text(FAKE_DOCKER)
    fake.chmod(0o755)


@pytest.mark.parametrize(
    ("selfcheck", "directory_check", "message"),
    [
        ("2", "0", b"image smoke failed: the preflight failed; nothing was created\n"),
        (
            "0",
            "2",
            b"image smoke failed: clean-up would refuse the scratch directory; "
            b"nothing else was created\n",
        ),
    ],
)
def test_a_failed_preflight_creates_nothing(
    stub_repo: Path,
    tmp_path: Path,
    selfcheck: str,
    directory_check: str,
    message: bytes,
) -> None:
    bin_dir = tmp_path / "bin"
    _fake_docker(bin_dir)
    scratch_parent = tmp_path / "scratch"
    scratch_parent.mkdir()
    environment = _preflight_environment(tmp_path, bin_dir, scratch_parent)
    environment["TMPDIR"] = f"{scratch_parent}/../scratch/."
    completed = subprocess.run(
        ["bash", str(stub_repo / "scripts" / "smoke-image")],
        env={
            **environment,
            "STUB_STATUS": selfcheck,
            "STUB_DIRECTORY_STATUS": directory_check,
        },
        capture_output=True,
        timeout=60,
    )
    assert completed.returncode == 1
    assert completed.stderr.endswith(message)
    assert not (tmp_path / "docker.log").exists()
    assert list(scratch_parent.iterdir()) == []
    records = _records(tmp_path / "record")
    assert records[0]["argv"] == ["selfcheck"]
    if directory_check == "2":
        # The directory it asked about: canonical, under the canonical
        # parent, named as clean-up requires, although TMPDIR was not.
        directory = records[1]["argv"][2]
        assert records[1]["argv"][:2] == ["selfcheck", "--directory"]
        assert os.path.dirname(directory) == os.path.realpath(scratch_parent)
        assert re.fullmatch(
            r"cairn-smoke\.[A-Za-z0-9]{10}", os.path.basename(directory)
        )


def test_without_python3_the_smoke_fails_before_creating_anything(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    _fake_docker(bin_dir)
    for tool in ("bash", "env", "dirname", "realpath", "mktemp", "rmdir"):
        found = shutil.which(tool)
        assert found is not None
        (bin_dir / tool).symlink_to(found)
    scratch_parent = tmp_path / "scratch"
    scratch_parent.mkdir()
    environment = _preflight_environment(tmp_path, bin_dir, scratch_parent)
    environment["PATH"] = str(bin_dir)
    completed = subprocess.run(
        [str(bin_dir / "bash"), str(SMOKE)],
        env=environment,
        capture_output=True,
        timeout=60,
    )
    assert completed.returncode == 1
    assert completed.stderr.endswith(
        b"image smoke failed: the preflight failed; nothing was created\n"
    )
    assert not (tmp_path / "docker.log").exists()
    assert list(scratch_parent.iterdir()) == []


def test_every_call_site_fails_on_any_non_zero_status_without_reading_it() -> None:
    statements = []
    lines = SMOKE_TEXT.splitlines()
    for index, line in enumerate(lines):
        if '"${smoke_checks[@]}"' in line:
            statement = [line.strip()]
            while statement[-1].endswith(("\\", "||")):
                index += 1
                statement.append(lines[index].strip())
            statements.append(" ".join(statement))
    scans = [s for s in statements if " scan " in s]
    cleanups = [s for s in statements if " cleanup " in s]
    selfchecks = [s for s in statements if " selfcheck" in s]
    assert len(scans) == 2 and len(cleanups) == 2 and len(selfchecks) == 2
    for scan_site in scans:
        assert scan_site.startswith('"${smoke_checks[@]}" scan ')
        assert re.search(r'<<<"\$component" \|\| fail "[^"]+"$', scan_site)
    round_trip, trap = sorted(cleanups, key=lambda s: s.startswith("if"))
    assert re.fullmatch(
        r'"\$\{smoke_checks\[@\]\}" cleanup .* \|\| fail "[^"]+"', round_trip
    )
    assert trap.startswith('if ! "${smoke_checks[@]}" cleanup ')
