"""scripts/recover-admin-token against a stub `docker` on PATH.

The stub records every call and behaves as a control file says: fail at a
Compose subcommand, print a given result from `run`, or hang until it is
signalled. Tokens are synthetic values of the runtime's shape; every test
checks that none reaches the script's output.
"""

import base64
import json
import os
import re
import secrets
import shlex
import signal
import stat
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "recover-admin-token"
REALM = "local"
LABEL = "local-recovery-1"
MANUAL = [
    "compose",
    "--env-file",
    "../images.lock",
    "--env-file",
    ".env",
    "-f",
    "compose.yaml",
]
START = ["up", "-d", "--wait", "--wait-timeout", "330"]
RECOVER = [
    "run",
    "--rm",
    "--name",
    "NAME",
    "cairn",
    "recover",
    "--config",
    "/etc/cairn/config.yaml",
    "--realm",
    REALM,
    "--label",
    LABEL,
]

COMMANDS = {"config", "stop", "run", "up", "ps"}
# Before the stop: config -q, the Garden checks, then the two renders that
# prove the no-logging override changes nothing else.
CHECKS = ["config", "config", "ps", "config", "config"]

# The stub follows Compose's -f rule: once any -f is given, only the named
# files are read, so an override alone yields a model of the override alone.
STUB = """\
import json
import os
import signal
import sys
import time
from pathlib import Path

stub = Path(os.environ["RECOVER_STUB_DIR"])
control = json.loads((stub / "control.json").read_text())
argv = sys.argv[1:]
containers = stub / "containers"
containers.mkdir(exist_ok=True)
if argv[:1] != ["compose"]:
    # The plain docker client: the one-off's name check and its removal.
    with (stub / "calls.jsonl").open("a") as log:
        log.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "umask": os.umask(0o077)}) + "\\n")
    if argv[:2] == ["ps", "-a"]:
        name = argv[argv.index("--filter") + 1].removeprefix("name=^/").rstrip("$")
        if (containers / name).exists() or control.get("name_exists"):
            print(name)
    elif argv[:2] == ["rm", "-f"]:
        stderr = os.environ.get("RECOVER_STDERR")
        if stderr:
            # Whether the script had offered the start command already.
            seen = "Start it with:" in Path(stderr).read_text()
            (stub / "rm-saw-start").write_text(str(seen))
        if control.get("rm_hangs"):
            time.sleep(120)
        if control.get("rm_fails"):
            sys.exit(1)
        (containers / argv[2]).unlink(missing_ok=True)
    sys.exit(0)
command = next((word for word in argv if word in COMMANDS), "")
files = [argv[i + 1] for i, word in enumerate(argv[:-1]) if word == "-f"]
override = [f for f in files if Path(f).name == "no-logging.yaml"]
entry = {"argv": argv, "cwd": os.getcwd(), "umask": os.umask(0o077)}
if override:
    path = Path(override[0])
    entry["override"] = {
        "mode": path.stat().st_mode & 0o777,
        "dir_mode": path.parent.stat().st_mode & 0o777,
        "text": path.read_text(),
    }
with (stub / "calls.jsonl").open("a") as log:
    log.write(json.dumps(entry) + "\\n")
if control.get("hang") == command:
    ignore = control.get("ignore_term")
    if ignore:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if command == "run":
        # The container outlives a signalled client, as Docker's does.
        (containers / argv[argv.index("--name") + 1]).touch()
    (stub / "hanging").write_text(command)
    if ignore:
        time.sleep(ignore)
        sys.exit(1)
    while True:
        time.sleep(0.05)
if control.get("fail") == command:
    sys.exit(1)
if command == "config" and "--services" in argv:
    print("cairn")
    if control.get("garden_service") and "--profile" in argv:
        print("garden")
elif command == "ps":
    print("cairn")
    if control.get("garden_container"):
        print("garden")
elif command == "config" and "--format" in argv:
    model = {"name": "project", "services": {"cairn": {"image": "cairn:test"}}}
    if override:
        quiet = {"logging": {"driver": "none"}}
        if len(files) == len(override):
            model = {"name": "project", "services": {"cairn": quiet}}
        else:
            model["services"]["cairn"].update(quiet)
    print(json.dumps(model))
elif command == "run" and "stdout" in control:
    sys.stdout.write(control["stdout"])
"""


def _token() -> tuple[str, str]:
    credential_id = str(uuid.uuid4())
    secret = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    return f"cairn1.{credential_id}.{secret}", credential_id


def _result(**changes: Any) -> tuple[dict[str, Any], str]:
    token, credential_id = _token()
    result = {
        "status": "ok",
        "operation": "recover",
        "instance_id": str(uuid.uuid4()),
        "realm_id": REALM,
        "principal_id": str(uuid.uuid4()),
        "grant_id": str(uuid.uuid4()),
        "credential_id": credential_id,
        "token": token,
    }
    result.update(changes)
    return result, token


@dataclass
class Rig:
    tmp: Path
    stub: Path
    project: Path
    credential: Path
    env: dict[str, str]

    def control(self, **values: Any) -> None:
        (self.stub / "control.json").write_text(json.dumps(values))

    def calls(self) -> list[list[str]]:
        log = self.stub / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line)["argv"] for line in log.read_text().splitlines()]

    def cwds(self) -> list[str]:
        log = self.stub / "calls.jsonl"
        return [json.loads(line)["cwd"] for line in log.read_text().splitlines()]

    def entries(self) -> list[dict[str, Any]]:
        log = self.stub / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def commands(self) -> list[str]:
        return [
            next(w for w in argv if w in COMMANDS)
            for argv in self.calls()
            if argv[:1] == ["compose"]
        ]

    def docker_calls(self) -> list[list[str]]:
        return [argv for argv in self.calls() if argv[:1] != ["compose"]]

    def oneoff(self) -> str:
        [name] = {
            w for argv in self.calls() for w in argv if w.startswith("cairn-recover-")
        }
        return name

    def args(self, *extra: str, credential: Path | None = None) -> list[str]:
        return [
            "--realm",
            REALM,
            "--label",
            LABEL,
            "--credential-file",
            str(credential or self.credential),
            *extra,
        ]

    def run(
        self, *args: str, cwd: Path | None = None, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env=env or self.env,
            cwd=cwd,
            timeout=30,
            check=False,
        )

    def popen(self) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [str(SCRIPT), *self.args("--project-dir", str(self.project))],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self.env,
        )

    def wait_for(self, marker: str, process: subprocess.Popen[str]) -> None:
        deadline = time.monotonic() + 20
        while not (self.stub / marker).exists():
            assert time.monotonic() < deadline, f"{marker} never appeared"
            assert process.poll() is None
            time.sleep(0.02)

    def work_dirs(self) -> list[Path]:
        directory = self.credential.parent
        if not directory.exists():
            return []
        return sorted(directory.glob(".recover-work.*"))

    def manual(self) -> subprocess.CompletedProcess[str]:
        return self.run(*self.args("--project-dir", str(self.project)))

    def results(self) -> list[Path]:
        directory = self.credential.parent
        if not directory.exists():
            return []
        return sorted(directory.glob(".recover-result.*"))


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    for ancestor in (tmp_path, *tmp_path.parents):
        assert not (ancestor / ".git").exists(), "tmp_path is inside a Git work tree"
    stub = tmp_path / "stub"
    bin_dir = stub / "bin"
    bin_dir.mkdir(parents=True)
    docker = bin_dir / "docker"
    docker.write_text(f"#!{sys.executable}\nCOMMANDS = {COMMANDS!r}\n{STUB}")
    docker.chmod(0o755)
    project = tmp_path / "project"
    project.mkdir()
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "RECOVER_STUB_DIR": str(stub),
        "LC_ALL": "C",
    }
    rig = Rig(tmp_path, stub, project, tmp_path / "keys" / "recovery.token", env)
    rig.control()
    return rig


def _clean(result: subprocess.CompletedProcess[str], *tokens: str) -> None:
    for token in tokens:
        assert token not in result.stdout
        assert token not in result.stderr
        secret = token.rsplit(".", 1)[1]
        assert secret not in result.stdout
        assert secret not in result.stderr


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def _start_line(result: subprocess.CompletedProcess[str]) -> list[str]:
    lines = result.stderr.splitlines()
    index = next(i for i, line in enumerate(lines) if "Start it with:" in line)
    return shlex.split(lines[index + 1])


def _override(rig: Rig) -> str:
    [path] = {
        word
        for argv in rig.calls()
        for word in argv
        if word.endswith("/no-logging.yaml")
    }
    return path


def _exists(name: str) -> list[str]:
    return ["ps", "-a", "--filter", f"name=^/{name}$", "--format", "{{.Names}}"]


def _sequence(prefix: list[str], override: str, name: str) -> list[list[str]]:
    recover = [name if word == "NAME" else word for word in RECOVER]
    return [
        [*prefix, "config", "-q"],
        [*prefix, "--profile", "*", "config", "--services"],
        [*prefix, "ps", "-a", "--services"],
        [*prefix, "config", "--format", "json"],
        [*prefix, "-f", override, "config", "--format", "json"],
        _exists(name),
        [*prefix, "stop", "cairn"],
        [*prefix, "-f", override, *recover],
        [*prefix, *START],
    ]


def _ids(result: dict[str, Any]) -> list[str]:
    return [
        f"principal_id={result['principal_id']}",
        f"credential_id={result['credential_id']}",
    ]


def test_success_runs_config_stop_recover_up_and_saves_only_the_token(
    rig: Rig,
) -> None:
    result, token = _result()
    rig.control(stdout=json.dumps(result) + "\n")

    completed = rig.manual()

    assert completed.returncode == 0, completed.stderr
    override = _override(rig)
    assert Path(override).parent.parent == rig.credential.parent
    name = rig.oneoff()
    assert re.fullmatch(r"cairn-recover-[0-9a-f]{16}", name)
    assert rig.calls() == _sequence(MANUAL, override, name)
    assert set(rig.cwds()) == {str(rig.project)}
    assert rig.work_dirs() == []
    assert rig.credential.read_text() == token + "\n"
    assert _mode(rig.credential) == 0o600
    assert _mode(rig.credential.parent) == 0o700
    assert completed.stdout.splitlines() == [
        *_ids(result),
        f"credential_file={rig.credential}",
    ]
    assert rig.results() == []
    assert "Start it with" not in completed.stderr
    _clean(completed, token)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"realm": "Local"}, "invalid Cairn realm identifier"),
        ({"label": "-bad"}, "invalid Cairn recovery label"),
        ({"credential": "relative/recovery.token"}, "credential path must be absolute"),
    ],
)
def test_format_refusals_come_before_any_docker_call(
    rig: Rig, change: dict[str, str], message: str
) -> None:
    args = {
        "realm": REALM,
        "label": LABEL,
        "credential": str(rig.credential),
    } | change

    completed = rig.run(
        "--realm",
        args["realm"],
        "--label",
        args["label"],
        "--credential-file",
        args["credential"],
        "--project-dir",
        str(rig.project),
    )

    assert completed.returncode == 3
    assert message in completed.stderr
    assert rig.calls() == []
    assert not rig.credential.parent.exists()


def test_credential_inside_a_git_work_tree_is_refused(rig: Rig) -> None:
    checkout = rig.tmp / "checkout"
    (checkout / ".git").mkdir(parents=True)
    target = checkout / "secrets" / "recovery.token"

    completed = rig.run(*rig.args("--project-dir", str(rig.project), credential=target))

    assert completed.returncode == 3
    assert "outside a Git work tree" in completed.stderr
    assert rig.calls() == []
    assert not target.parent.exists()


@pytest.mark.skipif(
    not any((path / ".git").exists() for path in (ROOT, *ROOT.parents)),
    reason="this copy of the repository is not a Git work tree",
)
def test_credential_inside_this_repository_is_refused(rig: Rig) -> None:
    target = ROOT / "recover-test-absent" / "recovery.token"

    completed = rig.run(*rig.args("--project-dir", str(rig.project), credential=target))

    assert completed.returncode == 3
    assert "outside a Git work tree" in completed.stderr
    assert rig.calls() == []
    assert not target.parent.exists()


def test_existing_credential_file_is_refused_unchanged(rig: Rig) -> None:
    rig.credential.parent.mkdir(mode=0o700)
    rig.credential.write_text("keep\n")

    completed = rig.manual()

    assert completed.returncode == 3
    assert "already exists" in completed.stderr
    assert rig.calls() == []
    assert rig.credential.read_text() == "keep\n"


def test_symlink_to_dev_null_is_refused(rig: Rig) -> None:
    rig.credential.parent.mkdir(mode=0o700)
    rig.credential.symlink_to("/dev/null")

    completed = rig.manual()

    assert completed.returncode == 3
    assert "already exists" in completed.stderr
    assert rig.calls() == []
    assert rig.credential.is_symlink()


def test_shared_credential_directory_is_refused_not_changed(rig: Rig) -> None:
    rig.credential.parent.mkdir()
    rig.credential.parent.chmod(0o755)

    completed = rig.manual()

    assert completed.returncode == 3
    assert "group or other permissions" in completed.stderr
    assert rig.calls() == []
    assert _mode(rig.credential.parent) == 0o755


def test_failing_config_is_refused_before_the_stop(rig: Rig) -> None:
    rig.control(fail="config")

    completed = rig.manual()

    assert completed.returncode == 3
    assert rig.commands() == ["config"]
    assert not rig.credential.exists()
    assert rig.results() == []
    assert "Start it with" not in completed.stderr


def test_failing_stop_reports_the_start_command(rig: Rig) -> None:
    rig.control(fail="stop")

    completed = rig.manual()

    assert completed.returncode == 4
    assert rig.commands() == [*CHECKS, "stop"]
    assert "Cairn may be stopped. Start it with:" in completed.stderr
    assert not rig.credential.exists()
    assert rig.results() == []


def test_recover_failing_with_empty_output_removes_everything(rig: Rig) -> None:
    rig.control(fail="run")

    completed = rig.manual()

    assert completed.returncode == 4
    assert rig.commands() == [*CHECKS, "stop", "run"]
    assert "Cairn is stopped. Start it with:" in completed.stderr
    assert _start_line(completed) == [
        "cd",
        str(rig.project),
        "&&",
        "docker",
        *MANUAL,
        *START,
    ]
    assert not rig.credential.exists()
    assert rig.results() == []
    assert completed.stdout == ""


def _two_values() -> tuple[str, str]:
    result, token = _result()
    return json.dumps(result) + "\n" + json.dumps(result) + "\n", token


def _garbage() -> tuple[str, str]:
    result, token = _result()
    return "not json " + token + "\n", token


def _bad(**changes: Any) -> tuple[str, str]:
    result, token = _result(**changes)
    return json.dumps(result), token


def _foreign_token() -> tuple[str, str]:
    other, _ = _token()
    result, token = _result()
    result["token"] = other
    return json.dumps(result), other


@pytest.mark.parametrize(
    "make",
    [
        _garbage,
        _two_values,
        lambda: _bad(status="error"),
        lambda: _bad(operation="bootstrap"),
        lambda: _bad(realm_id="other"),
        lambda: _bad(principal_id=None),
        lambda: _bad(token="cairn1.short"),
        _foreign_token,
    ],
    ids=[
        "garbage",
        "two-values",
        "status",
        "operation",
        "realm",
        "principal",
        "token-shape",
        "token-credential",
    ],
)
def test_invalid_recover_output_is_retained_privately_with_safe_commands(
    rig: Rig, make: Any
) -> None:
    stdout, token = make()
    rig.control(stdout=stdout)

    completed = rig.manual()

    assert completed.returncode == 4
    assert rig.commands() == [*CHECKS, "stop", "run"]
    assert not rig.credential.exists()
    [retained] = rig.results()
    assert retained.read_text() == stdout
    assert _mode(retained) == 0o600
    assert _mode(retained.parent) == 0o700
    assert str(retained) in completed.stderr
    assert "may hold a live replacement token" in completed.stderr
    assert f"jq 'del(.token)' {retained}" in completed.stderr
    assert f"--from-result {retained} --realm {REALM}" in completed.stderr
    assert "Cairn is stopped. Start it with:" in completed.stderr
    assert completed.stdout == ""
    _clean(completed, token)
    shown = subprocess.run(
        ["jq", "del(.token)", str(retained)],
        capture_output=True,
        text=True,
        check=False,
    )
    _clean(shown, token)


def test_failing_start_keeps_the_saved_credential_and_ids(rig: Rig) -> None:
    result, token = _result()
    rig.control(stdout=json.dumps(result), fail="up")

    completed = rig.manual()

    assert completed.returncode == 5
    assert rig.commands() == [*CHECKS, "stop", "run", "up"]
    assert completed.stdout.splitlines()[:2] == _ids(result)
    assert rig.credential.read_text() == token + "\n"
    assert _mode(rig.credential) == 0o600
    assert rig.results() == []
    assert "Cairn did not start. Start it with:" in completed.stderr
    _clean(completed, token)


@pytest.mark.parametrize(
    ("stage", "message"),
    [("stop", "Cairn may be stopped."), ("run", "Cairn is stopped.")],
)
def test_sigterm_after_the_stop_cleans_up_and_reports(
    rig: Rig, stage: str, message: str
) -> None:
    rig.control(hang=stage)
    process = rig.popen()
    rig.wait_for("hanging", process)

    process.send_signal(signal.SIGTERM)
    stdout, stderr = process.communicate(timeout=20)

    assert process.returncode == 143
    assert f"{message} Start it with:" in stderr
    assert not rig.credential.exists()
    assert rig.results() == []
    assert stdout == ""
    assert rig.commands()[-1] == stage
    assert rig.work_dirs() == []


def test_explicit_invocation_is_passed_through_unchanged(rig: Rig) -> None:
    result, token = _result()
    rig.control(stdout=json.dumps(result))
    invocation = [
        "docker",
        "compose",
        "--project-directory",
        "/state/my instance",
        "--env-file",
        "/state/my instance/compose.env",
        "-f",
        "/state/my instance/compose.yaml",
        "-p",
        "cairn-install-name",
    ]

    completed = rig.run(*rig.args("--", *invocation))

    assert completed.returncode == 0, completed.stderr
    assert rig.calls() == _sequence(invocation[1:], _override(rig), rig.oneoff())
    _clean(completed, token)


def test_explicit_invocation_start_command_is_exact(rig: Rig) -> None:
    rig.control(fail="run")
    invocation = ["docker", "compose", "-f", "/a b/compose.yaml", "-p", "x"]

    completed = rig.run(*rig.args("--", *invocation))

    assert completed.returncode == 4
    assert _start_line(completed) == ["cd", os.getcwd(), "&&", *invocation, *START]


def _retained(rig: Rig, content: str) -> Path:
    directory = rig.tmp / "retained"
    directory.mkdir(mode=0o700)
    path = directory / ".recover-result.test"
    path.write_text(content)
    path.chmod(0o600)
    return path


def test_from_result_installs_the_token_without_docker(rig: Rig) -> None:
    result, token = _result()
    retained = _retained(rig, json.dumps(result) + "\n")

    completed = rig.run(
        "--from-result",
        str(retained),
        "--realm",
        REALM,
        "--credential-file",
        str(rig.credential),
    )

    assert completed.returncode == 0, completed.stderr
    assert rig.calls() == []
    assert rig.credential.read_text() == token + "\n"
    assert _mode(rig.credential) == 0o600
    assert completed.stdout.splitlines() == [
        *_ids(result),
        f"credential_file={rig.credential}",
    ]
    assert not retained.exists()
    _clean(completed, token)


def test_from_result_refuses_an_invalid_result(rig: Rig) -> None:
    result, token = _result(realm_id="other")
    retained = _retained(rig, json.dumps(result))

    completed = rig.run(
        "--from-result",
        str(retained),
        "--realm",
        REALM,
        "--credential-file",
        str(rig.credential),
    )

    assert completed.returncode == 3
    assert rig.calls() == []
    assert not rig.credential.exists()
    assert retained.exists()
    assert completed.stdout == ""
    _clean(completed, token)


def test_help_documents_interface_and_exit_codes(rig: Rig) -> None:
    completed = rig.run("--help")

    assert completed.returncode == 0
    for text in (
        "--project-dir DIR",
        "-- COMPOSE...",
        "--from-result FILE",
        "Exit status:",
        "143",
    ):
        assert text in completed.stdout
    assert rig.calls() == []


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--realm", REALM],
        ["--realm", REALM, "--label", LABEL, "--credential-file", "/x/y"],
        ["--bogus"],
        ["--realm"],
        ["--realm", REALM, "--label", LABEL, "--credential-file", "/x/y", "--"],
        [
            "--realm",
            REALM,
            "--label",
            LABEL,
            "--credential-file",
            "/x/y",
            "--project-dir",
            "/p",
            "--",
            "docker",
        ],
        [
            "--from-result",
            "/r",
            "--realm",
            REALM,
            "--credential-file",
            "/x/y",
            "--label",
            LABEL,
        ],
    ],
)
def test_usage_errors_exit_two_without_calls(rig: Rig, args: list[str]) -> None:
    completed = rig.run(*args)

    assert completed.returncode == 2
    assert "--help" in completed.stderr
    assert rig.calls() == []


def test_only_the_recover_call_runs_without_docker_logging(rig: Rig) -> None:
    result, token = _result()
    rig.control(stdout=json.dumps(result))

    completed = rig.manual()

    assert completed.returncode == 0, completed.stderr
    override = _override(rig)
    with_override = [e for e in rig.entries() if override in e["argv"]]
    assert [next(w for w in e["argv"] if w in COMMANDS) for e in with_override] == [
        "config",
        "run",
    ]
    for entry in with_override:
        assert entry["override"] == {
            "mode": 0o600,
            "dir_mode": 0o700,
            "text": "services:\n  cairn:\n    logging: !override\n      driver: none\n",
        }
    for argv in rig.calls():
        if "stop" in argv or "up" in argv or "-q" in argv:
            assert override not in argv
    assert not Path(override).exists()
    _clean(completed, token)


def test_invocation_without_files_is_refused_before_the_stop(rig: Rig) -> None:
    """With no -f, Compose would read only the override: refuse, do not guess."""
    invocation = ["docker", "compose", "--project-directory", str(rig.project)]

    completed = rig.run(*rig.args("--", *invocation))

    assert completed.returncode == 3
    assert "without Docker logging" in completed.stderr
    assert "-f" in completed.stderr
    assert rig.commands() == CHECKS
    assert not rig.credential.exists()
    assert rig.work_dirs() == []


@pytest.mark.parametrize("where", ["garden_service", "garden_container"])
def test_garden_enabled_project_is_refused_before_the_stop(
    rig: Rig, where: str
) -> None:
    rig.control(**{where: True})

    completed = rig.manual()

    assert completed.returncode == 3
    assert "does not handle a Garden-enabled installation" in completed.stderr
    assert "not yet supported by a scripted procedure" in completed.stderr
    assert "stop" not in rig.commands()
    assert rig.commands() == CHECKS[:3]
    assert not rig.credential.exists()
    assert rig.work_dirs() == []


def test_second_signal_during_clean_up_is_ignored(rig: Rig) -> None:
    rig.control(hang="run", ignore_term=2)
    process = rig.popen()
    rig.wait_for("hanging", process)

    process.send_signal(signal.SIGTERM)
    time.sleep(0.5)
    process.send_signal(signal.SIGINT)
    process.send_signal(signal.SIGTERM)
    stdout, stderr = process.communicate(timeout=20)

    assert process.returncode == 143
    assert "Cairn is stopped. Start it with:" in stderr
    assert not rig.credential.exists()
    assert rig.results() == []
    assert rig.work_dirs() == []
    assert stdout == ""


def test_sigint_exits_130_with_clean_up(rig: Rig) -> None:
    rig.control(hang="run")
    process = rig.popen()
    rig.wait_for("hanging", process)

    process.send_signal(signal.SIGINT)
    stdout, stderr = process.communicate(timeout=20)

    assert process.returncode == 130
    assert "Cairn is stopped. Start it with:" in stderr
    assert not rig.credential.exists()
    assert rig.results() == []
    assert stdout == ""


def test_signal_after_the_token_is_saved_keeps_the_credential(rig: Rig) -> None:
    """A signal while the ids print, before the result is removed, must not
    delete the only saved copy of a minted token."""
    result, token = _result()
    rig.control(stdout=json.dumps(result))
    jq = rig.stub / "bin" / "jq"
    jq.write_text(
        "#!/bin/sh\n"
        'case " $* " in *" -rs "*)\n'
        '  : > "$RECOVER_STUB_DIR/printing"; sleep 1 ;;\n'
        "esac\n"
        'exec /usr/bin/jq "$@"\n'
    )
    jq.chmod(0o755)
    process = rig.popen()
    rig.wait_for("printing", process)

    process.send_signal(signal.SIGTERM)
    stdout, stderr = process.communicate(timeout=20)

    assert process.returncode == 143
    assert rig.credential.read_text() == token + "\n"
    assert _mode(rig.credential) == 0o600
    assert "Cairn is stopped. Start it with:" in stderr
    assert token not in stdout + stderr
    # The result was a second copy of a token already saved: it is removed,
    # the message says where the credential is, and the ids are printed.
    assert f"the credential is saved at {rig.credential}" in stderr
    assert "may hold a live replacement token" not in stderr
    assert not list(rig.credential.parent.glob(".recover-result.*"))
    assert f"principal_id={result['principal_id']}" in stdout
    assert f"credential_id={result['credential_id']}" in stdout


def test_every_call_runs_under_an_owner_only_umask(rig: Rig) -> None:
    """The credential and result files are created under umask 077, so no
    moment exists at which either is wider than 0600."""
    result, _ = _result()
    rig.control(stdout=json.dumps(result))

    completed = rig.manual()

    assert completed.returncode == 0, completed.stderr
    assert {entry["umask"] for entry in rig.entries()} == {0o077}


def test_project_dir_ignores_an_exported_cdpath(rig: Rig) -> None:
    result, _ = _result()
    rig.control(stdout=json.dumps(result))
    decoy = rig.tmp / "decoy"
    (decoy / "project").mkdir(parents=True)

    completed = rig.run(
        *rig.args("--project-dir", "project"),
        cwd=rig.tmp,
        env=rig.env | {"CDPATH": str(decoy)},
    )

    assert completed.returncode == 0, completed.stderr
    assert set(rig.cwds()) == {str(rig.project)}


def test_credential_directory_of_another_owner_is_refused(rig: Rig) -> None:
    rig.credential.parent.mkdir(mode=0o700)
    fake_id = rig.stub / "bin" / "id"
    fake_id.write_text(
        '#!/bin/sh\n[ "$1" = -u ] && { echo 4242; exit 0; }\nexec /usr/bin/id "$@"\n'
    )
    fake_id.chmod(0o755)

    completed = rig.manual()

    assert completed.returncode == 3
    assert "not owned by the caller" in completed.stderr
    assert rig.calls() == []
    assert not rig.credential.exists()


def test_from_result_refuses_a_symlink(rig: Rig) -> None:
    result, token = _result()
    retained = _retained(rig, json.dumps(result))
    link = retained.parent / "link.json"
    link.symlink_to(retained)

    completed = rig.run(
        "--from-result",
        str(link),
        "--realm",
        REALM,
        "--credential-file",
        str(rig.credential),
    )

    assert completed.returncode == 3
    assert "not a regular file" in completed.stderr
    assert not rig.credential.exists()
    assert retained.exists()
    _clean(completed, token)


def _removals(rig: Rig) -> list[list[str]]:
    return [argv for argv in rig.docker_calls() if argv[:2] == ["rm", "-f"]]


def test_cut_off_recover_container_is_removed_before_the_start_command(
    rig: Rig,
) -> None:
    rig.control(hang="run")
    stderr_path = rig.tmp / "stderr.txt"
    with stderr_path.open("w") as stderr_file:
        process = subprocess.Popen(
            [str(SCRIPT), *rig.args("--project-dir", str(rig.project))],
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            text=True,
            env=rig.env | {"RECOVER_STDERR": str(stderr_path)},
        )
        rig.wait_for("hanging", process)
        name = rig.oneoff()
        assert (rig.stub / "containers" / name).exists()

        process.send_signal(signal.SIGTERM)
        stdout, _ = process.communicate(timeout=30)
    stderr = stderr_path.read_text()

    assert process.returncode == 143
    assert _removals(rig) == [["rm", "-f", name]]
    assert (rig.stub / "rm-saw-start").read_text() == "False"
    # The removal is confirmed after it is issued.
    assert rig.docker_calls()[-1] == _exists(name)
    assert not (rig.stub / "containers" / name).exists()
    assert "Cairn is stopped. Start it with:" in stderr
    assert "could not be removed" not in stderr
    assert f"label {LABEL} now exists without a saved token" in stderr
    assert not rig.credential.exists()
    assert rig.results() == []
    assert stdout == ""


def test_failed_removal_names_the_container_before_the_start_command(
    rig: Rig,
) -> None:
    rig.control(hang="run", rm_fails=True)
    process = rig.popen()
    rig.wait_for("hanging", process)
    name = rig.oneoff()

    process.send_signal(signal.SIGTERM)
    stdout, stderr = process.communicate(timeout=30)

    assert process.returncode == 143
    assert _removals(rig) == [["rm", "-f", name]]
    warning = stderr.index(f"the recover container {name} could not be removed")
    assert f"docker rm -f {name}" in stderr[warning:]
    assert warning < stderr.index("Start it with:")
    assert stdout == ""


def test_a_docker_client_that_hangs_cannot_hang_the_clean_up(rig: Rig) -> None:
    """Clean-up ignores INT and TERM, so its Docker calls are bounded: a
    daemon that stops answering ends in the removal warning, not a hang."""
    rig.control(hang="run", rm_hangs=True)
    process = rig.popen()
    rig.wait_for("hanging", process)
    name = rig.oneoff()

    process.send_signal(signal.SIGTERM)
    stdout, stderr = process.communicate(timeout=90)

    assert process.returncode == 143
    warning = stderr.index(f"the recover container {name} could not be removed")
    assert warning < stderr.index("Start it with:")
    assert stdout == ""


def test_returned_recover_needs_no_removal_warning(rig: Rig) -> None:
    rig.control(fail="run")

    completed = rig.manual()

    assert completed.returncode == 4
    assert _removals(rig) == [["rm", "-f", rig.oneoff()]]
    assert "now exists without a saved token" not in completed.stderr
    assert "could not be removed" not in completed.stderr


def test_success_issues_no_removal(rig: Rig) -> None:
    result, _ = _result()
    rig.control(stdout=json.dumps(result))

    completed = rig.manual()

    assert completed.returncode == 0, completed.stderr
    assert _removals(rig) == []


def test_existing_container_name_is_refused_before_the_stop(rig: Rig) -> None:
    rig.control(name_exists=True)

    completed = rig.manual()

    assert completed.returncode == 3
    assert "already exists" in completed.stderr
    assert "stop" not in rig.commands()
    assert not rig.credential.exists()
    assert rig.work_dirs() == []
