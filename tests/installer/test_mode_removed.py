"""Records made in a removed mode are readable but no longer changeable."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cairn_install import cli, workflow
from cairn_install.core import (
    REMOVED_MODES,
    Context,
    InstallError,
    open_context,
    refuse_removed_record,
)

# Cairn 2.x offered rollback and blitz for disposable and native records.
DEFAULT_REMEDY = "Roll it back or blitz it with the cairn-install from Cairn 2.x."
REFUSAL = {
    "disposable": (
        "Installation demo was recorded with mode disposable, which this "
        "cairn-install no longer supports. " + DEFAULT_REMEDY
    ),
    "native": (
        "Installation demo was recorded with mode native, which this "
        "cairn-install no longer supports. " + DEFAULT_REMEDY
    ),
    "kubernetes": (
        "Installation demo was recorded with mode kubernetes, which this "
        "cairn-install no longer supports. Roll it back or blitz it with the "
        "cairn-install from Cairn 2.x."
    ),
    # Cairn 2.x had no rollback or blitz for garden-server.
    "garden-server": (
        "Installation demo was recorded with mode garden-server, which this "
        "cairn-install no longer supports. Use the cairn-install from Cairn "
        "2.x: garden-remove takes its Garden down, and garden-upgrade still "
        "works there, as does garden-backup when the record has a backup hook. "
        "That installer has no rollback or blitz for this mode."
    ),
}
REMOVED = sorted(REFUSAL)
# The transport record Cairn 2.x wrote for a Kubernetes installation.
KUBERNETES = {
    "context": "reference",
    "namespace": "demo",
    "storage_class": "cairn-rwop",
    "image": "registry.example/cairn@sha256:" + "a" * 64,
    "image_policy": "Always",
    "preloaded_image": False,
}
# The binding Cairn 2.x recorded for a verified garden-server installation:
# the --server-config options plus what its stages added.
EXTERNAL_ID = "44444444-4444-4444-8444-444444444444"
ADMIN_TOKEN = "/home/garden/never-read/admin.token"
SERVER = {
    "cairn": {
        "url": "http://127.0.0.1:8126",
        "instance_id": EXTERNAL_ID,
        "realm": "local",
        "admin_token_file": ADMIN_TOKEN,
    },
    "account": "garden",
    "requires": ["cairn.service"],
    "backup_hook": {
        "unit": "cairn-backup.service",
        "on_failure": "alert@%n.service",
        "export_dir": "/srv/backups/garden",
        "export_owner": "cairn",
        "label": "garden",
    },
    "installed": {"/usr/local/bin/garden": "b" * 64},
    "tools": {"sudo": "/usr/bin/sudo"},
    "accounts": {"group": "complete", "user": "complete"},
    "contracts": {"contract_digest": "c" * 64, "mcp_contract_digest": "d" * 64},
}


def _source(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    (source / "src" / "cairn").mkdir(parents=True)
    (source / "pyproject.toml").write_text("[project]\nname = 'cairn'\n")
    return source


def _record(tmp_path: Path, mode: str, *, garden: bool = True) -> Path:
    """A verified record in a removed mode as Cairn 2.x left it.

    This installer can no longer create one, so a docker record is rewritten.
    A garden-server record always carries Garden, as its install required it;
    a disposable record never does, as Cairn 2.x refused Garden for that mode.
    """
    state_root = tmp_path / "state"
    source = _source(tmp_path)
    with open_context(
        state_root,
        "demo",
        create={
            "mode": "docker",
            "port": 8126,
            "semantic": False,
            "source": str(source),
            "source_fingerprint": cli.source_fingerprint(source),
            "store": "postgres",
        },
    ) as ctx:
        ctx.state["mode"] = mode
        # Cairn 2.x recorded no store for any mode.
        del ctx.state["store"]
        ctx.state["status"] = "verified"
        if mode == "kubernetes":
            ctx.state["kubernetes"] = dict(KUBERNETES)
        elif mode == "garden-server":
            ctx.state["server"] = json.loads(json.dumps(SERVER))
            ctx.state["garden"] = {
                "origin": "server",
                "options": {
                    "endpoint": "https://garden.example:8443/mcp",
                    "port": 8443,
                    "scope": {"realm": "local", "segments": []},
                },
            }
        if garden and mode in {"kubernetes", "native"}:
            ctx.state["garden"] = {
                "origin": "installed",
                "options": {
                    "endpoint": "https://garden.example:8443/mcp",
                    "port": 8443,
                },
            }
        ctx.save()
    return state_root


def _tree(root: Path) -> dict[str, tuple[int, int, bytes | None]]:
    """Every entry with its inode and modification time, not only its bytes.

    Saving a record rewrites the same bytes through a new file, so bytes alone
    would not show a refusal that came after a save.
    """
    return {
        str(path.relative_to(root)): (
            path.lstat().st_ino,
            path.lstat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in sorted(root.rglob("*"))
    }


def _forbid_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail on any workflow step, command (Docker, kubectl, systemctl) or prompt."""
    for name in (
        "run_install",
        "rollback_install",
        "blitz_install",
        "add_garden",
        "remove_garden",
        "check_garden_remove",
        "backend",
    ):
        monkeypatch.setattr(
            workflow,
            name,
            lambda *args, _name=name, **kwargs: pytest.fail(f"{_name} ran"),
        )
    monkeypatch.setattr(
        Context,
        "command",
        lambda self, argv, *args, **kwargs: pytest.fail(f"ran {argv}"),
    )
    monkeypatch.setattr(
        "builtins.input", lambda prompt: pytest.fail(f"read stdin: {prompt}")
    )


@pytest.mark.parametrize(
    "arguments",
    [
        ["resume"],
        ["rollback"],
        ["blitz", "--yes"],
        ["blitz"],
        ["garden-add", "--garden-config", "/unused/garden.json", "--yes"],
        ["garden-remove", "--yes"],
        ["garden-upgrade", "--yes"],
        ["garden-backup", "--yes"],
        ["rehearse-restore", "--remove-leftovers"],
        ["install", "--port", "8126"],
        ["install", "--mode", "docker", "--port", "8126"],
        # --store is refused with the record, never applied to it.
        ["resume", "--store", "postgres"],
        ["install", "--store", "postgres", "--port", "8126"],
    ],
    ids=lambda value: "-".join(value[:3:2]),
)
@pytest.mark.parametrize("mode", REMOVED)
def test_every_changing_operation_refuses_a_removed_mode_record(
    mode: str,
    arguments: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = _record(tmp_path, mode)
    before = _tree(state_root)
    _forbid_changes(monkeypatch)

    result = cli.main(
        [
            *arguments,
            "--name",
            "demo",
            "--non-interactive",
            "--state-root",
            str(state_root),
        ],
        default_source=tmp_path / "source",
    )

    assert result == 2
    captured = capsys.readouterr()
    assert f"[mode_removed]: {REFUSAL[mode]}" in captured.err
    # Blitz refuses before its irreversible-deletion notice and prompt.
    assert "IRREVERSIBLE" not in captured.out
    assert _tree(state_root) == before


@pytest.mark.parametrize("mode", REMOVED)
def test_the_blitz_prompt_is_never_shown_interactively(
    mode: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = _record(tmp_path, mode, garden=False)
    before = _tree(state_root)
    _forbid_changes(monkeypatch)

    assert cli.main(["blitz", "--name", "demo", "--state-root", str(state_root)]) == 2
    captured = capsys.readouterr()
    assert "[mode_removed]" in captured.err
    assert "IRREVERSIBLE" not in captured.out
    assert _tree(state_root) == before


@pytest.mark.parametrize("mode", REMOVED)
def test_an_interrupted_blitz_journal_of_a_removed_mode_is_refused(
    mode: str, tmp_path: Path
) -> None:
    state_root = _record(tmp_path, mode)
    recorded = json.loads((state_root / "demo" / "state.json").read_text())
    journal = state_root / ".demo.blitz.json"
    journal.write_text(
        json.dumps(
            {**recorded, "status": "blitzing", "blitz_phase": "resources_removed"}
        )
    )
    journal.chmod(0o600)
    before = _tree(state_root)

    with pytest.raises(InstallError) as refused:
        open_context(state_root, "demo")

    assert refused.value.code == "mode_removed"
    assert _tree(state_root) == before


def test_status_and_ls_still_read_a_kubernetes_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = _record(tmp_path, "kubernetes")
    before = _tree(state_root)
    _forbid_changes(monkeypatch)

    assert cli.main(["status", "--name", "demo", "--state-root", str(state_root)]) == 0
    status = capsys.readouterr().out
    assert "Mode: kubernetes" in status
    assert '"status": "verified"' in status
    assert (
        '"endpoint": "kubectl --context reference --namespace demo '
        'port-forward service/cairn 8126:8000"'
    ) in status
    assert f'"mode_removed": "{REFUSAL["kubernetes"]}"' in status

    assert cli.main(["ls", "--state-root", str(state_root)]) == 0
    row = capsys.readouterr().out.splitlines()[1].split()
    assert row[:4] == ["demo", "kubernetes", "verified", "8126"]
    assert _tree(state_root) == before


def test_status_and_ls_still_read_a_garden_server_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = _record(tmp_path, "garden-server")
    before = _tree(state_root)
    _forbid_changes(monkeypatch)
    # The recorded admin token file does not exist: status names it only.
    assert not Path(ADMIN_TOKEN).exists()

    assert cli.main(["status", "--name", "demo", "--state-root", str(state_root)]) == 0
    output = capsys.readouterr().out
    assert "Mode: garden-server" in output
    assert "  Features: Garden server\n" in output
    status = json.loads(output[output.index("{") :])
    assert status["status"] == "verified"
    assert status["features"] == "Garden server"
    assert status["instance_id"] == EXTERNAL_ID
    assert status["endpoint"] == "http://127.0.0.1:8126"
    assert status["credential_file"] == ADMIN_TOKEN
    assert status["garden_endpoint"] == "https://garden.example:8443/mcp"
    assert status["garden"]["origin"] == "server"
    assert status["server"]["installed"] == SERVER["installed"]
    assert status["server"]["backup_hook"] == SERVER["backup_hook"]
    assert status["mode_removed"] == REFUSAL["garden-server"]

    assert cli.main(["ls", "--state-root", str(state_root)]) == 0
    row = capsys.readouterr().out.splitlines()[1].split()
    assert row == ["demo", "garden-server", "verified", "8126", "Garden", "server"]
    assert _tree(state_root) == before


@pytest.mark.parametrize(
    ("mode", "garden", "features"),
    [
        ("disposable", False, ["Attic", "only"]),
        ("native", True, ["Attic", "only;", "Garden"]),
    ],
)
def test_status_and_ls_still_read_a_disposable_or_native_record(
    mode: str,
    garden: bool,
    features: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = _record(tmp_path, mode, garden=garden)
    before = _tree(state_root)
    _forbid_changes(monkeypatch)
    # Status reads the record alone: no credential exists for it to read.
    credential = state_root / "demo" / "instance" / "credentials" / "admin.token"
    assert not credential.exists()

    assert cli.main(["status", "--name", "demo", "--state-root", str(state_root)]) == 0
    output = capsys.readouterr().out
    assert f"Mode: {mode}" in output
    status = json.loads(output[output.index("{") :])
    assert status["mode"] == mode
    assert status["status"] == "verified"
    assert status["endpoint"] == "http://127.0.0.1:8126"
    assert status["credential_file"] == str(credential)
    assert status["mode_removed"] == REFUSAL[mode]
    assert "store" not in status
    assert ("garden_endpoint" in status) is garden

    assert cli.main(["ls", "--state-root", str(state_root)]) == 0
    row = capsys.readouterr().out.splitlines()[1].split()
    assert row == ["demo", mode, "verified", "8126", *features]
    assert _tree(state_root) == before


def test_status_refuses_a_garden_server_record_without_its_binding(
    tmp_path: Path,
) -> None:
    state_root = _record(tmp_path, "garden-server")
    path = state_root / "demo" / "state.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "server": None}))
    before = _tree(state_root)

    assert cli.main(["status", "--name", "demo", "--state-root", str(state_root)]) == 2
    assert _tree(state_root) == before


@pytest.mark.parametrize(
    "arguments",
    [
        ["--mode", "kubernetes"],
        ["--mode", "docker", "--kube-context", "reference"],
        ["--mode", "docker", "--kube-preloaded-image"],
        ["--mode", "docker", "--kube-garden-receipt", "/some/receipt.json"],
        ["--mode", "garden-server"],
        ["--mode", "docker", "--server-config", "/some/server.json"],
        ["resume", "--server-config", "/some/server.json"],
        ["--mode", "disposable"],
        ["--mode", "native"],
        ["--keep-running"],
        ["--mode", "disposable", "--keep-running"],
        ["resume", "--keep-running"],
    ],
)
def test_removed_modes_and_options_are_gone_before_state_exists(
    arguments: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _forbid_changes(monkeypatch)
    result = cli.main(
        [
            "--non-interactive",
            "--name",
            "demo",
            *arguments,
            "--state-root",
            str(tmp_path / "state"),
        ],
        default_source=_source(tmp_path),
    )

    assert result == 2
    error = capsys.readouterr().err
    assert "[invalid_arguments]" in error
    if arguments[:1] == ["--mode"] and arguments[1] in REMOVED_MODES:
        assert (
            f"[invalid_arguments]: argument --mode: mode {arguments[1]} was "
            "removed in v3.0.0; docker is the only mode"
        ) in error
    assert not (tmp_path / "state").exists()


def test_docker_is_the_only_mode_and_every_other_is_removed() -> None:
    assert cli.MODES == ("docker",)
    assert REMOVED_MODES == {"disposable", "native", "kubernetes", "garden-server"}
    assert set(REFUSAL) == REMOVED_MODES


@pytest.mark.parametrize("mode", sorted(set(cli.MODES)))
def test_current_modes_are_not_refused(mode: str) -> None:
    refuse_removed_record({"name": "demo", "mode": mode, "store": "postgres"})


@pytest.mark.parametrize("mode", REMOVED)
def test_the_backend_refuses_a_removed_mode_rather_than_falling_through(
    mode: str, tmp_path: Path
) -> None:
    state_root = _record(tmp_path, mode, garden=False)
    recorded = json.loads((state_root / "demo" / "state.json").read_text())
    ctx: Any = type("Recorded", (), {"state": recorded, "mode": mode})()

    with pytest.raises(InstallError) as refused:
        workflow.backend(ctx)

    assert refused.value.code == "mode_removed"


def test_the_backend_never_falls_through_to_docker_for_another_mode() -> None:
    ctx: Any = type(
        "Recorded", (), {"state": {"name": "demo", "mode": "other"}, "mode": "other"}
    )()

    with pytest.raises(InstallError, match="Unknown installation mode 'other'"):
        workflow.backend(ctx)
