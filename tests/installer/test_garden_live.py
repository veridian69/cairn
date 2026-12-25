"""Opt-in real Cairn + built Garden host acceptance, using only temporary data."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import uvicorn
from support import tamper
from support.postgres import PostgresDatabase
from support.served import lease_free, store_block

from cairn.bootstrap.procedures import bootstrap_realm
from cairn.catalogue.pg_migration import initialise_instance
from cairn.runtime.composition import build_application
from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig
from cairn_install import docker, garden, garden_backup
from cairn_install.core import Context, InstallError, open_context
from cairn_install.verification import ready
from cairn_install.workflow import GardenAdapter

from .tls_support import self_signed


def _back_up(ctx: Context, binary: Path, host_config: Path, root: Path) -> Path:
    """garden-backup's own archive of the stopped Garden, without Docker."""
    stamp = "20261224T010203Z"
    backups = root / "backups"
    created = subprocess.run(
        [str(binary), "snapshot", "create", "--host-config", str(host_config)]
        + ["--backup-dir", str(backups), f"team-{stamp.lower()}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert created.returncode == 0, created.stderr
    snapshot_id = created.stdout.split()[2]

    class Exporter:
        def garden_export(self, snapshot: str, dest: Path) -> None:
            shutil.copytree(backups / snapshot, dest, dirs_exist_ok=True)

    ctx.write_file(ctx.root / "compose.yaml", "services: {}\n")
    archive = root / "safe" / f"garden-backup-{stamp}.tar"
    archive.parent.mkdir(mode=0o700)
    garden_backup._archive(
        ctx,
        cast(GardenAdapter, Exporter()),
        {"snapshot_id": snapshot_id, "archive": str(archive), "sha256": None},
        garden_backup._archive_tools(),
    )
    return archive


@pytest.mark.postgres
@pytest.mark.skipif(
    not os.environ.get("GARDEN_TEST_BINARY"),
    reason="explicit built Garden integration gate",
)
def test_managed_enrolment_tls_host_restart_and_retained_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    postgres_database: PostgresDatabase,
) -> None:
    binary = Path(os.environ["GARDEN_TEST_BINARY"])
    assert binary.is_absolute() and binary.is_file()
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    self_signed(cert, key, "garden.example.test", days=2)
    with socket.socket() as allocated:
        allocated.bind(("127.0.0.1", 0))
        garden_port = allocated.getsockname()[1]
    options_file = tmp_path / "garden.json"
    options_file.write_text(
        json.dumps(
            {
                "endpoint": "https://garden.example.test/mcp",
                "port": garden_port,
                "tls_cert_file": str(cert),
                "tls_key_file": str(key),
                "tls_ca_file": str(cert),
                "scope": {
                    "realm": "local",
                    "segments": [
                        {"kind": "job", "identifier": "acceptance"},
                        {"kind": "run", "identifier": "isolated"},
                    ],
                },
                "participants": {"val": "codex", "spike": "claude"},
                "expires_at": (datetime.now(UTC) + timedelta(days=1)).strftime(
                    "%Y-%m-%dT%H:%M:%S.%fZ"
                ),
            }
        )
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        cairn_port = listener.getsockname()[1]
        with open_context(
            tmp_path / "state",
            "acceptance",
            create={
                "source": str(Path(__file__).resolve().parents[2]),
                "mode": "docker",
                "store": "postgres",
                "semantic": False,
                "port": cairn_port,
                "garden": {"options": garden.load_options(options_file, "docker")},
            },
        ) as ctx:
            data, credentials = ctx.root / "data", ctx.root / "credentials"
            data.mkdir(mode=0o700)
            credentials.mkdir(mode=0o700)
            config = CairnConfig(
                schema_version="cairn.config/v1",
                instance_id=UUID(ctx.instance_id),
                mode="test",
                http=HttpConfig(host="127.0.0.1", port=cairn_port),
                paths=PathConfig(data=data, credentials=credentials),
                store=store_block(postgres_database, credentials),
            )

            def clock() -> datetime:
                return datetime.now(UTC)

            initialise_instance(
                postgres_database.owner.login(), config.instance_id, clock()
            )
            admin = bootstrap_realm(
                config,
                realm_id="local",
                label="integration-only",
                clock=clock,
                uuid_factory=uuid4,
                entropy=secrets.token_bytes,
            )
            lease_free(postgres_database)
            server = uvicorn.Server(
                uvicorn.Config(
                    build_application(config),
                    log_config=None,
                    log_level="critical",
                    access_log=False,
                )
            )
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [listener]}, daemon=True
            )
            thread.start()
            host = None
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    assert thread.is_alive() and time.monotonic() < deadline
                    time.sleep(0.01)
                garden.prepare(ctx)
                ctx.write_file(
                    credentials / "admin.token", admin.token + "\n", secret=True
                )
                garden.enrol(ctx, ready(ctx))
                host_config = ctx.root / "garden" / "host.json"
                ctx.write_file(
                    host_config,
                    json.dumps(
                        {
                            "gateway": garden.gateway_config(
                                ctx,
                                data_dir=str(ctx.root / "garden" / "data"),
                                cert_file=str(
                                    ctx.root / "garden" / "tls" / "server.crt"
                                ),
                                key_file=str(
                                    ctx.root / "garden" / "tls" / "server.key"
                                ),
                                daemon_url_file=str(
                                    ctx.root / "garden" / "run" / "daemon.url"
                                ),
                                listen=f"127.0.0.1:{garden_port}",
                                cairn_url=f"http://127.0.0.1:{cairn_port}/memory/v2/diagnose",
                            )
                        }
                    ),
                )
                monkeypatch.setattr(garden, "READY_SECONDS", 15)
                token, sender = (
                    ctx.read_secret(
                        Path(ctx.state["garden"]["agents"][name]["token_file"])
                    )
                    for name in ("val", "spike")
                )
                tls = garden.client_tls(str(cert))

                def call(
                    name: str, arguments: dict[str, object], bearer: str = token
                ) -> dict[str, Any]:
                    connection = garden._LocalTLS(
                        "garden.example.test", 443, "127.0.0.1", garden_port, tls, 5
                    )
                    try:
                        result = garden._rpc(
                            connection,
                            bearer,
                            2,
                            "tools/call",
                            {"name": name, "arguments": arguments},
                        )
                        assert not result.get("isError")
                        return result["structuredContent"]  # type: ignore[no-any-return]
                    finally:
                        connection.close()

                with (tmp_path / "host.log").open("wb") as log:
                    host = subprocess.Popen(
                        [str(binary), "host", "--config", str(host_config)],
                        stdout=log,
                        stderr=log,
                    )
                    garden.verify(ctx)
                    generation = ctx.state["garden"]["verification"]["val"][
                        "generation"
                    ]
                    sent = call(
                        "send_message",
                        {"content": "isolated retention proof", "recipients": ["val"]},
                        sender,
                    )

                    consumer = str(uuid4())

                    def next_message() -> dict[str, Any]:
                        return call("poll_inbox", {"consumer_id": consumer})

                    first = next_message()
                    assert first["message"]["id"] == sent["id"]
                    call(
                        "acknowledge",
                        {"consumer_id": consumer, "receipt": first["receipt"]},
                    )
                    waiting = call(
                        "send_message",
                        {"content": "unread", "recipients": ["val"]},
                        sender,
                    )
                    assert next_message()["message"]["id"] == waiting["id"]
                    host.terminate()
                    assert host.wait(timeout=10) == 0
                    host = subprocess.Popen(
                        [str(binary), "host", "--config", str(host_config)],
                        stdout=log,
                        stderr=log,
                    )
                    garden.enrol(ctx, admin.token)
                    garden.verify(ctx)
                    assert (
                        ctx.state["garden"]["verification"]["val"]["generation"]
                        == generation
                    )
                    history = call(
                        "read_messages", {"generation": generation, "limit": 20}
                    )
                    assert any(
                        item["id"] == sent["id"]
                        and item["content"] == "isolated retention proof"
                        for item in history["messages"]
                    )
                    garden.profiles(ctx)

                    # Back Garden up, lose it with its installation's record, and
                    # bring it back for the same Cairn from the archive alone.
                    host.terminate()
                    assert host.wait(timeout=10) == 0
                    data_dir = ctx.root / "garden" / "data"
                    archive = _back_up(ctx, binary, host_config, tmp_path)
                    shutil.rmtree(data_dir)
                    monkeypatch.setattr(garden_backup, "_DATA_DIR", str(data_dir))
                    options = garden.load_options(options_file, "docker")
                    restore = garden_backup.read_restore(ctx, archive, options)
                    with tamper.connect(postgres_database.conninfo()) as connection:

                        def principals(*names: str) -> list[tuple[Any, ...]]:
                            query = docker._garden_principals_sql(names)
                            rows = connection.execute(query.encode()).fetchall()
                            return sorted(rows)

                        assert principals("spike", "val") == sorted(
                            (identifier, f"garden-{name}", "workload")
                            for name, identifier in restore["principals"].items()
                        )
                        # Cairn never takes a label twice, whatever its kind.
                        taken = {
                            "realm_id": "local",
                            "kind": "human",
                            "label": "garden-taken",
                        }

                        def create() -> None:
                            garden.request(
                                ctx,
                                "/v1/create-principal",
                                admin.token,
                                data=json.dumps(taken).encode(),
                                key=str(uuid4()),
                            )

                        create()
                        with pytest.raises(InstallError, match="HTTP 400"):
                            create()
                        # Only what is asked, and a quote stays part of the name.
                        [row] = principals("new", "taken", "x') OR ('1'='1")
                        assert row[1:] == ("garden-taken", "human")
                    subprocess.run(
                        [
                            sys.executable,
                            "-c",
                            docker._GARDEN_RESTORE_CODE.replace(
                                "/src", str(data_dir.parent)
                            ),
                            *("data", "data.pre-restore", "data.restore"),
                            restore["snapshot_id"],
                        ],
                        input=archive.read_bytes(),
                        check=True,
                    )
                    options["stream"] = restore["stream"]

                    def held() -> list[list[str]]:
                        with tamper.connect(postgres_database.conninfo()) as connection:
                            rows = connection.execute(docker._GARDEN_HELD_SQL)
                            return [list(row) for row in rows]

                    def live() -> set[str]:
                        return {row[3] for row in held()}

                    inherited = {
                        agent[field]
                        for agent in ctx.state["garden"]["agents"].values()
                        for field in ("credential_id", "grant_id")
                    }
                    assert live() == inherited and len(inherited) == 4
                    with open_context(
                        tmp_path / "restored",
                        "acceptance",
                        create={
                            "source": str(ctx.source),
                            "mode": "docker",
                            "store": "postgres",
                            "semantic": False,
                            "port": cairn_port,
                            "instance_id": ctx.instance_id,
                            "garden": {
                                "options": options,
                                "agents": {
                                    name: {"adopted": identifier}
                                    for name, identifier in restore[
                                        "principals"
                                    ].items()
                                },
                            },
                        },
                    ) as again:
                        garden.prepare(again)
                        again.write_file(
                            again.root / "credentials" / "admin.token",
                            admin.token + "\n",
                            secret=True,
                        )
                        garden.enrol(again, ready(again))
                        config_path = again.root / "garden" / "host.json"
                        saved = json.loads(host_config.read_text())["gateway"]
                        gateway = garden.gateway_config(
                            again,
                            data_dir=str(data_dir),
                            cert_file=saved["tls_cert_file"],
                            key_file=saved["tls_key_file"],
                            daemon_url_file=saved["daemon_url_file"],
                            listen=saved["listen"],
                            cairn_url=f"http://127.0.0.1:{cairn_port}",
                        )
                        assert gateway["principals"] == saved["principals"]
                        again.write_file(
                            config_path,
                            json.dumps(
                                {"gateway": gateway, "stream": options["stream"]}
                            ),
                        )
                        host = subprocess.Popen(
                            [str(binary), "host", "--config", str(config_path)],
                            stdout=log,
                            stderr=log,
                        )
                        # verify uses the new credentials, call the one from before.
                        garden.verify(again)
                        issued = again.state["garden"]["agents"]["val"]["token_file"]
                        assert again.read_secret(Path(issued)) != token
                        restored = call(
                            "read_messages", {"generation": generation, "limit": 20}
                        )
                        assert restored["messages"] == history["messages"]
                        # A reset position would hand out the first message again.
                        assert next_message()["message"]["id"] == waiting["id"]
                        after = call(
                            "send_message",
                            {"content": "after the restore", "recipients": ["val"]},
                        )
                        assert after["id"] != sent["id"]

                        # Removal finds what an interrupted enrolment left: here
                        # val's record lost Cairn's answers, and Cairn never got
                        # one more request, which must not be sent now either.
                        agents = again.state["garden"]["agents"]
                        lost = agents["val"]
                        del lost["credential_id"], lost["grant_id"]
                        for operation in ("issue-credential", "create-grant"):
                            del lost["operations"][operation]["receipt"]
                        Path(issued).with_name("issue.json").unlink()
                        unsent = lost["operations"]["create-grant"]["body"]
                        agents["unsent"] = {
                            "operations": {
                                "create-grant": {"key": str(uuid4()), "body": unsent}
                            }
                        }
                        assert len(live() - inherited) == 4
                        garden.revoke(again, admin.token, held)
                        assert len(live() - inherited) == 4
                        # Another issuer's request under the key of val's, for what
                        # the first installation issued to spike.
                        spike = ctx.state["garden"]["agents"]["spike"]
                        with tamper.connect(postgres_database.conninfo()) as connection:
                            copied = connection.execute(
                                "INSERT INTO cairn.idempotency_records SELECT %s, "
                                "operation, %s, command_digest, result_schema, "
                                "result_bytes, result_digest, %s, original_event_id, "
                                "created_at FROM cairn.idempotency_records "
                                "WHERE idempotency_key = %s",
                                (
                                    spike["principal_id"],
                                    lost["operations"]["issue-credential"]["key"],
                                    str(uuid4()),
                                    spike["operations"]["issue-credential"]["key"],
                                ),
                            )
                            assert copied.rowcount == 1
                        again.state["garden"]["remove"] = {"phase": "stopping"}
                        garden.revoke(again, admin.token, held)
                        assert live() == inherited
                        assert "garden_unrevoked" not in again.state
                        # Asked again, Cairn would refuse; the catalogue is enough.
                        garden.revoke(again, admin.token, held)
                        assert live() == inherited
            finally:
                if host is not None and host.poll() is None:
                    host.terminate()
                    host.wait(timeout=10)
                server.should_exit = True
                thread.join(timeout=10)
                assert not thread.is_alive()
