"""Rendering of a guided Docker installation whose catalogue is PostgreSQL.

Plain unit tests: nothing here starts Docker or a database.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from cairn.runtime.config import load_config
from cairn_install.docker_assets import render_compose, render_config, render_pg_hba

REPOSITORY = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPOSITORY / "deploy" / "compose"
INSTANCE = "0b8d6c55-3c0e-4d8e-9a57-6f1f0d4b2c11"
# A `$` in an owner label and in the root proves that `_quoted` escapes both.
RUN = "run-$1"
ROOT = Path("/srv/cairn $x")
OWNER = {"io.cairn.install.instance": INSTANCE, "io.cairn.install.run": RUN}


def _postgres_image() -> str:
    for line in (REPOSITORY / "deploy" / "images.lock").read_text().splitlines():
        name, _, value = line.partition("=")
        if name == "POSTGRES_IMAGE":
            return value
    raise AssertionError("POSTGRES_IMAGE is not pinned in deploy/images.lock")


def _render(*, garden: bool, root: Path = ROOT, **extra: Any) -> str:
    return render_compose(
        image="cairn:1.2.3",
        port=18080,
        root=root,
        instance_id=INSTANCE,
        run_id=RUN,
        garden_image="cairn-garden:1.2.3" if garden else None,
        **extra,
    )


def _postgres(*, garden: bool, root: Path = ROOT) -> str:
    return _render(garden=garden, root=root, postgres_image=_postgres_image())


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# A fixed image, so that a new pin in deploy/images.lock leaves these alone.
PINNED_IMAGE = "postgres:17.2@sha256:" + "ab" * 32


# Computed from the renderer with store="postgres" before the SQLite store was
# removed. Installed files are verified by SHA-256, so a PostgreSQL
# installation's render must never change a byte.
@pytest.mark.parametrize(
    ("extra", "digest"),
    [
        ({}, "ca1b3fc181ff64d1d6bc3d49e7a6acc58f096221c951f61a586a52fccc8b05f7"),
        (
            {"garden_image": "cairn-garden:1.2.3"},
            "d4033eadddd22bbb0fd92f580db714010ebbe4672eed75354eba0afb40347246",
        ),
        (
            {
                "garden_image": "cairn-garden:1.2.3",
                "garden_port": 9443,
                "garden_listen": "::1",
            },
            "ad73fa4814c49c2de9293690f5a306e569b159cddf77adb6ebe4017ee349c05c",
        ),
    ],
)
def test_postgres_compose_is_byte_identical(extra: dict[str, Any], digest: str) -> None:
    arguments: dict[str, Any] = {
        "image": "cairn:1.2.3",
        "port": 18080,
        "root": ROOT,
        "instance_id": INSTANCE,
        "run_id": RUN,
        "postgres_image": PINNED_IMAGE,
        **extra,
    }
    assert _sha256(render_compose(**arguments)) == digest


@pytest.mark.parametrize(
    ("realm", "digest"),
    [
        # What installers before v3.5.0 wrote.
        (None, "a3997cb206eeb843b9acfeaf018cfb8277d5c2bb89b2d13dba7407d33a54bdcc"),
        ("local", "06584dbca9a44494310bbfa146f623dc306d9c1bcf98003f632aa649cdd22758"),
    ],
)
def test_postgres_config_is_byte_identical(realm: str | None, digest: str) -> None:
    assert _sha256(render_config(INSTANCE, realm)) == digest


def test_a_missing_postgres_image_is_refused() -> None:
    with pytest.raises(ValueError, match="postgres_image"):
        _render(garden=False, postgres_image="")


def test_postgres_config_loads_through_the_runtime_loader(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    # A legal realm name that YAML reads as null unless it is quoted.
    path.write_text(render_config(INSTANCE, "null"))

    config = load_config(path)

    assert config.store is not None
    assert str(config.instance_id) == INSTANCE
    assert config.store.host == "postgres"
    assert config.store.sslmode == "verify-full"
    assert config.attic.enabled
    assert not config.semantic_enabled
    assert config.mcp.instructions_realm == "null"
    example = yaml.safe_load((COMPOSE_DIR / "config.example.yaml").read_text())
    rendered = yaml.safe_load(path.read_text())
    assert rendered["store"] == example["store"]
    assert rendered["paths"] == example["paths"]


@pytest.mark.parametrize("garden", [False, True])
def test_postgres_compose_structure(garden: bool) -> None:
    text = _postgres(garden=garden)
    document = yaml.safe_load(text)
    services = document["services"]
    volumes = document["volumes"]

    expected_services = {"cairn", "postgres", "store-secret-init"}
    expected_volumes = {"cairn-data", "pgdata", "store-secrets"}
    if garden:
        expected_services |= {"garden", "garden-secret-init"}
        expected_volumes |= {"garden-data", "garden-tls"}
    assert set(services) == expected_services
    assert set(volumes) == expected_volumes
    # Ownership proof and blitz select by these labels: every service, volume
    # and the network carries them exactly.
    # Parsed without Compose's interpolation, so `$` is still escaped.
    labels = {key: value.replace("$", "$$") for key, value in OWNER.items()}
    for name, service in services.items():
        assert service["labels"] == labels, name
    for name, volume in volumes.items():
        assert volume["labels"] == labels, name
    assert document["networks"]["default"]["labels"] == labels

    postgres = services["postgres"]
    assert postgres["image"] == _postgres_image()
    assert "ports" not in postgres
    assert "network_mode" not in postgres
    assert postgres["healthcheck"]["test"][:2] == ["CMD", "pg_isready"]
    cairn = services["cairn"]
    assert cairn["ports"][0] == "127.0.0.1:18080:8000"
    assert cairn["depends_on"] == {"postgres": {"condition": "service_healthy"}}
    assert {
        "type": "volume",
        "source": "store-secrets",
        "target": "/var/run/secrets/cairn-store",
        "read_only": True,
    } in cairn["volumes"]
    assert document["secrets"] == {
        "postgres_password": {"file": "./postgres/secrets/postgres"}
    }
    init = services["store-secret-init"]
    assert init["profiles"] == ["store-init"]
    assert init["network_mode"] == "none"
    assert init["image"] == "cairn:1.2.3"
    assert [mount["target"] for mount in init["volumes"]] == [
        "/source/ca.crt",
        "/source/cairn_app",
        "/target",
    ]
    if garden:
        assert services["garden"]["network_mode"] == "service:cairn"
        assert "ports" not in services["garden"]
        assert "depends_on" not in services["garden"]
        assert cairn["ports"][1] == "0.0.0.0:8443:9443"


@pytest.mark.parametrize("garden", [False, True])
def test_postgres_compose_is_interpolation_free(garden: bool) -> None:
    """No `${`, and every `$` is Compose's `$$`
    escape, so no inherited variable can change what is started."""
    text = _postgres(garden=garden)
    assert "${" not in text
    assert "$" not in text.replace("$$", "")
    document = yaml.safe_load(text)
    # Binds stay project-relative, so the root's own `$` never reaches them.
    sources = [
        mount["source"]
        for service in document["services"].values()
        for mount in service.get("volumes", [])
        if mount["type"] == "bind"
    ]
    assert sources and all(source.startswith("./") for source in sources)


def test_no_postgres_port_is_published_whatever_the_options() -> None:
    for garden in (False, True):
        document = yaml.safe_load(_postgres(garden=garden))
        published = [
            entry
            for service in document["services"].values()
            for entry in service.get("ports", [])
        ]
        assert not any(entry.endswith(":5432") for entry in published)


def test_pg_hba_matches_the_shipped_rules() -> None:
    def rules(text: str) -> list[list[str]]:
        return [
            line.split()
            for line in text.splitlines()
            if line.strip() and not line.startswith("#")
        ]

    shipped = (COMPOSE_DIR / "postgres" / "pg_hba.conf").read_text()
    assert rules(render_pg_hba()) == rules(shipped)
    assert rules(render_pg_hba()) == [
        ["local", "all", "all", "scram-sha-256"],
        ["hostssl", "all", "all", "all", "scram-sha-256"],
    ]


# The postgres service keys compared for equality with compose.postgres.yaml.
PARITY_KEYS = (
    "environment",
    "secrets",
    "command",
    "cap_drop",
    "cap_add",
    "security_opt",
    "read_only",
    "tmpfs",
    "healthcheck",
    "stop_grace_period",
    "restart",
)


@pytest.mark.parametrize("garden", [False, True])
def test_postgres_service_matches_the_shipped_overlay(garden: bool) -> None:
    """The rendered `postgres` service against `deploy/compose/compose.postgres.yaml`.

    Equal: every key of PARITY_KEYS (the initdb arguments, the password
    secret, the server command with its TLS, `hba_file`, durability and
    logging settings, the capability set, no-new-privileges, the read-only
    root and its tmpfs mounts, the pg_isready health check, the grace period
    and restart policy); the absence of `user` (the image's root entrypoint
    drops to postgres) and of `network_mode`; each mount's type, target and
    read-only flag; Cairn's `depends_on` and its read-only `store-secrets`
    mount; and the secret's name.

    Deliberately different:
    - `image`: the overlay interpolates `${POSTGRES_IMAGE}`; the installer
      renders the value passed in, checked here against deploy/images.lock.
    - `ports`: the overlay publishes 5432 on loopback for provisioning from
      the host; the installer publishes nothing, so PostgreSQL is reachable
      only on the project network.
    - `labels`: the overlay's rig labels and rig identity are test-rig only;
      the installer's owner labels are checked in the structure test.
    - The TLS source mount point: `/run/rig-tls` in the overlay,
      `/run/store-tls` here, in the command and the mounts alike.
    - Bind and secret sources: the overlay interpolates the operator's
      `${POSTGRES_SECRETS_DIR}` and binds `./postgres/pg_hba.conf` of the
      repository; the installer uses the installation root's
      `postgres/secrets/` and the `postgres/pg_hba.conf` it renders there.
    """
    overlay = yaml.safe_load((COMPOSE_DIR / "compose.postgres.yaml").read_text())
    rendered = yaml.safe_load(_postgres(garden=garden))
    shipped = overlay["services"]["postgres"]
    ours = rendered["services"]["postgres"]

    def renamed(value: Any) -> Any:
        if isinstance(value, str):
            return value.replace("/run/rig-tls/", "/run/store-tls/")
        if isinstance(value, list):
            return [renamed(item) for item in value]
        return value

    for key in PARITY_KEYS:
        assert ours[key] == renamed(shipped[key]), key
    for key in ("user", "network_mode"):
        assert key not in ours and key not in shipped, key
    assert ours["image"] == _postgres_image()
    assert "ports" in shipped and "ports" not in ours

    def mounts(service: dict[str, Any]) -> list[tuple[str, str, bool]]:
        return [
            (mount["type"], renamed(mount["target"]), mount.get("read_only", False))
            for mount in service["volumes"]
        ]

    assert mounts(ours) == mounts(shipped)
    assert set(ours) - set(shipped) == set()
    assert set(shipped) - set(ours) == {"ports"}

    shipped_cairn = overlay["services"]["cairn"]
    ours_cairn = rendered["services"]["cairn"]
    assert ours_cairn["depends_on"] == shipped_cairn["depends_on"]
    for mount in shipped_cairn["volumes"]:
        assert mount in ours_cairn["volumes"]
    assert set(rendered["secrets"]) == set(overlay["secrets"])
    assert {"pgdata", "store-secrets"} <= set(rendered["volumes"])
    assert set(overlay["volumes"]) <= set(rendered["volumes"])


def test_store_secret_init_publishes_only_the_two_files_for_cairn() -> None:
    document = yaml.safe_load(_postgres(garden=False))
    init = document["services"]["store-secret-init"]
    code = init["command"][0]
    assert init["user"] == "0:0"
    assert init["read_only"] is True
    assert init["cap_drop"] == ["ALL"]
    assert init["cap_add"] == ["CHOWN", "DAC_OVERRIDE", "FOWNER"]
    assert init["restart"] == "no"
    assert 'names = ("ca.crt", "cairn_app")' in code
    assert 'publish("/target/" + name, value, 65532)' in code
    assert re.search(r'os\.chmod\("/target", 0o755\)', code)
    # The superuser's, owner's and backup role's passwords and every private
    # key stay out of the volume Cairn reads.
    sources = {mount["source"] for mount in init["volumes"]}
    assert sources == {
        "./postgres/secrets/ca.crt",
        "./postgres/secrets/cairn_app",
        "store-secrets",
    }
    compile(code, "store-secret-init", "exec")


@pytest.mark.parametrize(
    ("leftover", "refused"),
    [("stale-temporary", False), ("foreign-file", True), ("temporary-symlink", True)],
)
def test_store_secret_init_clears_only_its_own_stale_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leftover: str, refused: bool
) -> None:
    """A run killed inside publish() leaves ``.install-*``; the next run removes
    that regular file and nothing else, so a resume is not refused for ever."""
    document = yaml.safe_load(_postgres(garden=False))
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "ca.crt").write_bytes(b"certificate")
    (source / "cairn_app").write_bytes(b"application")
    if leftover == "stale-temporary":
        (target / ".install-abc123").write_bytes(b"partial")
    elif leftover == "foreign-file":
        (target / "other").write_bytes(b"x")
    else:
        (target / ".install-link").symlink_to(source / "ca.crt")
    code = (
        document["services"]["store-secret-init"]["command"][0]
        .replace("/source/", f"{source}/")
        .replace('"/target/"', f'"{target}/"')
        .replace('"/target"', f'"{target}"')
    )
    # The container runs as root and hands the files to uid 65532; here the
    # test user keeps them, so the publisher's own ownership check is told so.
    code = code.replace(", 65532)", f", {os.getuid()})")
    monkeypatch.setattr(os, "fchown", lambda *_: None)
    monkeypatch.setattr(os, "chown", lambda *_: None)

    if refused:
        with pytest.raises(SystemExit, match="holding other files"):
            exec(code, {"__name__": "store_secret_init_test"})  # noqa: S102
        assert not (target / "ca.crt").exists()
        return
    exec(code, {"__name__": "store_secret_init_test"})  # noqa: S102
    assert sorted(path.name for path in target.iterdir()) == ["ca.crt", "cairn_app"]
    assert (target / "cairn_app").read_bytes() == b"application"


@pytest.mark.parametrize(
    ("mode", "published", "refused"),
    [(0o400, b"new", False), (0o444, b"new", True), (0o400, b"old", True)],
)
def test_store_secret_init_accepts_a_replaced_ca_only_as_the_guide_publishes_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: int,
    published: bytes,
    refused: bool,
) -> None:
    """After a CA replacement, a resume that is not yet verified publishes
    again: the volume must hold the new bytes at 0400."""
    document = yaml.safe_load(_postgres(garden=False))
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "ca.crt").write_bytes(b"new")
    (source / "cairn_app").write_bytes(b"application")
    (target / "ca.crt").write_bytes(published)
    (target / "ca.crt").chmod(mode)
    code = (
        document["services"]["store-secret-init"]["command"][0]
        .replace("/source/", f"{source}/")
        .replace('"/target/"', f'"{target}/"')
        .replace('"/target"', f'"{target}"')
        .replace(", 65532)", f", {os.getuid()})")
    )
    monkeypatch.setattr(os, "fchown", lambda *_: None)
    monkeypatch.setattr(os, "chown", lambda *_: None)
    if refused:
        with pytest.raises(SystemExit, match="refusing to replace"):
            exec(code, {"__name__": "store_secret_init_test"})  # noqa: S102
        return
    exec(code, {"__name__": "store_secret_init_test"})  # noqa: S102
    assert (target / "ca.crt").read_bytes() == b"new"
