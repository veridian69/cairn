"""``mcp.instructions_realm`` tells agents which realm to use. A new
installation has it; an earlier one keeps its configuration until its operator
adds the block that the guide shows."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from cairn_install import docker, workflow
from cairn_install.core import Context, InstallError
from cairn_install.docker_assets import render_config

from .test_docker_postgres_lifecycle import (
    PgSim,
    _bind,
    _open,
    _prepare_and_provision,
)
from .test_docker_postgres_lifecycle import sim as sim  # the fixture

ROOT = Path(__file__).parents[2]
TOKEN = "cairn1.22222222-2222-4222-8222-222222222222." + "s" * 43


def _block(guide: str) -> str:
    """The guide's one command block for an existing installation, verbatim."""
    return subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "doc_blocks.py"),
            str(ROOT / "docs" / "operations" / guide),
            "--section",
            "Tell agents which realm to use",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _config(root: Path) -> Path:
    return root / "state" / "alpha" / "instance" / "config.yaml"


@pytest.fixture
def earlier(
    tmp_path: Path, sim: PgSim, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, str]:
    """An installation that an installer before v3.5.0 completed."""

    def ingest(ctx: Context, token: str) -> dict[str, Any]:
        ctx.state["receipts"]["ingest"] = {"synthetic": "receipt"}
        return {"synthetic": "receipt"}

    monkeypatch.setattr(workflow, "ready", lambda ctx: TOKEN)
    monkeypatch.setattr(workflow, "ingest", ingest)
    monkeypatch.setattr(workflow, "validate_ingest", lambda receipt: None)
    monkeypatch.setattr(workflow, "verify_reads", lambda ctx, python, saved: None)
    with monkeypatch.context() as patch:
        patch.setattr(
            docker,
            "render_config",
            lambda instance, realm: render_config(instance, None),
        )
        with _open(tmp_path, create=True) as ctx:
            _bind(ctx, sim)
            workflow.run_install(ctx)
            text = render_config(ctx.instance_id, None)
    assert _config(tmp_path).read_text() == text
    return _config(tmp_path), text


def _rollback(root: Path, sim: PgSim) -> None:
    with _open(root) as ctx:
        _bind(ctx, sim)
        workflow.rollback_install(ctx)


def _resume(root: Path, sim: PgSim) -> str:
    with _open(root) as ctx:
        _bind(ctx, sim)
        return str(workflow.run_install(ctx)["status"])


def test_a_new_installation_names_its_realm(tmp_path: Path, sim: PgSim) -> None:
    _prepare_and_provision(tmp_path, sim)
    text = _config(tmp_path).read_text()
    assert text.endswith('mcp:\n  instructions_realm: "local"\n')
    _prepare_and_provision(tmp_path, sim)
    assert _config(tmp_path).read_text() == text


def test_an_earlier_installation_keeps_its_configuration(
    tmp_path: Path, sim: PgSim, earlier: tuple[Path, str]
) -> None:
    config, text = earlier
    assert _resume(tmp_path, sim) == "verified"
    # After a rollback, resume prepares the files again.
    _rollback(tmp_path, sim)
    assert _resume(tmp_path, sim) == "verified"
    assert config.read_text() == text


def test_the_guide_adds_the_realm_to_an_earlier_installation(
    tmp_path: Path, sim: PgSim, earlier: tuple[Path, str]
) -> None:
    config, text = earlier
    _rollback(tmp_path, sim)
    home = tmp_path / "home"
    copy = home / ".local/state/cairn-install/notes/instance/config.yaml"
    copy.parent.mkdir(parents=True)
    copy.write_text(text)
    launcher = tmp_path / "cairn-install"
    launcher.write_text('#!/bin/sh\necho "$1" >> calls\n')
    launcher.chmod(0o755)
    for _ in range(2):  # a second run adds nothing
        subprocess.run(
            ["bash", "-c", _block("guided-installation.md")],
            cwd=tmp_path,
            env={"PATH": "/usr/bin:/bin", "HOME": str(home)},
            check=True,
        )
    assert (tmp_path / "calls").read_text().split() == ["rollback", "resume"] * 2
    config.write_bytes(copy.read_bytes())

    assert _resume(tmp_path, sim) == "verified"
    added = config.read_text()
    assert added == text + 'mcp:\n  instructions_realm: "local"\n'
    # It is recorded: later operations accept it, and resume keeps it.
    _rollback(tmp_path, sim)
    assert _resume(tmp_path, sim) == "verified"
    assert config.read_text() == added


@pytest.mark.parametrize(
    "edit",
    [
        'mcp:\n  instructions_realm: "other"\n',
        'mcp:\n  instructions_realm: "local"\nsemantic:\n  enabled: true\n',
    ],
)
def test_any_other_edit_is_still_refused(
    tmp_path: Path, sim: PgSim, earlier: tuple[Path, str], edit: str
) -> None:
    config, text = earlier
    config.write_text(text + edit)
    with pytest.raises(InstallError, match="Owned file changed"):
        _rollback(tmp_path, sim)
    assert config.read_text() == text + edit


def test_the_guide_changes_nothing_without_a_configuration(tmp_path: Path) -> None:
    """An interrupted installation may have none. A file made by the block would
    be unowned, and resume would refuse it."""
    instance = tmp_path / ".local/state/cairn-install/notes/instance"
    instance.mkdir(parents=True)
    launcher = tmp_path / "cairn-install"
    launcher.write_text("#!/bin/sh\ntouch called\n")
    launcher.chmod(0o755)
    done = subprocess.run(
        ["bash", "-c", _block("guided-installation.md")],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 1 and "Stop:" in done.stderr
    assert not list(instance.iterdir())
    assert not (tmp_path / "called").exists()


def _compose_block(
    instance: Path, *, running: bool = True
) -> subprocess.CompletedProcess[str]:
    """The Compose guide's block, with ``compose`` replaced by a stand-in that
    prints a container only while Cairn runs, and notes every restart."""
    listed = "echo 0123456789ab" if running else ":"
    script = (
        f'compose() {{ case $1 in ps) {listed};; *) echo "$*";; esac; }}\n'
        "instance=$1\n" + _block("compose-deployment.md")
    )
    return subprocess.run(
        ["bash", "-c", script, "bash", str(instance)],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("semantic", [False, True])
def test_the_compose_guide_adds_the_realm_once(tmp_path: Path, semantic: bool) -> None:
    names = ["config.yaml", "config-words.yaml"][: 1 + semantic]
    for name in names:
        (tmp_path / name).write_text("mode: production\n")
    for _ in range(2):
        done = _compose_block(tmp_path)
        assert (done.returncode, done.stdout) == (0, "restart cairn\n"), done.stderr
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted(names)
    for name in names:
        assert (tmp_path / name).read_text() == (
            'mode: production\nmcp:\n  instructions_realm: "local"\n'
        )


@pytest.mark.parametrize(
    ("name", "semantic"),
    [("config.yaml", False), ("config.yaml", True), ("config-words.yaml", True)],
)
def test_the_compose_guide_restarts_only_after_every_write(
    tmp_path: Path, name: str, semantic: bool
) -> None:
    for file in ["config.yaml", "config-words.yaml"][: 1 + semantic]:
        (tmp_path / file).write_text("mode: production\n")
    (tmp_path / name).chmod(0o444)
    done = _compose_block(tmp_path)
    assert (done.returncode, done.stdout) == (1, ""), done.stderr
    assert (tmp_path / name).read_text() == "mode: production\n"


@pytest.mark.parametrize("configured", [False, True])
def test_the_compose_guide_leaves_a_stopped_or_missing_cairn_alone(
    tmp_path: Path, configured: bool
) -> None:
    """``compose restart`` would also start a Cairn stopped on purpose."""
    if configured:
        (tmp_path / "config.yaml").write_text("mode: production\n")
    done = _compose_block(tmp_path, running=not configured)
    assert (done.returncode, done.stdout) == (1, "") and "Stop:" in done.stderr
    assert [path.read_text() for path in tmp_path.iterdir()] == (
        ["mode: production\n"] if configured else []
    )
