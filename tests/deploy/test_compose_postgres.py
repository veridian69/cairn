"""The catalogue-on-PostgreSQL overlay and its example configuration
(deploy/compose/compose.postgres.yaml over compose.yaml,
config.example.yaml, postgres/pg_hba.conf).

The sources are parsed, as ``test_compose_project.py`` parses the base, so
that the posture holds on a host without Docker: one pin shared with the
PostgreSQL tests, the database published on loopback only, the superuser's
password as a file, TLS for every TCP connection and SCRAM only, the
server's key staged into a tmpfs and failing closed, every bind read-only
with its source never created, Cairn unmodified (no ``user:``) reading its
store secrets from a read-only volume, and labels a provisioner and a
teardown can verify. With Docker, ``docker compose config`` renders the two
files together with images.lock.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import yaml
from support import postgres as pg

from cairn.runtime.config import load_config

REPOSITORY = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPOSITORY / "deploy" / "compose"
BASE_FILE = COMPOSE_DIR / "compose.yaml"
OVERLAY_FILE = COMPOSE_DIR / "compose.postgres.yaml"
HBA_FILE = COMPOSE_DIR / "postgres" / "pg_hba.conf"
EXAMPLE = COMPOSE_DIR / "config.example.yaml"
IMAGES_LOCK = REPOSITORY / "deploy" / "images.lock"
RIG_LABEL = pg.LABEL_PREFIX.removesuffix(".test-postgres") + ".pg-rig"
ID_LABEL = RIG_LABEL + ".id"
RIG_ID = "${CAIRN_RIG_ID:?the rig identity, from the secrets directory}"
STORE_SECRETS = "/var/run/secrets/cairn-store"

OVERLAY: dict[str, Any] = yaml.safe_load(OVERLAY_FILE.read_text(encoding="utf-8"))
POSTGRES: dict[str, Any] = OVERLAY["services"]["postgres"]
CAIRN: dict[str, Any] = OVERLAY["services"]["cairn"]


def _lock() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in IMAGES_LOCK.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator and not key.startswith("#"):
            values[key.strip()] = value.strip()
    return values


def _mount(service: dict[str, Any], target: str) -> dict[str, Any]:
    (found,) = [m for m in service["volumes"] if m["target"] == target]
    mount: dict[str, Any] = found
    return mount


def test_it_is_an_overlay_of_the_base_adding_postgres_and_a_one_off() -> None:
    assert set(OVERLAY["services"]) == {"cairn", "postgres", "store-secret-init"}
    assert "name" not in OVERLAY, "the project is named on every command"
    base = yaml.safe_load(BASE_FILE.read_text(encoding="utf-8"))
    assert set(base["services"]) == {"cairn"}
    # The overlay extends cairn with a dependency and one mount, nothing else.
    assert set(CAIRN) == {"depends_on", "volumes", "labels"}
    assert CAIRN["labels"] == {RIG_LABEL: "cairn", ID_LABEL: RIG_ID}
    assert CAIRN["depends_on"] == {"postgres": {"condition": "service_healthy"}}


def test_no_service_is_given_another_user() -> None:
    """D3: the unmodified 65532:0 Cairn image, and the postgres image's own
    entrypoint user."""
    assert "user" not in CAIRN and "user" not in POSTGRES
    assert "user" not in yaml.safe_load(BASE_FILE.read_text())["services"]["cairn"]


def test_cairn_reads_its_store_secrets_from_a_read_only_volume() -> None:
    assert CAIRN["volumes"] == [
        {
            "type": "volume",
            "source": "store-secrets",
            "target": STORE_SECRETS,
            "read_only": True,
        }
    ]
    assert OVERLAY["volumes"]["store-secrets"] == {
        "labels": {RIG_LABEL: "store-secrets", ID_LABEL: RIG_ID}
    }


def test_the_one_off_sees_two_files_and_the_volume_and_nothing_else() -> None:
    """Root, to give the files to 65532, so everything else is taken away. It
    has a profile, so `up` and `create` leave it out."""
    init = OVERLAY["services"]["store-secret-init"]
    assert init["profiles"] == ["store-init"]
    assert init["image"].startswith("${CAIRN_IMAGE:?")
    assert (init["user"], init["network_mode"]) == ("0:0", "none")
    assert init["read_only"] is True and init["cap_drop"] == ["ALL"]
    assert init["cap_add"] == ["CHOWN", "DAC_OVERRIDE", "FOWNER"]
    assert init["security_opt"] == ["no-new-privileges:true"]
    assert [m["target"] for m in init["volumes"]] == [
        "/source/ca.crt",
        "/source/cairn_app",
        "/target",
    ]
    for name in ("ca.crt", "cairn_app"):
        mount = _mount(init, f"/source/{name}")
        assert mount["source"].endswith(f"}}/{name}")
        assert mount["read_only"] is True
        assert mount["bind"] == {"create_host_path": False}


def test_the_image_is_the_tests_pin_through_images_lock() -> None:
    assert POSTGRES["image"].startswith("${POSTGRES_IMAGE:?")
    assert _lock()["POSTGRES_IMAGE"] == pg.IMAGE
    example = (COMPOSE_DIR / ".env.example").read_text(encoding="utf-8")
    assert "POSTGRES_IMAGE" not in example


def test_the_database_is_published_on_loopback_only() -> None:
    (published,) = POSTGRES["ports"]
    assert published.startswith("127.0.0.1:${POSTGRES_HOST_PORT:?")
    assert published.endswith(":5432")
    assert "network_mode" not in POSTGRES


def test_the_password_is_a_secret_file_and_scram_is_the_only_method() -> None:
    environment = POSTGRES["environment"]
    assert set(environment) == {"POSTGRES_PASSWORD_FILE", "POSTGRES_INITDB_ARGS"}
    assert environment["POSTGRES_PASSWORD_FILE"] == "/run/secrets/postgres_password"
    assert environment["POSTGRES_INITDB_ARGS"].split() == [
        "--auth-host=scram-sha-256",
        "--auth-local=scram-sha-256",
        "--encoding=UTF8",
        "--locale=C",
    ]
    assert POSTGRES["secrets"] == ["postgres_password"]
    assert OVERLAY["secrets"]["postgres_password"]["file"].endswith("}/postgres")
    text = OVERLAY_FILE.read_text(encoding="utf-8")
    assert "POSTGRES_PASSWORD:" not in text
    assert "POSTGRES_HOST_AUTH_METHOD" not in text


def test_every_tcp_connection_is_tls_and_scram() -> None:
    lines = [
        line.split()
        for line in HBA_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert lines == [
        ["local", "all", "all", "scram-sha-256"],
        ["hostssl", "all", "all", "all", "scram-sha-256"],
    ]
    hba = _mount(POSTGRES, "/etc/postgresql/pg_hba.conf")
    assert hba["source"] == "./postgres/pg_hba.conf"


def test_the_key_is_staged_into_a_tmpfs_and_the_start_fails_closed() -> None:
    """D1: the wrapper the image's root entrypoint runs."""
    shell, flags, script = POSTGRES["command"]
    assert (shell, flags) == ("sh", "-euc")
    steps = [step.strip() for step in script.split(";")]
    assert steps[:4] == [
        'test "$$(stat -f -c %T /run/postgresql-tls)" = tmpfs',
        "install -d -o postgres -g postgres -m 0700 /run/postgresql-tls",
        "install -o postgres -g postgres -m 0600 "
        "/run/rig-tls/server.key /run/postgresql-tls/server.key",
        "install -o postgres -g postgres -m 0644 "
        "/run/rig-tls/server.crt /run/postgresql-tls/server.crt",
    ]
    final = steps[4].split()
    assert final[:3] == ["exec", "docker-entrypoint.sh", "postgres"]
    assert final[3::2] == ["-c"] * 26
    assert final[4::2] == [
        "ssl=on",
        "ssl_cert_file=/run/postgresql-tls/server.crt",
        "ssl_key_file=/run/postgresql-tls/server.key",
        "ssl_min_protocol_version=TLSv1.2",
        "hba_file=/etc/postgresql/pg_hba.conf",
        "fsync=on",
        "synchronous_commit=on",
        "full_page_writes=on",
        "password_encryption=scram-sha-256",
        "shared_preload_libraries=",
        "session_preload_libraries=",
        "local_preload_libraries=",
        "log_destination=stderr",
        "log_error_verbosity=terse",
        "log_min_messages=warning",
        "log_min_error_statement=panic",
        "log_statement=none",
        "log_parameter_max_length=0",
        "log_parameter_max_length_on_error=0",
        "log_min_duration_statement=-1",
        "log_min_duration_sample=-1",
        "log_statement_sample_rate=0",
        "log_transaction_sample_rate=0",
        "debug_print_parse=off",
        "debug_print_rewritten=off",
        "debug_print_plan=off",
    ]
    assert len(steps) == 5
    assert POSTGRES["tmpfs"] == [
        "/run/postgresql-tls:rw,noexec,nosuid,nodev,size=1m,mode=0700",
        "/var/run/postgresql:rw,noexec,nosuid,nodev,size=1m",
        "/tmp:rw,noexec,nosuid,nodev,size=64m",
    ]


def test_the_database_service_is_hardened_as_far_as_the_image_allows() -> None:
    """S1: only the capabilities the root entrypoint needs to stage the key
    and drop to the postgres user, no privilege gain, a read-only root."""
    assert POSTGRES["cap_drop"] == ["ALL"]
    assert POSTGRES["cap_add"] == [
        "CHOWN",
        "DAC_OVERRIDE",
        "FOWNER",
        "SETUID",
        "SETGID",
    ]
    assert POSTGRES["security_opt"] == ["no-new-privileges:true"]
    assert POSTGRES["read_only"] is True
    assert "privileged" not in POSTGRES


def test_every_resource_carries_the_rig_and_its_identity() -> None:
    """The rig's one identity on both services, all three volumes and the
    network: what every subcommand requires, and what another rig's
    resources, or another project's of the same names, lack."""
    assert OVERLAY["volumes"] == {
        key: {"labels": {RIG_LABEL: key, ID_LABEL: RIG_ID}}
        for key in ("pgdata", "store-secrets", "cairn-data")
    }
    assert OVERLAY["networks"] == {
        "default": {"labels": {RIG_LABEL: "default", ID_LABEL: RIG_ID}}
    }
    for service in ("cairn", "postgres", "store-secret-init"):
        assert OVERLAY["services"][service]["labels"] == {
            RIG_LABEL: service,
            ID_LABEL: RIG_ID,
        }


def test_every_bind_is_read_only_and_never_creates_its_source() -> None:
    binds = [m for m in POSTGRES["volumes"] if m["type"] == "bind"]
    assert {m["target"] for m in binds} == {
        "/run/rig-tls/server.key",
        "/run/rig-tls/server.crt",
        "/etc/postgresql/pg_hba.conf",
    }
    for mount in binds:
        assert mount["read_only"] is True, mount["target"]
        assert mount["bind"] == {"create_host_path": False}, mount["target"]
    key = _mount(POSTGRES, "/run/rig-tls/server.key")
    assert key["source"].endswith("}/server.key")
    # The CA's key is mounted nowhere.
    assert "ca.key" not in OVERLAY_FILE.read_text(encoding="utf-8")


def test_the_data_is_a_project_prefixed_labelled_volume() -> None:
    data = _mount(POSTGRES, "/var/lib/postgresql/data")
    assert data == {
        "type": "volume",
        "source": "pgdata",
        "target": "/var/lib/postgresql/data",
    }
    assert OVERLAY["volumes"]["pgdata"] == {
        "labels": {RIG_LABEL: "pgdata", ID_LABEL: RIG_ID}
    }


def test_health_is_tcp_readiness_and_the_database_restarts_like_cairn() -> None:
    assert POSTGRES["healthcheck"]["test"] == [
        "CMD",
        "pg_isready",
        "--host=127.0.0.1",
        "--port=5432",
        "--username=postgres",
        "--dbname=postgres",
    ]
    assert POSTGRES["restart"] == "always"


@pytest.mark.postgres
def test_the_two_files_render_together_with_images_lock(tmp_path: Path) -> None:
    found = pg.find_docker()
    if isinstance(found, pg.Unavailable):
        pg.refuse(found)
    environment = tmp_path / "instance.env"
    environment.write_text(
        "CAIRN_HOST_PORT=58080\n"
        f"CAIRN_CONFIG_FILE={tmp_path / 'config.yaml'}\n"
        f"CAIRN_CREDENTIALS_DIR={tmp_path / 'credentials'}\n"
        "POSTGRES_HOST_PORT=55432\n"
        f"POSTGRES_SECRETS_DIR={tmp_path / 'secrets'}\n"
        "CAIRN_RIG_ID=22222222-2222-4222-8222-222222222222\n",
        encoding="utf-8",
    )
    rendered = subprocess.run(
        found.command(
            "compose",
            "--env-file", str(IMAGES_LOCK),
            "--env-file", str(environment),
            "-p", "cairn-pg-rigtest-render",
            "-f", str(BASE_FILE),
            "-f", str(OVERLAY_FILE),
            "config",
        ),
        capture_output=True,
        text=True,
        env=pg._docker_environment(),
        timeout=60,
        check=False,
    )  # fmt: skip
    assert rendered.returncode == 0, rendered.stderr
    document = yaml.safe_load(rendered.stdout)
    postgres = document["services"]["postgres"]
    cairn = document["services"]["cairn"]
    assert postgres["image"] == pg.IMAGE
    assert cairn["image"] == _lock()["CAIRN_IMAGE"]
    assert [p["host_ip"] for p in postgres["ports"]] == ["127.0.0.1"]
    assert "user" not in cairn
    assert cairn["read_only"] is True
    store = [m for m in cairn["volumes"] if m["target"] == STORE_SECRETS]
    assert store == [
        {
            "type": "volume",
            "source": "store-secrets",
            "target": STORE_SECRETS,
            "read_only": True,
        }
    ]
    assert document["volumes"]["store-secrets"]["name"] == (
        "cairn-pg-rigtest-render_store-secrets"
    )
    hba = [m for m in postgres["volumes"] if m["target"].endswith("pg_hba.conf")]
    assert [m["source"] for m in hba] == [str(HBA_FILE)]
    for service in (postgres, cairn):
        for mount in service["volumes"]:
            if mount["type"] == "bind":
                assert mount["bind"]["create_host_path"] is False, mount["target"]


def test_the_example_configuration_is_the_in_container_one(tmp_path: Path) -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    instance = "22222222-2222-4222-8222-222222222222"
    filled = text.replace("REPLACE_WITH_PROVISIONED_INSTANCE_UUID", instance)
    assert "REPLACE" not in yaml.safe_dump(yaml.safe_load(filled))
    path = tmp_path / "config.yaml"
    path.write_text(filled, encoding="utf-8")
    config = load_config(path)
    assert config.instance_id == UUID(instance)
    assert (config.http.host, config.http.port) == ("0.0.0.0", 8000)
    assert config.attic.enabled is True
    assert config.semantic is not None and config.semantic_enabled is False
    assert yaml.safe_load(text)["delivery"]["repair_cap"] == 50
    assert "graphiti" not in yaml.safe_load(text)
    store = config.store
    assert store is not None
    assert (store.host, store.port, store.database, store.user, store.sslmode) == (
        "postgres",
        5432,
        "cairn",
        "cairn_app",
        "verify-full",
    )
    assert store.password_file == Path(STORE_SECRETS) / "cairn_app"
    assert store.sslrootcert == Path(STORE_SECRETS) / "ca.crt"
