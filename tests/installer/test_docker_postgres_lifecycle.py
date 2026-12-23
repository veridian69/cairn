"""The guided Docker lifecycle on a PostgreSQL store, against a simulated daemon.

Nothing here starts Docker or a database. The simulation runs the shipped
store commands' file contract (`store secrets` writes 0600 files the effective
user owns) and counts what a real server would do (a database created once).
"""

from __future__ import annotations

import json
import os
import platform
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from cairn_install import cli, docker, workflow
from cairn_install.bootstrap import bootstrap
from cairn_install.core import Context, InstallError, open_context
from cairn_install.docker import Backend
from cairn_install.docker_assets import render_compose, render_pg_hba

from .pg_support import (
    POSTGRES_IMAGE,
    PULLED_ID,
    SECRET_NAMES,
    store_secrets,
    store_secrets_directory,
    write_image_pins,
)
from .test_docker_garden import (
    DockerSim,
    Interrupted,
    _filter_value,
    _record_garden,
)

PORT = 18090
TOKEN = "cairn1.12345678-1234-4234-8234-123456789abc." + "t" * 43


class PgSim(DockerSim):
    """DockerSim plus the project network, `compose run`/`down` and the store commands."""

    def __init__(self) -> None:
        super().__init__()
        self.networks: dict[str, dict[str, str]] = {}
        self.security = '["name=seccomp,profile=builtin","name=cgroupns"]'
        self.private: list[tuple[list[str], bool]] = []
        self.databases_created = 0
        self.bootstrapped = False
        self.migrations = 0
        self.migrated = False
        self.realms = 0

    def command(self, argv: Sequence[str], **kwargs: Any) -> str:
        self.private.append((list(argv), bool(kwargs.get("private"))))
        output = super().command(argv)
        capture = kwargs.get("stdout_path")
        if capture is not None:
            descriptor = os.open(capture, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                stream.write(output)
            return ""
        return output

    def _run(self, command: list[str]) -> str:
        if command[:3] == ["docker", "version", "--format"]:
            return "29.0.0 29.0.0\n"
        if command[:3] == ["docker", "compose", "version"]:
            return "2.40.0\n"
        if command[:2] == ["docker", "info"]:
            if "{{json .SecurityOptions}}" in command:
                return self.security
            return "linux x86_64\n"
        if command[:3] == ["docker", "network", "ls"]:
            name = (_filter_value(command, "name=") or "").strip("^$")
            return name if name in self.networks else ""
        if command[:3] == ["docker", "network", "inspect"]:
            return json.dumps(self.networks[command[-1]])
        if command[:3] == ["docker", "network", "rm"]:
            del self.networks[command[-1]]
            return ""
        if command[:2] == ["docker", "run"] and "store" in command:
            return self._store(command)
        return super()._run(command)

    def _compose(self, command: list[str]) -> str:
        document = _compose_document(command)
        project = command[command.index("-p") + 1]
        profiles, rest = _compose_invocation(command)
        verb = rest[0]
        if verb in {"up", "create"}:
            self.networks.setdefault(
                f"{project}_default",
                dict(document["networks"]["default"]["labels"])
                | {"com.docker.compose.project": project},
            )
        if verb == "down":
            assert "-v" not in rest and "--volumes" not in rest
            services = document["services"]
            for identifier, container in list(self.containers.items()):
                if container.get("name") == MINT:
                    continue  # Compose leaves a running one-off alone.
                wanted = services.get(container["service"], {}).get("profiles")
                if not wanted or set(wanted) & profiles:
                    del self.containers[identifier]
            if all(c["labels"] == {} for c in self.containers.values()):
                self.networks.pop(f"{project}_default", None)
            return ""
        if verb == "run":
            return self._lifecycle(command, rest[1:], project, document)
        return super()._compose(command)

    def _lifecycle(
        self,
        command: list[str],
        arguments: list[str],
        project: str,
        document: dict[str, Any],
    ) -> str:
        arguments = _service_arguments(arguments)
        assert arguments[0] == "cairn", "postgres needs Compose deps"
        operation = arguments[1]
        if "postgres" in document["services"]:
            # Without --no-deps Compose starts the healthy dependency first.
            self._up(document, project, set(), ["postgres"])
        assert self._running("postgres"), "the catalogue is not reachable"
        if operation == "check-config":
            return json.dumps({"status": "ok", "instance_id": self.instance_id})
        if operation == "verify":
            return json.dumps(
                {
                    "status": "ok",
                    "operation": "verify",
                    "instance_id": self.instance_id,
                    "realm_count": self.realms,
                }
            )
        if operation == "bootstrap":
            assert self.migrated
            self.realms += 1
            return json.dumps(
                {
                    "status": "ok",
                    "operation": "bootstrap",
                    "instance_id": self.instance_id,
                    "realm_id": "local",
                    "token": TOKEN,
                }
            )
        raise InstallError(f"refused on PostgreSQL: {operation}")

    def _running(self, service: str) -> bool:
        return any(
            c["service"] == service and c["running"] for c in self.containers.values()
        )

    def _store(self, command: list[str]) -> str:
        assert command[command.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
        mounts = [
            command[index + 1]
            for index, value in enumerate(command)
            if value == "--mount"
        ]
        _, secret_mount = store_secrets_directory(command)
        index = command.index("store")
        operation = command[index + 1]
        network = command[command.index("--network") + 1]
        if operation == "secrets":
            assert network == "none" and not secret_mount.endswith(",readonly")
            return store_secrets(command)
        assert network.endswith("_default") and network in self.networks
        assert self._running("postgres"), "postgres is not running"
        if operation == "bootstrap":
            assert not secret_mount.endswith(",readonly")
            outcome = "current"
            if not self.bootstrapped:
                self.databases_created += 1
                self.bootstrapped = True
                outcome = "created"
            return json.dumps(
                {"status": "ok", "operation": "bootstrap", "outcome": outcome}
            )
        if operation == "migrate":
            assert self.bootstrapped and secret_mount.endswith(",readonly")
            assert any("target=/etc/cairn/config.yaml" in m for m in mounts)
            outcome = "current" if self.migrated else "created"
            self.migrations += 1
            self.migrated = True
            return json.dumps(
                {"status": "ok", "operation": "migrate", "outcome": outcome}
            )
        raise InstallError(f"unsupported store command: {operation}")

    instance_id = ""


def _compose_document(command: list[str]) -> dict[str, Any]:
    import yaml

    loaded: dict[str, Any] = yaml.safe_load(
        Path(command[command.index("-f") + 1]).read_text()
    )
    return loaded


def _compose_invocation(command: list[str]) -> tuple[set[str], list[str]]:
    rest = command[command.index("-p") + 2 :]
    profiles: set[str] = set()
    overrides: list[str] = []
    while rest and rest[0] in {"-f", "--profile"}:
        if rest[0] == "--profile":
            profiles.add(rest[1])
        else:
            overrides.append(rest[1])
        rest = rest[2:]
    # Only the two one-offs that print a token run without Docker logging. The
    # override on anything else would silence a long-running service.
    minting = rest[0] == "run" and _service_arguments(rest[1:])[1] in {
        "bootstrap",
        "recover",
    }
    override = Path(command[command.index("-f") + 1]).with_name("compose.mint.yaml")
    assert overrides == ([str(override)] if minting else []), command
    return profiles, rest


def _service_arguments(arguments: list[str]) -> list[str]:
    """What follows the options of `compose run`: the service and its command."""
    assert arguments[0] == "--rm", arguments
    return arguments[3:] if arguments[1] == "--name" else arguments[1:]


def _make_source(root: Path) -> None:
    source = root / "source"
    (source / "garden").mkdir(parents=True)
    (source / "Dockerfile").write_text("FROM scratch\n")
    (source / "garden" / "Dockerfile").write_text("FROM scratch\n")
    (source / "pyproject.toml").write_text(
        '[project]\nname = "drystane-cairn"\nversion = "7.8.9"\n'
    )
    write_image_pins(source)


def _open(root: Path, *, create: bool = False) -> Context:
    options: dict[str, Any] | None = None
    if create:
        options = {
            "mode": "docker",
            "port": PORT,
            "semantic": False,
            "source": str(root / "source"),
            "source_fingerprint": "a" * 64,
            "store": "postgres",
        }
    return open_context(root / "state", "alpha", create=options)


@pytest.fixture
def sim(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> PgSim:
    monkeypatch.setattr(Backend, "_bridge_preflight", lambda self: None)
    monkeypatch.setattr(docker, "_check_loopback_port", lambda port: None)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    _make_source(tmp_path)
    return PgSim()


def _bind(ctx: Context, sim: PgSim) -> Backend:
    ctx.command = sim.command  # type: ignore[method-assign]
    sim.instance_id = ctx.instance_id
    return Backend(ctx)


def _prepare_and_provision(root: Path, sim: PgSim) -> None:
    """What run_install repeats on every resume before bootstrap."""
    with _open(root, create=not (root / "state" / "alpha").exists()) as ctx:
        backend = _bind(ctx, sim)
        backend.preflight()
        backend.prepare()
        backend.provision_store()


def _secret_values(ctx: Context) -> dict[str, bytes]:
    directory = ctx.root / "postgres" / "secrets"
    return {name: (directory / name).read_bytes() for name in SECRET_NAMES}


def _store_operations(sim: PgSim) -> list[str]:
    return [
        command[command.index("store") + 1]
        for command in sim.log
        if command[:2] == ["docker", "run"] and "store" in command
    ]


def _summary(command: list[str]) -> str | None:
    """A short name for each command that changes Docker or the database."""
    if command[:2] == ["docker", "build"]:
        return "build"
    if command[:2] == ["docker", "run"] and "store" in command:
        return "store " + command[command.index("store") + 1]
    if command[:2] != ["docker", "compose"] or "-p" not in command:
        return None
    _, rest = _compose_invocation(command)
    verb = rest[0]
    if verb == "run":
        return "run " + _service_arguments(rest[1:])[1]
    if verb == "up":
        target = [a for a in rest[1:] if not a.startswith("-")]
        return "up " + (target[-1] if target else "all")
    if verb in {"create", "stop", "down", "config"}:
        return verb
    return None


def test_full_postgres_install_runs_every_stage_and_command_in_order(
    tmp_path: Path, sim: PgSim, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt = {"synthetic": "receipt"}

    def ingest(ctx: Context, token: str) -> dict[str, Any]:
        ctx.state["receipts"]["ingest"] = receipt
        return receipt

    monkeypatch.setattr(workflow, "ready", lambda ctx: TOKEN)
    monkeypatch.setattr(workflow, "ingest", ingest)
    monkeypatch.setattr(workflow, "verify_reads", lambda ctx, python, saved: None)
    with _open(tmp_path, create=True) as ctx:
        _bind(ctx, sim)
        workflow.run_install(ctx)
        values = _secret_values(ctx)
        state_text = (ctx.directory / "state.json").read_text()
        log_text = (ctx.directory / "commands.log").read_text()
        steps = list(ctx.state["steps"])
        status = ctx.state["status"]
        record = ctx.state["resources"]["docker"]
        secrets_mode = stat.S_IMODE((ctx.root / "postgres" / "secrets").stat().st_mode)
        hba = ctx.root / "postgres" / "pg_hba.conf"
        hba_text, hba_mode = hba.read_text(), stat.S_IMODE(hba.stat().st_mode)

    assert status == "verified"
    assert steps == [
        "preflight",
        "prepare",
        "store",
        "bootstrap",
        "start",
        "verify",
        "restart",
    ]
    assert [s for s in map(_summary, sim.log) if s is not None] == [
        "build",
        "store secrets",
        "config",
        "create",
        "up postgres",
        "store bootstrap",
        "store migrate",
        "up store-secret-init",
        "run check-config",
        "run verify",
        "run bootstrap",
        "up all",
        "stop",
        "up all",
    ]
    assert record["store"] == {
        "secrets": "complete",
        "bootstrap": "complete",
        "bootstrap_outcome": "created",
        "migrate": "complete",
        "migrate_outcome": "created",
        "publish": "complete",
    }
    assert record["postgres_image"] == POSTGRES_IMAGE
    assert sim.databases_created == 1 and sim.migrations == 1 and sim.realms == 1
    bootstrap_command = next(
        command for command in sim.log if _summary(command) == "run bootstrap"
    )
    assert bootstrap_command[-4:] == [
        "--realm",
        "local",
        "--label",
        "local-administrator",
    ]
    state = json.loads(state_text)
    assert "restored_from" not in state and "realm" not in state
    # One-off store containers: an init so none outlives a stopped installer,
    # and migration sees the CA certificate and the owner's password only.
    store_runs = {
        _summary(command): command
        for command in sim.log
        if (_summary(command) or "").startswith("store ")
    }
    assert set(store_runs) == {"store secrets", "store bootstrap", "store migrate"}
    for command in store_runs.values():
        # A docker option, so before the image and the command it runs.
        assert command[:4] == ["docker", "run", "--rm", "--init"]
    instance = tmp_path / "state" / "alpha" / "instance"
    migrate = store_runs["store migrate"]
    assert [
        migrate[index + 1]
        for index, argument in enumerate(migrate)
        if argument == "--mount"
    ] == [
        f"type=bind,source={instance}/postgres/secrets/ca.crt,"
        "target=/var/run/secrets/cairn-store/ca.crt,readonly",
        f"type=bind,source={instance}/postgres/secrets/cairn_owner,"
        "target=/var/run/secrets/cairn-store/cairn_owner,readonly",
        f"type=bind,source={instance}/config.yaml,"
        "target=/etc/cairn/config.yaml,readonly",
    ]
    # Every store command keeps its output out of the log.
    assert all(private for command, private in sim.private if "store" in command)
    assert secrets_mode == 0o700
    assert (hba_text, hba_mode) == (render_pg_hba(), 0o644)
    for name, value in values.items():
        text = value.decode().strip()
        assert len(text) > 20, name
        assert not any(text in " ".join(command) for command in sim.log), name
        assert text not in state_text, name
        assert text not in log_text, name
    compose = (tmp_path / "state" / "alpha" / "instance" / "compose.yaml").read_text()
    assert "POSTGRES_PASSWORD:" not in compose and "password_file:" not in compose


def test_resume_of_a_verified_installation_only_starts_it_with_a_replaced_ca(
    tmp_path: Path, sim: PgSim, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guide ends a CA replacement with ``resume``: it must neither
    generate secrets nor publish, so the new files stay as the guide left
    them, and the set-aside directory does not stop it."""

    def ingest(ctx: Context, token: str) -> dict[str, Any]:
        ctx.state["receipts"]["ingest"] = {"synthetic": "receipt"}
        return {"synthetic": "receipt"}

    monkeypatch.setattr(workflow, "ready", lambda ctx: TOKEN)
    monkeypatch.setattr(workflow, "ingest", ingest)
    monkeypatch.setattr(workflow, "validate_ingest", lambda receipt: None)
    monkeypatch.setattr(workflow, "verify_reads", lambda ctx, python, saved: None)
    with _open(tmp_path, create=True) as ctx:
        _bind(ctx, sim)
        workflow.run_install(ctx)
        secrets = ctx.root / "postgres" / "secrets"
        retired = ctx.root / "retired-tls"
        retired.mkdir(mode=0o700)
        for name in ("ca.key", "ca.crt", "server.key", "server.crt"):
            (secrets / name).rename(retired / name)
            (secrets / name).write_bytes(b"new " + name.encode())
            (secrets / name).chmod(0o600)
        replaced = _secret_values(ctx)
    done = len(sim.log)
    with _open(tmp_path) as ctx:
        _bind(ctx, sim)
        workflow.run_install(ctx)
        assert ctx.state["status"] == "verified"
        assert _secret_values(ctx) == replaced
    assert [s for s in map(_summary, sim.log[done:]) if s is not None] == ["up all"]


@pytest.mark.parametrize(
    ("point", "when", "repeated"),
    [
        # Secrets written, the run stopped before Compose created anything.
        ("store secrets", "after", ["secrets"]),
        # PostgreSQL healthy, never bootstrapped.
        ("store bootstrap", "before", []),
        # Bootstrapped, its completion not yet recorded: it runs once more.
        ("store bootstrap", "after", ["bootstrap"]),
        # Migrated, its completion not yet recorded.
        ("store migrate", "after", ["migrate"]),
        # Provisioned, Cairn's secrets not yet published.
        ("up store-secret-init", "before", []),
    ],
)
def test_resume_after_each_store_step_repeats_nothing_destructive(
    tmp_path: Path, sim: PgSim, point: str, when: str, repeated: list[str]
) -> None:
    sim.interrupt = (lambda command: _summary(command) == point, when)
    with pytest.raises(Interrupted):
        _prepare_and_provision(tmp_path, sim)
    with _open(tmp_path) as ctx:
        before = _secret_values(ctx)
        recorded = dict(ctx.state["resources"]["docker"].get("store", {}))
    first = _store_operations(sim)
    _prepare_and_provision(tmp_path, sim)
    with _open(tmp_path) as ctx:
        assert _secret_values(ctx) == before
        assert ctx.state["resources"]["docker"]["store"]["publish"] == "complete"
    resumed = _store_operations(sim)[len(first) :]
    # Secrets are re-validated on every run; bootstrap and migrate run again
    # only when their completion was not recorded.
    assert resumed[0] == "secrets"
    for step in ("bootstrap", "migrate"):
        expected = 0 if recorded.get(step) == "complete" else 1
        assert resumed.count(step) == expected, (step, recorded)
    assert all(step in resumed or step == "secrets" for step in repeated)
    assert sim.databases_created == 1
    assert sim.migrated
    assert {c["service"] for c in sim.containers.values()} == {
        "cairn",
        "postgres",
        "store-secret-init",
    }


def test_a_missing_generated_secret_is_refused_not_regenerated(
    tmp_path: Path, sim: PgSim
) -> None:
    _prepare_and_provision(tmp_path, sim)
    with _open(tmp_path) as ctx:
        (ctx.root / "postgres" / "secrets" / "cairn_owner").unlink()
    count = len(_store_operations(sim))
    with pytest.raises(InstallError, match="refusing to generate replacements"):
        _prepare_and_provision(tmp_path, sim)
    assert len(_store_operations(sim)) == count


def test_bootstrap_stage_never_runs_the_runtime_migrate_on_postgres(
    tmp_path: Path, sim: PgSim
) -> None:
    with _open(tmp_path, create=True) as ctx:
        backend = _bind(ctx, sim)
        with pytest.raises(InstallError, match="store migrate"):
            backend.lifecycle_argv("migrate")
        assert "--no-deps" not in backend.lifecycle_argv("verify")
        with pytest.raises(InstallError, match="not provisioned"):
            bootstrap(ctx, backend)
    assert sim.log == []


def test_preflight_refuses_rootless_and_remapped_docker(
    tmp_path: Path, sim: PgSim
) -> None:
    for options in ('["name=rootless"]', '["name=seccomp","name=userns"]'):
        sim.security = options
        with _open(tmp_path, create=True) as ctx:
            backend = _bind(ctx, sim)
            with pytest.raises(InstallError) as refused:
                backend.preflight()
            assert refused.value.code == "unsupported_docker"
            assert "PostgreSQL is the only store" in str(refused.value)
            assert "sqlite" not in str(refused.value).lower()
            assert "postgres_image" not in ctx.state["resources"]["docker"]


@pytest.mark.parametrize("refusal", ["rootless", "work-tree", "machine", "daemon"])
@pytest.mark.parametrize("prepared", [False, True])
def test_a_refusal_resume_cannot_pass_replaces_the_resume_advice(
    tmp_path: Path,
    sim: PgSim,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    refusal: str,
    prepared: bool,
) -> None:
    if refusal == "rootless":
        sim.security = '["name=rootless"]'
    elif refusal == "work-tree":
        (tmp_path / ".git").mkdir()
    elif refusal == "machine":
        monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    with _open(tmp_path, create=True) as ctx:
        backend = _bind(ctx, sim)
        if refusal == "daemon":
            command = backend._command
            monkeypatch.setattr(
                backend,
                "_command",
                lambda argv, **options: (
                    "linux aarch64"
                    if "{{.OSType}} {{.Architecture}}" in argv
                    else command(argv, **options)
                ),
            )
        monkeypatch.setattr(workflow, "backend", lambda ctx: backend)
        if prepared:
            # A later run may hold data, so blitz must never be the advice.
            ctx.state["steps"]["prepare"] = "complete"
        with pytest.raises(InstallError):
            workflow.run_install(ctx)
        output = capsys.readouterr().out
        assert ("Use resume with the same name" in output) == prepared
        assert ("cairn-install blitz --name alpha --state-root" in output) != prepared
        if not prepared:
            # The advice works: nothing exists yet, so blitz removes the record.
            assert workflow.blitz_install(ctx)["status"] == "deleted"
            assert not ctx.directory.exists()


def test_a_refusal_resume_can_pass_keeps_the_resume_advice(
    tmp_path: Path, sim: PgSim, capsys: pytest.CaptureFixture[str]
) -> None:
    with _open(tmp_path, create=True) as ctx:
        (ctx.source / "Dockerfile").unlink()
        _bind(ctx, sim)
        with pytest.raises(InstallError, match="no Dockerfile"):
            workflow.run_install(ctx)
    output = capsys.readouterr().out
    assert "Use resume with the same name" in output
    assert "blitz" not in output


def test_preflight_refuses_a_state_root_inside_a_git_work_tree(
    tmp_path: Path, sim: PgSim
) -> None:
    (tmp_path / ".git").mkdir()
    with _open(tmp_path, create=True) as ctx:
        with pytest.raises(InstallError, match="Git work tree"):
            _bind(ctx, sim).preflight()


def test_postgres_image_is_recorded_and_a_changed_pin_is_refused(
    tmp_path: Path, sim: PgSim
) -> None:
    with _open(tmp_path, create=True) as ctx:
        _bind(ctx, sim).preflight()
        assert ctx.state["resources"]["docker"]["postgres_image"] == POSTGRES_IMAGE
    (tmp_path / "source" / "deploy" / "images.lock").write_text(
        "POSTGRES_IMAGE=pgvector/pgvector@sha256:" + "c" * 64 + "\n"
    )
    with _open(tmp_path) as ctx:
        with pytest.raises(InstallError, match="differs from deploy/images.lock"):
            _bind(ctx, sim).preflight()


def test_ownership_rollback_and_blitz_cover_postgres_and_keep_the_pulled_image(
    tmp_path: Path, sim: PgSim
) -> None:
    _prepare_and_provision(tmp_path, sim)
    project = "cairn-install-alpha"
    with _open(tmp_path) as ctx:
        backend = _bind(ctx, sim)
        backend.start()
        backend.validate_ownership()
        record = ctx.state["resources"]["docker"]
        assert set(record["containers"]) == {"cairn", "postgres", "store-secret-init"}
        assert record["volumes"] == {
            short: f"{project}_{short}"
            for short in ("cairn-data", "pgdata", "store-secrets")
        }
        backend.rollback()
    down = next(c for c in sim.log if "down" in c)
    assert "--profile" in down and "store-init" in down
    assert sim.containers == {}
    assert set(sim.volumes) == {
        f"{project}_{short}" for short in ("cairn-data", "pgdata", "store-secrets")
    }
    with _open(tmp_path) as ctx:
        _bind(ctx, sim).blitz()
    assert sim.containers == {} and sim.volumes == {} and sim.networks == {}
    assert list(sim.images) == [PULLED_ID]
    assert not any(c[1:3] == ["image", "rm"] and PULLED_ID in c for c in sim.log)


def test_blitz_removes_running_postgres_containers_and_volumes(
    tmp_path: Path, sim: PgSim
) -> None:
    _prepare_and_provision(tmp_path, sim)
    with _open(tmp_path) as ctx:
        backend = _bind(ctx, sim)
        backend.start()
        backend.blitz()
    removed = {c[-1] for c in sim.log if c[1:3] == ["volume", "rm"]}
    assert removed == {
        "cairn-install-alpha_cairn-data",
        "cairn-install-alpha_pgdata",
        "cairn-install-alpha_store-secrets",
    }
    assert sim.containers == {} and list(sim.images) == [PULLED_ID]


def _expected_compose(ctx: Context, backend: Backend, *, garden: bool) -> str:
    return render_compose(
        image=backend.image,
        port=ctx.port,
        root=ctx.root,
        instance_id=ctx.instance_id,
        run_id=ctx.run_id,
        garden_image=backend.garden_image if garden else None,
        garden_port=18443,
        postgres_image=POSTGRES_IMAGE,
    )


def test_garden_add_and_remove_keep_the_postgres_services(
    tmp_path: Path, sim: PgSim, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cairn_install import garden

    monkeypatch.setattr(garden, "gateway_config", lambda ctx, **kw: {"fixed": kw})
    monkeypatch.setattr(
        garden,
        "require_listener_available",
        lambda port, *, wildcard, address=None: None,
    )
    _prepare_and_provision(tmp_path, sim)
    with _open(tmp_path) as ctx:
        backend = _bind(ctx, sim)
        backend.start()
        plain = (ctx.root / "compose.yaml").read_text()
        assert plain == _expected_compose(ctx, backend, garden=False)
        _record_garden(ctx)
        backend = _bind(ctx, sim)
        backend.garden_attach()
        backend.garden_prepare()
        backend.garden_start()
        attached = (ctx.root / "compose.yaml").read_text()
        assert attached == _expected_compose(ctx, backend, garden=True)
        backend.validate_ownership()
        assert {"postgres", "garden", "cairn"} <= set(
            ctx.state["resources"]["docker"]["volumes"]
        ) | set(ctx.state["resources"]["docker"]["containers"])
        assert "pgdata" in ctx.state["resources"]["docker"]["volumes"]
        backend.garden_stop()
        backend.garden_detach(delete_data=True)
        assert (ctx.root / "compose.yaml").read_text() == plain
        backend.validate_ownership()
        assert set(ctx.state["resources"]["docker"]["volumes"]) == {
            "cairn-data",
            "pgdata",
            "store-secrets",
        }
    assert sim.running_services() >= {"cairn", "postgres"}
    assert sim.databases_created == 1


def test_detach_without_a_pre_add_copy_renders_the_postgres_layout(
    tmp_path: Path, sim: PgSim
) -> None:
    _prepare_and_provision(tmp_path, sim)
    with _open(tmp_path) as ctx:
        backend = _bind(ctx, sim)
        backend._restore_pre_add_compose()  # noqa: SLF001
        assert (ctx.root / "compose.yaml").read_text() == _expected_compose(
            ctx, backend, garden=False
        )


# --- The command line -----------------------------------------------------------


def _cli_source(tmp_path: Path) -> Path:
    source = tmp_path / "cli-source"
    (source / "src" / "cairn").mkdir(parents=True)
    (source / "src" / "cairn" / "__init__.py").write_text("\n")
    (source / "pyproject.toml").write_text("[project]\nname='cairn'\n")
    return source


def _stub_workflow(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(
        workflow, "run_install", lambda ctx: calls.append(ctx.state.get("store"))
    )
    return calls


def _install(tmp_path: Path, source: Path, *extra: str) -> int:
    return cli.main(
        [
            "--non-interactive",
            "--mode",
            "docker",
            "--name",
            "demo",
            "--port",
            "19000",
            "--state-root",
            str(tmp_path / "state"),
            *extra,
        ],
        default_source=source,
    )


def _recorded(tmp_path: Path) -> dict[str, Any]:
    state: dict[str, Any] = json.loads(
        (tmp_path / "state" / "demo" / "state.json").read_text()
    )
    return state


@pytest.mark.parametrize("flag", [(), ("--store", "postgres")])
def test_store_is_recorded_for_a_docker_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: tuple[str, ...]
) -> None:
    calls = _stub_workflow(monkeypatch)
    assert _install(tmp_path, _cli_source(tmp_path), *flag) == 0
    assert _recorded(tmp_path)["store"] == "postgres"
    assert calls == ["postgres"]


def test_store_sqlite_is_refused_on_a_recorded_installation_before_any_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls = _stub_workflow(monkeypatch)
    source = _cli_source(tmp_path)
    assert _install(tmp_path, source, "--store", "postgres") == 0
    path = tmp_path / "state" / "demo" / "state.json"
    before = (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns)
    state_root = str(tmp_path / "state")
    capsys.readouterr()
    removed = (
        "[invalid_arguments]: argument --store: store sqlite was removed in "
        "v3.0.0; postgres is the only store"
    )

    assert (
        cli.main(
            [
                "resume",
                "--name",
                "demo",
                "--store",
                "sqlite",
                "--state-root",
                state_root,
            ]
        )
        == 2
    )
    assert removed in capsys.readouterr().err
    assert _install(tmp_path, source, "--store", "sqlite") == 2
    assert removed in capsys.readouterr().err
    assert calls == ["postgres"]
    assert (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) == before

    assert (
        cli.main(
            [
                "resume",
                "--name",
                "demo",
                "--store",
                "postgres",
                "--state-root",
                state_root,
            ]
        )
        == 0
    )
    assert calls == ["postgres", "postgres"]


def test_a_docker_record_without_a_store_is_sqlite_and_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Never reinterpreted as the PostgreSQL default, with or without --store."""
    calls = _stub_workflow(monkeypatch)
    source = _cli_source(tmp_path)
    assert _install(tmp_path, source) == 0
    path = tmp_path / "state" / "demo" / "state.json"
    state = json.loads(path.read_text())
    del state["store"]
    path.write_text(json.dumps(state))
    state_root = str(tmp_path / "state")
    capsys.readouterr()

    for arguments in (
        ["resume", "--store", "postgres"],
        ["resume"],
    ):
        code = cli.main(
            [*arguments, "--name", "demo", "--state-root", state_root],
            default_source=source,
        )
        assert code == 2
        assert "[store_removed]" in capsys.readouterr().err
    assert _install(tmp_path, source) == 2
    assert "[store_removed]" in capsys.readouterr().err
    assert _install(tmp_path, source, "--store", "postgres") == 2
    assert "[store_removed]" in capsys.readouterr().err
    assert calls == ["postgres"]
    assert "store" not in json.loads(path.read_text())


def test_install_repeated_without_a_store_keeps_the_recorded_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The default applies to a new record only, never to an existing one."""
    calls = _stub_workflow(monkeypatch)
    source = _cli_source(tmp_path)
    assert _install(tmp_path, source, "--store", "postgres") == 0
    before = _recorded(tmp_path)
    capsys.readouterr()

    assert _install(tmp_path, source) == 0
    assert "Catalogue store: postgres" in capsys.readouterr().out
    assert _recorded(tmp_path)["store"] == before["store"] == "postgres"
    assert calls == ["postgres", "postgres"]


@pytest.mark.parametrize("operation", ["rollback", "blitz", "status", "garden-add"])
def test_store_is_only_valid_with_install_or_resume(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], operation: str
) -> None:
    code = cli.main(
        [
            operation,
            "--name",
            "demo",
            "--store",
            "postgres",
            "--state-root",
            str(tmp_path),
        ]
    )
    assert code == 2
    assert "--store is only valid with install or resume" in capsys.readouterr().err


MINT = "cairn-install-alpha-mint"


@pytest.mark.parametrize("committed", [False, True])
def test_resume_settles_a_leftover_minting_one_off_before_it_counts(
    tmp_path: Path, sim: PgSim, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    """The installer was killed; its one-off may still be running."""
    monkeypatch.setattr("cairn_install.bootstrap.MINT_FINISH_SECONDS", 0)
    _prepare_and_provision(tmp_path, sim)
    sim.interrupt = (
        lambda command: _summary(command) == "run bootstrap",
        "after" if committed else "before",
    )
    with _open(tmp_path) as ctx:
        ctx.state["steps"]["store"] = "complete"
        with pytest.raises(Interrupted):
            bootstrap(ctx, _bind(ctx, sim))
        cairn = next(c for c in sim.containers.values() if c["service"] == "cairn")
        sim.containers["left"] = cairn | {"id": "left", "name": MINT, "running": True}
    sim.log.clear()
    with _open(tmp_path) as ctx:
        backend = _bind(ctx, sim)
        if committed:
            with pytest.raises(InstallError) as refused:
                bootstrap(ctx, backend)
            assert refused.value.code == "needs_credential_recovery"
        else:
            bootstrap(ctx, backend)
    assert "left" not in sim.containers
    removal = sim.log.index(["docker", "container", "rm", "--force", "left"])
    verify = next(i for i, c in enumerate(sim.log) if _summary(c) == "run verify")
    assert removal < verify
    assert sim.realms == 1


def test_a_foreign_container_under_the_minting_name_is_refused(
    tmp_path: Path, sim: PgSim
) -> None:
    _prepare_and_provision(tmp_path, sim)
    cairn = next(c for c in sim.containers.values() if c["service"] == "cairn")
    sim.containers["other"] = cairn | {"id": "other", "name": MINT, "labels": {}}
    with _open(tmp_path) as ctx:
        with pytest.raises(InstallError, match="Refusing foreign Docker container"):
            # At once: there is nothing of ours to wait for.
            _bind(ctx, sim).settle_mint(30)
        _bind(ctx, sim).rollback()
    assert list(sim.containers) == ["other"]


def test_a_one_off_docker_cannot_remove_is_named(
    tmp_path: Path, sim: PgSim, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare_and_provision(tmp_path, sim)
    cairn = next(c for c in sim.containers.values() if c["service"] == "cairn")
    sim.containers["left"] = cairn | {"id": "left", "name": MINT}
    clock = iter(range(0, 1000, 4))
    monkeypatch.setattr("cairn_install.docker.time.monotonic", lambda: next(clock))
    monkeypatch.setattr("cairn_install.docker.time.sleep", lambda seconds: None)
    with _open(tmp_path) as ctx:
        backend = _bind(ctx, sim)

        def stuck(argv: Sequence[str], **kwargs: Any) -> str:
            if list(argv[1:3]) == ["container", "rm"]:
                raise InstallError("daemon busy")
            return sim.command(argv, **kwargs)

        ctx.command = stuck  # type: ignore[method-assign]
        with pytest.raises(InstallError, match=f"docker rm --force {MINT}"):
            backend.settle_mint(0)


def test_only_minting_one_offs_carry_the_no_logging_override(
    tmp_path: Path, sim: PgSim
) -> None:
    with _open(tmp_path, create=True) as ctx:
        backend = _bind(ctx, sim)
        for operation in ("bootstrap", "recover"):
            assert _summary(backend.lifecycle_argv(operation)) == f"run {operation}"
        plain = [
            backend.lifecycle_argv("check-config"),
            backend.lifecycle_argv("verify"),
            [*backend._all_compose, "up", "--detach"],
        ]
        for command in plain:
            assert not any("compose.mint.yaml" in word for word in command)
            assert _summary(command) is not None
            # The simulator would refuse one that did.
            at = command.index("-p") + 2
            override = ["-f", str(ctx.root / "compose.mint.yaml")]
            with pytest.raises(AssertionError):
                _summary([*command[:at], *override, *command[at:]])


def _leave_one_off(sim: PgSim) -> None:
    cairn = next(c for c in sim.containers.values() if c["service"] == "cairn")
    sim.containers["left"] = cairn | {"id": "left", "name": MINT, "running": True}


@pytest.mark.parametrize("failing", ["ls", "rm"])
def test_a_docker_call_that_times_out_still_names_the_one_off(
    tmp_path: Path, sim: PgSim, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    _prepare_and_provision(tmp_path, sim)
    _leave_one_off(sim)
    clock = iter(range(0, 1000, 4))
    monkeypatch.setattr("cairn_install.docker.time.monotonic", lambda: next(clock))
    monkeypatch.setattr("cairn_install.docker.time.sleep", lambda seconds: None)
    with _open(tmp_path) as ctx:
        backend = _bind(ctx, sim)

        def stuck(argv: Sequence[str], **kwargs: Any) -> str:
            if list(argv[1:3]) == ["container", failing]:
                raise InstallError("Command interrupted or timed out", "interrupted")
            return sim.command(argv, **kwargs)

        ctx.command = stuck  # type: ignore[method-assign]
        with pytest.raises(InstallError, match=f"docker rm --force {MINT}") as left:
            backend.settle_mint(0)
        assert left.value.code == "interrupted"


@pytest.mark.parametrize("caller", ["resume", "rollback"])
def test_an_interrupt_while_settling_still_removes_the_one_off(
    tmp_path: Path,
    sim: PgSim,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caller: str,
) -> None:
    _prepare_and_provision(tmp_path, sim)
    _leave_one_off(sim)
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 1:
            raise KeyboardInterrupt

    monkeypatch.setattr("cairn_install.docker.time.sleep", sleep)
    with _open(tmp_path) as ctx:
        backend = _bind(ctx, sim)
        ctx.state["steps"]["store"] = "complete"
        ctx.state["bootstrap_intent"] = str(ctx.root / "credentials/bootstrap.json")
        with pytest.raises(KeyboardInterrupt):
            if caller == "resume":
                bootstrap(ctx, backend)
            else:
                backend.rollback()
    assert "left" not in sim.containers
    assert f"Waiting up to 30 seconds for {MINT}" in capsys.readouterr().out


def test_rollback_and_blitz_remove_a_living_one_off(
    tmp_path: Path, sim: PgSim, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(docker, "MINT_FINISH_SECONDS", 0)
    _prepare_and_provision(tmp_path, sim)
    _leave_one_off(sim)
    with _open(tmp_path) as ctx:
        _bind(ctx, sim).rollback()
        assert not sim.containers and not sim.networks
    _prepare_and_provision(tmp_path, sim)
    _leave_one_off(sim)
    with _open(tmp_path) as ctx:
        backend = _bind(ctx, sim)
        backend.prove_blitz()
        backend.blitz()
    assert not sim.containers and not sim.networks and not sim.volumes


@pytest.mark.parametrize("during", ["ls", "inspect", "rm"])
@pytest.mark.parametrize("removed", [False, True])
def test_an_interrupted_docker_call_stops_the_caller_after_the_removal(
    tmp_path: Path,
    sim: PgSim,
    monkeypatch: pytest.MonkeyPatch,
    during: str,
    removed: bool,
) -> None:
    """Docker may have done the work before the interrupt was reported."""
    _prepare_and_provision(tmp_path, sim)
    _leave_one_off(sim)
    clock = iter(range(0, 1000, 20))
    monkeypatch.setattr("cairn_install.docker.time.monotonic", lambda: next(clock))
    monkeypatch.setattr("cairn_install.docker.time.sleep", lambda seconds: None)
    monkeypatch.setattr(docker, "_MINT_REMOVAL_SECONDS", 200)
    armed = [True]
    with _open(tmp_path) as ctx:
        backend = _bind(ctx, sim)

        def interrupted(argv: Sequence[str], **kwargs: Any) -> str:
            if list(argv[1:3]) == ["container", during] and armed:
                armed.clear()
                if removed:
                    del sim.containers["left"]
                raise InstallError("Command interrupted", "interrupted")
            return sim.command(argv, **kwargs)

        ctx.command = interrupted  # type: ignore[method-assign]
        with pytest.raises(InstallError) as stopped:
            backend.settle_mint(30)
        assert stopped.value.code == "interrupted"
        assert "may still be running" not in str(stopped.value)
    assert "left" not in sim.containers
