"""Garden add and remove: fake-runner state machines and CLI preconditions."""

from __future__ import annotations

import copy
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from cairn_install import cli, garden, workflow
from cairn_install.core import InstallError, open_context

ERRORS: list[type[BaseException]] = [InstallError, KeyboardInterrupt]

# Points are hit in flow order; occurrence 2 targets the restart stage.
ADD_FAULTS = [
    ("preflight", 1),
    ("garden_files", 1),
    ("garden_attach", 1),
    ("start", 1),
    ("ready", 1),
    ("verify_reads", 1),
    ("enrol", 1),
    ("garden_prepare", 1),
    ("garden_start", 1),
    ("garden_verify", 1),
    ("garden_stop", 1),
    ("garden_start", 2),
    ("garden_verify", 2),
]

# (point, occurrence, remove phase recorded when the interruption lands)
REMOVE_FAULTS = [
    ("garden_stop", 1, "stopping"),
    ("start", 1, "stopping"),
    ("ready", 1, "stopping"),
    ("revoke", 1, "stopping"),
    ("garden_detach", 1, "detaching"),
    ("ready", 2, "detached"),
    ("verify_reads", 1, "detached"),
    ("revoke", 2, "detached"),
]

ADD_CALLS = [
    "ownership",
    "preflight",
    "garden_files",
    "garden_attach",
    "start",
    "ready",
    "verify_reads",
    "enrol",
    "garden_prepare",
    "garden_start",
    "garden_verify",
    "profiles",
    "garden_stop",
    "garden_start",
    "garden_verify",
    "profiles",
]

REMOVE_CALLS = [
    "garden_stop",
    "start",
    "ready",
    "revoke",
    "garden_detach",
    "ready",
    "verify_reads",
    "revoke",
]


def future(days: int = 7) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


RESTORED = {"bundle": "/backups/bundle", "manifest_sha256": "a" * 64}


def garden_options(**extra: Any) -> dict[str, Any]:
    options: dict[str, Any] = {
        "endpoint": "https://garden.example.test:8443/mcp",
        "port": 8443,
        "scope": {"realm": "local", "segments": []},
        "classification": "internal",
        "participants": {"val": "codex"},
        "expires_at": future(),
        "stream": {"max_age": "168h", "max_bytes": 1024**3},
    }
    options.update(extra)
    return options


class Faults:
    """One-shot interruption at a named point; occurrences count from arming."""

    def __init__(self) -> None:
        self.seen: dict[str, int] = {}
        self.armed: tuple[str, int, type[BaseException]] | None = None

    def arm(self, point: str, occurrence: int, error: type[BaseException]) -> None:
        self.seen[point] = 0
        self.armed = (point, occurrence, error)

    def hit(self, point: str) -> None:
        count = self.seen.get(point, 0) + 1
        self.seen[point] = count
        if self.armed is not None and self.armed[:2] == (point, count):
            error = self.armed[2]
            self.armed = None
            raise error(f"injected interruption at {point}")


class World:
    """Fake Cairn and Garden. Idempotency keys decide what the fake Cairn stores."""

    def __init__(self, faults: Faults) -> None:
        self.faults = faults
        self.ctx: Any = None
        self.calls: list[str] = []
        self.snapshots: list[Any] = []
        self.running = False
        self.garden_running = False
        self.garden_attached = False
        self.garden_data = False
        self.detach_requests: list[bool] = []
        self.principal_keys: list[str] = []
        self.principals: set[str] = set()
        self.revoke_keys: list[str] = []
        self.revoked: set[str] = set()

    def hit(self, point: str) -> None:
        self.calls.append(point)
        self.faults.hit(point)


class CairnHooks:
    runtime_python = "python"

    def __init__(self, world: World) -> None:
        self.world = world

    def validate_ownership(self) -> None:
        self.world.snapshots.append(copy.deepcopy(self.world.ctx.state.get("garden")))
        self.world.hit("ownership")

    def preflight(self) -> None:
        self.world.hit("preflight")

    def prepare(self) -> None:
        raise AssertionError("verified paths never prepare")

    def restore_images(self) -> None:
        self.world.hit("restore_images")

    def is_running(self) -> bool:
        return self.world.running

    def start(self) -> None:
        self.world.running = True
        self.world.hit("start")

    def stop(self) -> None:
        self.world.running = False

    def restart(self) -> None:
        raise AssertionError("garden add restarts only Garden")

    def rollback(self) -> None:
        self.world.running = False
        self.world.hit("rollback")

    def close(self) -> None:
        pass

    def validate_blitz_inventory(self) -> None:
        self.world.hit("validate_blitz")

    def check_blitz(self) -> None:
        pass

    def prove_blitz(self) -> None:
        pass

    def blitz(self) -> None:
        self.world.hit("blitz")


class GardenHooks:
    def __init__(self, world: World) -> None:
        self.world = world

    def preflight(self) -> None:
        self.world.hit("garden_preflight")

    def garden_attach(self) -> None:
        self.world.garden_attached = True
        self.world.hit("garden_attach")

    def garden_detach(self, *, delete_data: bool) -> None:
        self.world.garden_attached = False
        if delete_data:
            self.world.garden_data = False
        self.world.detach_requests.append(delete_data)
        self.world.hit("garden_detach")

    def garden_forget_detach(self) -> None:
        pass

    def garden_held(self) -> list[list[str]]:
        return []

    def garden_prepare(self) -> None:
        self.world.garden_data = True
        self.world.hit("garden_prepare")

    def garden_start(self) -> None:
        self.world.garden_running = True
        self.world.hit("garden_start")

    def garden_stop(self) -> None:
        self.world.garden_running = False
        self.world.hit("garden_stop")

    def garden_crash(self) -> str | None:
        return None

    def garden_open_endpoint(self) -> None:
        pass

    def garden_close_endpoint(self) -> None:
        pass

    def validate_blitz_inventory(self) -> None:
        self.world.hit("garden_validate_blitz")

    def check_blitz(self) -> None:
        pass

    def prove_blitz(self) -> None:
        pass

    def blitz(self) -> None:
        self.world.hit("garden_blitz")


class DockerBackend(CairnHooks, GardenHooks):
    """Docker's adapter serves both roles; the garden hooks sit on the same object."""

    def __init__(self, world: World) -> None:
        CairnHooks.__init__(self, world)
        GardenHooks.__init__(self, world)

    def preflight(self) -> None:
        CairnHooks.preflight(self)


class Env:
    def __init__(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
    ) -> None:
        self.mode = mode
        self.state_root = tmp_path / "state"
        self.source = tmp_path / "source"
        self.faults = Faults()
        self.world = World(self.faults)
        world = self.world

        assert mode == "docker"
        backend: Any = DockerBackend(world)

        def make_backend(ctx: Any, **kwargs: Any) -> Any:
            world.ctx = ctx
            return backend

        monkeypatch.setattr(workflow, "backend", make_backend)
        monkeypatch.setattr(
            workflow, "bootstrap", lambda *a: pytest.fail("no bootstrap")
        )
        monkeypatch.setattr(workflow, "ingest", lambda *a: pytest.fail("no ingest"))
        monkeypatch.setattr(workflow, "validate_ingest", lambda receipt: None)
        monkeypatch.setattr(workflow, "ready", self._ready)
        monkeypatch.setattr(workflow, "verify_reads", self._verify_reads)
        monkeypatch.setattr(garden, "prepare", lambda ctx: world.hit("garden_files"))
        monkeypatch.setattr(garden, "enrol", self._enrol)
        monkeypatch.setattr(garden, "revoke", self._revoke)
        monkeypatch.setattr(garden, "verify", self._verify)
        monkeypatch.setattr(garden, "profiles", lambda ctx: world.hit("profiles"))
        monkeypatch.setattr(garden, "garden_fingerprint", lambda source: "fp-1")
        monkeypatch.setattr(garden, "source_version", lambda source: "0.7.21")

    def _ready(self, ctx: Any) -> str:
        self.world.hit("ready")
        if not self.world.running:
            raise InstallError("Cairn is not running")
        return "admin-token"

    def _verify_reads(self, ctx: Any, python: str, receipt: dict[str, Any]) -> None:
        assert receipt == {"proof": "same"}
        self.world.hit("verify_reads")

    def _verify(self, ctx: Any, *args: Any, **kwargs: Any) -> None:
        self.world.hit("garden_verify")
        if not self.world.garden_running:
            raise InstallError("Garden is not running")

    def _enrol(self, ctx: Any, token: str) -> None:
        # The key is saved before the request, as the real enrolment does.
        agent = ctx.state["garden"].setdefault("agents", {}).setdefault("val", {})
        key = agent.setdefault("principal_key", str(uuid4()))
        ctx.save()
        self.world.principal_keys.append(key)
        self.world.principals.add(key)
        self.world.hit("enrol")
        agent["principal_id"] = key
        ctx.save()

    def _revoke(self, ctx: Any, token: str, held: Any) -> None:
        garden_state = ctx.state["garden"]
        if "remove" not in garden_state:
            return
        for name in sorted(garden_state.get("agents", {})):
            record = garden_state.setdefault("revocations", {}).setdefault(name, {})
            key = record.setdefault("revoke_key", str(uuid4()))
            ctx.save()
            self.world.revoke_keys.append(key)
            self.world.revoked.add(key)
            self.world.hit("revoke")

    def make_verified(self, status: str = "verified") -> None:
        self.source.mkdir(exist_ok=True)
        with open_context(
            self.state_root,
            "demo",
            create={
                "source": str(self.source),
                "mode": self.mode,
                "store": "postgres",
                "port": 19000,
                "semantic": False,
            },
        ) as ctx:
            ctx.state["status"] = status
            ctx.state["receipts"]["ingest"] = {"proof": "same"}
            ctx.save()


def verified_with_garden(env: Env) -> None:
    """Verified installation with a completed clean add; the call log starts empty."""
    env.make_verified()
    with open_context(env.state_root, "demo") as ctx:
        workflow.add_garden(ctx, garden_options())
    env.world.calls.clear()
    env.faults.seen.clear()


@pytest.mark.parametrize("mode", ["docker"])
def test_clean_add_runs_the_verified_flow_once_and_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    env = Env(tmp_path, monkeypatch, mode)
    env.make_verified()
    with open_context(env.state_root, "demo") as ctx:
        result = workflow.add_garden(ctx, garden_options())

        assert ctx.state["status"] == "verified"
        assert ctx.state["garden"]["add"] == {"phase": "complete"}
        assert ctx.state["garden"]["origin"] == "added"
        assert ctx.state["garden"]["source"] == {
            "path": str(env.source),
            "garden_fingerprint": "fp-1",
            "version": "0.7.21",
        }
        assert ctx.state["steps"]["garden_restart"] == "complete"
        assert "verified_recheck" not in ctx.state
        assert result["status"] == "verified"
    assert env.world.snapshots[0]["add"] == {"phase": "recorded"}
    assert env.world.calls == list(ADD_CALLS)
    assert len(env.world.principals) == 1
    assert env.world.garden_attached and env.world.garden_running
    assert env.world.garden_data


@pytest.mark.parametrize("mode", ["docker"])
@pytest.mark.parametrize("error", ERRORS)
@pytest.mark.parametrize("point,occurrence", ADD_FAULTS)
def test_interrupted_add_resumes_with_the_saved_enrolment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    error: type[BaseException],
    point: str,
    occurrence: int,
) -> None:
    env = Env(tmp_path, monkeypatch, mode)
    env.make_verified()
    with open_context(env.state_root, "demo") as ctx:
        env.faults.arm(point, occurrence, error)
        with pytest.raises(error):
            workflow.add_garden(ctx, garden_options())
        expected_status = "interrupted" if error is KeyboardInterrupt else "failed"
        assert ctx.state["status"] == expected_status
        assert ctx.state["garden"]["origin"] == "added"
        assert ctx.state["garden"]["add"] == {"phase": "recorded"}
        assert ctx.state["verified_recheck"] is True

        assert workflow.run_install(ctx)["status"] == "verified"

        assert ctx.state["garden"]["add"] == {"phase": "complete"}
        assert ctx.state["steps"]["garden_restart"] == "complete"
        assert "last_error" not in ctx.state
    # Replays reuse one saved key, so the fake Cairn never stores a second principal.
    assert len(set(env.world.principal_keys)) == 1
    assert len(env.world.principals) == 1
    assert env.world.garden_attached and env.world.garden_running
    assert env.world.garden_data


def test_add_refuses_before_writing_unless_the_installation_is_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch, "docker")
    env.make_verified(status="failed")
    with open_context(env.state_root, "demo") as ctx:
        with pytest.raises(InstallError, match="needs a verified installation"):
            workflow.add_garden(ctx, garden_options())
        assert "garden" not in ctx.state
    assert env.world.calls == []


def test_journal_precedes_every_side_effect_of_the_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch, "docker")
    env.make_verified()
    with open_context(env.state_root, "demo") as ctx:
        env.faults.arm("ownership", 1, KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            workflow.add_garden(ctx, garden_options())
    assert env.world.calls == ["ownership"]
    assert env.world.snapshots[0]["origin"] == "added"


@pytest.mark.parametrize("mode", ["docker"])
@pytest.mark.parametrize("error", ERRORS)
@pytest.mark.parametrize("point,occurrence,phase", REMOVE_FAULTS)
@pytest.mark.parametrize("delete_data", [False, True])
def test_interrupted_remove_reruns_to_the_requested_data_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    error: type[BaseException],
    point: str,
    occurrence: int,
    phase: str,
    delete_data: bool,
) -> None:
    env = Env(tmp_path, monkeypatch, mode)
    verified_with_garden(env)
    with open_context(env.state_root, "demo") as ctx:
        env.faults.arm(point, occurrence, error)
        with pytest.raises(error):
            workflow.remove_garden(ctx, delete_data=delete_data)
        assert ctx.state["garden"]["remove"] == {
            "phase": phase,
            "delete_data": delete_data,
        }

        result = workflow.remove_garden(ctx, delete_data=delete_data)

        assert result["status"] == "verified"
        assert "garden" not in ctx.state
        assert "verified_recheck" not in ctx.state
        [archived] = ctx.state["garden_history"]
        assert archived["origin"] == "added"
        assert archived["remove"] == {"phase": "detached", "delete_data": delete_data}
        assert archived["removed_at"].endswith("Z")
    # Revocation reuses one saved key; the fake Cairn revokes that single credential.
    assert len(set(env.world.revoke_keys)) == 1
    assert env.world.revoked == set(env.world.revoke_keys)
    assert env.world.detach_requests[-1] is delete_data
    assert env.world.garden_attached is False
    assert env.world.garden_running is False
    assert env.world.garden_data is (not delete_data)


@pytest.mark.parametrize("explicit", [False, True], ids=["default", "explicit"])
def test_clean_remove_revokes_before_detaching_and_keeps_data_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool
) -> None:
    env = Env(tmp_path, monkeypatch, "docker")
    verified_with_garden(env)
    with open_context(env.state_root, "demo") as ctx:
        options = ctx.state["garden"]["options"]
        options.update(
            kubernetes_service_type="LoadBalancer" if explicit else "ClusterIP",
            allowed_cidrs=["192.0.2.0/24"] if explicit else [],
        )
        ctx.save()
        workflow.remove_garden(ctx, delete_data=False)
        assert ctx.state["status"] == "verified"
        removed = ctx.state["garden_history"][0]
        assert removed["remove"]["phase"] == "detached"
        assert removed["options"] == options
    assert env.world.calls == REMOVE_CALLS
    assert env.world.garden_data is True


def test_remove_may_add_delete_data_only_before_detach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch, "docker")
    verified_with_garden(env)
    with open_context(env.state_root, "demo") as ctx:
        env.faults.arm("revoke", 1, InstallError)
        with pytest.raises(InstallError):
            workflow.remove_garden(ctx, delete_data=False)
        # Before detachment the recorded policy may still become delete.
        workflow.remove_garden(ctx, delete_data=True)
        assert ctx.state["garden_history"][0]["remove"]["delete_data"] is True
    assert env.world.garden_data is False


def test_delete_data_is_frozen_once_backend_detachment_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch, "docker")
    verified_with_garden(env)
    with open_context(env.state_root, "demo") as ctx:
        env.faults.arm("garden_detach", 1, InstallError)
        with pytest.raises(InstallError):
            workflow.remove_garden(ctx, delete_data=False)
        assert ctx.state["garden"]["remove"]["phase"] == "detaching"
        before = dict(ctx.state["garden"]["remove"])
        with pytest.raises(InstallError, match="already started keeping its data"):
            workflow.remove_garden(ctx, delete_data=True)
        # The refusal writes nothing, so the original choice still finishes.
        assert ctx.state["garden"]["remove"] == before
        workflow.remove_garden(ctx, delete_data=False)
        assert ctx.state["garden_history"][0]["remove"]["delete_data"] is False
    assert env.world.detach_requests == [False, False]
    assert env.world.garden_data is True


def test_recorded_delete_data_cannot_revert_to_keep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch, "docker")
    verified_with_garden(env)
    with open_context(env.state_root, "demo") as ctx:
        env.faults.arm("revoke", 1, InstallError)
        with pytest.raises(InstallError):
            workflow.remove_garden(ctx, delete_data=True)
        with pytest.raises(InstallError, match="already recorded --delete-data"):
            workflow.remove_garden(ctx, delete_data=False)
        assert ctx.state["garden"]["remove"]["delete_data"] is True


def test_detached_keep_cannot_be_upgraded_to_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch, "docker")
    verified_with_garden(env)
    with open_context(env.state_root, "demo") as ctx:
        env.faults.arm("verify_reads", 1, InstallError)
        with pytest.raises(InstallError):
            workflow.remove_garden(ctx, delete_data=False)
        assert ctx.state["garden"]["remove"]["phase"] == "detached"
        with pytest.raises(InstallError, match="cannot be deleted now"):
            workflow.remove_garden(ctx, delete_data=True)
        assert ctx.state["garden"]["remove"]["delete_data"] is False


def test_remove_refuses_an_incomplete_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch, "docker")
    env.make_verified()
    with open_context(env.state_root, "demo") as ctx:
        env.faults.arm("start", 1, InstallError)
        with pytest.raises(InstallError):
            workflow.add_garden(ctx, garden_options())
        with pytest.raises(InstallError, match="Garden add is incomplete"):
            workflow.remove_garden(ctx, delete_data=False)
        assert "remove" not in ctx.state["garden"]


def test_rollback_during_an_incomplete_add_still_resumes_the_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch, "docker")
    env.make_verified()
    with open_context(env.state_root, "demo") as ctx:
        env.faults.arm("garden_attach", 1, InstallError)
        with pytest.raises(InstallError):
            workflow.add_garden(ctx, garden_options())
        assert workflow.rollback_install(ctx)["status"] == "rolled_back"
        assert ctx.state["verified_recheck"] is True
        assert workflow.run_install(ctx)["status"] == "verified"
        assert ctx.state["garden"]["add"] == {"phase": "complete"}
    assert len(env.world.principals) == 1


def test_rollback_is_refused_while_garden_removal_is_in_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch, "docker")
    verified_with_garden(env)
    with open_context(env.state_root, "demo") as ctx:
        env.faults.arm("revoke", 1, InstallError)
        with pytest.raises(InstallError):
            workflow.remove_garden(ctx, delete_data=False)
        with pytest.raises(InstallError, match="Garden removal is in progress"):
            workflow.rollback_install(ctx)
        assert env.world.running is True


def test_status_reports_added_garden_fields_without_probing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch, "docker")
    verified_with_garden(env)
    monkeypatch.setattr(
        workflow,
        "ready",
        lambda ctx: pytest.fail("status must not probe the live service"),
    )
    with open_context(env.state_root, "demo") as ctx:
        replacement = str(ctx.root / "garden" / "x")
        ctx.state["file_replacements"] = {replacement: {"old": "a", "new": "b"}}
        ctx.save()
        result = workflow.status_install(ctx)

    garden_status = result["garden"]
    assert garden_status["origin"] == "added"
    assert garden_status["version"] == "0.7.21"
    assert garden_status["add_phase"] == "complete"
    assert garden_status["expires_at"].endswith("Z")
    assert garden_status["days_left"] in {6, 7}
    assert "remove_phase" not in garden_status
    assert result["pending_replacements"] == {replacement: {"old": "a", "new": "b"}}


def test_status_reports_an_installed_garden_as_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch, "docker")
    env.make_verified()
    with open_context(env.state_root, "demo") as ctx:
        ctx.state["garden"] = {"options": {"endpoint": "https://g.example/mcp"}}
        ctx.save()
        result = workflow.status_install(ctx)
    assert result["garden"]["origin"] == "installed"
    assert "version" not in result["garden"]
    assert "pending_replacements" not in result


# CLI preconditions and confirmation. Workflow operations are replaced by
# recorders; the real precondition helpers run. cli.main reports InstallError
# on stderr and returns 2, so refusals are asserted through that contract.


def cli_source(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    (source / "src" / "cairn").mkdir(parents=True)
    (source / "src" / "cairn" / "__init__.py").write_text("\n")
    (source / "pyproject.toml").write_text("[project]\nname='cairn'\n")
    return source


def cli_installation(
    root: Path,
    source: Path,
    *,
    mode: str = "docker",
    status: str = "verified",
    garden: dict[str, Any] | None = None,
    port: int = 19000,
    restored_from: dict[str, Any] | None = None,
) -> Path:
    state_root = root / "state"
    with open_context(
        state_root,
        "demo",
        create={
            "source": str(source),
            "mode": mode,
            "store": "postgres",
            "port": port,
            "semantic": False,
            "source_fingerprint": cli.source_fingerprint(source),
        },
    ) as ctx:
        ctx.state["status"] = status
        ctx.state["receipts"]["ingest"] = {"proof": "same"}
        if garden is not None:
            ctx.state["garden"] = garden
        if restored_from is not None:
            ctx.state["restored_from"] = restored_from
        ctx.save()
    return state_root


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setattr(cli, "platform", SimpleNamespace(system=lambda: "Linux"))
    calls: list[tuple[str, Any]] = []
    config = tmp_path / "garden.json"
    config.write_text("{}\n")
    options = garden_options()
    monkeypatch.setattr(
        garden, "load_options", lambda path, mode, *, retained=None: dict(options)
    )

    def add_garden(ctx: Any, opts: dict[str, Any], restore: Any) -> dict[str, str]:
        assert restore is None
        calls.append(("add", opts))
        return {"status": "verified"}

    def remove_garden(ctx: Any, *, delete_data: bool) -> dict[str, str]:
        calls.append(("remove", delete_data))
        return {"status": "verified"}

    monkeypatch.setattr(workflow, "add_garden", add_garden)
    monkeypatch.setattr(workflow, "remove_garden", remove_garden)
    env = SimpleNamespace(kept=None, probes=[])

    def kept_retention(ctx: Any, *, restore_image: bool = False) -> Any:
        env.probes.append(restore_image)
        return env.kept

    monkeypatch.setattr(workflow, "kept_retention", kept_retention)
    monkeypatch.setattr(workflow, "check_new_participants", lambda ctx, options: None)
    monkeypatch.setattr(
        "builtins.input",
        lambda prompt: pytest.fail(f"unexpected prompt: {prompt}"),
    )
    env.root = tmp_path
    env.source = cli_source(tmp_path)
    env.config = config
    env.options = options
    env.calls = calls
    return env


def add_args(env: SimpleNamespace, state_root: Path, *extra: str) -> list[str]:
    return [
        "garden-add",
        "--name",
        "demo",
        "--garden-config",
        str(env.config),
        "--state-root",
        str(state_root),
        *extra,
    ]


def remove_args(state_root: Path, *extra: str) -> list[str]:
    return ["garden-remove", "--name", "demo", "--state-root", str(state_root), *extra]


def run_cli(
    argv: list[str], source: Path, capsys: pytest.CaptureFixture[str]
) -> tuple[int, str]:
    code = cli.main(argv, default_source=source)
    return code, capsys.readouterr().err


def test_add_requires_a_garden_configuration_file(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    code, err = run_cli(
        ["garden-add", "--name", "demo", "--state-root", str(cli_env.root)],
        cli_env.source,
        capsys,
    )
    assert code == 2
    assert "--garden-config is required for garden-add" in err


def test_add_refuses_a_nonlocal_restore_before_options_confirmation_or_writes(
    cli_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = cli_installation(
        cli_env.root,
        cli_env.source,
        restored_from={**RESTORED, "realm": "cairn"},
    )
    state_path = state_root / "demo" / "state.json"
    before = state_path.read_bytes()
    state_inode = state_path.stat().st_ino
    paths = set(state_root.rglob("*"))
    monkeypatch.setattr(
        garden, "load_options", lambda *_: pytest.fail("Garden options were loaded")
    )
    monkeypatch.setattr(
        cli,
        "_confirm_garden_change",
        lambda **_: pytest.fail("Garden add reached confirmation"),
    )

    code, err = run_cli(add_args(cli_env, state_root), cli_env.source, capsys)

    assert code == 2
    assert (
        "[invalid_arguments]: Garden add requires an installation recovered in the local realm"
        in err
    )
    assert cli_env.calls == []
    assert set(state_root.rglob("*")) == paths
    assert state_path.read_bytes() == before
    assert state_path.stat().st_ino == state_inode


@pytest.mark.parametrize(
    "status,garden,match",
    [
        ("failed", None, "needs a verified installation"),
        (
            "verified",
            {
                "options": garden_options(),
                "origin": "added",
                "add": {"phase": "recorded"},
            },
            "Garden add is incomplete; run resume --name demo",
        ),
        (
            "verified",
            {
                "options": garden_options(),
                "origin": "added",
                "add": {"phase": "complete"},
            },
            "Garden is already managed",
        ),
        (
            "verified",
            {
                "options": garden_options(),
                "origin": "added",
                "add": {"phase": "complete"},
                "remove": {"phase": "stopping", "delete_data": False},
            },
            "Garden removal is in progress; run garden-remove --name demo again",
        ),
    ],
)
def test_add_precondition_refusals(
    cli_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    status: str,
    garden: dict[str, Any] | None,
    match: str,
) -> None:
    state_root = cli_installation(
        cli_env.root, cli_env.source, status=status, garden=garden
    )
    code, err = run_cli(add_args(cli_env, state_root), cli_env.source, capsys)
    assert code == 2
    assert match in err
    assert cli_env.calls == []


def test_add_refuses_installations_of_removed_modes(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    # Cairn 2.x recorded these installations; this installer cannot make any.
    for mode in ("kubernetes", "garden-server", "disposable", "native"):
        removed = cli_installation(cli_env.root / mode, cli_env.source)
        recorded = removed / "demo" / "state.json"
        recorded.write_text(
            json.dumps(json.loads(recorded.read_text()) | {"mode": mode})
        )
        code, err = run_cli(add_args(cli_env, removed), cli_env.source, capsys)
        assert code == 2
        assert "[mode_removed]" in err
    assert cli_env.calls == []


def test_add_refuses_a_port_collision_and_expired_authority(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root = cli_installation(cli_env.root, cli_env.source, port=8443)
    code, err = run_cli(add_args(cli_env, state_root), cli_env.source, capsys)
    assert code == 2
    assert "different listening ports" in err
    cli_env.options["port"] = 9443
    cli_env.options["expires_at"] = "2000-01-01T00:00:00.000000Z"
    code, err = run_cli(add_args(cli_env, state_root), cli_env.source, capsys)
    assert code == 2
    assert "authority has expired" in err
    assert cli_env.calls == []


def test_add_refuses_a_different_source_like_resume(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root = cli_installation(cli_env.root, cli_env.source)
    other = cli_source(cli_env.root / "other")
    code, err = run_cli(
        add_args(cli_env, state_root, "--source", str(other)),
        cli_env.source,
        capsys,
    )
    assert code == 2
    assert "Recorded installation options differ" in err
    assert cli_env.calls == []


@pytest.mark.parametrize(
    "restored_from",
    [
        None,
        RESTORED,
        {**RESTORED, "realm": "local"},
    ],
    ids=["fresh", "old-restore-without-realm", "local-restore"],
)
def test_add_passes_added_defaults(
    cli_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    restored_from: dict[str, Any] | None,
) -> None:
    state_root = cli_installation(
        cli_env.root, cli_env.source, restored_from=restored_from
    )
    code, _ = run_cli(
        add_args(cli_env, state_root, "--non-interactive", "--yes"),
        cli_env.source,
        capsys,
    )
    assert code == 0
    [(operation, options)] = cli_env.calls
    assert operation == "add"
    assert options["stream"] == {"max_age": "168h", "max_bytes": 1024**3}


def test_docker_add_non_interactive_refuses_without_yes(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root = cli_installation(cli_env.root, cli_env.source, mode="docker")
    code, err = run_cli(
        add_args(cli_env, state_root, "--non-interactive"),
        cli_env.source,
        capsys,
    )
    assert code == 2
    assert "--yes is required for garden-add" in err
    assert cli_env.calls == []


def test_docker_add_prompt_answers_decide(
    cli_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = cli_installation(cli_env.root, cli_env.source, mode="docker")
    answers = iter(["n", "Y"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    code, err = run_cli(add_args(cli_env, state_root), cli_env.source, capsys)
    assert code == 2
    assert "not confirmed" in err
    assert cli_env.calls == []
    code, _ = run_cli(add_args(cli_env, state_root), cli_env.source, capsys)
    assert code == 0
    assert [name for name, _ in cli_env.calls] == ["add"]


def test_docker_add_announces_the_cairn_restart(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root = cli_installation(cli_env.root, cli_env.source, mode="docker")
    code = cli.main(
        add_args(cli_env, state_root, "--non-interactive", "--yes"),
        default_source=cli_env.source,
    )
    assert code == 0
    assert "Cairn will be recreated" in capsys.readouterr().out
    assert [name for name, _ in cli_env.calls] == ["add"]


def test_yes_is_limited_to_confirmed_garden_operations(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root = cli_installation(cli_env.root, cli_env.source)
    code, err = run_cli(
        ["status", "--name", "demo", "--state-root", str(state_root), "--yes"],
        cli_env.source,
        capsys,
    )
    assert code == 2
    assert "--yes is only valid with blitz, garden-add and garden-remove" in err


def test_delete_data_is_only_valid_for_garden_remove(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root = cli_installation(cli_env.root, cli_env.source)
    code, err = run_cli(
        ["status", "--name", "demo", "--state-root", str(state_root), "--delete-data"],
        cli_env.source,
        capsys,
    )
    assert code == 2
    assert "--delete-data is only valid with garden-remove" in err


def test_remove_requires_a_managed_garden(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root = cli_installation(cli_env.root, cli_env.source)
    code, err = run_cli(remove_args(state_root, "--yes"), cli_env.source, capsys)
    assert code == 2
    assert "not managed by this installation" in err
    assert cli_env.calls == []


def test_remove_non_interactive_needs_yes(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    garden_state = {
        "options": garden_options(),
        "origin": "added",
        "add": {"phase": "complete"},
    }
    state_root = cli_installation(cli_env.root, cli_env.source, garden=garden_state)
    code, err = run_cli(
        remove_args(state_root, "--non-interactive"), cli_env.source, capsys
    )
    assert code == 2
    assert "--yes is required for garden-remove" in err
    assert cli_env.calls == []


def test_remove_prompt_refusal_changes_nothing(
    cli_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    garden_state = {
        "options": garden_options(),
        "origin": "added",
        "add": {"phase": "complete"},
    }
    state_root = cli_installation(cli_env.root, cli_env.source, garden=garden_state)
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    code, err = run_cli(remove_args(state_root), cli_env.source, capsys)
    assert code == 2
    assert "not confirmed" in err
    assert cli_env.calls == []


def test_remove_yes_with_delete_data_records_the_request(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    garden_state = {
        "options": garden_options(),
        "origin": "added",
        "add": {"phase": "complete"},
    }
    state_root = cli_installation(cli_env.root, cli_env.source, garden=garden_state)
    code = cli.main(
        remove_args(state_root, "--yes", "--delete-data"),
        default_source=cli_env.source,
    )
    assert code == 0
    assert cli_env.calls == [("remove", True)]
    assert "permanently deleted" in capsys.readouterr().out


def test_remove_refuses_delete_data_downgrade_before_confirmation(
    cli_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    garden_state = {
        "options": garden_options(),
        "origin": "added",
        "add": {"phase": "complete"},
        "remove": {"phase": "stopping", "delete_data": True},
    }
    state_root = cli_installation(
        cli_env.root, cli_env.source, status="failed", garden=garden_state
    )
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("no prompt"))
    code, err = run_cli(remove_args(state_root, "--yes"), cli_env.source, capsys)
    assert code == 2
    assert "already recorded --delete-data" in err
    assert cli_env.calls == []


def test_docker_remove_announces_the_cairn_restart(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    garden_state = {
        "options": garden_options(),
        "origin": "added",
        "add": {"phase": "complete"},
    }
    state_root = cli_installation(
        cli_env.root, cli_env.source, mode="docker", garden=garden_state
    )
    code = cli.main(
        remove_args(state_root, "--non-interactive", "--yes"),
        default_source=cli_env.source,
    )
    assert code == 0
    assert "Cairn will be recreated to detach Garden" in capsys.readouterr().out
    assert cli_env.calls == [("remove", False)]


def test_resume_refuses_while_garden_removal_is_in_progress(
    cli_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    garden_state = {
        "options": garden_options(),
        "origin": "added",
        "add": {"phase": "complete"},
        "remove": {"phase": "stopping", "delete_data": False},
    }
    state_root = cli_installation(
        cli_env.root, cli_env.source, status="failed", garden=garden_state
    )
    monkeypatch.setattr(workflow, "run_install", lambda ctx: pytest.fail("no resume"))
    code, err = run_cli(
        ["resume", "--name", "demo", "--state-root", str(state_root)],
        cli_env.source,
        capsys,
    )
    assert code == 2
    assert "Garden removal is in progress; run garden-remove --name demo again" in err


def test_resume_completes_an_interrupted_add_without_a_config_file(
    cli_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    garden_state = {
        "options": garden.with_add_defaults(garden_options(), None),
        "origin": "added",
        "add": {"phase": "recorded"},
        "source": {
            "path": str(cli_env.source),
            "garden_fingerprint": "fp-1",
            "version": "0.7.21",
        },
    }
    state_root = cli_installation(
        cli_env.root, cli_env.source, status="failed", garden=garden_state
    )
    seen: list[str] = []
    monkeypatch.setattr(workflow, "run_install", lambda ctx: seen.append(ctx.name))
    code, _ = run_cli(
        ["resume", "--name", "demo", "--state-root", str(state_root)],
        cli_env.source,
        capsys,
    )
    assert code == 0
    assert seen == ["demo"]


def test_resume_with_the_config_file_matches_the_added_defaults(
    cli_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Reuse one options dict: garden_options() stamps expires_at from the clock.
    garden_state = {
        "options": garden.with_add_defaults(dict(cli_env.options), None),
        "origin": "added",
        "add": {"phase": "recorded"},
    }
    state_root = cli_installation(
        cli_env.root, cli_env.source, status="failed", garden=garden_state
    )
    monkeypatch.setattr(workflow, "run_install", lambda ctx: None)
    resume = [
        "resume",
        "--name",
        "demo",
        "--garden-config",
        str(cli_env.config),
        "--state-root",
        str(state_root),
    ]
    code, _ = run_cli(resume, cli_env.source, capsys)
    assert code == 0
    cli_env.options["endpoint"] = "https://replacement.example.test/mcp"
    code, err = run_cli(resume, cli_env.source, capsys)
    assert code == 2
    assert "Recorded Garden options differ" in err


@pytest.mark.parametrize("config", [True, False])
@pytest.mark.parametrize("origin", ["added", None])
def test_resume_refuses_a_finished_add_that_lost_its_stream(
    cli_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    config: bool,
    origin: str | None,
) -> None:
    options = dict(cli_env.options)
    del options["stream"], cli_env.options["stream"]
    garden_state: dict[str, Any] = {"options": options}
    if origin is not None:
        garden_state |= {"origin": origin, "add": {"phase": "complete"}}
    state_root = cli_installation(cli_env.root, cli_env.source, garden=garden_state)
    state = state_root / "demo" / "state.json"
    before = state.read_bytes()
    monkeypatch.setattr(workflow, "run_install", lambda ctx: None)
    argv = ["resume", "--name", "demo", "--state-root", str(state_root)]
    if config:
        argv += ["--garden-config", str(cli_env.config)]
    code, err = run_cli(argv, cli_env.source, capsys)
    if origin is None:
        # install records no stream unless the configuration names one.
        assert code == 0, err
        return
    assert code == 2
    assert "is damaged (garden.options.stream); nothing was changed" in err
    assert state.read_bytes() == before


UNLIMITED = {"max_age": "0", "max_bytes": 0}


@pytest.mark.parametrize(
    ("kept", "requested", "recorded"),
    [
        (UNLIMITED, None, UNLIMITED),
        (UNLIMITED, UNLIMITED | {"max_age": "0h"}, UNLIMITED | {"max_age": "0h"}),
        (None, None, garden.ADD_RETENTION),
    ],
)
def test_re_add_records_the_retention_of_kept_data(
    cli_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    kept: dict[str, Any] | None,
    requested: dict[str, Any] | None,
    recorded: dict[str, Any],
) -> None:
    state_root = cli_installation(cli_env.root, cli_env.source)
    cli_env.kept = kept
    del cli_env.options["stream"]
    if requested is not None:
        cli_env.options["stream"] = requested
    code, err = run_cli(add_args(cli_env, state_root, "--yes"), cli_env.source, capsys)
    assert code == 0, err
    [(_, options)] = cli_env.calls
    assert options["stream"] == recorded


def test_re_add_refuses_another_retention_for_kept_data_before_any_write(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root = cli_installation(cli_env.root, cli_env.source)
    cli_env.kept = UNLIMITED
    state = state_root / "demo" / "state.json"
    before = state.read_bytes()
    code, err = run_cli(add_args(cli_env, state_root, "--yes"), cli_env.source, capsys)
    assert code == 2
    assert "kept data uses stream max_age 0 and max_bytes 0; garden-add cannot" in err
    assert cli_env.calls == []
    assert state.read_bytes() == before


@pytest.fixture
def stuck_add(cli_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Any:
    """An add an older installer recorded at 168h over a stream without limits."""
    state_root = cli_installation(
        cli_env.root,
        cli_env.source,
        status="failed",
        garden={
            "options": dict(cli_env.options),
            "options_digest": "of-the-refused-options",
            "origin": "added",
            "add": {"phase": "recorded"},
        },
    )
    host = {"gateway": {"listen": "x"}, "stream": dict(garden.ADD_RETENTION)}
    with open_context(state_root, "demo") as ctx:
        path = ctx.root / "garden" / "host.json"
        ctx.write_file(path, json.dumps(host), mode=0o644)
    cli_env.kept = UNLIMITED
    seen: list[Any] = []
    monkeypatch.setattr(
        workflow,
        "run_install",
        lambda ctx: seen.append(copy.deepcopy(ctx.state["garden"])),
    )
    resume = ["resume", "--name", "demo", "--state-root", str(state_root)]
    return SimpleNamespace(
        state_root=state_root,
        state=state_root / "demo" / "state.json",
        host=host,
        path=path,
        seen=seen,
        resume=resume,
        with_config=[*resume, "--garden-config", str(cli_env.config)],
    )


@pytest.mark.parametrize("requested", ["no config", None, "0", "0h"])
def test_resume_repairs_an_add_recorded_against_the_kept_retention(
    cli_env: SimpleNamespace,
    stuck_add: Any,
    capsys: pytest.CaptureFixture[str],
    requested: str | None,
) -> None:
    argv = stuck_add.resume if requested == "no config" else stuck_add.with_config
    kept = dict(UNLIMITED)
    del cli_env.options["stream"]
    if requested in ("0", "0h"):
        kept["max_age"] = requested
        cli_env.options["stream"] = kept
    # A second run finds nothing left to repair and accepts the same input.
    for _ in range(2):
        code, err = run_cli(argv, cli_env.source, capsys)
        assert code == 0, err
        garden_state = stuck_add.seen.pop()
        assert garden_state["options"]["stream"] == kept
        assert "options_digest" not in garden_state
        assert json.loads(stuck_add.path.read_text()) == stuck_add.host | {
            "stream": kept
        }
    # The owned-file record follows the replacement, so later checks accept it.
    with open_context(stuck_add.state_root, "demo") as ctx:
        ctx.check_file(stuck_add.path)


MESSAGE_KEPT = "resume cannot change that to max_age 168h"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({}, MESSAGE_KEPT),
        (
            {"stream": UNLIMITED, "endpoint": "https://other.example.test/mcp"},
            "Recorded Garden options differ",
        ),
        ({"stream": UNLIMITED, "expired": True}, "expired"),
    ],
)
def test_resume_validates_everything_before_it_repairs_an_add(
    cli_env: SimpleNamespace,
    stuck_add: Any,
    capsys: pytest.CaptureFixture[str],
    change: dict[str, Any],
    message: str,
) -> None:
    if change.pop("expired", False):
        with open_context(stuck_add.state_root, "demo") as ctx:
            ctx.state["garden"]["options"]["expires_at"] = future(-1)
            ctx.save()
    cli_env.options.update(change)
    before = stuck_add.state.read_bytes(), stuck_add.path.read_bytes()
    code, err = run_cli(stuck_add.with_config, cli_env.source, capsys)
    assert code == 2
    assert message in err
    assert stuck_add.seen == []
    assert (stuck_add.state.read_bytes(), stuck_add.path.read_bytes()) == before
    # The probe may build an image, so only what needs its answer comes after it.
    assert cli_env.probes == ([] if message != MESSAGE_KEPT else [True])


def test_resume_finishes_an_interrupted_repair(
    cli_env: SimpleNamespace,
    stuck_add: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    replace = os.replace

    def interrupted(source: Any, target: Any) -> None:
        if Path(target) == stuck_add.path:
            raise InstallError("injected interruption")
        replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr("cairn_install.core.os.replace", interrupted)
        code, _ = run_cli(stuck_add.resume, cli_env.source, capsys)
        assert code == 2
    assert "file_replacements" in stuck_add.state.read_text()
    code, err = run_cli(stuck_add.resume, cli_env.source, capsys)
    assert code == 0, err
    assert json.loads(stuck_add.path.read_text())["stream"] == UNLIMITED


@pytest.mark.parametrize("kept", [None, garden.ADD_RETENTION])
def test_resume_leaves_an_add_its_stream_accepts(
    cli_env: SimpleNamespace,
    stuck_add: Any,
    capsys: pytest.CaptureFixture[str],
    kept: dict[str, Any] | None,
) -> None:
    cli_env.kept = kept
    del cli_env.options["stream"]
    host = stuck_add.path.read_bytes()
    code, err = run_cli(stuck_add.with_config, cli_env.source, capsys)
    assert code == 0, err
    assert stuck_add.seen[0]["options"]["stream"] == garden.ADD_RETENTION
    assert stuck_add.path.read_bytes() == host


@pytest.mark.parametrize("mode", ["docker"])
@pytest.mark.parametrize("state", ["added-complete", "added-incomplete", "removed"])
def test_blitz_deletes_an_installation_with_an_added_garden(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    state: str,
) -> None:
    fake = Env(tmp_path, monkeypatch, mode)
    if state == "added-incomplete":
        fake.make_verified()
        with open_context(fake.state_root, "demo") as ctx:
            fake.faults.arm("start", 1, InstallError)
            with pytest.raises(InstallError):
                workflow.add_garden(ctx, garden_options())
    else:
        verified_with_garden(fake)
        if state == "removed":
            with open_context(fake.state_root, "demo") as ctx:
                workflow.remove_garden(ctx, delete_data=True)
    fake.world.calls.clear()

    with open_context(fake.state_root, "demo") as ctx:
        if state == "removed":
            assert "garden" not in ctx.state
            assert len(ctx.state["garden_history"]) == 1
        else:
            assert ctx.state["garden"]["origin"] == "added"
        result = workflow.blitz_install(ctx)
        assert result["status"] == "deleted"
        assert not ctx.directory.exists()

    assert "blitz" in fake.world.calls
    # Docker's own blitz takes Garden down with Cairn.
    assert "garden_blitz" not in fake.world.calls


CORRECTED = {"max_age": "5m", "max_bytes": 7}


@pytest.fixture
def short_add(cli_env: SimpleNamespace, stuck_add: Any) -> Any:
    """An add an older installer recorded at 1m, so NATS made no stream."""
    with open_context(stuck_add.state_root, "demo") as ctx:
        short = {"max_age": "1m", "max_bytes": 0}
        ctx.state["garden"]["options"]["stream"] = short
        ctx.replace_file(
            stuck_add.path, json.dumps(stuck_add.host | {"stream": short}), mode=0o644
        )
    cli_env.kept = None
    cli_env.options["stream"] = dict(CORRECTED)
    return stuck_add


@pytest.mark.parametrize("requested", [CORRECTED, UNLIMITED, None])
def test_resume_adopts_a_corrected_max_age_while_no_stream_exists(
    cli_env: SimpleNamespace,
    short_add: Any,
    capsys: pytest.CaptureFixture[str],
    requested: dict[str, Any] | None,
) -> None:
    del cli_env.options["stream"]
    if requested is not None:
        cli_env.options["stream"] = dict(requested)
    # Omitted, it is what garden-add would record.
    expected = requested or garden.ADD_RETENTION
    # The second run finds the correction recorded and accepts the same input.
    for _ in range(2):
        code, err = run_cli(short_add.with_config, cli_env.source, capsys)
        assert code == 0, err
        recorded = short_add.seen.pop()
        assert recorded["options"]["stream"] == expected
        assert "options_digest" not in recorded
        assert json.loads(short_add.path.read_text())["stream"] == expected
        if requested is None:
            cli_env.options.pop("stream", None)
    # From then on the correction is as fixed as any other option.
    cli_env.options["stream"] = {"max_age": "6m", "max_bytes": 7}
    code, err = run_cli(short_add.with_config, cli_env.source, capsys)
    assert code == 2 and "Recorded Garden options differ" in err


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("no config", "resume --name demo --garden-config with that file"),
        ("other option", "Recorded Garden options differ"),
        ("unreadable", "Cannot read the stream settings"),
    ],
)
def test_resume_corrects_a_short_max_age_only_when_it_is_safe(
    cli_env: SimpleNamespace,
    short_add: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    message: str,
) -> None:
    if case == "other option":
        cli_env.options["endpoint"] = "https://other.example.test/mcp"
    if case == "unreadable":

        def unreadable(ctx: Any, **options: Any) -> None:
            raise InstallError("Cannot read the stream settings of Garden's kept data")

        monkeypatch.setattr(workflow, "kept_retention", unreadable)
    argv = short_add.resume if case == "no config" else short_add.with_config
    before = short_add.state.read_bytes(), short_add.path.read_bytes()
    code, err = run_cli(argv, cli_env.source, capsys)
    assert code == 2 and message in err
    assert short_add.seen == []
    assert (short_add.state.read_bytes(), short_add.path.read_bytes()) == before
    assert cli_env.probes == ([True] if case == "no config" else [])


def test_resume_prefers_a_kept_stream_to_a_corrected_max_age(
    cli_env: SimpleNamespace, short_add: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    cli_env.kept = UNLIMITED
    code, err = run_cli(short_add.with_config, cli_env.source, capsys)
    assert code == 2 and "resume cannot change that to max_age 5m" in err
    assert short_add.seen == []


@pytest.fixture
def short_install(short_add: Any) -> Any:
    """A first install an older installer recorded at 1m and could not finish."""
    with open_context(short_add.state_root, "demo") as ctx:
        del ctx.state["garden"]["origin"], ctx.state["garden"]["add"]
        ctx.state["steps"]["garden_start"] = "running"
        ctx.save()
    return short_add


@pytest.mark.parametrize("status", ["failed", "interrupted", "rolled_back"])
@pytest.mark.parametrize("age", ["5m", "0"])
def test_resume_corrects_the_short_max_age_of_an_unfinished_install(
    cli_env: SimpleNamespace,
    short_install: Any,
    capsys: pytest.CaptureFixture[str],
    status: str,
    age: str,
) -> None:
    with open_context(short_install.state_root, "demo") as ctx:
        ctx.state["status"] = status
        ctx.save()
    expected = {"max_age": age, "max_bytes": 0}
    cli_env.options["stream"] = dict(expected)
    # The second run finds the correction recorded and accepts the same input.
    for _ in range(2):
        code, err = run_cli(short_install.with_config, cli_env.source, capsys)
        assert code == 0, err
        recorded = short_install.seen.pop()
        assert recorded["options"] == cli_env.options
        assert "options_digest" not in recorded
        assert json.loads(short_install.path.read_text())["stream"] == expected


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("no config", "resume --name demo --garden-config with that file"),
        ("other option", "change only stream max_age in the original"),
        ("other size", "change only stream max_age in the original"),
        ("no stream setting", "change only stream max_age in the original"),
        ("damaged", "Recorded Garden options are invalid"),
        ("other stream", "Leave out --garden-config to use the kept settings"),
        ("stream, other option", "change only stream max_age in the original"),
        ("stream, no setting", "change only stream max_age in the original"),
        ("verified", "resume with the original configuration"),
        ("recheck", "resume with the original configuration"),
        ("finished, rolled back", "resume with the original configuration"),
        ("blitzing", "being deleted; run blitz again"),
    ],
)
def test_resume_corrects_an_install_only_when_it_is_unfinished_and_safe(
    cli_env: SimpleNamespace,
    short_install: Any,
    capsys: pytest.CaptureFixture[str],
    case: str,
    message: str,
) -> None:
    cli_env.options["stream"] = {"max_age": "5m", "max_bytes": 0}
    if "stream, " in case:
        cli_env.kept = {"max_age": "5m", "max_bytes": 0}
    if "other option" in case:
        cli_env.options["endpoint"] = "https://other.example.test/mcp"
    elif case == "other size":
        cli_env.options["stream"]["max_bytes"] = 7
    elif case in ("no stream setting", "stream, no setting"):
        del cli_env.options["stream"]
    elif case == "other stream":
        cli_env.kept = {"max_age": "6m", "max_bytes": 0}
    with open_context(short_install.state_root, "demo") as ctx:
        if case == "damaged":
            ctx.state["garden"]["options"]["stream"] = {"max_age": 1}
        elif case == "recheck":
            ctx.state["verified_recheck"] = True
        elif case == "finished, rolled back":
            ctx.state["status"] = "rolled_back"
            ctx.state["steps"]["restart"] = "complete"
        elif case in ("verified", "blitzing"):
            ctx.state["status"] = case
        ctx.save()
    argv = short_install.resume if case == "no config" else short_install.with_config
    before = short_install.state.read_bytes(), short_install.path.read_bytes()
    code, err = run_cli(argv, cli_env.source, capsys)
    assert code == 2 and message in err
    assert short_install.seen == []
    assert (short_install.state.read_bytes(), short_install.path.read_bytes()) == before
    if case == "other stream":
        # The probe may have built an image, so not "nothing was changed".
        assert "Garden's data and stream settings are unchanged" in err
        assert "othing was changed" not in err
    # Only these two need the probe, which may build an image, to be refused.
    assert cli_env.probes == ([True] if case in ("no config", "other stream") else [])


@pytest.mark.parametrize("config", [True, False])
@pytest.mark.parametrize("age", ["5m", "300s"])
def test_resume_records_a_correction_that_garden_used_before_it_was_saved(
    cli_env: SimpleNamespace,
    short_install: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    age: str,
    config: bool,
) -> None:
    cli_env.options["stream"] = {"max_age": age, "max_bytes": 0}
    replace = os.replace

    def interrupted(source: Any, target: Any) -> None:
        replace(source, target)
        if Path(target) == short_install.path:
            raise InstallError("injected interruption")

    with monkeypatch.context() as patch:
        patch.setattr("cairn_install.core.os.replace", interrupted)
        code, err = run_cli(short_install.with_config, cli_env.source, capsys)
        assert code == 2 and "injected interruption" in err
    options = json.loads(short_install.state.read_text())["garden"]["options"]
    assert options["stream"]["max_age"] == "1m"
    assert json.loads(short_install.path.read_text())["stream"]["max_age"] == age
    # The restarting Garden read the published file and made its stream.
    cli_env.kept = {"max_age": "5m", "max_bytes": 0}
    expected = cli_env.options["stream"] if config else cli_env.kept
    argv = short_install.with_config if config else short_install.resume
    for _ in range(2):
        code, err = run_cli(argv, cli_env.source, capsys)
        assert code == 0, err
        assert short_install.seen.pop()["options"]["stream"] == expected
        assert json.loads(short_install.path.read_text())["stream"] == expected
    with open_context(short_install.state_root, "demo") as ctx:
        ctx.check_file(short_install.path)
