"""Records made with semantic search are readable but no longer changeable."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cairn_install import cli
from cairn_install.core import InstallError, open_context

REFUSAL = (
    "Installation demo was recorded with semantic search (Graphiti and FalkorDB), "
    "which this cairn-install no longer supports. Roll it back or blitz it with "
    "the cairn-install from Cairn 2.x."
)
# Each way a Cairn 2.x record says it owns Graphiti and FalkorDB resources.
LEGACY_MARKERS: dict[str, dict[str, Any]] = {
    "semantic": {"semantic": True},
    "falkordb-runtime": {"falkordb_runtime": {"image": "cairn.local/falkordb"}},
    "kubernetes-receipt": {
        "mode": "kubernetes",
        "kubernetes": {"context": "reference", "falkordb_receipt": {"nodes": []}},
    },
}


def _source(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    (source / "src" / "cairn").mkdir(parents=True)
    (source / "pyproject.toml").write_text("[project]\nname = 'cairn'\n")
    return source


def _record(tmp_path: Path, marker: str) -> Path:
    state_root = tmp_path / "state"
    source = _source(tmp_path)
    with open_context(
        state_root,
        "demo",
        create={
            "mode": "docker",
            "store": "postgres",
            "port": 8123,
            "semantic": False,
            "source": str(source),
            "source_fingerprint": cli.source_fingerprint(source),
        },
    ) as ctx:
        ctx.state.update(LEGACY_MARKERS[marker])
        ctx.state["status"] = "verified"
        ctx.state["garden"] = {
            "origin": "added",
            "options": {"endpoint": "https://garden.example:8443/mcp", "port": 8443},
        }
        ctx.save()
    return state_root


def _forbid_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    from cairn_install import workflow

    for name in (
        "run_install",
        "rollback_install",
        "blitz_install",
        "add_garden",
        "remove_garden",
        "check_garden_remove",
    ):
        monkeypatch.setattr(
            workflow,
            name,
            lambda *args, _name=name, **kwargs: pytest.fail(f"{_name} ran"),
        )
    monkeypatch.setattr(
        "builtins.input", lambda prompt: pytest.fail(f"read stdin: {prompt}")
    )


@pytest.mark.parametrize("marker", sorted(LEGACY_MARKERS))
@pytest.mark.parametrize(
    "arguments",
    [
        ["resume"],
        ["rollback"],
        ["blitz", "--yes"],
        ["garden-add", "--garden-config", "/unused/garden.json", "--yes"],
        ["garden-remove", "--yes"],
        ["garden-upgrade", "--yes"],
        ["garden-backup", "--yes"],
        ["rehearse-restore", "--remove-leftovers"],
    ],
    ids=lambda value: value[0] if isinstance(value, list) else value,
)
def test_every_changing_operation_refuses_a_semantic_record(
    marker: str,
    arguments: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = _record(tmp_path, marker)
    state = state_root / "demo" / "state.json"
    before = state.read_bytes()
    _forbid_workflow(monkeypatch)

    result = cli.main(
        [
            *arguments,
            "--name",
            "demo",
            "--non-interactive",
            "--state-root",
            str(state_root),
        ]
    )

    assert result == 2
    error = capsys.readouterr().err
    if marker == "kubernetes-receipt" and arguments[0] in {
        "garden-upgrade",
        "garden-backup",
    }:
        # These operations refuse a removed mode before opening the record.
        assert "[mode_removed]" in error
    else:
        assert f"[semantic_removed]: {REFUSAL}" in error
    assert state.read_bytes() == before


@pytest.mark.parametrize("marker", sorted(LEGACY_MARKERS))
def test_reinstalling_the_same_name_refuses_a_semantic_record(
    marker: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = _record(tmp_path, marker)
    state = state_root / "demo" / "state.json"
    before = state.read_bytes()
    _forbid_workflow(monkeypatch)

    result = cli.main(
        [
            "install",
            "--mode",
            "docker",
            "--name",
            "demo",
            "--port",
            "8123",
            "--non-interactive",
            "--state-root",
            str(state_root),
        ],
        default_source=tmp_path / "source",
    )

    assert result == 2
    assert f"[semantic_removed]: {REFUSAL}" in capsys.readouterr().err
    assert state.read_bytes() == before


def test_an_interrupted_semantic_blitz_journal_is_refused(tmp_path: Path) -> None:
    state_root = _record(tmp_path, "semantic")
    recorded = json.loads((state_root / "demo" / "state.json").read_text())
    journal = state_root / ".demo.blitz.json"
    journal.write_text(
        json.dumps(
            {**recorded, "status": "blitzing", "blitz_phase": "resources_removed"}
        )
    )
    journal.chmod(0o600)

    with pytest.raises(InstallError) as refused:
        open_context(state_root, "demo")

    assert refused.value.code == "semantic_removed"


def test_status_and_ls_still_read_a_semantic_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = _record(tmp_path, "semantic")
    state = state_root / "demo" / "state.json"
    before = state.read_bytes()
    _forbid_workflow(monkeypatch)

    assert cli.main(["status", "--name", "demo", "--state-root", str(state_root)]) == 0
    status = capsys.readouterr().out
    assert "Features: Attic plus semantic search; Garden" in status
    assert '"status": "verified"' in status

    assert cli.main(["ls", "--state-root", str(state_root)]) == 0
    listing = capsys.readouterr().out
    assert "demo" in listing
    assert "Attic plus semantic search; Garden" in listing
    assert state.read_bytes() == before


def test_a_new_record_is_written_without_semantic_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cairn_install import workflow

    source = _source(tmp_path)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(workflow, "run_install", lambda ctx: seen.append(ctx.state))

    assert (
        cli.main(
            [
                "--non-interactive",
                "--mode",
                "docker",
                "--name",
                "demo",
                "--state-root",
                str(tmp_path / "state"),
            ],
            default_source=source,
        )
        == 0
    )

    assert seen[0]["semantic"] is False
    assert "falkordb_runtime" not in seen[0]
    assert "provider_key_file" not in seen[0]
