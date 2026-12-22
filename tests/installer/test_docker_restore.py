"""install --restore-from: the refusals, the store and bootstrap stages, resume.

Nothing here starts Docker or a database. RestoreSim extends the simulated
PostgreSQL daemon with `cairn restore`, its offline verify probe and
`cairn recover`; FakeServer answers the installer's HTTP requests.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cairn.authority.gate import _REALM_ID_PATTERN
from cairn_install import bootstrap, cli, core, docker, verification, workflow
from cairn_install.core import Context, InstallError, open_context
from cairn_install.docker import Backend
from cairn_install.restore import read_bundle, select_realm

from .test_cli import install_workflow, source_tree
from .test_docker_garden import Interrupted
from .test_docker_postgres_lifecycle import (
    PORT,
    PgSim,
    _make_source,
    _service_arguments,
    _summary,
)

INSTANCE = "0b7c3f6e-5a1d-4c2b-9e8f-7a6b5c4d3e2f"
RUN_ID = "4f3e2d1c-0b9a-4876-8543-210fedcba987"
PRINCIPAL = "6a5b4c3d-2e1f-4a0b-8c9d-0e1f2a3b4c5d"
MINTED = "cairn1.22345678-1234-4234-8234-123456789abc." + "m" * 43
DIGEST = "d" * 64
MANIFEST: dict[str, Any] = {
    "schema_version": "cairn.backup/v2",
    "store": "postgres",
    "instance_id": INSTANCE,
    "created_at": "2026-12-18T08:27:45.401105Z",
    "server_version_num": 170004,
    "pgvector_version": "0.8.0",
    "pgvector_schema": "public",
    "definition_digest": DIGEST,
    "migration_history": [{"version": 1, "name": "baseline", "sql_sha256": DIGEST}],
    "audit_boundary": [
        {
            "chain_kind": "realm",
            "chain_identity": "local",
            "sequence": 13,
            "head_digest": DIGEST,
        }
    ],
    "members": [{"name": "catalogue.pgdump", "bytes": 10, "sha256": DIGEST}],
}


def _write_manifest(bundle: Path, manifest: object) -> None:
    raw = manifest if isinstance(manifest, bytes) else json.dumps(manifest).encode()
    bundle.mkdir(mode=0o700, exist_ok=True)
    (bundle / "manifest.json").write_bytes(raw)
    (bundle / "manifest.json").chmod(0o600)


def _write_realms(bundle: Path, *realms: str) -> None:
    head = MANIFEST["audit_boundary"][0]
    _write_manifest(
        bundle,
        MANIFEST
        | {
            "audit_boundary": [
                head | {"chain_kind": "instance", "chain_identity": INSTANCE}
            ]
            + [head | {"chain_identity": realm} for realm in realms]
        },
    )


def _refusal(code: str, recovery: str = "", detail: str = "") -> InstallError:
    fields = {"code": code, "recovery": recovery, "detail": detail}
    line = json.dumps({"status": "error"} | {k: v for k, v in fields.items() if v})
    return InstallError("Command failed with exit 4", stderr=line)


class RestoreSim(PgSim):
    """PgSim plus `cairn restore`, the offline verify probe and `cairn recover`."""

    def __init__(self) -> None:
        super().__init__()
        self.restores = 0
        # empty; loaded (committed, application grants not yet applied);
        # granted (not activated); activated.
        self.state = "empty"
        self.refuse: tuple[str, ...] | None = None
        self.probe_fails: InstallError | None = None
        self.unreadable: dict[str, object] | None = None
        self.recovers = 0
        self.bundle_realms: tuple[str, ...] = ("local",)
        # The bundle's principals; each recover adds one. Labels are unique,
        # as the catalogue's uq_principals_label index makes them.
        self.principals = 3
        self.labels = {"local-administrator", "reader", "writer"}

    @property
    def activated(self) -> bool:
        return self.state == "activated"

    def _run(self, command: list[str]) -> str:
        if command[:2] == ["docker", "run"] and "restore" in command:
            return self._restore(command)
        if command[:2] == ["docker", "run"] and "verify" in command:
            if self.probe_fails is not None:
                raise self.probe_fails
            if self.activated:
                accepted = "--accept-unreadable-texts" in command
                assert self.unreadable is None or accepted
                return json.dumps(
                    {
                        "status": "ok",
                        "operation": "verify",
                        "instance_id": INSTANCE,
                        **({"unreadable_texts": self.unreadable} if accepted else {}),
                    }
                )
            # The probe runs as cairn_app, which cannot see an ungranted load.
            detail = {
                "empty": "catalogue_not_migrated",
                "granted": "store_not_activated",
            }.get(self.state, "")
            raise _refusal("catalogue_unavailable", detail=detail)
        return super()._run(command)

    def _restore(self, command: list[str]) -> str:
        assert self.bootstrapped and not self.migrated
        assert self._running("postgres")
        self.restores += 1
        if self.refuse == ("timeout",):
            raise InstallError("Command interrupted or timed out", "interrupted")
        if self.refuse == ("docker",):
            raise InstallError(
                "Command failed with exit 125",
                stderr="docker: Error response from daemon: bind source path does "
                "not exist",
            )
        if self.state != "empty":
            # Restore checks its target before it loads anything.
            raise _refusal("target_not_empty", "owner_check_required")
        if self.refuse is not None:
            code, recovery, *state = self.refuse
            self.state = (
                state[0]
                if state
                else ("empty" if recovery == "fix_and_retry" else "granted")
            )
            raise _refusal(code, recovery)
        accepted = "--accept-unreadable-texts" in command
        if self.unreadable is not None and not accepted:
            self.state = "granted"
            raise InstallError(
                "Command failed with exit 4",
                stderr=json.dumps(
                    {
                        "status": "error",
                        "code": "stored_text_unreadable",
                        "recovery": "restore_target_dirty",
                        "unreadable_texts": self.unreadable,
                    }
                ),
            )
        self.state = "activated"
        self.realms = len(self.bundle_realms)
        return json.dumps(
            {
                "status": "ok",
                "operation": "restore",
                "store": "postgres",
                "instance_id": INSTANCE,
                "run_id": RUN_ID,
                "pending_projection": 0,
                **({"unreadable_texts": self.unreadable} if accepted else {}),
            }
        )

    def _lifecycle(
        self,
        command: list[str],
        arguments: list[str],
        project: str,
        document: dict[str, Any],
    ) -> str:
        operation = _service_arguments(arguments)[1]
        assert operation != "bootstrap", "a restored catalogue is never bootstrapped"
        if operation == "verify":
            assert self.unreadable is None or "--accept-unreadable-texts" in arguments
            return json.dumps(
                {
                    "status": "ok",
                    "operation": "verify",
                    "instance_id": INSTANCE,
                    "realm_count": self.realms,
                    "principal_count": self.principals,
                }
            )
        if operation == "recover":
            assert self.activated
            assert arguments[-4:-1:2] == ["--realm", "--label"]
            realm = arguments[-3]
            if realm not in self.bundle_realms:
                raise _refusal("realm_unknown")
            label = arguments[-1]
            assert re.fullmatch(r"restored-admin-[0-9a-f]{8}", label), label
            if label in self.labels:
                # The insert violates the unique label index.
                raise _refusal("internal_error")
            self.labels.add(label)
            self.recovers += 1
            self.principals += 1
            return json.dumps(
                {
                    "status": "ok",
                    "operation": "recover",
                    "instance_id": INSTANCE,
                    "realm_id": realm,
                    "principal_id": PRINCIPAL,
                    "token": MINTED,
                }
            )
        return super()._lifecycle(command, arguments, project, document)


class FakeServer:
    """The restored Cairn's HTTP side: who authenticates and who may write."""

    def __init__(self, source: Path) -> None:
        self.source = source
        self.writers: set[str] = set()
        self.grants: list[dict[str, Any]] = []
        self.ingests: list[str] = []
        self.ingest_scopes: list[dict[str, Any]] = []
        self.reads: list[str] = []
        # Set to lose the reply of the next committed grant.
        self.cut_grant_reply = False

    def request(
        self, ctx: Context, endpoint: str, token: str = "", **kwargs: Any
    ) -> dict[str, Any]:
        if endpoint == "/health/ready":
            return {"status": "ready"}
        if token != MINTED:
            raise InstallError(
                f"{endpoint} returned HTTP 401; retained state is unchanged"
            )
        if endpoint == "/v1/instance":
            contracts = self.source / "src" / "cairn" / "contracts"
            return {
                "contract_identity": "cairn/v1",
                "instance_id": INSTANCE,
                "product_version": "7.8.9",
                "contract_digest": _sha(contracts / "cairn-openapi-v1.json"),
                "mcp_contract_digest": _sha(contracts / "cairn-mcp-tools-v1.json"),
            }
        if endpoint == "/v1/create-grant":
            # A retained idempotency key replays the committed grant.
            if any(grant["key"] == kwargs["key"] for grant in self.grants):
                return {"outcome": "replayed", "result": {"grant_id": RUN_ID}}
            self.grants.append(
                {"body": json.loads(kwargs["data"]), "key": kwargs["key"]}
            )
            self.writers.add(MINTED)
            if self.cut_grant_reply:
                self.cut_grant_reply = False
                raise Interrupted("after the grant committed")
            return {"outcome": "committed", "result": {"grant_id": RUN_ID}}
        assert endpoint == "/v1/ingest"
        if token not in self.writers:
            raise InstallError(
                f"{endpoint} returned HTTP 403; retained state is unchanged"
            )
        self.ingests.append(token)
        self.ingest_scopes.append(json.loads(kwargs["data"])["scope"])
        return {
            "outcome": "committed",
            "mutation_receipt": {},
            "audit_receipt": {},
            "result": {
                "evidence_id": RUN_ID,
                "assertion_id": RUN_ID,
                "fact_ids": [RUN_ID],
            },
        }


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _label(command: list[str]) -> str | None:
    if command[:2] == ["docker", "run"] and "restore" in command:
        return "restore"
    if command[:2] == ["docker", "run"] and "verify" in command:
        return "probe verify"
    return _summary(command)


@pytest.fixture
def sim(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> RestoreSim:
    monkeypatch.setattr(Backend, "_bridge_preflight", lambda self: None)
    monkeypatch.setattr(docker, "_check_loopback_port", lambda port: None)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    _make_source(tmp_path)
    contracts = tmp_path / "source" / "src" / "cairn" / "contracts"
    contracts.mkdir(parents=True)
    for name in ("cairn-openapi-v1.json", "cairn-mcp-tools-v1.json"):
        (contracts / name).write_text("{}\n")
    _write_manifest(tmp_path / "bundle", MANIFEST)
    return RestoreSim()


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeServer:
    """ready and ingest run for real against FakeServer; reads are recorded."""
    fake = FakeServer(tmp_path / "source")
    monkeypatch.setattr(verification, "request", fake.request)
    monkeypatch.setattr(bootstrap, "request", fake.request)

    def verify_reads(ctx: Context, python: str, receipt: Any) -> None:
        fake.reads.append(ctx.read_secret(ctx.root / "credentials" / "admin.token"))

    monkeypatch.setattr(workflow, "verify_reads", verify_reads)
    return fake


def _open(root: Path) -> Context:
    create = None
    if not (root / "state" / "alpha").exists():
        restored, realms = read_bundle(root / "bundle")
        restored["realm"] = select_realm(realms, None)
        create = {
            "mode": "docker",
            "port": PORT,
            "semantic": False,
            "source": str(root / "source"),
            "source_fingerprint": "a" * 64,
            "store": "postgres",
            "instance_id": restored.pop("instance_id"),
            "restored_from": restored,
        }
    return open_context(root / "state", "alpha", create=create)


def _bind(ctx: Context, sim: RestoreSim) -> Backend:
    ctx.command = sim.command  # type: ignore[method-assign]
    sim.instance_id = ctx.instance_id
    return Backend(ctx)


def _provision(root: Path, sim: RestoreSim) -> None:
    with _open(root) as ctx:
        backend = _bind(ctx, sim)
        backend.preflight()
        backend.prepare()
        backend.provision_store()


def _install(root: Path, sim: RestoreSim) -> None:
    with _open(root) as ctx:
        _bind(ctx, sim)
        workflow.run_install(ctx)


def _labels(sim: RestoreSim) -> list[str]:
    return [label for label in map(_label, sim.log) if label is not None]


def test_a_restored_install_restores_in_place_of_migrate_and_mints_an_admin(
    tmp_path: Path, sim: RestoreSim, server: FakeServer
) -> None:
    with _open(tmp_path) as ctx:
        _bind(ctx, sim)
        result = workflow.run_install(ctx)
        state = dict(ctx.state)
        instance = ctx.root
        state_text = (ctx.directory / "state.json").read_text()
        log_text = (ctx.directory / "commands.log").read_text()
        token = (ctx.root / "credentials" / "admin.token").read_text()
        copy = (ctx.root / "postgres" / "restore-manifest.json").read_bytes()
        secrets = {
            path.name: path.read_text().strip()
            for path in (ctx.root / "postgres" / "secrets").iterdir()
        }

    assert state["status"] == "verified" and state["instance_id"] == INSTANCE
    assert _labels(sim) == [
        "build",
        "store secrets",
        "config",
        "create",
        "up postgres",
        "store bootstrap",
        "restore",
        "up store-secret-init",
        "run check-config",
        "run verify",
        "run recover",
        "up all",
        "stop",
        "up all",
    ]
    assert sim.restores == 1 and sim.recovers == 1 and not sim.migrated
    assert state["resources"]["docker"]["store"]["restore"] == "complete"
    raw = (tmp_path / "bundle" / "manifest.json").read_bytes()
    assert copy == raw
    assert result["restored_from"] == {
        "bundle": str(tmp_path / "bundle"),
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "created_at": MANIFEST["created_at"],
        "restore_run_id": RUN_ID,
        "admin_label": state["restored_from"]["admin_label"],
        "realm": "local",
    }
    assert re.fullmatch(
        r"restored-admin-[0-9a-f]{8}", result["restored_from"]["admin_label"]
    )
    run = next(command for command in sim.log if _label(command) == "restore")
    secrets_dir = instance / "postgres" / "secrets"
    assert [run[i + 1] for i, a in enumerate(run) if a in {"--mount", "--env"}] == [
        f"type=bind,source={secrets_dir}/ca.crt,"
        "target=/var/run/secrets/cairn-store/ca.crt,readonly",
        f"type=bind,source={secrets_dir}/cairn_owner,"
        "target=/var/run/secrets/cairn-store/cairn_owner,readonly",
        f"type=bind,source={secrets_dir}/cairn_app,"
        "target=/var/run/secrets/cairn-store/cairn_app,readonly",
        f"type=bind,source={instance}/config.yaml,"
        "target=/etc/cairn/config.yaml,readonly",
        f"type=bind,source={instance}/postgres/restore-manifest.json,"
        "target=/backup/bundle/manifest.json,readonly",
        f"type=bind,source={tmp_path}/bundle/catalogue.pgdump,"
        "target=/backup/bundle/catalogue.pgdump,readonly",
        f"type=bind,source={instance}/postgres/restore-staging,"
        "target=/var/tmp/cairn-restore",
        "TMPDIR=/var/tmp/cairn-restore",
    ]
    assert run[-8:] == [
        "restore",
        "--config",
        "/etc/cairn/config.yaml",
        "--bundle",
        "/backup/bundle",
        "--owner-password-file",
        "/var/run/secrets/cairn-store/cairn_owner",
        "--attest-trusted-source",
    ]
    assert all(private for command, private in sim.private if "restore" in command)
    # The minted token is the credential, and restored-admin granted itself
    # what first bootstrap gives, at the realm root, once, before writing.
    assert token == MINTED + "\n"
    assert server.grants == [
        {
            "key": state["restored_from"]["admin_grant_key"],
            "body": {
                "realm_id": "local",
                "grant": {
                    "principal_id": PRINCIPAL,
                    "realm_id": "local",
                    "segments": [],
                    "operations": [
                        "audit-read",
                        "ingest",
                        "invalidate",
                        "promote",
                        "retrieve",
                    ],
                    "read_clearance": "restricted",
                    "write_classifications": ["internal", "public", "restricted"],
                    "expires_at": None,
                },
            },
        }
    ]
    assert server.ingests == [MINTED] and set(server.reads) == {MINTED}
    assert state["restored_from"]["principals_before"] == 3 and sim.principals == 4
    for value in [MINTED, *secrets.values()]:
        assert not any(value in " ".join(command) for command in sim.log)
        assert value not in state_text and value not in log_text


def _cut(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, when: Any) -> None:
    """Raise Interrupted once, at the first call of owner.name where when holds."""
    original = getattr(owner, name)

    def cut(*args: Any, **kwargs: Any) -> Any:
        if when(*args, **kwargs):
            monkeypatch.setattr(owner, name, original)
            raise Interrupted(name)
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, cut)


def _is_admin_token(path: Any, *args: Any, **kwargs: Any) -> bool:
    return Path(path).name == "admin.token"


@pytest.mark.parametrize(
    "point",
    [
        "intent recorded, recover not run",
        "captured, admin.token not recorded",
        "admin.token recorded, not published",
        "admin.token published, stage not complete",
        "grant committed, reply lost",
    ],
)
def test_an_interrupted_publication_resumes_with_one_principal_and_one_grant(
    tmp_path: Path,
    sim: RestoreSim,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    point: str,
) -> None:
    if point == "intent recorded, recover not run":
        sim.interrupt = (lambda command: _summary(command) == "run recover", "before")
    if point == "captured, admin.token not recorded":
        _cut(
            monkeypatch,
            Context,
            "write_file",
            lambda self, path, *a, **k: _is_admin_token(path),
        )
    if point == "admin.token recorded, not published":
        # Context.write_file records the file's digest, then links the file.
        _cut(
            monkeypatch, os, "link", lambda source, target, **k: _is_admin_token(target)
        )
    if point == "admin.token published, stage not complete":
        write_file = Context.write_file

        def then_stop(self: Context, path: Path, *args: Any, **kwargs: Any) -> None:
            write_file(self, path, *args, **kwargs)
            if path.name == "admin.token":
                monkeypatch.setattr(Context, "write_file", write_file)
                raise Interrupted("after admin.token")

        monkeypatch.setattr(Context, "write_file", then_stop)
    if point == "grant committed, reply lost":
        server.cut_grant_reply = True
    with pytest.raises(Interrupted):
        _install(tmp_path, sim)
    _install(tmp_path, sim)
    with _open(tmp_path) as ctx:
        assert ctx.state["status"] == "verified"
        assert ctx.state["restored_from"]["admin_principal_id"] == PRINCIPAL
        assert ctx.state["restored_from"]["principals_before"] == 3
        assert "recover_attempt" not in ctx.state
        token = (ctx.root / "credentials" / "admin.token").read_text()
    assert token == MINTED + "\n"
    assert sim.recovers == 1 and sim.principals == 4
    assert len(server.grants) == 1 and server.ingests == [MINTED]
    assert set(server.reads) == {MINTED}


@pytest.mark.parametrize("truncated", [False, True])
def test_a_lost_capture_is_minted_again_only_if_recover_added_no_principal(
    tmp_path: Path, sim: RestoreSim, server: FakeServer, truncated: bool
) -> None:
    """Recover committed, then the run ended before its capture was complete.

    A refused resume keeps the credential decision and what recovery needs:
    no admin.token, no second recover and no new attempt name; restored_from
    (with the chosen label), recover_intent and the owned and intended files
    unchanged. The status and diagnostic fields of the record do change.
    """
    sim.interrupt = (lambda command: _summary(command) == "run recover", "after")
    with pytest.raises(Interrupted):
        _install(tmp_path, sim)
    capture = tmp_path / "state" / "alpha" / "instance" / "credentials" / "recover.json"
    if truncated:
        capture.write_text("{truncated")
        capture.chmod(0o600)
    record = tmp_path / "state" / "alpha" / "state.json"
    before = json.loads(record.read_text())
    for _ in range(2):
        with pytest.raises(InstallError, match="may have committed") as error:
            _install(tmp_path, sim)
        assert error.value.code == "needs_credential_recovery"
        after = json.loads(record.read_text())
        for key in ("restored_from", "recover_intent", "owned_files", "file_intents"):
            assert after.get(key) == before.get(key), key
        assert "recover_attempt" not in after
    assert sim.recovers == 1 and sim.principals == 4
    assert not (capture.parent / "admin.token").exists()
    assert capture.exists() == truncated


def _recover_labels(sim: RestoreSim) -> list[str]:
    return [command[-1] for command in sim.log if _summary(command) == "run recover"]


def test_a_bundle_holding_earlier_restored_admins_restores_under_a_new_label(
    tmp_path: Path, sim: RestoreSim, server: FakeServer
) -> None:
    """A second-generation bundle holds the first restore's principal."""
    sim.labels |= {"restored-admin", "restored-admin-0a1b2c3d"}
    _install(tmp_path, sim)
    with _open(tmp_path) as ctx:
        label = ctx.state["restored_from"]["admin_label"]
        assert ctx.state["status"] == "verified"
    assert label not in {"restored-admin", "restored-admin-0a1b2c3d"}
    assert _recover_labels(sim) == [label] and sim.recovers == 1


def test_a_retried_mint_reuses_the_saved_label(
    tmp_path: Path, sim: RestoreSim, server: FakeServer
) -> None:
    sim.interrupt = (lambda command: _summary(command) == "run recover", "before")
    with pytest.raises(Interrupted):
        _install(tmp_path, sim)
    with _open(tmp_path) as ctx:
        saved = ctx.state["restored_from"]["admin_label"]
    _install(tmp_path, sim)
    assert _recover_labels(sim) == [saved, saved] and sim.recovers == 1


def test_two_restores_choose_different_labels(
    tmp_path: Path, sim: RestoreSim, server: FakeServer
) -> None:
    labels = []
    for root in (tmp_path, tmp_path / "second"):
        if root != tmp_path:
            shutil.copytree(tmp_path / "source", root / "source", symlinks=True)
            shutil.copytree(tmp_path / "bundle", root / "bundle")
            sim = RestoreSim()
        _install(root, sim)
        with _open(root) as ctx:
            labels.append(ctx.state["restored_from"]["admin_label"])
    assert labels[0] != labels[1]


def test_an_unreadable_recover_capture_is_kept_and_recover_runs_again(
    tmp_path: Path, sim: RestoreSim, server: FakeServer
) -> None:
    """The offline check shows the cut-off recover added no principal."""
    _provision(tmp_path, sim)
    with _open(tmp_path) as ctx:
        capture = ctx.root / "credentials" / "recover.json"
        capture.write_text("{truncated")
        capture.chmod(0o600)
        ctx.state["recover_intent"] = str(capture)
        ctx.state["restored_from"]["principals_before"] = sim.principals
        ctx.save()
    _install(tmp_path, sim)
    with _open(tmp_path) as ctx:
        assert ctx.state["recover_intent"].endswith("/recover-1.json")
        assert capture.read_text() == "{truncated"
    assert sim.recovers == 1


def test_the_restored_admin_grant_reuses_its_key_and_is_made_once(
    tmp_path: Path, sim: RestoreSim, server: FakeServer
) -> None:
    with _open(tmp_path) as ctx:
        ctx.state["restored_from"]["admin_principal_id"] = PRINCIPAL
        ctx.state["restored_from"]["admin_grant_key"] = RUN_ID
        bootstrap.grant_restored_admin(ctx, MINTED)
        bootstrap.grant_restored_admin(ctx, MINTED)
    assert [grant["key"] for grant in server.grants] == [RUN_ID]


@pytest.mark.parametrize(
    ("when", "run_id"),
    [
        # Killed before restore started: the probe finds no catalogue.
        ("before", RUN_ID),
        # Killed after restore activated, before the installer recorded it:
        # the probe finds this instance's catalogue; its run ID is lost.
        ("after", None),
    ],
)
def test_resume_after_an_interrupted_restore_never_restores_twice(
    tmp_path: Path, sim: RestoreSim, when: str, run_id: str | None
) -> None:
    sim.interrupt = (lambda command: _label(command) == "restore", when)
    with pytest.raises(Interrupted):
        _provision(tmp_path, sim)
    _provision(tmp_path, sim)
    with _open(tmp_path) as ctx:
        assert ctx.state["resources"]["docker"]["store"]["restore"] == "complete"
        assert ctx.state["restored_from"]["restore_run_id"] == run_id
    assert sim.restores == 1 and "probe verify" in _labels(sim)


@pytest.mark.parametrize(
    ("refusal", "code"),
    [
        (("timeout",), "interrupted"),
        (("docker",), "restore_outcome_unknown"),
        (("stage_failed", "fix_and_retry"), "restore_refused"),
    ],
)
def test_a_restore_that_left_the_database_empty_is_run_again_on_resume(
    tmp_path: Path, sim: RestoreSim, refusal: tuple[str, ...], code: str
) -> None:
    sim.refuse = refusal
    with pytest.raises(InstallError) as error:
        _provision(tmp_path, sim)
    assert error.value.code == code and "blitz" not in str(error.value).lower()
    sim.refuse = None
    _provision(tmp_path, sim)
    assert sim.restores == 2 and sim.activated


@pytest.mark.parametrize(
    "refusal",
    [
        ("post_load_failed", "restore_target_dirty"),
        ("activation_outcome_unknown", "owner_check_required"),
        # An unknown hint is never trusted.
        ("x", "fix_and_retry_later"),
    ],
)
def test_a_loaded_unactivated_restore_advises_blitz_only_from_the_offline_check(
    tmp_path: Path, sim: RestoreSim, refusal: tuple[str, str]
) -> None:
    _write_realms(tmp_path / "bundle", "cairn")
    sim.refuse = refusal
    with pytest.raises(InstallError) as first:
        _provision(tmp_path, sim)
    assert refusal[0] in str(first.value) and "blitz" not in str(first.value).lower()
    sim.refuse = None
    for _ in range(2):
        with pytest.raises(InstallError, match="Run cairn-install blitz") as again:
            _provision(tmp_path, sim)
        assert again.value.code == "restore_target_dirty"
        root = tmp_path / "state"
        assert f"blitz --name alpha --state-root {root} " in str(again.value)
        assert f"instance {INSTANCE}" in str(again.value)
        assert "install again with --restore-from and --restore-realm cairn" in str(
            again.value
        )
    assert sim.restores == 1


def test_unreadable_texts_are_named_and_restored_only_when_accepted(
    tmp_path: Path, sim: RestoreSim, server: FakeServer
) -> None:
    fact = "00000001-0000-4000-8000-000000000000"
    sim.unreadable = {"bodies": 1, "reasons": 0, "facts": 1, "fact_ids": [fact]}
    with pytest.raises(InstallError, match="--accept-unreadable-texts") as refused:
        _provision(tmp_path, sim)
    assert refused.value.code == "restore_target_dirty"
    assert "1 fact bodies" in str(refused.value) and fact in str(refused.value)
    # As after the blitz the refusal leads to, installed again with the option.
    sim.state = "empty"
    with _open(tmp_path) as ctx:
        ctx.state["restored_from"]["accept_unreadable_texts"] = True
        ctx.save()
    _install(tmp_path, sim)
    with _open(tmp_path) as ctx:
        assert ctx.state["status"] == "verified"
        assert ctx.state["restored_from"]["unreadable_texts"] == sim.unreadable
        shown = workflow.status_install(ctx)["restored_from"]
        assert shown["unreadable_texts"] == sim.unreadable


def test_a_load_committed_before_its_grants_stays_unknown_and_never_reruns(
    tmp_path: Path, sim: RestoreSim
) -> None:
    """The probe runs as cairn_app, which cannot read an ungranted load."""
    sim.refuse = ("post_load_failed", "restore_target_dirty", "loaded")
    with pytest.raises(InstallError):
        _provision(tmp_path, sim)
    sim.refuse = None
    for _ in range(2):
        with pytest.raises(
            InstallError, match="The owner checks for a guided installation"
        ) as again:
            _provision(tmp_path, sim)
        assert again.value.code == "restore_outcome_unknown"
        assert "blitz" not in str(again.value).lower()
    assert sim.restores == 1


def test_a_malformed_probe_answer_is_an_unknown_outcome(
    tmp_path: Path, sim: RestoreSim, monkeypatch: pytest.MonkeyPatch
) -> None:
    sim.refuse = ("timeout",)
    with pytest.raises(InstallError):
        _provision(tmp_path, sim)
    sim.refuse = None
    run = RestoreSim._run

    def garbled(self: RestoreSim, command: list[str]) -> str:
        if command[:2] == ["docker", "run"] and command[-3] == "verify":
            return "not json"
        return run(self, command)

    monkeypatch.setattr(RestoreSim, "_run", garbled)
    with pytest.raises(InstallError) as error:
        _provision(tmp_path, sim)
    assert error.value.code == "restore_outcome_unknown" and sim.restores == 1


def test_the_manifest_copy_is_logged_by_digest_not_contents(
    tmp_path: Path, sim: RestoreSim
) -> None:
    _provision(tmp_path, sim)
    log = (tmp_path / "state" / "alpha" / "commands.log").read_text()
    raw = (tmp_path / "bundle" / "manifest.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() + ") to" in log
    assert "pgvector_schema" not in log


def test_an_activation_whose_reply_was_lost_is_adopted_on_resume(
    tmp_path: Path, sim: RestoreSim
) -> None:
    sim.refuse = ("activation_outcome_unknown", "owner_check_required", "activated")
    with pytest.raises(InstallError) as error:
        _provision(tmp_path, sim)
    assert error.value.code == "restore_owner_check_required"
    sim.refuse = None
    _provision(tmp_path, sim)
    with _open(tmp_path) as ctx:
        assert ctx.state["resources"]["docker"]["store"]["restore"] == "complete"
    assert sim.restores == 1


def test_a_lost_reply_still_records_the_accepted_unreadable_texts(
    tmp_path: Path, sim: RestoreSim
) -> None:
    """Restore's own report is gone, so the count comes from the probe."""
    sim.unreadable = {"bodies": 1, "reasons": 0, "facts": 1, "fact_ids": [RUN_ID]}
    sim.refuse = ("activation_outcome_unknown", "owner_check_required", "activated")
    with pytest.raises(InstallError):
        _provision(tmp_path, sim)
    with _open(tmp_path) as ctx:
        ctx.state["restored_from"]["accept_unreadable_texts"] = True
        ctx.save()
    sim.refuse = None
    _provision(tmp_path, sim)
    with _open(tmp_path) as ctx:
        shown = workflow.status_install(ctx)["restored_from"]
        assert shown["unreadable_texts"] == sim.unreadable
    assert sim.restores == 1


@pytest.mark.parametrize(
    "failure",
    [
        InstallError("Command interrupted or timed out", "interrupted"),
        InstallError("Command failed with exit 125", stderr="docker: daemon error"),
        _refusal("catalogue_unavailable"),
    ],
)
def test_an_inconclusive_probe_changes_nothing_and_starts_no_restore(
    tmp_path: Path, sim: RestoreSim, failure: InstallError
) -> None:
    sim.refuse = ("timeout",)
    with pytest.raises(InstallError):
        _provision(tmp_path, sim)
    sim.refuse, sim.probe_fails = None, failure
    with _open(tmp_path) as ctx:
        before = json.dumps(ctx.state["resources"]["docker"]["store"])
    with pytest.raises(InstallError) as error:
        _provision(tmp_path, sim)
    assert error.value.code in {"interrupted", "restore_outcome_unknown"}
    with _open(tmp_path) as ctx:
        assert json.dumps(ctx.state["resources"]["docker"]["store"]) == before
    assert sim.restores == 1


def test_the_probe_sees_only_what_verify_needs(tmp_path: Path, sim: RestoreSim) -> None:
    sim.refuse = ("timeout",)
    with pytest.raises(InstallError):
        _provision(tmp_path, sim)
    sim.refuse = None
    # The bundle has gone: an activated catalogue is still adopted.
    sim.state = "activated"
    shutil.rmtree(tmp_path / "bundle")
    _provision(tmp_path, sim)
    probe = next(command for command in sim.log if _label(command) == "probe verify")
    mounts = [probe[i + 1] for i, a in enumerate(probe) if a == "--mount"]
    assert [mount.split("target=")[1] for mount in mounts] == [
        "/var/run/secrets/cairn-store/ca.crt,readonly",
        "/var/run/secrets/cairn-store/cairn_app,readonly",
        "/etc/cairn/config.yaml,readonly",
    ]


@pytest.mark.parametrize("resume", [False, True])
def test_a_bundle_changed_after_confirmation_is_refused_before_loading(
    tmp_path: Path, sim: RestoreSim, resume: bool
) -> None:
    if resume:
        # The first attempt was refused before loading; then the bundle changed.
        sim.refuse = ("stage_failed", "fix_and_retry")
        with pytest.raises(InstallError):
            _provision(tmp_path, sim)
        sim.refuse = None
    else:
        with _open(tmp_path):
            pass
    _write_manifest(
        tmp_path / "bundle", MANIFEST | {"created_at": "2026-12-19T00:00:00.000000Z"}
    )
    for _ in range(2):
        with pytest.raises(
            InstallError, match="changed since it was confirmed"
        ) as error:
            _provision(tmp_path, sim)
        assert error.value.code == "bundle_changed"
    assert sim.restores == (1 if resume else 0)


def test_an_archive_that_does_not_match_the_confirmed_manifest_is_bundle_changed(
    tmp_path: Path, sim: RestoreSim
) -> None:
    sim.refuse = ("digest_mismatch", "fix_and_retry")
    with pytest.raises(InstallError, match="digest_mismatch") as error:
        _provision(tmp_path, sim)
    assert error.value.code == "bundle_changed"


def test_restore_refusal_lines_are_read_only_when_closed() -> None:
    line = {
        "status": "error",
        "code": "post_load_failed",
        "recovery": "restore_target_dirty",
    }
    forged = json.dumps(line | {"status": "ok"})
    assert (
        docker._closed_refusal(json.dumps(line))["recovery"] == "restore_target_dirty"
    )
    assert docker._closed_refusal(forged) == {}
    assert docker._closed_refusal("docker: Error response from daemon") == {}
    error = docker._restore_stopped(json.dumps(line | {"code": "X\x1b[8m"}))
    assert error.code == "restore_outcome_unknown" and "\x1b" not in str(error)


# The CLI: refusals before anything is created, and the instance lock.


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setattr(cli, "platform", SimpleNamespace(system=lambda: "Linux"))
    docker_calls: list[list[str]] = []
    labelled: dict[str, str] = {}

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        docker_calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, labelled.get(argv[1], ""), "")

    monkeypatch.setattr(subprocess, "run", run)
    installs: list[dict[str, Any]] = []
    run_install = workflow.run_install
    status_install = workflow.status_install
    install_workflow(
        monkeypatch, run_install=lambda ctx: installs.append(dict(ctx.state))
    )
    bundle = tmp_path / "bundle"
    _write_manifest(bundle, MANIFEST)
    return SimpleNamespace(
        source=source_tree(tmp_path),
        state=tmp_path / "state",
        bundle=bundle,
        docker_calls=docker_calls,
        labelled=labelled,
        installs=installs,
        run_install=run_install,
        status_install=status_install,
    )


def _cli_install(env: SimpleNamespace, *extra: str, name: str = "alpha") -> int:
    return cli.main(
        [
            "install",
            "--name",
            name,
            "--port",
            str(PORT),
            "--state-root",
            str(env.state),
            "--restore-from",
            str(env.bundle),
            *extra,
        ],
        default_source=env.source,
    )


def test_install_from_a_bundle_takes_its_instance_id_and_records_it(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        _cli_install(cli_env, "--non-interactive", "--attest-trusted-source", "--yes")
        == 0
    )
    out = capsys.readouterr().out
    assert f"new installation of instance {INSTANCE}" in out
    assert "must never serve again" in out
    [state] = cli_env.installs
    assert state["instance_id"] == INSTANCE
    raw = (cli_env.bundle / "manifest.json").read_bytes()
    assert state["restored_from"] == {
        "bundle": str(cli_env.bundle),
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "created_at": MANIFEST["created_at"],
        "restore_run_id": None,
        "realm": "local",
    }
    label = f"label=io.cairn.install.instance={INSTANCE}"
    checks = [
        ["docker", "container", "ls", "--all", "--format", "{{.Names}}"]
        + ["--filter", label],
        ["docker", "volume", "ls", "--format", "{{.Name}}", "--filter", label],
    ]
    # Before the prompt, then again under the exclusive state-root lock.
    assert cli_env.docker_calls == checks + checks


def _assert_refused(
    env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    code: str,
    message: str,
    *,
    before: set[str] | None = None,
) -> None:
    err = capsys.readouterr().err
    assert f"[{code}]" in err and message in err, err
    assert env.installs == []
    # Docker is only ever listed, never changed.
    assert all(call[2] == "ls" for call in env.docker_calls)
    if before is None:
        assert not env.state.exists()
    else:
        assert {path.name for path in env.state.iterdir()} == before


@pytest.mark.parametrize(
    ("realms", "flags", "code", "message"),
    [
        (
            ("local", "cairn"),
            [],
            "restore_realm_required",
            "Choose a recovery realm with --restore-realm NAME. Bundle realms: cairn, local.",
        ),
        (
            ("cairn", "local"),
            ["--restore-realm", "other"],
            "restore_realm_unknown",
            "The requested recovery realm is absent from the bundle. Bundle realms: cairn, local.",
        ),
        (
            (),
            [],
            "restore_realm_empty",
            "The bundle has no realms. An administrator cannot be recovered.",
        ),
        (
            ("\x1b[8m" + "private-looking-value",),
            [],
            "manifest_invalid",
            "Backup manifest contains an invalid realm name.",
        ),
    ],
)
def test_restore_realm_refusals_create_nothing(
    cli_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    realms: tuple[str, ...],
    flags: list[str],
    code: str,
    message: str,
) -> None:
    _write_realms(cli_env.bundle, *realms)
    assert (
        _cli_install(
            cli_env, "--non-interactive", "--attest-trusted-source", "--yes", *flags
        )
        == 2
    )
    _assert_refused(cli_env, capsys, code, message)
    assert cli_env.docker_calls == []


@pytest.mark.parametrize(
    ("requested", "code"),
    [(None, "restore_realm_required"), ("other", "restore_realm_unknown")],
)
def test_restore_realm_refusals_list_only_the_first_ten_names(
    requested: str | None, code: str
) -> None:
    realms = [f"realm-{index:04d}" for index in range(1024)]
    with pytest.raises(InstallError) as error:
        select_realm(realms, requested)

    assert error.value.code == code
    assert str(error.value).endswith(
        f"Bundle realms: {', '.join(realms[:10])} (and 1014 more)."
    )
    assert all(realm not in str(error.value) for realm in realms[10:])


def test_installer_realm_grammar_matches_the_server() -> None:
    # Both validators use fullmatch; the server's explicit end anchor is redundant.
    assert core.REALM_NAME.pattern == _REALM_ID_PATTERN.pattern.removesuffix(r"\Z")
    assert core.REALM_NAME.flags == _REALM_ID_PATTERN.flags


@pytest.mark.parametrize(
    ("realms", "flags", "interrupt"),
    [
        (("cairn",), [], False),
        (("cairn", "local"), ["--restore-realm", "cairn"], False),
        (("cairn", "local"), ["--restore-realm", "cairn"], True),
    ],
    ids=["sole", "explicit", "resume"],
)
def test_restore_uses_selected_realm(
    cli_env: SimpleNamespace,
    sim: RestoreSim,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    realms: tuple[str, ...],
    flags: list[str],
    interrupt: bool,
) -> None:
    _write_realms(cli_env.bundle, *realms)
    sim.bundle_realms = realms
    run_install: Callable[[Context], dict[str, Any]] = cli_env.run_install

    def run(ctx: Context) -> dict[str, Any]:
        _bind(ctx, sim)
        return run_install(ctx)

    install_workflow(
        monkeypatch, run_install=run, status_install=cli_env.status_install
    )
    state_path = cli_env.state / "alpha" / "state.json"
    if interrupt:
        _cut(
            monkeypatch,
            Context,
            "write_file",
            lambda self, path, *a, **k: _is_admin_token(path),
        )
        with pytest.raises(Interrupted):
            _cli_install(
                cli_env, "--non-interactive", "--attest-trusted-source", "--yes", *flags
            )
        assert sim.recovers == 1
        assert json.loads(state_path.read_text())["restored_from"]["realm"] == "cairn"
        # The capture survives. The bundle need no longer be present once activated.
        (cli_env.bundle / "manifest.json").unlink()
        assert (
            cli.main(
                [
                    "resume",
                    "--name",
                    "alpha",
                    "--state-root",
                    str(cli_env.state),
                    "--non-interactive",
                ],
                default_source=cli_env.source,
            )
            == 0
        )
    else:
        assert (
            _cli_install(
                cli_env, "--non-interactive", "--attest-trusted-source", "--yes", *flags
            )
            == 0
        )

    state = json.loads(state_path.read_text())
    assert state["status"] == "verified"
    assert state["restored_from"]["realm"] == "cairn"
    assert sim.restores == sim.recovers == 1
    recover = next(command for command in sim.log if _label(command) == "run recover")
    assert recover[-4:-1] == ["--realm", "cairn", "--label"]
    [grant] = server.grants
    assert grant["body"]["realm_id"] == grant["body"]["grant"]["realm_id"] == "cairn"
    [scope] = server.ingest_scopes
    assert scope["realm"] == "cairn"
    assert "Recovery realm: cairn" in capsys.readouterr().out
    common = ["--state-root", str(cli_env.state)]
    assert cli.main(["status", "--name", "alpha", *common]) == 0
    status = capsys.readouterr().out
    assert '"realm": "cairn"' in status
    assert cli.main(["ls", *common]) == 0
    listing = capsys.readouterr().out
    assert "RECOVERY REALM" in listing and "cairn" in listing


@pytest.mark.parametrize(
    ("arguments", "code", "message"),
    [
        (
            ["resume", "--restore-from", "/b"],
            "invalid_arguments",
            "only valid with install",
        ),
        (["--attest-trusted-source"], "invalid_arguments", "needs --restore-from"),
        (["--restore-realm", "cairn"], "invalid_arguments", "needs --restore-from"),
        (["--accept-unreadable-texts"], "invalid_arguments", "needs --restore-from"),
    ],
)
def test_restore_flags_outside_install_from_a_bundle_are_refused(
    cli_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    code: str,
    message: str,
) -> None:
    assert cli.main([*arguments, "--state-root", str(cli_env.state)]) == 2
    _assert_refused(cli_env, capsys, code, message)


HOSTILE: list[tuple[str, object, str]] = [
    ("four fields", {k: MANIFEST[k] for k in list(MANIFEST)[:4]}, "manifest_invalid"),
    ("extra key", MANIFEST | {"note": "x"}, "manifest_invalid"),
    (
        "duplicate instance_id",
        json.dumps(MANIFEST)[:-1].encode()
        + b', "instance_id": "11111111-1111-4111-8111-111111111111"}',
        "manifest_invalid",
    ),
    (
        "uppercase UUID",
        MANIFEST | {"instance_id": INSTANCE.upper()},
        "manifest_invalid",
    ),
    ("v3", MANIFEST | {"schema_version": "cairn.backup/v3"}, "manifest_invalid"),
    (
        "conceal in created_at",
        MANIFEST | {"created_at": MANIFEST["created_at"] + "\x1b[8m"},
        "manifest_invalid",
    ),
    (
        "bloated created_at",
        json.dumps(
            MANIFEST | {"created_at": "\u00e9" * 600_000}, ensure_ascii=False
        ).encode(),
        "manifest_invalid",
    ),
    ("not JSON", b"{", "manifest_invalid"),
    ("deep nesting", b"[" * 200_000 + b"]" * 200_000, "manifest_invalid"),
    ("over 2 MiB", b" " * (2 * 1024 * 1024 + 1), "installation_failed"),
    ("v1", {"schema_version": "cairn.backup/v1"}, "bundle_unsupported"),
    ("SQLite store", MANIFEST | {"store": "sqlite"}, "bundle_unsupported"),
]


@pytest.mark.parametrize(("label", "manifest", "code"), HOSTILE)
def test_a_hostile_or_invalid_manifest_is_refused_before_anything_is_created(
    cli_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    label: str,
    manifest: object,
    code: str,
) -> None:
    _write_manifest(cli_env.bundle, manifest)
    assert (
        _cli_install(cli_env, "--non-interactive", "--attest-trusted-source", "--yes")
        == 2
    )
    _assert_refused(cli_env, capsys, code, "")
    out = capsys.readouterr().out
    assert "\x1b" not in out and len(out) < 4096


@pytest.mark.parametrize(
    ("extra", "code", "message"),
    [
        ([], "invalid_arguments", "needs --attest-trusted-source"),
        (
            ["--attest-trusted-source", "--garden-config", "/g.json"],
            "invalid_arguments",
            "a restore brings back no Garden",
        ),
        (
            ["--attest-trusted-source"],
            "confirmation_required",
            "--yes is required for install --restore-from",
        ),
    ],
)
def test_a_bundle_install_is_refused_before_anything_is_created(
    cli_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    code: str,
    message: str,
) -> None:
    assert _cli_install(cli_env, "--non-interactive", *extra) == 2
    _assert_refused(cli_env, capsys, code, message)


def test_a_bundle_path_with_a_control_character_is_refused(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    cli_env.bundle = tmp_path / "bun\x1b[8mdle"
    _write_manifest(cli_env.bundle, MANIFEST)
    assert (
        _cli_install(cli_env, "--non-interactive", "--attest-trusted-source", "--yes")
        == 2
    )
    _assert_refused(cli_env, capsys, "installation_failed", "cannot be shown")


def test_a_failing_docker_listing_refuses_the_restore(
    cli_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(argv: list[str], **kwargs: Any) -> Any:
        cli_env.docker_calls.append(argv)
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(subprocess, "run", run)
    assert (
        _cli_install(cli_env, "--non-interactive", "--attest-trusted-source", "--yes")
        == 2
    )
    _assert_refused(cli_env, capsys, "installation_failed", "Cannot list Docker")


@pytest.mark.parametrize("kind", ["container", "volume"])
def test_a_docker_resource_labelled_with_the_instance_is_refused(
    cli_env: SimpleNamespace, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    cli_env.labelled[kind] = "cairn-install-gone-postgres-1\n"
    assert (
        _cli_install(cli_env, "--non-interactive", "--attest-trusted-source", "--yes")
        == 2
    )
    _assert_refused(
        cli_env,
        capsys,
        "instance_exists",
        f"No record under this state root holds instance {INSTANCE}, but Docker "
        f"{kind}s labelled with it exist: cairn-install-gone-postgres-1",
    )


def _record(
    env: SimpleNamespace, name: str, instance_id: str = INSTANCE
) -> dict[str, Any]:
    options = {
        "mode": "docker",
        "port": PORT + 1,
        "semantic": False,
        "source": str(env.source),
        "source_fingerprint": "a" * 64,
        "store": "postgres",
        "instance_id": instance_id,
    }
    with open_context(env.state, name, create=options) as ctx:
        return dict(ctx.state)


OTHER = "11111111-1111-4111-8111-111111111111"


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@pytest.mark.parametrize(
    ("name", "instance_id", "shape", "message"),
    [
        # A name collision with an unrelated installation: choose another name.
        (
            "alpha",
            OTHER,
            "record",
            "An installation named alpha is already recorded under {root} for "
            "another instance, or cannot be read; choose another --name",
        ),
        ("alpha", OTHER, "unreadable", "choose another --name"),
        ("alpha", OTHER, "journal", "choose another --name"),
        # This instance is installed, damaged or not: never a blitz here.
        ("alpha", INSTANCE, "record", "is already installed as alpha under {root}"),
        ("beta", INSTANCE, "record", "is already installed as beta under {root}"),
        (
            "beta",
            INSTANCE,
            "journal",
            "An unfinished blitz of beta under {root} still holds instance "
            f"{INSTANCE}; finish it with cairn-install blitz --name beta "
            "--state-root {root} before restoring, once its confirmation shows "
            "that instance ID",
        ),
        (
            "beta",
            OTHER,
            "unreadable",
            "Cannot read the record beta under {root} to check its instance ID; "
            "inspect it with cairn-install ls --verbose --state-root {root}",
        ),
    ],
)
def test_a_held_name_or_instance_is_refused_with_its_own_message(
    cli_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    name: str,
    instance_id: str,
    shape: str,
    message: str,
) -> None:
    state = _record(cli_env, name, instance_id)
    if shape == "journal":
        # An interrupted blitz leaves only its journal behind.
        shutil.rmtree(cli_env.state / name)
        path = cli_env.state / f".{name}.blitz.json"
        path.write_text(
            json.dumps(
                state | {"status": "blitzing", "blitz_phase": "resources_removed"}
            )
        )
        path.chmod(0o600)
    if shape == "unreadable":
        (cli_env.state / name / "state.json").write_text("{")
    before = _tree(cli_env.state)
    assert (
        _cli_install(cli_env, "--non-interactive", "--attest-trusted-source", "--yes")
        == 2
    )
    err = capsys.readouterr().err
    message = message.replace("{root}", str(cli_env.state))
    assert "[instance_exists]" in err and message in err, err
    assert "Nothing was changed." in err and cli_env.installs == []
    if instance_id == INSTANCE and shape == "record":
        assert "Replace a damaged installation on the same host" in err
    assert "blitz it" not in err.lower()
    # The installation that holds the name or instance is untouched.
    assert _tree(cli_env.state) == before
    assert cli_env.docker_calls == []


def test_an_unrelated_installation_under_another_name_does_not_hold_the_restore(
    cli_env: SimpleNamespace,
) -> None:
    _record(cli_env, "beta", OTHER)
    before = (cli_env.state / "beta" / "state.json").read_bytes()
    assert (
        _cli_install(cli_env, "--non-interactive", "--attest-trusted-source", "--yes")
        == 0
    )
    assert [state["name"] for state in cli_env.installs] == ["alpha"]
    assert (cli_env.state / "beta" / "state.json").read_bytes() == before


def test_a_restore_confirmed_while_another_was_recorded_is_refused(
    cli_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A waits at its prompt; B, with --yes, records the instance; A answers y."""

    def answer(prompt: str) -> str:
        assert (
            _cli_install(
                cli_env,
                "--non-interactive",
                "--attest-trusted-source",
                "--yes",
                name="beta",
            )
            == 0
        )
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    assert _cli_install(cli_env, "--attest-trusted-source") == 2
    assert "is already installed as beta" in capsys.readouterr().err
    assert [state["name"] for state in cli_env.installs] == ["beta"]
    assert sorted(path.name for path in cli_env.state.iterdir()) == ["beta"]


def test_a_restore_that_reaches_the_lock_second_is_refused_and_creates_nothing(
    cli_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B arrives while A holds the state root exclusively, between check and record."""
    opened = core._open_context_locked
    results: list[int] = []

    def holding(*args: Any, **kwargs: Any) -> Context:
        if not results:
            results.append(
                _cli_install(
                    cli_env,
                    "--non-interactive",
                    "--attest-trusted-source",
                    "--yes",
                    name="beta",
                )
            )
        return opened(*args, **kwargs)

    monkeypatch.setattr(core, "_open_context_locked", holding)
    assert (
        _cli_install(cli_env, "--non-interactive", "--attest-trusted-source", "--yes")
        == 0
    )
    assert results == [2]
    assert "busy" in capsys.readouterr().err
    assert [state["name"] for state in cli_env.installs] == ["alpha"]
    assert sorted(path.name for path in cli_env.state.iterdir()) == ["alpha"]


def test_status_shows_where_an_installation_was_restored_from(
    tmp_path: Path, sim: RestoreSim, monkeypatch: pytest.MonkeyPatch
) -> None:
    del sim
    with _open(tmp_path) as ctx:
        ctx.state["restored_from"]["restore_run_id"] = RUN_ID
        ctx.save()
    monkeypatch.setattr(cli, "platform", SimpleNamespace(system=lambda: "Linux"))
    arguments = ["status", "--name", "alpha", "--state-root", str(tmp_path / "state")]
    capture: list[Any] = []
    monkeypatch.setattr(cli, "_render_result", lambda r, **k: capture.append(r))
    assert cli.main(arguments) == 0
    [result] = capture
    assert result["restored_from"]["restore_run_id"] == RUN_ID
    assert result["instance_id"] == INSTANCE


def test_command_failure_keeps_redacted_stderr_for_closed_refusals(
    tmp_path: Path, sim: RestoreSim
) -> None:
    del sim
    with _open(tmp_path) as ctx:
        ctx.add_secret("hunter2-secret-value")
        with pytest.raises(InstallError) as error:
            ctx.command(
                [
                    "sh",
                    "-c",
                    'echo \'{"code": "x"}\' hunter2-secret-value >&2; exit 4',
                ],
                private=True,
            )
    assert error.value.stderr.strip() == '{"code": "x"} [redacted]'


# The installer's copies of runtime rules, held to the runtime.


def _variants() -> list[tuple[str, bytes]]:
    def raw(value: object) -> bytes:
        return json.dumps(value).encode()

    def history(**entry: object) -> dict[str, Any]:
        return MANIFEST | {
            "migration_history": [MANIFEST["migration_history"][0] | entry]
        }

    def head(**entry: object) -> dict[str, Any]:
        return MANIFEST | {"audit_boundary": [MANIFEST["audit_boundary"][0] | entry]}

    def member(**entry: object) -> dict[str, Any]:
        return MANIFEST | {"members": [MANIFEST["members"][0] | entry]}

    cases = [
        ("valid", raw(MANIFEST)),
        ("no heads", raw(MANIFEST | {"audit_boundary": []})),
    ]
    cases += [
        (f"without {key}", raw({k: v for k, v in MANIFEST.items() if k != key}))
        for key in MANIFEST
    ]
    cases += [
        (label, raw(value))
        for label, value in [
            ("extra key", MANIFEST | {"x": 1}),
            ("store other", MANIFEST | {"store": "other"}),
            ("braced UUID", MANIFEST | {"instance_id": "{" + INSTANCE + "}"}),
            ("UUID int", MANIFEST | {"instance_id": 5}),
            ("no fraction", MANIFEST | {"created_at": "2026-12-18T08:27:45Z"}),
            ("short fraction", MANIFEST | {"created_at": "2026-12-18T08:27:45.4Z"}),
            ("offset", MANIFEST | {"created_at": "2026-12-18T08:27:45.401105+00:00"}),
            ("server 0", MANIFEST | {"server_version_num": 0}),
            ("server bool", MANIFEST | {"server_version_num": True}),
            ("server text", MANIFEST | {"server_version_num": "170004"}),
            ("empty pgvector", MANIFEST | {"pgvector_version": ""}),
            ("digest upper", MANIFEST | {"definition_digest": "D" * 64}),
            ("digest short", MANIFEST | {"definition_digest": "d" * 63}),
            ("history empty", MANIFEST | {"migration_history": []}),
            ("history version 0", history(version=0)),
            ("history extra", history(extra=1)),
            ("history name empty", history(name="")),
            ("head sequence -1", head(sequence=-1)),
            ("head digest bad", head(head_digest="x")),
            ("head kind int", head(chain_kind=1)),
            ("two members", MANIFEST | {"members": MANIFEST["members"] * 2}),
            ("member name", member(name="other.pgdump")),
            ("member bytes -1", member(bytes=-1)),
            ("member sha short", member(sha256="d")),
            ("list", [MANIFEST]),
        ]
    ]
    cases += [
        ("not JSON", b"{"),
        ("not UTF-8", b'{"a": "\xff"}'),
        ("duplicate key", raw(MANIFEST)[:-1] + b', "store": "postgres"}'),
        ("deep nesting", b"[" * 100_000 + b"]" * 100_000),
    ]
    return cases


@pytest.mark.parametrize(("label", "raw"), _variants())
def test_the_manifest_check_agrees_with_the_runtime(
    tmp_path: Path, label: str, raw: bytes
) -> None:
    from cairn.operations.pg_restore import PgRestoreError, _read_manifest

    _write_manifest(tmp_path / "bundle", raw)
    try:
        _read_manifest(tmp_path / "bundle")
        runtime = True
    except PgRestoreError:
        runtime = False
    try:
        read_bundle(tmp_path / "bundle")
        installer = True
    except InstallError:
        installer = False
    assert installer == runtime, label


# Where a bundle may lie, and recovery commands that name their state root.


@pytest.mark.parametrize("shape", ["inside", "dot-dot", "symlink", "default root"])
def test_a_bundle_a_blitz_could_delete_is_refused_before_anything_is_created(
    cli_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    shape: str,
) -> None:
    _record(cli_env, "beta", OTHER)
    inside = cli_env.state / "beta" / "backups" / "bundle"
    if shape == "default root":
        # The default state root, while this restore names another one.
        home = tmp_path / "home"
        monkeypatch.setenv("HOME", str(home))
        inside = home / ".local" / "state" / "cairn-install" / "x" / "bundle"
    inside.parent.mkdir(parents=True)
    shutil.copytree(cli_env.bundle, inside)
    cli_env.bundle = {
        "inside": inside,
        "default root": inside,
        "dot-dot": tmp_path / "elsewhere" / ".." / inside.relative_to(tmp_path),
        "symlink": tmp_path / "link",
    }[shape]
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "link").symlink_to(inside)
    before = _tree(cli_env.state)
    assert (
        _cli_install(cli_env, "--non-interactive", "--attest-trusted-source", "--yes")
        == 2
    )
    err = capsys.readouterr().err
    if shape == "symlink":
        # Refused before it is followed; the resolved check stands behind it.
        assert "[installation_failed]" in err and "contains a symlink" in err, err
    else:
        assert "[bundle_in_state_root]" in err and "Nothing was changed." in err, err
    assert cli_env.installs == [] and cli_env.docker_calls == []
    assert _tree(cli_env.state) == before


def test_the_resolved_check_refuses_a_symlink_into_the_state_root(
    tmp_path: Path,
) -> None:
    from cairn_install.restore import refuse_bundle_in_state_root

    root = tmp_path / "state"
    (root / "beta").mkdir(parents=True)
    (tmp_path / "link").symlink_to(root / "beta")
    with pytest.raises(InstallError) as error:
        refuse_bundle_in_state_root(tmp_path / "link" / "bundle", [root])
    assert error.value.code == "bundle_in_state_root"
    refuse_bundle_in_state_root(tmp_path / "bundle", [root])


def test_one_name_under_two_state_roots_is_told_apart(
    cli_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """A blitz journal under a custom root; a healthy namesake under another."""
    healthy_root = tmp_path / "default-state"
    healthy = SimpleNamespace(source=cli_env.source, state=healthy_root)
    _record(healthy, "beta", OTHER)
    healthy_before = _tree(healthy_root)
    state = _record(cli_env, "beta", INSTANCE)
    shutil.rmtree(cli_env.state / "beta")
    journal = cli_env.state / ".beta.blitz.json"
    journal.write_text(
        json.dumps(state | {"status": "blitzing", "blitz_phase": "resources_removed"})
    )
    journal.chmod(0o600)
    assert (
        _cli_install(cli_env, "--non-interactive", "--attest-trusted-source", "--yes")
        == 2
    )
    err = capsys.readouterr().err
    assert (
        f"finish it with cairn-install blitz --name beta --state-root {cli_env.state} "
        in err
    ), err
    assert f"holds instance {INSTANCE}" in err
    # Blitz's own confirmation names the state root and the instance, so each
    # namesake can be told apart before anything is deleted.
    for root, instance in ((healthy_root, OTHER), (cli_env.state, INSTANCE)):
        assert (
            cli.main(
                [
                    "blitz",
                    "--name",
                    "beta",
                    "--state-root",
                    str(root),
                    "--non-interactive",
                ]
            )
            == 2
        )
        out = capsys.readouterr().out
        assert f"for 'beta' under {root} (instance {instance})" in out, out
    assert _tree(healthy_root) == healthy_before and journal.exists()
