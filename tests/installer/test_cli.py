from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from cairn_install import cli
from cairn_install.core import InstallError, open_context, open_read_context

from .record_support import garden_options, journal


def source_tree(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    (source / "src" / "cairn").mkdir(parents=True)
    (source / "src" / "cairn" / "__init__.py").write_text("\n")
    (source / "pyproject.toml").write_text("[project]\nname='cairn'\n")
    (source / "uv.lock").write_text("version = 1\n")
    return source


@pytest.mark.parametrize("operation", ["garden-upgrade", "garden-backup"])
def test_new_garden_operations_dispatch_and_render(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    operation: str,
) -> None:
    from cairn_install import garden_backup, garden_upgrade

    calls = []

    def run(args: object, state_root: Path) -> dict[str, str]:
        calls.append((args, state_root))
        return {"status": "verified"}

    module = garden_upgrade if operation == "garden-upgrade" else garden_backup
    monkeypatch.setattr(module, "run", run)
    assert (
        cli.main(
            [
                operation,
                "--name",
                "demo",
                "--yes",
                "--state-root",
                str(tmp_path / "state"),
            ]
        )
        == 0
    )
    assert len(calls) == 1
    assert calls[0][1] == tmp_path / "state"
    heading = (
        "Garden upgrade complete"
        if operation == "garden-upgrade"
        else "Garden backup complete"
    )
    assert heading in capsys.readouterr().out


@pytest.mark.parametrize("operation", ["garden-upgrade", "garden-backup"])
@pytest.mark.parametrize("code", [0, 2])
def test_new_garden_operations_preserve_integer_exit_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    code: int,
) -> None:
    from cairn_install import garden_backup, garden_upgrade

    module = garden_upgrade if operation == "garden-upgrade" else garden_backup
    monkeypatch.setattr(module, "run", lambda *args: code)
    assert (
        cli.main([operation, "--name", "demo", "--state-root", str(tmp_path / "state")])
        == code
    )
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["status", "--rollback"], "--rollback is only valid with garden-upgrade"),
        (
            ["garden-backup", "--restore-data"],
            "--restore-data and --keep-data require garden-upgrade --rollback",
        ),
        (
            ["garden-upgrade", "--keep-data"],
            "--restore-data and --keep-data require garden-upgrade --rollback",
        ),
        (
            ["garden-upgrade", "--rollback", "--restore-data", "--keep-data"],
            "--restore-data and --keep-data are mutually exclusive",
        ),
        (
            ["garden-upgrade", "--output", "/tmp/archive"],
            "--output is only valid with garden-backup",
        ),
        (
            ["garden-backup", "--delete-data"],
            "--delete-data is only valid with garden-remove",
        ),
    ],
)
def test_new_garden_flag_guards(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    message: str,
) -> None:
    assert cli.main([*arguments, "--state-root", str(tmp_path / "state")]) == 2
    assert message in capsys.readouterr().err
    assert not (tmp_path / "state").exists()


def test_new_garden_parser_flags_and_server_mode_boundary() -> None:
    args = cli._parser().parse_args(["garden-upgrade", "--rollback", "--restore-data"])
    assert args.rollback and args.restore_data and not args.keep_data
    assert cli._parser().parse_args(
        ["garden-backup", "--output", "/tmp/archive"]
    ).output == Path("/tmp/archive")
    with pytest.raises(InstallError, match="mode garden-server was removed in v3.0.0"):
        cli._parser().parse_args(["--mode", "garden-server"])
    with pytest.raises(InstallError, match="invalid choice|unrecognized arguments"):
        cli._parser().parse_args(["--server-config", "/tmp/s.json"])


@pytest.mark.parametrize("operation", ["garden-upgrade", "garden-backup"])
def test_new_garden_interrupts_name_the_recovery_operation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    operation: str,
) -> None:
    from cairn_install import garden_backup, garden_upgrade

    def interrupt(*args: object) -> None:
        raise KeyboardInterrupt

    module = garden_upgrade if operation == "garden-upgrade" else garden_backup
    monkeypatch.setattr(module, "run", interrupt)
    assert (
        cli.main([operation, "--name", "demo", "--state-root", str(tmp_path / "state")])
        == 130
    )
    assert f"Run {operation} again" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("operation", "message"),
    [
        ("garden-upgrade", "Garden is not managed by this installation"),
        ("garden-backup", "No managed Garden installation to back up"),
    ],
)
def test_new_garden_operations_dispatch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    message: str,
) -> None:
    with open_context(
        tmp_path / "state",
        "demo",
        create={
            "mode": "docker",
            "store": "postgres",
            "source": str(tmp_path),
            "port": 8000,
            "semantic": False,
        },
    ):
        pass
    saved = (tmp_path / "state" / "demo" / "state.json").read_bytes()
    assert (
        cli.main([operation, "--name", "demo", "--state-root", str(tmp_path / "state")])
        == 2
    )
    assert message in capsys.readouterr().err
    assert (tmp_path / "state" / "demo" / "state.json").read_bytes() == saved


@pytest.mark.parametrize("scoped", [False, True])
def test_resume_scopes_only_garden_source_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scoped: bool,
) -> None:
    source = source_tree(tmp_path)
    (source / "garden" / "cmd").mkdir(parents=True)
    garden_file = source / "garden" / "cmd" / "main.go"
    garden_file.write_text("old Garden")
    state_root = tmp_path / "state"
    full = cli.source_fingerprint(source)
    with open_context(
        state_root,
        "demo",
        create={
            "mode": "docker",
            "store": "postgres",
            "source": str(source),
            "source_fingerprint": full,
            "port": 8000,
            "semantic": False,
        },
    ) as ctx:
        if scoped:
            ctx.state["source_fingerprint_scope"] = "excluding_garden"
            ctx.state["cairn_fingerprint"] = cli.source_fingerprint(
                source, exclude_garden=True
            )
            ctx.save()
        assert cli.cairn_fingerprint(ctx.state) == (
            ctx.state["cairn_fingerprint"] if scoped else full
        )
    calls = []
    install_workflow(
        monkeypatch,
        run_install=lambda ctx: calls.append(ctx.state["source_fingerprint"]),
    )
    garden_file.write_text("new Garden")
    arguments = ["resume", "--name", "demo", "--state-root", str(state_root)]
    assert cli.main(arguments) == (0 if scoped else 2)
    assert calls == ([full] if scoped else [])
    (source / "src" / "cairn" / "__init__.py").write_text("changed Cairn")
    assert cli.main(arguments) == 2
    assert "fingerprint" in capsys.readouterr().err
    with open_read_context(state_root, "demo") as ctx:
        assert ctx.state["source_fingerprint"] == full


@pytest.mark.parametrize("relative", ["garden/main.go", "garden/internal/main.go"])
def test_scoped_fingerprint_skips_garden_files_and_trees(
    tmp_path: Path, relative: str
) -> None:
    source = source_tree(tmp_path)
    target = source / relative
    target.parent.mkdir(parents=True)
    target.write_text("first")
    full = cli.source_fingerprint(source)
    scoped = cli.source_fingerprint(source, exclude_garden=True)
    target.write_text("second")
    assert cli.source_fingerprint(source) != full
    assert cli.source_fingerprint(source, exclude_garden=True) == scoped


@pytest.mark.parametrize("digest", [None, "", "invalid", True])
def test_scoped_fingerprint_requires_a_retained_digest(digest: object) -> None:
    with pytest.raises(InstallError, match="cairn_fingerprint is missing or invalid"):
        cli.cairn_fingerprint(
            {
                "source_fingerprint_scope": "excluding_garden",
                "cairn_fingerprint": digest,
                "source_fingerprint": "a" * 64,
            }
        )


def test_scoped_source_check_keeps_source_path_immutable(tmp_path: Path) -> None:
    source = source_tree(tmp_path)
    other = source_tree(tmp_path / "other")
    with open_context(
        tmp_path / "state",
        "demo",
        create={
            "source": str(source),
            "mode": "docker",
            "store": "postgres",
            "port": 8000,
            "semantic": False,
            "source_fingerprint": cli.source_fingerprint(source),
            "source_fingerprint_scope": "excluding_garden",
            "cairn_fingerprint": cli.source_fingerprint(source, exclude_garden=True),
        },
    ) as ctx:
        cli._assert_cairn_source(ctx, source)
        with pytest.raises(InstallError, match=r"options differ \(source\)"):
            cli._assert_cairn_source(ctx, other)


def test_garden_add_reuses_scoped_cairn_source_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cairn_install import garden

    source = source_tree(tmp_path)
    state_root = tmp_path / "state"
    (source / "garden").mkdir()
    target = source / "garden" / "main.go"
    target.write_text("old Garden")
    with open_context(
        state_root,
        "demo",
        create={
            "source": str(source),
            "mode": "docker",
            "store": "postgres",
            "port": 8000,
            "semantic": False,
            "source_fingerprint": cli.source_fingerprint(source),
            "source_fingerprint_scope": "excluding_garden",
            "cairn_fingerprint": cli.source_fingerprint(source, exclude_garden=True),
        },
    ) as ctx:
        ctx.state["status"] = "verified"
        ctx.save()

    def stop_at_options(path: Path, mode: str) -> None:
        raise InstallError("Reached Garden options")

    monkeypatch.setattr(garden, "load_options", stop_at_options)
    args = cli._parser().parse_args(
        ["garden-add", "--name", "demo", "--garden-config", "garden.json"]
    )
    target.write_text("new Garden")
    with pytest.raises(InstallError, match="Reached Garden options"):
        cli._run_garden_add(args, state_root)
    (source / "src" / "cairn" / "__init__.py").write_text("changed Cairn")
    with pytest.raises(InstallError, match="cairn_fingerprint"):
        cli._run_garden_add(args, state_root)


@pytest.mark.parametrize("pending", ["upgrade", "backup"])
@pytest.mark.parametrize(
    "operation", ["resume", "garden-add", "garden-remove", "rollback"]
)
def test_pending_garden_operations_refuse_cli_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pending: str,
    operation: str,
) -> None:
    from cairn_install import workflow

    state_root = tmp_path / "state"
    with open_context(
        state_root,
        "demo",
        create={
            "mode": "docker",
            "store": "postgres",
            "source": str(tmp_path / "missing"),
            "port": 8000,
            "semantic": False,
            "garden": {"options": garden_options(), pending: journal(pending)},
        },
    ) as ctx:
        saved = (ctx.directory / "state.json").read_bytes()
    monkeypatch.setattr(
        workflow, "backend", lambda *a, **kw: pytest.fail("backend must not be opened")
    )
    arguments = [operation, "--name", "demo", "--state-root", str(state_root), "--yes"]
    if operation in {"resume", "rollback"}:
        arguments.remove("--yes")
    if operation == "garden-add":
        arguments.extend(["--garden-config", str(tmp_path / "missing.json")])
    assert cli.main(arguments) == 2
    assert f"run garden-{pending} --name demo again" in capsys.readouterr().err
    assert (state_root / "demo" / "state.json").read_bytes() == saved


def test_configuration_is_flushed_before_later_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Redirected automation logs must keep the plan ahead of stderr errors."""

    class BufferedOutput(io.StringIO):
        flushed = False

        def flush(self) -> None:
            self.flushed = True
            super().flush()

    output = BufferedOutput()
    monkeypatch.setattr(sys, "stdout", output)

    cli._show_configuration(  # noqa: SLF001
        operation="install",
        name="demo",
        mode="docker",
        port=8123,
        semantic=True,
        garden=False,
        source=tmp_path,
        state_root=tmp_path / "state",
    )

    assert output.flushed


def test_main_flushes_all_stdout_before_rendering_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BufferedOutput(io.StringIO):
        flushed = False

        def flush(self) -> None:
            self.flushed = True
            super().flush()

    output = BufferedOutput()

    class ErrorOutput(io.StringIO):
        def write(self, value: str) -> int:
            assert output.flushed
            return super().write(value)

    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(sys, "stderr", ErrorOutput())
    monkeypatch.setattr(
        cli,
        "_run",
        lambda args, source: (_ for _ in ()).throw(InstallError("failed")),
    )

    assert cli.main([]) == 2


def test_garden_options_are_immutable_but_runtime_receipts_can_accumulate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from cairn_install import garden

    monkeypatch.setattr(cli, "platform", SimpleNamespace(system=lambda: "Linux"))
    source = source_tree(tmp_path)
    options = garden_options()
    monkeypatch.setattr(garden, "load_options", lambda path, mode: dict(options))

    def install(ctx: object) -> None:
        ctx.state["garden"]["agents"] = {"val": {"principal_id": "retained"}}  # type: ignore[attr-defined]
        ctx.save()  # type: ignore[attr-defined]

    install_workflow(monkeypatch, run_install=install)
    arguments = [
        "--non-interactive",
        "--mode",
        "docker",
        "--name",
        "demo",
        "--garden-config",
        str(tmp_path / "garden.json"),
        "--state-root",
        str(tmp_path / "state"),
    ]
    assert cli.main(arguments, default_source=source) == 0
    assert cli.main(arguments, default_source=source) == 0
    options["endpoint"] = "https://replacement.example:8443/mcp"
    assert cli.main(arguments, default_source=source) == 2
    assert "Recorded Garden options differ" in capsys.readouterr().err


def test_garden_port_cannot_collide_with_cairn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cairn_install import garden

    source = source_tree(tmp_path)
    monkeypatch.setattr(garden, "load_options", lambda path, mode: {"port": 8000})
    assert (
        cli.main(
            [
                "--non-interactive",
                "--mode",
                "docker",
                "--name",
                "demo",
                "--garden-config",
                str(tmp_path / "garden.json"),
                "--state-root",
                str(tmp_path / "state"),
            ],
            default_source=source,
        )
        == 2
    )
    assert not (tmp_path / "state" / "demo" / "state.json").exists()


def install_workflow(monkeypatch: pytest.MonkeyPatch, **functions: object) -> None:
    from cairn_install import workflow

    defaults: dict[str, object] = {
        "run_install": lambda ctx: None,
        "status_install": lambda ctx: None,
        "rollback_install": lambda ctx: None,
    }
    defaults.update(functions)
    for name, function in defaults.items():
        monkeypatch.setattr(workflow, name, function)


def test_non_interactive_missing_required_values_never_reads_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "builtins.input", lambda prompt: pytest.fail(f"read stdin: {prompt}")
    )

    result = cli.main(["--non-interactive", "--state-root", str(tmp_path)])

    assert result == 2
    assert "--name is required in non-interactive mode" in capsys.readouterr().err


def test_interactive_wizard_uses_clear_feature_names_and_shows_plan_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "platform", SimpleNamespace(system=lambda: "Linux"))
    source = source_tree(tmp_path)
    answers = iter(["demo", "8123"])
    prompts: list[str] = []

    def answer(prompt: str) -> str:
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr("builtins.input", answer)

    def run_install(ctx: object) -> None:
        output = capsys.readouterr().out
        assert "Features: Attic only" in output
        assert "semantic" not in output
        assert "Configuration" in output
        assert "Mode: docker" in output
        assert "Port: 8123" in output

    install_workflow(monkeypatch, run_install=run_install)

    assert (
        cli.main(["--state-root", str(tmp_path / "state")], default_source=source) == 0
    )
    # Docker is the only mode: the wizard never asks for one.
    assert prompts == ["Installation name: ", f"Port [{cli.DEFAULT_PORT}]: "]


@pytest.mark.parametrize(
    "removed",
    [
        ["--semantic"],
        ["--falkordb-runtime=/some/runtime.json"],
        ["--provider-key-file=/some/key"],
        ["--kube-falkordb-receipt=/some/receipt.json"],
    ],
)
def test_removed_semantic_options_are_refused_before_state_exists(
    removed: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = source_tree(tmp_path)
    install_workflow(
        monkeypatch, run_install=lambda ctx: pytest.fail("workflow must not run")
    )

    result = cli.main(
        [
            "--non-interactive",
            "--mode",
            "docker",
            "--name",
            "demo",
            *removed,
            "--state-root",
            str(tmp_path / "state"),
        ],
        default_source=source,
    )

    assert result == 2
    error = capsys.readouterr().err
    assert "[invalid_arguments]" in error
    assert "unrecognized arguments: " + removed[0] in error
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize(
    ("flag", "value"),
    [("--port", "23456")],
)
def test_resume_refuses_an_explicit_core_option_that_differs_from_state(
    flag: str,
    value: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = source_tree(tmp_path)
    state_root = tmp_path / "state"
    calls: list[str] = []
    install_workflow(monkeypatch, run_install=lambda ctx: calls.append(ctx.mode))
    assert (
        cli.main(
            [
                "--non-interactive",
                "--mode",
                "docker",
                "--name",
                "demo",
                "--port",
                "19000",
                "--state-root",
                str(state_root),
            ],
            default_source=source,
        )
        == 0
    )
    resume = ["resume", "--name", "demo", "--state-root", str(state_root), flag]
    if value is not None:
        resume.append(value)

    assert cli.main(resume) == 2
    assert "Recorded installation options differ" in capsys.readouterr().err
    assert calls == ["docker"]


def test_status_does_not_rewrite_recorded_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = source_tree(tmp_path)
    state_root = tmp_path / "state"
    install_workflow(monkeypatch)
    assert (
        cli.main(
            [
                "--non-interactive",
                "--mode",
                "docker",
                "--name",
                "demo",
                "--state-root",
                str(state_root),
            ],
            default_source=source,
        )
        == 0
    )
    state = state_root / "demo" / "state.json"
    before = state.stat()

    assert cli.main(["status", "--name", "demo", "--state-root", str(state_root)]) == 0

    after = state.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_status_reads_partial_blitz_after_instance_lock_was_removed(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    with open_context(
        state_root,
        "demo",
        create={
            "source": str(tmp_path),
            "mode": "docker",
            "store": "postgres",
            "port": 8000,
            "semantic": False,
        },
    ) as ctx:
        ctx.state.update(status="blitzing", blitz_phase="resources_removed")
        ctx.save()
        journal = state_root / ".demo.blitz.json"
        journal.write_text(json.dumps(ctx.state))
        os.chmod(journal, 0o600)

    (state_root / "demo" / "installer.lock").unlink()
    with open_read_context(state_root, "demo") as recovered:
        assert recovered.state["status"] == "blitzing"
        assert recovered.state["instance_id"] == ctx.state["instance_id"]


def test_status_rejects_a_fifo_instance_lock_without_blocking(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    with open_context(
        state_root,
        "demo",
        create={
            "source": str(tmp_path),
            "mode": "docker",
            "store": "postgres",
            "port": 8000,
            "semantic": False,
        },
    ):
        pass
    lock = state_root / "demo" / "installer.lock"
    lock.unlink()
    os.mkfifo(lock, 0o600)

    with pytest.raises(InstallError, match="Installer lock must be"):
        open_read_context(state_root, "demo")


def test_status_respects_the_final_deletion_root_lease(tmp_path: Path) -> None:
    from cairn_install.core import state_root_guard

    state_root = tmp_path / "state"
    with open_context(
        state_root,
        "demo",
        create={
            "source": str(tmp_path),
            "mode": "docker",
            "store": "postgres",
            "port": 8000,
            "semantic": False,
        },
    ):
        pass

    with state_root_guard(state_root, exclusive=True):
        with pytest.raises(InstallError, match="cleanup is busy"):
            open_read_context(state_root, "demo")


def test_source_fingerprint_is_content_based_and_ignores_evidence(
    tmp_path: Path,
) -> None:
    source = source_tree(tmp_path)
    (source / "README.md").write_text("Cairn\n")
    before = cli.source_fingerprint(source)
    (source / "docs" / "evidence").mkdir(parents=True)
    (source / "docs" / "evidence" / "run.log").write_text("changing output")

    assert cli.source_fingerprint(source) == before

    (source / "src" / "cairn" / "__init__.py").write_text("VERSION = 2\n")
    assert cli.source_fingerprint(source) != before

    changed_source = source_tree(tmp_path / "other")
    (changed_source / "README.md").write_text("Changed package metadata\n")
    assert cli.source_fingerprint(changed_source) != cli.source_fingerprint(
        source_tree(tmp_path / "baseline")
    )

    (source / "deploy").mkdir()
    (source / "deploy" / "images.lock").write_text("image=first\n")
    image_fingerprint = cli.source_fingerprint(source)
    (source / "deploy" / "images.lock").write_text("image=second\n")
    assert cli.source_fingerprint(source) != image_fingerprint


def test_source_fingerprint_includes_rendered_kubernetes_manifest(
    tmp_path: Path,
) -> None:
    source = source_tree(tmp_path)
    rendered = source / "deploy" / "kustomize" / "rendered"
    rendered.mkdir(parents=True)
    manifest = rendered / "kubernetes.yaml"
    manifest.write_text("kind: Service\nmetadata:\n  name: cairn\n")

    before = cli.source_fingerprint(source)
    manifest.write_text("kind: Service\nmetadata:\n  name: changed-cairn\n")

    assert cli.source_fingerprint(source) != before


def test_source_fingerprint_refuses_symlinked_install_tree(tmp_path: Path) -> None:
    source = source_tree(tmp_path)
    real_package = source / "src" / "real-cairn"
    (source / "src" / "cairn").rename(real_package)
    (source / "src" / "cairn").symlink_to(real_package, target_is_directory=True)

    with pytest.raises(InstallError, match="symlink"):
        cli.source_fingerprint(source)


def test_resume_reuses_recorded_options_and_identifiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = source_tree(tmp_path)
    state_root = tmp_path / "state"
    captured: list[tuple[str, str, str, int, bool]] = []

    def run_install(ctx: object) -> None:
        captured.append(
            (
                ctx.run_id,  # type: ignore[attr-defined]
                ctx.instance_id,  # type: ignore[attr-defined]
                ctx.mode,  # type: ignore[attr-defined]
                ctx.port,  # type: ignore[attr-defined]
                ctx.semantic,  # type: ignore[attr-defined]
            )
        )

    install_workflow(monkeypatch, run_install=run_install)
    assert (
        cli.main(
            [
                "--non-interactive",
                "--mode",
                "docker",
                "--name",
                "demo",
                "--port",
                "8123",
                "--state-root",
                str(state_root),
            ],
            default_source=source,
        )
        == 0
    )
    assert cli.main(["resume", "--name", "demo", "--state-root", str(state_root)]) == 0
    assert captured == [captured[0], captured[0]]
    assert captured[0][2:] == ("docker", 8123, False)


@pytest.mark.parametrize("operation", ["status", "rollback"])
def test_recovery_operations_do_not_require_source(
    operation: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = source_tree(tmp_path)
    state_root = tmp_path / "state"
    called: list[str] = []
    install_workflow(monkeypatch)
    assert (
        cli.main(
            [
                "--non-interactive",
                "--mode",
                "docker",
                "--name",
                "demo",
                "--state-root",
                str(state_root),
            ],
            default_source=source,
        )
        == 0
    )
    source.rename(tmp_path / "source-gone")
    install_workflow(
        monkeypatch,
        status_install=lambda ctx: called.append("status"),
        rollback_install=lambda ctx: called.append("rollback"),
    )

    assert cli.main([operation, "--name", "demo", "--state-root", str(state_root)]) == 0
    assert called == [operation]


def test_source_launcher_runs_without_an_installed_package(tmp_path: Path) -> None:
    launcher = Path(__file__).parents[2] / "cairn-install"
    result = subprocess.run(
        [str(launcher), "--help"],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert "Guided Cairn installer" in result.stdout


def test_sigterm_stops_active_child_before_releasing_lock(tmp_path: Path) -> None:
    """The child is held inside its own SIGTERM handler, a point the test
    controls: a second installer is refused the lock there, and takes it
    once the child has gone."""
    source = source_tree(tmp_path)
    state_root = tmp_path / "state"
    child_pid_file = tmp_path / "child.pid"
    child_stopping = tmp_path / "child.stopping"
    child_may_go = tmp_path / "child.may-go"
    # The pid is written whole under another name and renamed into place:
    # the file the test waits for never exists empty or half written.
    child_program = (
        "import os,signal,time\n"
        "from pathlib import Path\n"
        "def stop(*_):\n"
        f"    Path({str(child_stopping)!r}).touch()\n"
        f"    while not Path({str(child_may_go)!r}).exists(): time.sleep(0.01)\n"
        "    os._exit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        f"ready = Path({str(child_pid_file)!r}); "
        "partial = ready.with_name(ready.name + '.partial'); "
        "partial.write_text(str(os.getpid())); os.replace(partial, ready); "
        "time.sleep(60)"
    )
    program = f"""
import sys
from pathlib import Path
from cairn_install import cli, workflow

def run_install(ctx):
    ctx.command([sys.executable, '-c', {child_program!r}], cwd=ctx.directory)

workflow.run_install = run_install
raise SystemExit(cli.main([
    '--non-interactive', '--mode', 'docker', '--name', 'signal-test',
    '--state-root', {str(state_root)!r}
], default_source=Path({str(source)!r})))
"""
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(Path(__file__).parents[2] / "src")
    # Entered, so that its pipes are closed however the test ends: left to
    # the collector, a failure's open pipes would be reported against
    # whichever later test it happened to run in.
    with subprocess.Popen(
        [sys.executable, "-c", program],
        cwd=Path(__file__).parents[2],
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        child_pid: int | None = None
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not child_pid_file.exists():
                if process.poll() is not None:
                    break
                time.sleep(0.02)
            assert child_pid_file.exists(), process.communicate(timeout=1)
            child_pid = int(child_pid_file.read_text())

            process.send_signal(signal.SIGTERM)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not child_stopping.exists():
                time.sleep(0.01)
            assert child_stopping.exists(), "the child was never told to stop"
            # The installer kills a child that outstays its five seconds'
            # grace, so this is asked at once, and once.
            with pytest.raises(InstallError, match="another installer is using"):
                with open_context(state_root, "signal-test"):
                    pass
            os.kill(child_pid, 0)  # it was still there when that was refused
            child_may_go.touch()
            _stdout, stderr = process.communicate(timeout=10)

            assert process.returncode == 2
            assert "interrupted" in stderr
            with pytest.raises(ProcessLookupError):
                os.kill(child_pid, 0)
            with open_context(state_root, "signal-test") as ctx:
                assert ctx.state["run_id"]
                assert ctx.state["instance_id"]
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def test_main_restores_signal_handlers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = source_tree(tmp_path)
    install_workflow(monkeypatch)
    previous = {
        number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGHUP)
    }

    assert (
        cli.main(
            [
                "--non-interactive",
                "--mode",
                "docker",
                "--name",
                "restore",
                "--state-root",
                str(tmp_path / "state"),
            ],
            default_source=source,
        )
        == 0
    )

    assert {number: signal.getsignal(number) for number in previous} == previous


def test_main_outside_main_thread_does_not_install_signal_handlers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = source_tree(tmp_path)
    install_workflow(monkeypatch)
    monkeypatch.setattr(
        signal,
        "signal",
        lambda *args: pytest.fail("signal handlers touched outside main thread"),
    )
    results: list[int] = []
    worker = threading.Thread(
        target=lambda: results.append(
            cli.main(
                [
                    "--non-interactive",
                    "--mode",
                    "docker",
                    "--name",
                    "threaded",
                    "--state-root",
                    str(tmp_path / "thread-state"),
                ],
                default_source=source,
            )
        ),
        # A run that never ends fails this test and does not keep pytest.
        daemon=True,
    )

    worker.start()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert results == [0]


def test_resume_reports_expired_garden_authority_before_rechecking_the_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unchanged file whose expires_at has passed needs recovery, not editing."""
    from cairn_install import garden

    monkeypatch.setattr(cli, "platform", SimpleNamespace(system=lambda: "Linux"))
    source = source_tree(tmp_path)
    options = garden_options(expires_at="2000-01-01T00:00:00.000000Z")
    calls: list[int] = []

    def load_options(path: object, mode: object) -> dict[str, object]:
        calls.append(1)
        if len(calls) > 1:
            raise InstallError(
                "Invalid Garden options: expires_at must be in the future"
            )
        return dict(options)

    monkeypatch.setattr(garden, "load_options", load_options)
    install_workflow(monkeypatch)
    arguments = [
        "--non-interactive",
        "--mode",
        "docker",
        "--name",
        "demo",
        "--garden-config",
        str(tmp_path / "garden.json"),
        "--state-root",
        str(tmp_path / "state"),
    ]
    assert cli.main(arguments, default_source=source) == 0
    resume = [
        "resume",
        "--non-interactive",
        "--name",
        "demo",
        "--garden-config",
        str(tmp_path / "garden.json"),
        "--state-root",
        str(tmp_path / "state"),
    ]
    assert cli.main(resume, default_source=source) == 2
    error = capsys.readouterr().err
    assert "Garden authority has expired; explicit recovery is required" in error
    assert "expires_at must be in the future" not in error


# The list as Cairn 2.0.6 shipped it. A record made by that installer holds a
# digest computed over these inputs from its own checkout.
_CAIRN_2_FINGERPRINT_FILES = (
    "pyproject.toml",
    "uv.lock",
    "Dockerfile",
    ".dockerignore",
    "README.md",
    "LICENSE.md",
    "LICENSE-Apache-2.0.txt",
    "NOTICE.md",
    "deploy/images.lock",
    "deploy/kustomize/rendered/kubernetes.yaml",
    "deploy/kustomize/rendered/kubernetes-retrieval.yaml",
    "integrations/codex/cairn-memory/SKILL.md",
    "integrations/claude/cairn-memory/SKILL.md",
    "garden/go.mod",
    "garden/go.sum",
    "garden/main.go",
    "garden/Dockerfile",
)


def test_the_fingerprint_keeps_every_input_a_cairn_2_record_was_made_with(
    tmp_path: Path,
) -> None:
    """Resume and the Garden operations re-hash the recorded checkout with the
    current list, so an entry dropped from it refuses every older record."""
    assert set(_CAIRN_2_FINGERPRINT_FILES) <= set(cli.FINGERPRINT_FILES)
    assert [
        name for name in cli.FINGERPRINT_FILES if name in _CAIRN_2_FINGERPRINT_FILES
    ] == list(_CAIRN_2_FINGERPRINT_FILES)

    source = tmp_path / "source"
    retrieval = source / "deploy/kustomize/rendered/kubernetes-retrieval.yaml"
    retrieval.parent.mkdir(parents=True)
    assert retrieval not in cli._fingerprint_paths(source)
    retrieval.write_text("kind: List\n")
    assert retrieval in cli._fingerprint_paths(source)


# Converted from test_garden_native.py's macOS Garden refusals: cairn-install
# now refuses every non-Linux platform, Garden or not, before any change.
def test_non_linux_refuses_install_before_creating_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "platform", SimpleNamespace(system=lambda: "Darwin"))
    install_workflow(
        monkeypatch, run_install=lambda ctx: pytest.fail("workflow must not run")
    )
    state = tmp_path / "state"
    assert (
        cli.main(
            [
                "install",
                "--garden-config",
                str(tmp_path / "garden.json"),
                "--name",
                "mac",
                "--port",
                "18231",
                "--state-root",
                str(state),
                "--non-interactive",
            ],
            default_source=source_tree(tmp_path),
        )
        == 2
    )
    assert (
        "[unsupported_platform]: cairn-install supports Linux only; macOS support "
        "was removed in v3.0.0"
    ) in capsys.readouterr().err
    assert not state.exists()


@pytest.mark.parametrize(
    "operation",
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
    ids=lambda value: value[0],
)
def test_non_linux_refuses_a_retained_installation_before_any_change(
    operation: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = source_tree(tmp_path)
    state_root = tmp_path / "state"
    with open_context(
        state_root,
        "mac",
        create={
            "mode": "docker",
            "store": "postgres",
            "port": 18231,
            "semantic": False,
            "source": str(source),
            "source_fingerprint": cli.source_fingerprint(source),
            "garden": {"options": garden_options()},
        },
    ):
        pass
    saved = (state_root / "mac" / "state.json").read_bytes()
    monkeypatch.setattr(cli, "platform", SimpleNamespace(system=lambda: "Darwin"))
    install_workflow(
        monkeypatch,
        run_install=lambda ctx: pytest.fail("workflow must not run"),
        rollback_install=lambda ctx: pytest.fail("workflow must not run"),
    )
    arguments = [*operation, "--name", "mac", "--state-root", str(state_root)]
    assert cli.main([*arguments, "--non-interactive"]) == 2
    assert "[unsupported_platform]" in capsys.readouterr().err
    assert (state_root / "mac" / "state.json").read_bytes() == saved

    # Reading the record needs no Linux host.
    assert cli.main(["status", "--name", "mac", "--state-root", str(state_root)]) == 0
    assert cli.main(["ls", "--state-root", str(state_root)]) == 0
    assert (state_root / "mac" / "state.json").read_bytes() == saved
