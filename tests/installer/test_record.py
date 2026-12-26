"""A damaged record is refused with an InstallError, never a traceback."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args

import pytest

from cairn_install import cli, garden, workflow
from cairn_install.core import InstallError, open_context
from cairn_install.record import Purpose, check_record

from .record_support import garden_options, journal, release
from .test_cli import source_tree
from .test_garden import configuration

__all__ = ["configuration"]

MISSING = object()
SECRET = "do-not-show"
COMMANDS = {
    "status": [],
    "resume": [],
    "rollback": [],
    "install": ["--port", "8126"],
    "garden-add": ["--garden-config", "/unused/garden.json", "--yes"],
    "garden-remove": ["--yes"],
    "garden-upgrade": ["--source", "/unused", "--yes"],
    "garden-backup": ["--yes"],
    "rehearse-restore": ["--remove-leftovers"],
}
# Read by status, so by every command.
STATUS_DAMAGE: list[tuple[str, Any]] = [
    ("port", SECRET),
    ("port", MISSING),
    ("semantic", MISSING),
    ("status", MISSING),
    ("instance_id", 7),
    ("source", MISSING),
    ("mode", ["docker"]),
    ("steps", MISSING),
    ("steps", []),
    ("file_replacements", {"/file": SECRET}),
    ("garden_unrevoked", [SECRET]),
    ("garden_unrevoked", [{"valid_until": SECRET}]),
    ("garden", None),
    ("garden.options", MISSING),
    ("garden.options.expires_at", SECRET),
    ("garden.previous", {}),
    ("garden.upgrade", {}),
    ("garden.upgrades", [SECRET]),
    ("garden.upgrades", [{}]),
    ("garden.upgrades", {}),
    ("garden.backup", {}),
    ("garden.backups", [{}]),
    ("garden.add", None),
    ("garden.remove", {}),
]
# Read only by commands that change the installation.
CHANGE_DAMAGE: list[tuple[str, Any]] = [
    ("resources", MISSING),
    ("resources.docker", []),
    ("resources.docker.garden_images", {"current": SECRET}),
    ("resources.docker.garden_builds", {"garden:0.8.0": {"id": 7}}),
    ("resources.docker.volumes", []),
    ("receipts", MISSING),
    ("owned_files", []),
    ("garden_history", [SECRET]),
    ("garden.source", {"version": "0.8.0"}),
    ("garden.options.participants", MISSING),
    ("garden.options.scope", {}),
    ("garden.upgrade.id", MISSING),
    ("garden.upgrade.direction", []),
    ("garden.upgrade.to", None),
    ("garden.upgrade.to.artefact", MISSING),
    ("garden.backup.archive", MISSING),
    ("garden.agents", {"val": SECRET}),
]


# Stopping reads these; damage to any other field must not prevent it.
ROLLBACK_READS = {
    "status",
    "instance_id",
    "source",
    "mode",
    "steps",
    "file_replacements",
    "owned_files",
    "resources",
    "resources.docker",
    "resources.docker.garden_images",
    "resources.docker.volumes",
    "garden",
    "garden.add",
    "garden.backup",
    "garden.upgrade",
    "garden.upgrade.to",
}


def _identifier(value: Any) -> str:
    return "missing" if value is MISSING else json.dumps(value)[:30]


def _parameters(damage: list[tuple[str, Any]]) -> list[Any]:
    return [
        pytest.param(path, value, id=f"{path}={_identifier(value)}")
        for path, value in damage
    ]


def _refusals(commands: Iterable[str], damage: list[tuple[str, Any]]) -> list[Any]:
    """Every command with the damage it must refuse."""
    return [
        pytest.param(command, path, value, id=f"{command}-{path}={_identifier(value)}")
        for command in commands
        for path, value in damage
        if command != "rollback" or path in ROLLBACK_READS
    ]


@pytest.fixture
def state_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(cli, "platform", SimpleNamespace(system=lambda: "Linux"))
    source = source_tree(tmp_path)
    root = tmp_path / "state"
    with open_context(
        root,
        "demo",
        create={
            "mode": "docker",
            "store": "postgres",
            "port": 8126,
            "semantic": False,
            "source": str(source),
            "source_fingerprint": cli.source_fingerprint(source),
        },
    ) as ctx:
        cold_copy = {"path": "/recorded/data.tar", "sha256": "c" * 64, "bytes": 1}
        ctx.state.update(
            status="verified",
            resources={"docker": {"garden_images": {}, "volumes": {}}},
            garden={
                "options": garden_options(),
                "source": release("0.9.0"),
                "previous": release(),
                "agents": {"val": {"operations": {}}},
                "upgrade": journal("upgrade", "complete"),
                "upgrades": [
                    {
                        "id": "11111111-1111-4111-8111-111111111111",
                        "direction": "upgrade",
                        "from_version": "0.8.0",
                        "to_version": "0.9.0",
                        "at": "2026-12-22T00:00:00.000000Z",
                        "cold_copy": cold_copy,
                        "data_choice": None,
                    }
                ],
                "backup": journal("backup", "complete"),
            },
        )
        ctx.save()
    return root


def _damage(state_root: Path, path: str, value: Any) -> bytes:
    record = state_root / "demo" / "state.json"
    state = json.loads(record.read_bytes())
    *parents, key = path.split(".")
    parent = state
    for name in parents:
        parent = parent[name]
    if value is MISSING:
        del parent[key]
    else:
        parent[key] = copy.deepcopy(value)
    record.write_text(json.dumps(state))
    return record.read_bytes()


def _run(state_root: Path, command: str, *arguments: str) -> int:
    return cli.main(
        [
            command,
            *arguments,
            "--name",
            "demo",
            "--non-interactive",
            "--state-root",
            str(state_root),
        ],
        default_source=state_root.parent / "source",
    )


def _refused(
    state_root: Path,
    command: str,
    before: bytes,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(workflow, "backend", lambda ctx: pytest.fail("backend opened"))
    assert _run(state_root, command, *COMMANDS[command]) == 2
    captured = capsys.readouterr()
    assert "The installer record of demo is damaged" in captured.err
    assert SECRET not in captured.out + captured.err
    assert (state_root / "demo" / "state.json").read_bytes() == before


def test_the_undamaged_record_is_read_by_status(
    state_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(state_root, "status") == 0
    output = capsys.readouterr().out
    status = json.loads(output[output.index("{") :])
    assert status["garden"]["previous_version"] == "0.8.0"
    assert status["garden"]["last_upgrade"]["to"] == "0.9.0"


@pytest.mark.parametrize("command", ["resume", "rollback", "garden-remove"])
def test_the_undamaged_record_reaches_the_backend(
    state_root: Path, command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def backend(ctx: Any) -> None:
        raise InstallError("backend reached", "reached")

    monkeypatch.setattr(workflow, "backend", backend)
    args = cli._parser().parse_args(
        [command, "--name", "demo", "--non-interactive", *COMMANDS[command]]
        + ["--state-root", str(state_root)]
    )
    with pytest.raises(InstallError, match="backend reached"):
        cli._run(args, state_root.parent / "source")


@pytest.mark.parametrize(
    ("command", "path", "value"), _refusals(COMMANDS, STATUS_DAMAGE)
)
def test_every_command_refuses_a_record_status_cannot_read(
    state_root: Path,
    command: str,
    path: str,
    value: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if path in {"garden.add", "garden.remove"}:
        _damage(state_root, path, {})
    before = _damage(state_root, path, value)
    _refused(state_root, command, before, monkeypatch, capsys)


@pytest.mark.parametrize(
    ("command", "path", "value"),
    _refusals([name for name in COMMANDS if name != "status"], CHANGE_DAMAGE),
)
def test_a_changing_command_refuses_damage_before_it_starts(
    state_root: Path,
    command: str,
    path: str,
    value: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = _damage(state_root, path, value)
    assert _run(state_root, "status") == 0
    capsys.readouterr()
    _refused(state_root, command, before, monkeypatch, capsys)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        case
        for case in _parameters([*STATUS_DAMAGE, *CHANGE_DAMAGE])
        # A recorded removal is finished with garden-remove, damaged or not.
        if case.values[0] not in {*ROLLBACK_READS, "garden.remove"}
    ],
)
def test_rollback_stops_services_whatever_else_is_damaged(
    state_root: Path,
    path: str,
    value: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _damage(state_root, path, value)
    stopped: list[str] = []
    adapter = SimpleNamespace(
        validate_ownership=lambda: None, rollback=lambda: stopped.append("stopped")
    )
    monkeypatch.setattr(workflow, "backend", lambda ctx: adapter)
    assert _run(state_root, "rollback") == 0
    assert stopped == ["stopped"]
    record = json.loads((state_root / "demo" / "state.json").read_bytes())
    assert record["status"] == "rolled_back"
    captured = capsys.readouterr()
    assert "Status: rolled_back" in captured.out
    assert SECRET not in captured.out + captured.err


ENDPOINTS = [
    "https://garden.example.test:8443/mcp",
    "HTTPS://garden.example.test:8443/mcp",
    "https://garden.example.test:8443/mcp#",
    "https://garden.example.test:8443/mcp?",
    "https://garden.example.test:8443/mcp\n",
    " https://garden.example.test/mcp",
    "https://garden\t.example.test/mcp",
    "https://GARDEN.example.test/mcp",
    "https://192.0.2.1/mcp",
    "https://[2001:db8::1]:9443/mcp",
]


@pytest.mark.parametrize(
    "options",
    [
        *({"endpoint": endpoint} for endpoint in ENDPOINTS),
        {"port": 1024},
        {"image": None},
        {"listen_address": "::"},
        {"stream": {"max_age": "0", "max_bytes": 0}},
        {"expires_at": "2099-01-01T00:00:00Z", "classification": "public"},
        {"scope": {"realm": "local", "segments": []}},
        {"allowed_cidrs": [], "kubernetes_service_type": "ClusterIP"},
    ],
    ids=repr,
)
def test_every_option_load_options_accepts_is_a_readable_record(
    state_root: Path,
    configuration: tuple[Path, dict[str, Any]],
    options: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    path, raw = configuration
    path.write_text(json.dumps(raw | options))
    # Options retired in v3.0.0 are still accepted for a record that has them.
    recorded = garden.load_options(path, "docker", retained=options)
    _damage(state_root, "garden.options", recorded)
    state = json.loads((state_root / "demo" / "state.json").read_bytes())
    for purpose in get_args(Purpose):
        check_record(state, "demo", purpose)
    assert _run(state_root, "status") == 0
    capsys.readouterr()
    assert cli.main(["ls", "--state-root", str(state_root)]) == 0
    assert "unavailable" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "endpoint",
    [7, "http://garden.example.test/mcp", "https://garden.example.test/mcp/", ""],
)
def test_an_endpoint_load_options_refuses_is_a_damaged_record(
    state_root: Path,
    configuration: tuple[Path, dict[str, Any]],
    endpoint: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path, raw = configuration
    path.write_text(json.dumps(raw | {"endpoint": endpoint}))
    with pytest.raises(InstallError, match="Invalid Garden options"):
        garden.load_options(path, "docker")
    _damage(state_root, "garden.options.endpoint", endpoint)
    assert _run(state_root, "status") == 2
    assert "is damaged" in capsys.readouterr().err


@pytest.mark.parametrize("command", [*COMMANDS, "blitz"])
@pytest.mark.parametrize("content", ['{"schema": 1, "na', "[" * 100_000])
def test_every_command_refuses_unreadable_json(
    state_root: Path,
    command: str,
    content: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (state_root / "demo" / "state.json").write_text(content)
    assert _run(state_root, command, *COMMANDS.get(command, ["--yes"])) == 2
    assert "Cannot safely read recorded installer state" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("path", "value"),
    _parameters(
        [
            ("run_id", MISSING),
            ("source", MISSING),
            ("resources", []),
            ("resources.docker", []),
            ("resources.docker.garden_images", {"current": SECRET}),
            ("garden", []),
            ("garden.source", SECRET),
        ]
    ),
)
def test_blitz_refuses_damage_to_what_deletion_reads(
    state_root: Path,
    path: str,
    value: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = _damage(state_root, path, value)
    monkeypatch.setattr(workflow, "backend", lambda ctx: pytest.fail("backend opened"))
    assert _run(state_root, "blitz", "--yes") == 2
    captured = capsys.readouterr()
    assert "The installer record of demo is damaged" in captured.err
    assert "IRREVERSIBLE" not in captured.out
    assert (state_root / "demo" / "state.json").read_bytes() == before


@pytest.mark.parametrize(
    ("path", "value"),
    _parameters(
        [("port", SECRET), ("steps", MISSING), ("garden.previous", {})],
    ),
)
def test_blitz_still_removes_a_record_damaged_elsewhere(
    state_root: Path, path: str, value: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _damage(state_root, path, value)
    adapter = SimpleNamespace(
        check_blitz=lambda: None, prove_blitz=lambda: None, blitz=lambda: None
    )
    monkeypatch.setattr(workflow, "backend", lambda ctx: adapter)
    assert _run(state_root, "blitz", "--yes") == 0
    assert not (state_root / "demo").exists()


@pytest.mark.parametrize("command", ["rollback", "blitz"])
def test_an_add_without_its_stream_can_still_be_stopped_and_removed(
    state_root: Path, command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _damage(state_root, "garden.origin", "added")
    _damage(state_root, "garden.add", {"phase": "complete"})
    calls: list[str] = []
    adapter = SimpleNamespace(
        validate_ownership=lambda: None,
        rollback=lambda: calls.append("rollback"),
        check_blitz=lambda: None,
        prove_blitz=lambda: None,
        blitz=lambda: calls.append("blitz"),
    )
    monkeypatch.setattr(workflow, "backend", lambda ctx: adapter)
    assert _run(state_root, command, *(["--yes"] if command == "blitz" else [])) == 0
    assert calls == [command]
