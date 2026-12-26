"""Docker records on the removed SQLite store are readable but no longer changeable.

A record says SQLite either with "store": "sqlite" or, written before --store
existed, with no "store" field at all; both are refused alike.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from cairn_install import cli, workflow
from cairn_install.core import (
    LEGACY_STORE,
    REMOVED_STORES,
    Context,
    InstallError,
    open_context,
    refuse_removed_record,
)
from cairn_install.docker import Backend

from .test_mode_removed import _forbid_changes, _source, _tree

REFUSAL = (
    "Installation demo has a SQLite catalogue, which this cairn-install no "
    "longer installs or operates. Use the cairn-install from Cairn 2.x: "
    "rollback keeps the catalogue and blitz deletes it. To keep its memories, "
    "move the catalogue to PostgreSQL with cairn store-move on Cairn 2.0.x "
    "before any blitz (docs/install.md, "
    '"Deprecated: SQLite, Graphiti and FalkorDB").'
)
# "missing": a Docker record written before --store existed.
SHAPES = ["sqlite", "missing"]


def _record(tmp_path: Path, shape: str, *, garden: bool = True) -> Path:
    """A verified Docker record on SQLite as Cairn 2.x left it.

    This installer can no longer create one, so a PostgreSQL record is
    rewritten.
    """
    state_root = tmp_path / "state"
    source = _source(tmp_path)
    with open_context(
        state_root,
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
        ctx.state["status"] = "verified"
        if shape == "missing":
            del ctx.state["store"]
        else:
            ctx.state["store"] = shape
        if garden:
            ctx.state["garden"] = {
                "origin": "installed",
                "options": {
                    "endpoint": "https://garden.example:8443/mcp",
                    "port": 8443,
                    "kubernetes_service_type": "LoadBalancer",
                    "allowed_cidrs": ["192.0.2.0/24"],
                },
            }
        ctx.save()
    return state_root


def _recorded(state_root: Path) -> dict[str, Any]:
    value: dict[str, Any] = json.loads((state_root / "demo" / "state.json").read_text())
    return value


@pytest.mark.parametrize(
    "arguments",
    [
        ["resume"],
        ["resume", "--store", "postgres"],
        ["rollback"],
        ["blitz", "--yes"],
        ["blitz"],
        ["garden-add", "--garden-config", "/unused/garden.json", "--yes"],
        ["garden-remove", "--yes"],
        ["garden-upgrade", "--yes"],
        ["garden-backup", "--yes"],
        ["rehearse-restore", "--remove-leftovers"],
        ["install", "--port", "8126"],
        # --store postgres never reinterprets the record as PostgreSQL.
        ["install", "--store", "postgres", "--port", "8126"],
    ],
    ids=lambda value: "-".join(value[:3:2]),
)
@pytest.mark.parametrize("shape", SHAPES)
def test_every_changing_operation_refuses_a_sqlite_record(
    shape: str,
    arguments: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = _record(tmp_path, shape)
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
    assert f"[store_removed]: {REFUSAL}" in captured.err
    # Blitz refuses before its irreversible-deletion notice and prompt.
    assert "IRREVERSIBLE" not in captured.out
    assert _tree(state_root) == before


@pytest.mark.parametrize("shape", SHAPES)
def test_the_blitz_prompt_is_never_shown_interactively(
    shape: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = _record(tmp_path, shape, garden=False)
    before = _tree(state_root)
    _forbid_changes(monkeypatch)

    assert cli.main(["blitz", "--name", "demo", "--state-root", str(state_root)]) == 2
    captured = capsys.readouterr()
    assert "[store_removed]" in captured.err
    assert "IRREVERSIBLE" not in captured.out
    assert _tree(state_root) == before


@pytest.mark.parametrize("shape", SHAPES)
def test_an_interrupted_blitz_journal_of_a_sqlite_record_is_refused(
    shape: str, tmp_path: Path
) -> None:
    state_root = _record(tmp_path, shape)
    journal = state_root / ".demo.blitz.json"
    journal.write_text(
        json.dumps(
            {
                **_recorded(state_root),
                "status": "blitzing",
                "blitz_phase": "resources_removed",
            }
        )
    )
    journal.chmod(0o600)
    before = _tree(state_root)

    with pytest.raises(InstallError) as refused:
        open_context(state_root, "demo")

    assert refused.value.code == "store_removed"
    assert _tree(state_root) == before


@pytest.mark.parametrize("shape", SHAPES)
def test_status_and_ls_still_read_a_sqlite_record(
    shape: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = _record(tmp_path, shape)
    before = _tree(state_root)
    _forbid_changes(monkeypatch)

    assert cli.main(["status", "--name", "demo", "--state-root", str(state_root)]) == 0
    output = capsys.readouterr().out
    assert "Mode: docker" in output
    status = json.loads(output[output.index("{") :])
    assert status["status"] == "verified"
    assert status["store"] == "sqlite"
    assert status["store_removed"] == REFUSAL
    assert "mode_removed" not in status

    assert cli.main(["ls", "--state-root", str(state_root)]) == 0
    row = capsys.readouterr().out.splitlines()[1].split()
    assert row == ["demo", "docker", "verified", "8126", "Attic", "only;", "Garden"]
    assert cli.main(["ls", "--verbose", "--state-root", str(state_root)]) == 0
    assert json.loads(capsys.readouterr().out)[0]["store"] == "sqlite"
    assert _tree(state_root) == before


def test_status_of_a_postgres_record_has_no_store_note(tmp_path: Path) -> None:
    state_root = _record(tmp_path, "sqlite")
    path = state_root / "demo" / "state.json"
    path.write_text(json.dumps({**_recorded(state_root), "store": "postgres"}))
    with open_context(state_root, "demo") as ctx:
        status = workflow.status_install(ctx)
    assert status["store"] == "postgres"
    assert "store_removed" not in status


@pytest.mark.parametrize("operation", ["install", "resume"])
def test_store_sqlite_is_refused_before_any_state_exists(
    operation: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _forbid_changes(monkeypatch)
    result = cli.main(
        [
            operation,
            "--non-interactive",
            "--name",
            "demo",
            "--port",
            "8126",
            "--store",
            "sqlite",
            "--state-root",
            str(tmp_path / "state"),
        ],
        default_source=_source(tmp_path),
    )

    assert result == 2
    assert (
        "[invalid_arguments]: argument --store: store sqlite was removed in "
        "v3.0.0; postgres is the only store"
    ) in capsys.readouterr().err
    assert not (tmp_path / "state").exists()


def test_postgres_is_the_only_store() -> None:
    assert cli.STORES == ("postgres",)
    assert cli.DEFAULT_STORE == "postgres"
    assert REMOVED_STORES == ("sqlite",)
    # The reading of a record from before --store never changes.
    assert LEGACY_STORE == "sqlite"


@pytest.mark.parametrize("shape", SHAPES)
def test_a_removed_mode_is_reported_before_a_removed_store(shape: str) -> None:
    state: dict[str, Any] = {"name": "demo", "mode": "native"}
    if shape != "missing":
        state["store"] = shape
    with pytest.raises(InstallError) as refused:
        refuse_removed_record(state)
    assert refused.value.code == "mode_removed"


def test_a_postgres_docker_record_is_not_refused() -> None:
    refuse_removed_record({"name": "demo", "mode": "docker", "store": "postgres"})


@pytest.mark.parametrize("shape", SHAPES)
def test_the_backend_refuses_a_sqlite_record(shape: str, tmp_path: Path) -> None:
    recorded = _recorded(_record(tmp_path, shape, garden=False))
    ctx: Any = type("Recorded", (), {"state": recorded, "mode": "docker"})()

    with pytest.raises(InstallError) as refused:
        workflow.backend(ctx)

    assert refused.value.code == "store_removed"


@pytest.mark.parametrize("shape", SHAPES)
def test_the_docker_backend_never_operates_a_sqlite_record(
    shape: str, tmp_path: Path
) -> None:
    """Defence behind the refusal: nothing but PostgreSQL reaches Docker."""
    recorded = _recorded(_record(tmp_path, shape, garden=False))
    ctx: Any = type("Recorded", (), {"state": recorded, "name": "demo"})()

    with pytest.raises(InstallError, match="not PostgreSQL"):
        Backend(cast(Context, ctx))
