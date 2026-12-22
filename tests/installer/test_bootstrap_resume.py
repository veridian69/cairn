import json
import os
import pty
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from cairn_install.bootstrap import bootstrap
from cairn_install.core import Context, InstallError, open_context

TOKEN = "cairn1.12345678-1234-4234-8234-123456789abc." + "a" * 43
OTHER_TOKEN = "cairn1.87654321-4321-4321-8321-cba987654321." + "b" * 43


class FakeBackend:
    def lifecycle_argv(self, operation: str) -> list[str]:
        return [operation]

    def settle_mint(self, wait: float) -> None:
        pass


def _context(tmp_path: Path) -> Context:
    ctx = open_context(
        tmp_path / "state",
        "demo",
        create={
            "source": str(tmp_path),
            "mode": "docker",
            "store": "postgres",
            "port": 19000,
            "semantic": False,
        },
    )
    # The store stage runs before bootstrap.
    ctx.state["steps"]["store"] = "complete"
    return ctx


def _lifecycle(ctx: Context, calls: list[str]) -> Callable[..., str]:
    def command(argv: list[str], **kwargs: Any) -> str:
        calls.append(argv[0])
        return json.dumps(
            {
                "status": "ok",
                "operation": argv[0],
                "instance_id": ctx.instance_id,
                "realm_count": 1,
            }
        )

    return command


def _record_completed_bootstrap(
    ctx: Context, *, capture_payload: dict[str, Any] | None = None
) -> tuple[Path, Path]:
    capture = ctx.root / "credentials" / "bootstrap.json"
    credential = ctx.root / "credentials" / "admin.token"
    payload = capture_payload or {
        "status": "ok",
        "operation": "bootstrap",
        "instance_id": ctx.instance_id,
        "realm_id": "local",
        "token": TOKEN,
    }
    ctx.state["bootstrap_intent"] = str(capture)
    ctx.save()
    ctx.write_file(capture, json.dumps(payload), secret=True)
    ctx.write_file(credential, TOKEN + "\n", secret=True)
    return capture, credential


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("instance_id", "wrong-instance"),
        ("operation", "recover"),
        ("realm_id", "other"),
        ("token", OTHER_TOKEN),
    ],
)
def test_resume_rejects_admin_token_when_bootstrap_capture_disagrees(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: str,
) -> None:
    with _context(tmp_path) as ctx:
        payload = {
            "status": "ok",
            "operation": "bootstrap",
            "instance_id": ctx.instance_id,
            "realm_id": "local",
            "token": TOKEN,
        }
        payload[field] = value
        capture, credential = _record_completed_bootstrap(ctx, capture_payload=payload)
        before = (capture.read_bytes(), credential.read_bytes())
        calls: list[str] = []
        monkeypatch.setattr(ctx, "command", _lifecycle(ctx, calls))

        with pytest.raises(InstallError):
            bootstrap(ctx, FakeBackend())

        assert (capture.read_bytes(), credential.read_bytes()) == before
        assert "bootstrap" not in calls
        log = (ctx.directory / "commands.log").read_text()
        assert TOKEN not in log
        assert OTHER_TOKEN not in log


def test_resume_rejects_missing_recorded_bootstrap_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _context(tmp_path) as ctx:
        capture, credential = _record_completed_bootstrap(ctx)
        capture.unlink()
        before = credential.read_bytes()
        calls: list[str] = []
        monkeypatch.setattr(ctx, "command", _lifecycle(ctx, calls))

        with pytest.raises(InstallError):
            bootstrap(ctx, FakeBackend())

        assert not capture.exists()
        assert credential.read_bytes() == before
        assert "bootstrap" not in calls


def test_resume_accepts_matching_recorded_capture_created_by_bootstrap_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _context(tmp_path) as ctx:
        capture, credential = _record_completed_bootstrap(ctx)
        del ctx.state["owned_files"][str(capture)]
        del ctx.state["file_intents"][str(capture)]
        ctx.save()
        calls: list[str] = []
        monkeypatch.setattr(ctx, "command", _lifecycle(ctx, calls))

        bootstrap(ctx, FakeBackend())

        assert ctx.read_secret(capture)
        assert ctx.read_secret(credential) == TOKEN
        assert "bootstrap" not in calls


def test_resume_rejects_unowned_bootstrap_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _context(tmp_path) as ctx:
        capture, credential = _record_completed_bootstrap(ctx)
        del ctx.state["bootstrap_intent"]
        del ctx.state["owned_files"][str(capture)]
        del ctx.state["file_intents"][str(capture)]
        ctx.save()
        calls: list[str] = []
        monkeypatch.setattr(ctx, "command", _lifecycle(ctx, calls))

        with pytest.raises(InstallError, match="Unowned bootstrap capture"):
            bootstrap(ctx, FakeBackend())

        assert credential.read_text().strip() == TOKEN
        assert "bootstrap" not in calls


@pytest.mark.parametrize("settled", [True, False])
def test_a_failed_mint_settles_its_one_off_before_it_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settled: bool
) -> None:
    with _context(tmp_path) as ctx:
        calls: list[Any] = []

        def command(argv: list[str], **kwargs: Any) -> str:
            calls.append((argv[0], kwargs.get("finish_seconds")))
            if argv[0] == "bootstrap":
                raise InstallError("Command interrupted", "interrupted")
            return json.dumps(
                {
                    "status": "ok",
                    "operation": argv[0],
                    "instance_id": ctx.instance_id,
                    "realm_count": 0,
                }
            )

        class Backend(FakeBackend):
            def settle_mint(self, wait: float) -> None:
                calls.append(("settle", wait))
                if not settled:
                    raise InstallError("one-off left behind")

        monkeypatch.setattr(ctx, "command", command)
        with pytest.raises(InstallError, match="Command interrupted") as stopped:
            bootstrap(ctx, Backend())
        assert stopped.value.code == "interrupted"
        assert ("one-off left behind" in str(stopped.value)) is not settled
        assert calls == [
            ("check-config", None),
            ("verify", None),
            ("bootstrap", 30),
            ("settle", 0),
        ]


# A docker that keeps one minting one-off until it is removed or finishes.
DOCKER = """#!{python}
import json, os, pathlib, sys, time
here = pathlib.Path({here!r})
args = sys.argv[1:]
with open(here / "docker.log", "a") as log:
    log.write(" ".join(args) + chr(10))
alive = here / "alive"
if args[:2] == ["container", "ls"]:
    print("left" if alive.exists() else "", end="")
elif args[:2] == ["container", "inspect"]:
    print((here / "labels").read_text())
elif args[:2] == ["container", "rm"]:
    alive.unlink()
elif "run" in args:
    operation = args[args.index("--config") - 1]
    answer = dict(status="ok", operation=operation, realm_count=0,
                  instance_id=(here / "instance").read_text(),
                  realm_id="local", token={token!r})
    if operation == "bootstrap":
        alive.touch()
        time.sleep({needs})
        alive.unlink(missing_ok=True)
    print(json.dumps(answer))
"""

INSTALLER = """
import json, sys
from pathlib import Path
from cairn_install import cli, docker, workflow

here = Path(sys.argv[1])

class Backend(docker.Backend):
    def validate_ownership(self, **kwargs): pass
    def preflight(self): pass
    def prepare(self): pass
    def provision_store(self): pass
    def is_running(self): return False
    def __init__(self, ctx):
        super().__init__(ctx)
        (here / "instance").write_text(ctx.instance_id)
        (here / "labels").write_text(json.dumps(self._owner_labels))

workflow.backend = Backend
raise SystemExit(cli.main([
    "--non-interactive", "--mode", "docker", "--name", "demo",
    "--state-root", str(here / "state"),
], default_source=here / "source"))
"""


@pytest.mark.parametrize("output", ["closed pipe", "hung-up terminal"])
@pytest.mark.parametrize(
    ("number", "needs", "captured"),
    [
        # A second Ctrl-C ends the wait, and the one-off is removed.
        (signal.SIGINT, 60, False),
        # A closed terminal may send SIGHUP twice: still one interrupt.
        (signal.SIGHUP, 3, True),
    ],
)
def test_an_interrupted_mint_is_settled_when_nothing_can_be_printed(
    tmp_path: Path, output: str, number: int, needs: int, captured: bool
) -> None:
    from .test_cli import source_tree

    source_tree(tmp_path)
    stub = tmp_path / "bin" / "docker"
    stub.parent.mkdir()
    stub.write_text(
        DOCKER.format(
            python=sys.executable, here=str(tmp_path), token=TOKEN, needs=needs
        )
    )
    stub.chmod(0o755)
    reader, writer = os.pipe() if output == "closed pipe" else pty.openpty()
    environment = os.environ | {
        "PATH": f"{stub.parent}:{os.environ['PATH']}",
        "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
    }
    with subprocess.Popen(
        [sys.executable, "-c", INSTALLER, str(tmp_path)],
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=writer,
        stderr=writer,
        start_new_session=True,
    ) as process:
        try:
            os.close(writer)
            deadline = time.monotonic() + 20
            while not (tmp_path / "alive").exists():
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.05)
            os.close(reader)
            for _ in range(2):
                process.send_signal(number)
                time.sleep(0.5)
            assert process.wait(timeout=20) == 2
        finally:
            if process.poll() is None:
                process.kill()
    assert not (tmp_path / "alive").exists()
    log = (tmp_path / "docker.log").read_text().splitlines()
    assert ("container rm --force left" in log) is not captured
    root = tmp_path / "state" / "demo"
    state = json.loads((root / "state.json").read_text())
    assert state["status"] == "failed"
    assert "interrupted" in state["last_error"]
    capture = (root / "instance" / "credentials" / "bootstrap.json").read_text()
    assert (TOKEN in capture) is captured
    assert "Installation stopped" in (root / "commands.log").read_text()
