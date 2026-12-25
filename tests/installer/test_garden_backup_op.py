"""Backup journals and real tar verification with a simulated Garden backend."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cairn_install import cli, garden, garden_backup, garden_upgrade, workflow
from cairn_install.core import Context, InstallError, open_context

from .record_support import (
    GARDEN_DATABASE,
    GARDEN_SNAPSHOT,
    garden_archive,
    garden_options,
    journal,
    release,
)


class World:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.snapshots: dict[str, str] = {}
        self.created = 0
        self.deleted: set[str] = set()
        self.running = True
        self.generation = "generation-one"
        self.fault: tuple[str, type[BaseException]] | None = None
        self.host = b'{"gateway":{"data_dir":"/var/lib/garden/data"}}\n'
        self.bad_export = False

    def hit(self, point: str) -> None:
        self.calls.append(point)
        if self.fault and self.fault[0] == point:
            _, error = self.fault
            self.fault = None
            raise error(f"injected {point}")

    def garden_stop(self) -> None:
        self.running = False
        self.hit("stop")

    def garden_start(self) -> None:
        self.running = True
        self.hit("start")

    def garden_crash(self) -> str | None:
        return None

    def garden_open_endpoint(self) -> None:
        self.hit("open")

    def garden_close_endpoint(self) -> None:
        self.calls.append("close_endpoint")

    def garden_snapshot(self, name: str) -> str:
        assert not self.running
        if name not in self.snapshots:
            self.snapshots[name] = "20261020T010203Z-" + name
            self.created += 1
        self.hit("snapshot")
        return self.snapshots[name]

    def garden_export(self, snapshot_id: str, dest: Path) -> None:
        assert self.running
        assert snapshot_id not in self.deleted
        self.hit("export")
        payload = {
            "host.json": self.host,
            "data/.garden-owned": b"owned",
            "data/state.db": b"fixture data",
        }
        entries = [
            {
                "path": path,
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "mode": 0o600,
            }
            for path, content in sorted(payload.items())
        ]
        manifest = {
            "format_version": 1,
            "id": snapshot_id,
            "binary_version": "0.8.0",
            "config_file": "host.json",
            "config_sha256": hashlib.sha256(self.host).hexdigest(),
            "state_schema_version": 1,
            "memory_schema_version": 1,
            "files": entries,
            "total_bytes": sum(len(content) for content in payload.values()),
        }
        for path, content in {
            **payload,
            "manifest.json": json.dumps(manifest).encode(),
        }.items():
            target = dest / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        if self.bad_export:
            (dest / "data/state.db").write_bytes(b"tampered")

    def garden_snapshot_delete(self, snapshot_id: str) -> None:
        self.deleted.add(snapshot_id)
        self.hit("delete")

    def close(self) -> None:
        self.calls.append("close")


class Env:
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mode: str = "docker",
        name: str = "demo",
    ) -> None:
        self.state_root = tmp_path / "state"
        self.output = tmp_path / "output"
        self.source = tmp_path / "source"
        self.world = World()
        self.name = name
        self.phase_fault: tuple[str, type[BaseException]] | None = None
        self.original_save = Context.save
        self.source.mkdir()
        monkeypatch.setattr(workflow, "backend", lambda ctx: self.world)
        monkeypatch.setattr(workflow, "_garden_adapter", lambda adapter: adapter)
        monkeypatch.setattr(garden, "verify", self.verify)
        monkeypatch.setattr(Context, "save", lambda ctx: self.save(ctx))
        with open_context(
            self.state_root,
            name,
            create={
                "source": str(self.source),
                "mode": mode,
                "store": "postgres",
                "port": 19000,
                "semantic": False,
            },
        ) as ctx:
            ctx.state["status"] = "verified"
            ctx.state["garden"] = {"options": garden_options(), "source": release()}
            for path, content in {
                ctx.root / "garden/host.json": self.world.host.decode(),
                ctx.root / "garden/tls/server.crt": "fixture cert",
                ctx.root / "garden/tls/server.key": "fixture key",
                ctx.root / "garden/tls/ca.crt": "fixture ca",
                ctx.root / "compose.yaml": "services: {}\n",
            }.items():
                ctx.write_file(path, content)
            ctx.save()

    def verify(self, ctx: Context) -> None:
        assert self.world.running
        self.world.hit("verify")
        ctx.state["garden"]["verification"] = {
            "val": {"generation": self.world.generation}
        }
        ctx.save()

    def save(self, ctx: Context) -> None:
        self.original_save(ctx)
        phase = ctx.state.get("garden", {}).get("backup", {}).get("phase")
        if self.phase_fault and self.phase_fault[0] == phase:
            _, error = self.phase_fault
            self.phase_fault = None
            raise error(f"injected after {phase} save")

    def run(self, *, output: Path | None = None, yes: bool = True) -> dict[str, Any]:
        result = garden_backup.run(
            argparse.Namespace(
                name=self.name,
                output=output,
                yes=yes,
                non_interactive=True,
                verbose=False,
            ),
            self.state_root,
        )
        assert isinstance(result, dict)
        return result

    def state(self) -> dict[str, Any]:
        value = json.loads((self.state_root / self.name / "state.json").read_text())
        assert isinstance(value, dict)
        return value

    def update(self, action: Any) -> None:
        with open_context(self.state_root, self.name) as ctx:
            action(ctx.state)
            ctx.save()


@pytest.mark.parametrize("explicit", [False, True], ids=["default", "explicit"])
def test_archive_is_accepted_and_tampering_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    explicit: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = Env(tmp_path, monkeypatch)
    options = garden_options(
        kubernetes_service_type="LoadBalancer" if explicit else "ClusterIP",
        allowed_cidrs=["192.0.2.0/24"] if explicit else [],
    )
    env.update(lambda state: state["garden"].update(options=options))
    result = env.run()
    archive = Path(result["archive"])
    tools = garden_backup._archive_tools()
    assert (
        tools.verify_garden(archive.parent, archive.stem)["config_file"] == "host.json"
    )
    assert archive.parent == env.state_root / "demo/garden-backups"
    assert "deleted by blitz" in capsys.readouterr().out
    assert archive.stat().st_mode & 0o777 == 0o600
    assert archive.parent.stat().st_mode & 0o777 == 0o700
    assert (
        archive.with_suffix(".tar.sha256").read_text()
        == f"{result['sha256']}  {archive.name}\n"
    )
    with tarfile.open(archive) as tar:
        names = tar.getnames()
        assert "tls/ca.crt" in names
        assert "compose.yaml" in names
        assert not any(name.startswith("unit/") for name in names)
    state = env.state()
    assert state["garden"]["options"] == options
    assert state["garden"]["backup"]["phase"] == "complete"
    assert len(state["garden"]["backups"]) == 1
    assert env.world.created == len(env.world.deleted) == 1
    assert (
        env.world.calls.index("start")
        < env.world.calls.index("export")
        < env.world.calls.index("delete")
    )
    assert env.world.running
    with archive.open("r+b") as stream:
        stream.seek(1024)
        stream.write(b"tampered")
    with pytest.raises(ValueError, match="digest mismatch"):
        tools.verify_garden(archive.parent, archive.stem)


@pytest.mark.parametrize(
    "phase", ["recorded", "stopped", "snapshotted", "started", "archived", "complete"]
)
@pytest.mark.parametrize("error", [InstallError, KeyboardInterrupt])
def test_interrupt_after_each_phase_then_rerun(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    error: type[BaseException],
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.phase_fault = (phase, error)
    with pytest.raises(error):
        env.run()
    before = env.state()["garden"]["backup"]
    assert before["phase"] == phase
    assert env.state()["status"] == (
        "interrupted" if error is KeyboardInterrupt else "failed"
    )
    assert "run garden-backup --name demo again" in env.state()["last_error"]
    assert env.world.running
    if phase in {"stopped", "snapshotted"}:
        assert env.world.calls[-3:] == ["verify", "close_endpoint", "close"]
    env.run()
    state = env.state()
    assert state["garden"]["backup"]["id"] == before["id"]
    assert state["garden"]["backup"]["phase"] == "complete"
    assert env.world.created == 1
    assert len(env.world.deleted) == len(state["garden"]["backups"]) == 1
    assert state["status"] == "verified"
    assert "last_error" not in state


@pytest.mark.parametrize("point", ["stop", "snapshot", "start", "export", "delete"])
def test_interrupt_after_hook_side_effect_then_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.world.fault = (point, KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        env.run(output=env.output)
    assert env.world.running
    if point in {"stop", "snapshot"}:
        assert env.world.calls[-3:] == ["verify", "close_endpoint", "close"]
    env.run()  # Retain an explicit output even when omitted on the retry.
    assert env.world.created == 1
    assert len(env.world.deleted) == 1
    assert Path(env.state()["garden"]["backup"]["archive"]).parent == env.output


@pytest.mark.parametrize("point", ["stop", "snapshot"])
@pytest.mark.parametrize(
    "error", [InstallError, OSError, RuntimeError, KeyboardInterrupt]
)
def test_hook_failure_recovers_before_rerun(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    point: str,
    error: type[BaseException],
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.world.fault = (point, error)
    with pytest.raises(
        KeyboardInterrupt if error is KeyboardInterrupt else InstallError
    ):
        env.run()
    assert env.world.running
    assert env.world.calls[-5:] == [
        "start",
        "open",
        "verify",
        "close_endpoint",
        "close",
    ]
    assert not env.world.deleted
    env.run()
    assert env.world.created == len(env.world.deleted) == 1


@pytest.mark.parametrize("phase", ["stopped", "snapshotted"])
def test_journal_failure_before_write_recovers_before_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    env = Env(tmp_path, monkeypatch)
    save = Context.save

    def interrupt(ctx: Context) -> None:
        if ctx.state["garden"].get("backup", {}).get("phase") == phase:
            monkeypatch.setattr(Context, "save", save)
            raise OSError("journal persistence failed")
        save(ctx)

    monkeypatch.setattr(Context, "save", interrupt)
    with pytest.raises(InstallError):
        env.run()
    assert env.world.running
    assert env.world.calls[-3:] == ["verify", "close_endpoint", "close"]
    env.run()
    assert env.world.created == len(env.world.deleted) == 1


@pytest.mark.parametrize("point", ["start", "verify"])
def test_recovery_failure_keeps_original_error_and_attempts_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    env = Env(tmp_path, monkeypatch)
    stop = env.world.garden_stop

    def fail_stop() -> None:
        stop()
        env.world.fault = (point, InstallError)
        raise InstallError("original stop failure")

    monkeypatch.setattr(env.world, "garden_stop", fail_stop)
    with pytest.raises(InstallError, match="original stop failure"):
        env.run()
    state = env.state()
    assert state["status"] == "failed"
    assert "original stop failure" in state["last_error"]
    assert f"injected {point}" in state["last_error"]
    assert env.world.calls[-5:] == [
        "start",
        "open",
        "verify",
        "close_endpoint",
        "close",
    ]
    assert env.world.running
    monkeypatch.setattr(env.world, "garden_stop", stop)
    env.run()
    assert env.world.created == len(env.world.deleted) == 1


def test_snapshot_created_before_journal_reuses_backup_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.world.fault = ("snapshot", KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        env.run()
    backup = env.state()["garden"]["backup"]
    assert backup["snapshot_id"] is None
    snapshots = dict(env.world.snapshots)
    assert list(snapshots) == [f"demo-{backup['id'].lower()}"]
    assert env.world.created == 1
    env.run()
    assert env.world.snapshots == snapshots
    assert env.world.created == 1
    assert env.world.deleted == set(snapshots.values())


@pytest.mark.parametrize("phase", ["snapshotted", "started", "archived", "complete"])
@pytest.mark.parametrize("changed", [False, True])
def test_resumed_backup_restarts_and_checks_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, changed: bool
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.phase_fault = (phase, KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        env.run()
    archive = Path(env.state()["garden"]["backup"]["archive"])
    published = archive.read_bytes() if archive.exists() else None
    env.world.running = False  # Simulate a host reboot between attempts.
    env.world.calls.clear()
    if changed:
        env.world.generation = "changed-after-reboot"
        with pytest.raises(InstallError, match="generation changed"):
            env.run()
        assert not {"export", "delete"}.intersection(env.world.calls)
        assert (archive.read_bytes() if archive.exists() else None) == published
        assert env.state()["status"] == "failed"
        env.world.generation = "generation-one"
        env.run()
    else:
        env.run()
        assert env.world.calls.index("start") < env.world.calls.index("verify")
        for point in ("export", "delete"):
            if point in env.world.calls:
                assert env.world.calls.index("verify") < env.world.calls.index(point)
    assert env.world.running
    assert env.state()["garden"]["backup"]["phase"] == "complete"


@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.parametrize("version", ["0.7.20", "0.8.0-rc1", "garbage"])
def test_version_refusal_has_no_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, recorded: bool
) -> None:
    env = Env(tmp_path, monkeypatch)
    if recorded:
        env.update(lambda state: state["garden"].update(source=release(version)))
    else:
        # Installed with Cairn: the version comes from the proven back-fill.
        env.update(lambda state: state["garden"].pop("source"))
        monkeypatch.setattr(
            garden_upgrade, "_source", lambda ctx, adapter: {"version": version}
        )
    before = env.state()
    with pytest.raises(InstallError, match="garden-upgrade first"):
        env.run()
    assert env.state() == before
    # The back-fill proof opens the backend; nothing touches Garden.
    assert set(env.world.calls) <= {"close"}


def test_garden_installed_with_cairn_backs_up_after_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.update(lambda state: state["garden"].pop("source"))
    proved: list[str] = []

    def source(ctx: Context, adapter: Any) -> dict[str, Any]:
        proved.append(ctx.name)
        return {"version": "0.8.0"}

    monkeypatch.setattr(garden_upgrade, "_source", source)
    env.run()
    assert proved
    assert env.state()["garden"]["backup"]["phase"] == "complete"
    assert "source" not in env.state()["garden"]


@pytest.mark.parametrize("mode", ["kubernetes", "garden-server"])
def test_unsupported_modes_refuse_without_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    env = Env(tmp_path, monkeypatch)
    # Only Cairn 2.x could record a Kubernetes or garden-server installation.
    env.update(lambda state: state.update(mode=mode))
    before = env.state()
    with pytest.raises(InstallError) as refused:
        env.run()
    assert refused.value.code == "mode_removed"
    assert env.state() == before
    assert not env.world.calls


@pytest.mark.parametrize("name", ["a" * 17, "abcdefgh-ijklmnopq"])
def test_invalid_label_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    env = Env(tmp_path, monkeypatch, name=name)
    with pytest.raises(InstallError, match="cannot form a label"):
        env.run()
    assert not env.world.calls


def test_hyphenated_name_forms_stripped_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch, name="nat-gup")
    env.run()
    (snapshot_id,) = env.world.snapshots.values()
    tools = garden_backup._archive_tools()
    match = tools.LABELLED_SNAPSHOT.fullmatch(snapshot_id)
    assert match and match["label"] == "natgup"
    assert env.state()["garden"]["backup"]["phase"] == "complete"


def test_confirmation_required_before_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    before = env.state()
    with pytest.raises(InstallError, match="--yes is required"):
        env.run(yes=False)
    assert env.state() == before
    assert not env.world.calls
    assert not (env.state_root / "demo/garden-backups").exists()


@pytest.mark.parametrize("unsafe", ["mode", "symlink", "parent-symlink", "file"])
def test_output_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unsafe: str
) -> None:
    env = Env(tmp_path, monkeypatch)
    if unsafe == "file":
        env.output.write_text("unowned")
    else:
        env.output.mkdir()
        env.output.chmod(0o755 if unsafe == "mode" else 0o700)  # whatever the umask
    output = env.output
    if unsafe in {"symlink", "parent-symlink"}:
        link = tmp_path / "link"
        link.symlink_to(output, target_is_directory=True)
        output = link if unsafe == "symlink" else link / "child"
    before = env.state()
    with pytest.raises(InstallError):
        env.run(output=output)
    assert env.state() == before
    assert not env.world.calls


def test_changed_output_refused_midflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.world.fault = ("snapshot", KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        env.run(output=env.output)
    with pytest.raises(InstallError, match="original --output"):
        env.run(output=tmp_path / "elsewhere")
    env.run(output=env.output)


def test_changed_generation_never_archives_or_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.phase_fault = ("started", KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        env.run()
    env.world.generation = "different-generation"
    with pytest.raises(InstallError, match="generation changed"):
        env.run()
    assert "export" not in env.world.calls
    assert not env.world.deleted
    env.world.generation = "generation-one"
    env.run()
    assert len(env.world.deleted) == 1


def test_invalid_export_never_deletes_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.world.bad_export = True
    with pytest.raises(InstallError, match="backup failed"):
        env.run()
    assert env.world.running
    assert not env.world.deleted
    assert env.state()["garden"]["backup"]["phase"] == "started"
    assert not Path(env.state()["garden"]["backup"]["archive"]).exists()
    env.world.bad_export = False
    env.run()
    assert len(env.world.deleted) == 1


def test_tampered_archived_publication_never_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.phase_fault = ("archived", KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        env.run()
    archive = Path(env.state()["garden"]["backup"]["archive"])
    archive.write_bytes(b"tampered")
    with pytest.raises(InstallError):
        env.run()
    assert not env.world.deleted


def test_archive_resume_between_publications(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    link = os.link

    def interrupt(source: Path, destination: Path) -> None:
        if destination.suffix == ".sha256":
            monkeypatch.setattr(os, "link", link)
            raise KeyboardInterrupt
        link(source, destination)

    monkeypatch.setattr(os, "link", interrupt)
    with pytest.raises(KeyboardInterrupt):
        env.run()
    assert env.state()["garden"]["backup"]["phase"] == "started"
    env.run()
    assert env.world.calls.count("export") == 1
    assert len(env.world.deleted) == 1


@pytest.mark.parametrize("kind", ["tar", "sidecar", "sidecar-symlink"])
def test_retry_refuses_unjournalled_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.phase_fault = ("started", KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        env.run()
    archive = Path(env.state()["garden"]["backup"]["archive"])
    path = archive if kind == "tar" else archive.with_suffix(".tar.sha256")
    original = b"unrelated publication must survive\n"
    if kind == "sidecar-symlink":
        target = tmp_path / "foreign-checksum"
        target.write_bytes(original)
        path.symlink_to(target)
    else:
        path.write_bytes(original)
        path.chmod(0o600)
    env.world.calls.clear()
    with pytest.raises(InstallError):
        env.run()
    assert path.read_bytes() == original
    assert path.is_symlink() == (kind == "sidecar-symlink")
    assert not {"export", "delete"}.intersection(env.world.calls)
    assert env.state()["garden"]["backup"]["sha256"] is None


@pytest.mark.parametrize("tar_published", [False, True])
def test_sidecar_publication_race_preserves_existing_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tar_published: bool
) -> None:
    env = Env(tmp_path, monkeypatch)
    link = os.link
    checksum = b"foreign checksum arriving during publication\n"

    def collide(source: Path, destination: Path) -> None:
        if destination.suffix == ".sha256":
            if tar_published:
                monkeypatch.setattr(os, "link", collide_again)
                raise KeyboardInterrupt
            destination.write_bytes(checksum)
            destination.chmod(0o600)
        link(source, destination)

    def collide_again(source: Path, destination: Path) -> None:
        if destination.suffix == ".sha256":
            destination.write_bytes(checksum)
            destination.chmod(0o600)
        link(source, destination)

    monkeypatch.setattr(os, "link", collide)
    if tar_published:
        with pytest.raises(KeyboardInterrupt):
            env.run()
    with pytest.raises(InstallError):
        env.run()
    archive = Path(env.state()["garden"]["backup"]["archive"])
    assert archive.with_suffix(".tar.sha256").read_bytes() == checksum
    assert not env.world.deleted


def test_cli_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env(tmp_path, monkeypatch)
    assert (
        cli.main(
            [
                "garden-backup",
                "--name",
                "demo",
                "--state-root",
                str(env.state_root),
                "--yes",
                "--non-interactive",
            ]
        )
        == 0
    )
    assert env.state()["garden"]["backup"]["phase"] == "complete"


def test_output_foreign_owner_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.output.mkdir(mode=0o700)
    original_stat = Path.stat

    def foreign_stat(path: Path, **kwargs: Any) -> Any:
        info = original_stat(path, **kwargs)
        if path == env.output:
            return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1)
        return info

    monkeypatch.setattr(Path, "stat", foreign_stat)
    before = env.state()
    with pytest.raises(InstallError, match="owned by you"):
        env.run(output=env.output)
    assert env.state() == before
    assert not env.world.calls


def test_history_retains_ten_receipts_without_deleting_archives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.update(
        lambda state: state["garden"].update(
            backups=[
                {
                    "id": str(index),
                    "archive": str(index),
                    "sha256": "a" * 64,
                    "at": "2026-12-22T00:00:00.000000Z",
                    "snapshot_id": f"snapshot-{index}",
                }
                for index in range(12)
            ]
        )
    )
    result = env.run()
    history = env.state()["garden"]["backups"]
    assert len(history) == 10
    assert [item["id"] for item in history[:-1]] == [
        str(index) for index in range(3, 12)
    ]
    assert history[-1]["archive"] == result["archive"]
    assert history[-1]["phase"] == "complete"
    assert Path(result["archive"]).exists()


@pytest.mark.parametrize("operation", ["upgrade", "add", "remove"])
def test_pending_other_operation_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.update(lambda state: state["garden"].update({operation: journal(operation)}))
    before = env.state()
    with pytest.raises(InstallError, match="in progress"):
        env.run()
    assert env.state() == before
    assert not env.world.calls


def test_no_ca_is_optional(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env(tmp_path, monkeypatch)
    (env.state_root / "demo/instance/garden/tls/ca.crt").unlink()
    result = env.run()
    with tarfile.open(result["archive"]) as archive:
        assert "tls/ca.crt" not in archive.getnames()


def test_unowned_deployment_refused_before_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)

    def forget(state: dict[str, Any]) -> None:
        path = str(env.state_root / "demo/instance/compose.yaml")
        state["owned_files"].pop(path, None)
        state.get("file_intents", {}).pop(path, None)

    env.update(forget)
    with pytest.raises(InstallError, match="unowned"):
        env.run()
    assert "stop" not in env.world.calls


def test_snapshot_id_must_match_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    monkeypatch.setattr(env.world, "garden_snapshot", lambda name: "../../escape")
    with pytest.raises(InstallError, match="snapshot ID differs"):
        env.run()
    assert not env.world.deleted
    assert "export" not in env.world.calls


def test_generation_required_before_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.world.generation = ""
    with pytest.raises(InstallError, match="no generation"):
        env.run()
    assert "stop" not in env.world.calls


def test_completed_backup_cannot_mask_unrelated_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.run()
    env.update(
        lambda state: state.update(
            status="failed", last_error="unrelated Cairn failure"
        )
    )
    before = env.state()
    env.world.calls.clear()
    with pytest.raises(InstallError, match="run resume"):
        env.run()
    assert env.state() == before
    assert not env.world.calls


def test_same_second_does_not_reuse_snapshot_even_with_another_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    now = datetime.now(UTC)
    monkeypatch.setattr(garden_backup, "datetime", SimpleNamespace(now=lambda tz: now))
    env.run()
    with pytest.raises(InstallError, match="already exists for this second"):
        env.run(output=env.output)
    assert env.world.created == 1
    assert len(env.state()["garden"]["backups"]) == 1


def test_failed_initial_verification_can_retry_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.world.fault = ("verify", InstallError)
    with pytest.raises(InstallError):
        env.run()
    assert env.state()["garden"]["backup"]["phase"] == "recorded"
    assert "stop" not in env.world.calls
    env.run()
    assert env.world.created == 1


def test_no_managed_garden_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.update(lambda state: state.pop("garden"))
    before = env.state()
    with pytest.raises(InstallError, match="No managed Garden"):
        env.run()
    assert env.state() == before


def test_completion_is_one_durable_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, monkeypatch)
    env.phase_fault = ("archived", KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        env.run()
    save = Context.save
    commits: list[str] = []

    def atomic_completion(ctx: Context) -> None:
        if ctx.state["garden"]["backup"]["phase"] == "complete":
            # Termination immediately after any save must leave recoverable state.
            assert ctx.state["status"] == "verified"
            assert "last_error" not in ctx.state
            assert ctx.state["garden"]["backups"][-1]["phase"] == "complete"
            commits.append("complete")
        save(ctx)

    monkeypatch.setattr(Context, "save", atomic_completion)
    env.run()
    assert commits == ["complete"]
    assert env.world.created == 1


def test_packaged_installer_bundles_the_archive_verifier(tmp_path: Path) -> None:
    import subprocess
    import sys
    import zipfile

    repository = Path(__file__).resolve().parents[2]
    built = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(tmp_path / "dist")],
        cwd=repository,
        capture_output=True,
        timeout=180,
        check=False,
    )
    assert built.returncode == 0, "wheel build failed"
    (wheel,) = (tmp_path / "dist").glob("*.whl")
    site = tmp_path / "site"
    with zipfile.ZipFile(wheel) as archive:
        for name in ("backup_common.py", "garden_common.py"):
            member = f"cairn_install/backup_tools/{name}"
            assert (
                archive.read(member)
                == (repository / "scripts" / "backup" / name).read_bytes()
            )
        archive.extractall(site)
    # Outside any source tree, the installer must load its bundled copy.
    loaded = subprocess.run(
        [
            sys.executable,
            "-c",
            "from cairn_install.garden_backup import _archive_tools; "
            "print(_archive_tools().__file__)",
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(site)},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert loaded.stdout.strip() == str(
        site / "cairn_install" / "backup_tools" / "garden_common.py"
    )


INSTANCE = "0b7c3f6e-5a1d-4c2b-9e8f-7a6b5c4d3e2f"
PRINCIPAL = "22222222-2222-4222-8222-222222222222"


def read_archive(
    tmp_path: Path, archive: Path, *, version: str = "3.4.0"
) -> dict[str, Any]:
    """Read it as garden-add does; the copy stays, as if it had been recorded."""
    source = tmp_path / "source"
    source.mkdir(exist_ok=True)
    (source / "pyproject.toml").write_text(f'[project]\nversion = "{version}"\n')
    directory = tmp_path / "installation"
    directory.mkdir(mode=0o700, exist_ok=True)
    state = {"source": str(source), "instance_id": INSTANCE, "name": "team"}
    ctx = Context(directory, state, -1)
    given = archive.read_bytes() if archive.exists() else b""
    with garden_backup.unrecorded_copy(ctx):
        restore = garden_backup.read_restore(ctx, archive, garden_options())
        state["garden"] = {"restore": restore}  # type: ignore[assignment]
    # The copy alone serves the import; the operator's archive may go.
    copy = garden_backup.restore_copy(ctx)
    assert copy.parent.parent == directory and copy.stat().st_mode & 0o777 == 0o600
    assert copy.read_bytes() == given
    assert sorted(path.name for path in copy.parent.iterdir()) == [
        archive.name,
        archive.name + ".sha256",
    ]
    garden_backup.discard_restore(ctx)
    assert not copy.parent.exists()
    with pytest.raises(InstallError, match="garden-remove --name team"):
        garden_backup.restore_copy(ctx)
    return restore


@pytest.mark.parametrize(
    ("taken", "installed"),
    [
        ("0.8.0", "3.4.0"),
        ("3.4.0", "3.4.0"),
        # The way back: an earlier release takes the backup it made itself.
        ("3.2.0", "3.2.0"),
    ],
)
def test_garden_add_reads_an_archive_of_its_own_release_or_an_earlier_one(
    tmp_path: Path, taken: str, installed: str
) -> None:
    archive = garden_archive(
        tmp_path / "safe",
        instance_id=INSTANCE,
        principals={PRINCIPAL: "val"},
        version=taken,
        stream={"max_age": "168h", "max_bytes": 1024},
    )
    assert read_archive(tmp_path, archive, version=installed) == {
        "phase": "recorded",
        "archive": str(archive),
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "snapshot_id": GARDEN_SNAPSHOT,
        "principals": {"val": PRINCIPAL},
        "stream": {"max_age": "168h", "max_bytes": 1024},
    }


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"instance_id": PRINCIPAL}, "belongs to Cairn instance"),
        (
            {"scope": {"realm": "local", "segments": [{"kind": "job"}]}},
            "another scope than the Garden configuration",
        ),
        (
            {"classification": "restricted"},
            "another classification than the Garden configuration",
        ),
        ({"data_dir": "/srv/garden/data"}, "did not keep its data in"),
        ({"version": "0.7.21"}, "accepts archives from 0.8.0"),
        ({"version": "3.4.1"}, "this installation's Garden is 3.4.0"),
        ({"version": "dev"}, "an unreleased Garden took it"),
        ({"principals": {INSTANCE: "spike"}}, "its 1 participants are not exactly"),
        (
            {"principals": {PRINCIPAL: "val", INSTANCE: "spike"}},
            "its 2 participants are not exactly those",
        ),
        ({"principals": {"not-an-id": "val"}}, "not a valid garden-backup archive"),
        ({"stream": {"max_age": "soon", "max_bytes": 0}}, "not a valid"),
        ({"database": None}, "it has no data/state.db"),
        ({"database": b"no database"}, "not a sound SQLite database"),
        (
            {"database": GARDEN_DATABASE[:4096] + b"x" * (len(GARDEN_DATABASE) - 4096)},
            "not a sound SQLite database",
        ),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_garden_add_refuses_an_archive_that_does_not_fit(
    tmp_path: Path, change: dict[str, Any], reason: str
) -> None:
    facts: dict[str, Any] = {
        "instance_id": INSTANCE,
        "principals": {PRINCIPAL: "val"},
    }
    archive = garden_archive(tmp_path / "safe", **facts | change)
    with pytest.raises(InstallError, match=reason) as caught:
        read_archive(tmp_path, archive)
    assert caught.value.code == "garden_backup_refused"
    assert not (tmp_path / "installation" / "garden-restore").exists()


SECRET = "hunter2\x1b[31m"


@pytest.mark.parametrize(
    "change",
    [
        {"instance_id": SECRET},
        {"scope": {"realm": SECRET}},
        {"classification": SECRET},
        {"data_dir": SECRET},
        {"version": SECRET},
        {"version": "3.4.1+hunter2"},
        {"principals": {PRINCIPAL: SECRET}},
        {"principals": {SECRET: "val"}},
        {"stream": {"max_age": SECRET, "max_bytes": 0}},
        {"stream": {SECRET: 1}},
    ],
    ids=lambda change: "-".join(change),
)
def test_a_refusal_does_not_quote_the_archive(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    facts: dict[str, Any] = {"instance_id": INSTANCE, "principals": {PRINCIPAL: "val"}}
    archive = garden_archive(tmp_path / "safe", **facts | change)
    with pytest.raises(InstallError) as caught:
        read_archive(tmp_path, archive)
    assert caught.value.code == "garden_backup_refused"
    assert "hunter2" not in str(caught.value) and "\x1b" not in str(caught.value)
    assert caught.value.__suppress_context__


def test_a_refusal_does_not_quote_an_error_about_the_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = garden_archive(
        tmp_path / "safe", instance_id=INSTANCE, principals={PRINCIPAL: "val"}
    )

    def extract_garden(*args: Any) -> Any:
        raise OSError(36, "File name too long", SECRET)  # a member's name

    monkeypatch.setattr(
        garden_backup._archive_tools(), "extract_garden", extract_garden
    )
    with pytest.raises(InstallError, match=r"cannot read it \(OSError\)") as caught:
        read_archive(tmp_path, archive)
    assert "hunter2" not in str(caught.value)


def test_an_archive_is_refused_without_room_for_its_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = garden_archive(
        tmp_path / "safe", instance_id=INSTANCE, principals={PRINCIPAL: "val"}
    )
    room = 2 * archive.stat().st_size + 64 * 1024**2
    usage = SimpleNamespace(free=room - 1)
    monkeypatch.setattr("shutil.disk_usage", lambda path: usage)
    with pytest.raises(InstallError, match="needs 65 MiB free in .* has 64 MiB"):
        read_archive(tmp_path, archive)
    usage.free = room
    read_archive(tmp_path, archive)


def test_an_archive_replaced_after_it_was_opened_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = garden_archive(
        tmp_path / "safe", instance_id=INSTANCE, principals={PRINCIPAL: "val"}
    )
    sound = archive.read_bytes()
    real = garden_backup._copy_archive

    def swap(source: Path, directory: Path) -> str:
        digest = real(source, directory)
        source.write_bytes(b"replaced after it was opened")
        return digest

    monkeypatch.setattr(garden_backup, "_copy_archive", swap)
    read_archive(tmp_path, archive)
    assert archive.read_bytes() != sound


def test_garden_add_refuses_a_file_that_is_not_a_private_verified_archive(
    tmp_path: Path,
) -> None:
    archive = garden_archive(
        tmp_path / "safe", instance_id=INSTANCE, principals={PRINCIPAL: "val"}
    )
    other = archive.with_suffix(".txt")
    other.write_text("not the archive beside it")
    other.chmod(0o600)
    with pytest.raises(InstallError, match="garden-backup-STAMP.tar"):
        read_archive(tmp_path, other)
    archive.chmod(0o644)
    with pytest.raises(InstallError, match="mode 0600"):
        read_archive(tmp_path, archive)
    archive.chmod(0o600)
    archive.with_suffix(".tar.sha256").unlink()
    with pytest.raises(InstallError, match="sha256"):
        read_archive(tmp_path, archive)
    archive.unlink()
    archive.with_suffix(".tar.sha256").write_text("")
    with pytest.raises(InstallError, match="No such file"):
        read_archive(tmp_path, archive)


@pytest.mark.parametrize("operation", ["install", "resume", "garden-upgrade"])
def test_garden_backup_option_belongs_to_garden_add(
    operation: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = ["--name", "demo", "--state-root", str(tmp_path), "--garden-backup"]
    assert cli.main([operation, *arguments, "/safe/archive.tar"]) == 2
    assert "--garden-backup is only valid with garden-add" in capsys.readouterr().err
