"""Damage every field of a full record in turn, then run the commands on it.

The daemon is simulated; nothing here starts Docker.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import traceback
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cairn_install import cli, docker, garden, workflow
from cairn_install.core import Context

from .record_support import garden_options, journal, release
from .test_docker_garden import (
    GardenHookSim,
    _bind,
    _open,
    daemon,
    hook_daemon,
)

__all__ = ["daemon", "hook_daemon"]

MISSING = object()
DAMAGE: tuple[Any, ...] = (None, 7, "damaged", {}, ["damaged"], {"damaged": 7}, MISSING)


def _command(sim: GardenHookSim, argv: Any, **options: Any) -> str:
    if any("cairn-preflight" in argument for argument in argv):
        return ""  # The probe resources are long gone.
    if argv[:2] == ["docker", "compose"] and argv[-1] == "down":
        sim.containers.clear()
        return ""
    return sim.command(argv, **options)


class Installation:
    """An upgraded installation that is put back before every command."""

    def __init__(self, root: Path, sim: GardenHookSim, *, removed: bool) -> None:
        self.root = root
        self.sim = sim
        with _open(root) as ctx:
            backend = _bind(ctx, sim)
            legacy = dict(backend._docker["garden_image"])
            artefact = backend.garden_stage(ctx.source)
            backend.garden_swap(artefact)
            old = {"image": legacy["reference"], "id": legacy["id"]}
            token, network, server, client = backend._bridge_names()
            backend._docker["bridge_preflight"] = {
                "label": token,
                "network": network,
                "server": server,
                "client": client,
                "cleanup": "complete",
            }
            backend._docker["store"] = {"secrets": "complete"}
            cold_copy = {"path": "/recorded/data.tar", "sha256": "c" * 64, "bytes": 1}
            fingerprint = garden.garden_fingerprint(ctx.source)
            current = release("7.8.9", garden_fingerprint=fingerprint)
            receipt = {
                **journal("backup", "complete"),
                "sha256": "a" * 64,
                "at": "2026-12-22T00:00:00.000000Z",
                "snapshot_id": "snapshot",
            }
            ctx.state["garden"].update(
                options=garden_options(stream=dict(garden.INSTALL_RETENTION)),
                source={**current, "artefact": artefact},
                previous=release(artefact=old),
                agents={"val": {"operations": {}, "token_file": "/recorded"}},
                add={"phase": "complete"},
                upgrade={
                    **journal("upgrade", "complete"),
                    "from": release(artefact=old),
                    "to": {**current, "artefact": artefact},
                    "cold_copy": cold_copy,
                },
                upgrades=[
                    {
                        "id": "11111111-1111-4111-8111-111111111111",
                        "direction": "upgrade",
                        "from_version": "0.8.0",
                        "to_version": "7.8.9",
                        "at": "2026-12-22T00:00:00.000000Z",
                        "cold_copy": cold_copy,
                        "data_choice": None,
                    }
                ],
                backup=receipt,
                backups=[receipt],
            )
            ctx.state["garden_history"] = [{"agents": {"val": {"operations": {}}}}]
            if removed:
                backend.garden_detach(delete_data=False)
                ctx.state["garden_history"].append(ctx.state.pop("garden"))
                # A removal whose effect landed before its receipt was cleared.
                backend._docker["file_deletions"] = ["/recorded/gone"]
                backend._docker["volume_removal"] = {"volume": "gone"}
            ctx.state["status"] = "verified"
            ctx.state["receipts"] = {"ingest": {"proof": "same"}, "instance": {}}
            ctx.save()
        self.state_root = root / "state"
        self.record = self.state_root / "alpha" / "state.json"
        self.state: dict[str, Any] = json.loads(self.record.read_bytes())
        self.pristine = root / "pristine"
        shutil.copytree(self.state_root, self.pristine)

    def run(self, command: str, state: dict[str, Any]) -> tuple[int, GardenHookSim]:
        shutil.rmtree(self.state_root)
        shutil.copytree(self.pristine, self.state_root)
        self.record.write_text(json.dumps(state))
        sim = copy.deepcopy(self.sim)
        arguments = [command, "--state-root", str(self.state_root)]
        if command != "ls":
            arguments += ["--name", "alpha", "--non-interactive"]
        if command in {"blitz", "garden-remove"}:
            arguments.append("--yes")
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                Context, "command", lambda _, argv, **kw: _command(sim, argv, **kw)
            )
            return cli.main(arguments), sim


@pytest.fixture(params=[False, True], ids=["garden", "garden-removed"])
def installed(
    tmp_path: Path, hook_daemon: SimpleNamespace, request: pytest.FixtureRequest
) -> Installation:
    # The commands' effects outside Docker and the record are not under test.
    patch = hook_daemon.monkeypatch
    patch.setattr(os, "fsync", lambda fd: None)
    patch.setattr(docker, "_check_loopback_port", lambda port: None)
    patch.setattr(docker.Backend, "preflight", lambda self: None)
    patch.setattr(cli, "_assert_cairn_source", lambda ctx, source: None)
    patch.setattr(workflow, "ready", lambda ctx: "token")
    patch.setattr(workflow, "validate_ingest", lambda receipt: None)
    patch.setattr(workflow, "verify_reads", lambda ctx, python, receipt: None)
    for name in ("prepare", "profiles", "verify"):
        patch.setattr(garden, name, lambda ctx: None)
    for name in ("enrol", "revoke"):
        patch.setattr(garden, name, lambda ctx, token, held=None: None)
    (tmp_path / "source" / "src" / "cairn").mkdir(parents=True)
    return Installation(tmp_path, hook_daemon.sim, removed=request.param)


def _paths(value: Any, path: tuple[Any, ...] = ()) -> Iterator[tuple[Any, ...]]:
    children = (
        value.items()
        if isinstance(value, dict)
        else enumerate(value)
        if isinstance(value, list)
        else ()
    )
    for key, child in children:
        yield (*path, key)
        yield from _paths(child, (*path, key))


def _damaged(state: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    for path in _paths(state):
        for value in DAMAGE:
            damaged = copy.deepcopy(state)
            parent: Any = damaged
            for key in path[:-1]:
                parent = parent[key]
            if value is MISSING:
                del parent[path[-1]]
            else:
                parent[path[-1]] = copy.deepcopy(value)
            shown = "missing" if value is MISSING else json.dumps(value)
            yield f"{'.'.join(map(str, path))}={shown}", damaged


def _is_file_digest(label: str) -> bool:
    """One owned file stands for them all."""
    return label.startswith(("owned_files./", "file_intents./")) and (
        "compose.yaml" not in label
    )


@pytest.mark.parametrize(
    "command", ["status", "ls", "rollback", "blitz", "resume", "garden-remove"]
)
def test_damage_is_refused_or_harmless_never_a_traceback(
    installed: Installation, command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = installed.run(command, installed.state)
    error = capsys.readouterr().err
    if command == "garden-remove" and "garden" not in installed.state:
        assert "Garden is not managed" in error
        return
    assert code == 0, error
    problems = []
    for label, state in _damaged(installed.state):
        if _is_file_digest(label):
            continue
        try:
            code, sim = installed.run(command, state)
        except Exception as error:
            frame = traceback.extract_tb(error.__traceback__)[-1]
            problems.append(f"{label}: {error!r} at {frame.filename}:{frame.lineno}")
            continue
        error_text = capsys.readouterr().err
        if code == 0:
            continue
        after = json.loads(installed.record.read_bytes())
        # Blitz leaves no other way out once it has begun, and a record called
        # damaged is said to be unchanged.
        if after != state and (command == "blitz" or "is damaged" in error_text):
            problems.append(f"{label}: changed the record: {error_text}")
        if command == "blitz" and any(
            getattr(sim, kind) != getattr(installed.sim, kind)
            for kind in ("containers", "volumes", "images")
        ):
            problems.append(f"{label}: changed Docker: {error_text}")
    assert not problems, "\n".join(problems)
