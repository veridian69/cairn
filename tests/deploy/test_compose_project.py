"""Slice 8 task 6: the guards the Compose project must satisfy.

`docker compose config -q` in `make check` proves the project parses,
interpolates and validates. It says nothing about whether the project
still has the production posture P-69 pins, which is what this module
holds.

Four claims carry the weight:

- **I-12's loopback rule.** The published address is not a parameter.
  Publication beyond this host is a reverse proxy an operator puts there
  deliberately, and no `.env` value can turn it on by accident.
- **P-61's single pin.** The images come from ``deploy/images.lock``
  through interpolation, and the committed example sets neither, so the
  pin cannot be changed in one consumer and forgotten in another.
- **No index.** The project has no index service, no index password and
  no proxy variable at all.
- **I-08's silence.** No committed file in the project carries a
  credential.

The sources are parsed rather than `docker compose config` being run:
the tests must mean the same thing on a host with no Docker, and the
interpolation this module asserts about is precisely what `config`
resolves away.

Module-local helpers for the reason the other test modules record:
``tests`` has no package markers, so no ``conftest.py`` can be shared.
"""

from pathlib import Path
from typing import Any

import yaml

REPOSITORY = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPOSITORY / "deploy" / "compose"
IMAGES_LOCK = REPOSITORY / "deploy" / "images.lock"

CAIRN_DATA_PATH = "/var/lib/cairn"
CONFIG_PATH = "/etc/cairn/config.yaml"
CREDENTIALS_PATH = "/var/run/secrets/cairn"


def _project(*names: str) -> dict[str, Any]:
    """One composition, merged the way ``-f a -f b`` merges it.

    Only the keys this project actually overlays are merged, and they are
    merged per service, which is all the overlays need: they add services
    and add keys to an existing one.
    """
    merged: dict[str, Any] = {"services": {}, "volumes": {}}
    for name in names:
        document = yaml.safe_load((COMPOSE_DIR / name).read_text(encoding="utf-8"))
        for service, definition in document.get("services", {}).items():
            merged["services"].setdefault(service, {}).update(definition)
        merged["volumes"].update(document.get("volumes") or {})
    return merged


def _env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key] = value
    return values


def _mount(service: dict[str, Any], target: str) -> dict[str, Any]:
    matches = [mount for mount in service["volumes"] if mount["target"] == target]
    assert len(matches) == 1, f"expected exactly one mount at {target}"
    mount: dict[str, Any] = matches[0]
    return mount


BASE = _project("compose.yaml")


def test_the_project_publishes_only_on_loopback() -> None:
    """I-12 made structural rather than documented.

    The host address is a literal and only the port is a parameter, so
    the one thing an operator can get wrong here is which loopback port
    an instance answers on.
    """
    published = BASE["services"]["cairn"]["ports"]
    assert len(published) == 1
    # Not split on ":" — the mandatory-variable syntax carries one of its
    # own, which is exactly the shape being asserted.
    assert published[0].startswith("127.0.0.1:${CAIRN_HOST_PORT:?")
    assert published[0].endswith(":8000")


def test_no_other_service_publishes_anything() -> None:
    for name, service in BASE["services"].items():
        if name == "cairn":
            continue
        assert "ports" not in service, f"{name} publishes a port"


def test_images_come_from_the_pin_and_the_example_cannot_shadow_it() -> None:
    """P-61: one place a version changes, and the project reads it.

    Both halves are needed. Interpolation alone would still permit a
    second copy in ``.env.example`` that quietly wins, because Compose
    resolves the later ``--env-file`` first.
    """
    pins = _env_file(IMAGES_LOCK)
    example = _env_file(COMPOSE_DIR / ".env.example")
    for service, variable in (("cairn", "CAIRN_IMAGE"),):
        image = BASE["services"][service]["image"]
        assert image.startswith(f"${{{variable}:?"), (
            f"{service} does not take its image from {variable}"
        )
        assert variable in pins, f"{variable} is not pinned in deploy/images.lock"
        assert variable not in example, f".env.example shadows the {variable} pin"


def test_the_base_project_carries_no_index_and_no_proxy_variable() -> None:
    """A stray index service would be an unauthenticated database nobody
    asked for; a stray proxy variable would route an instance's outbound
    traffic through a gateway that does not exist on a single host.
    """
    assert set(BASE["services"]) == {"cairn"}
    assert set(BASE["volumes"]) == {"cairn-data"}
    environment = BASE["services"]["cairn"].get("environment", {})
    assert not [name for name in environment if "PROXY" in name.upper()]


def test_no_service_carries_a_credential_in_its_environment() -> None:
    """I-08 and I-19 applied to the project, after Operator's ruling of 13
    August 2026: every credential here is a file. Nothing in this project
    puts a credential in an environment variable, in `.env`, or on a
    command line, and this test is what keeps one from creeping back.
    """
    example = _env_file(COMPOSE_DIR / ".env.example")
    assert not [name for name in example if "PASSWORD" in name.upper()]
    for name, service in BASE["services"].items():
        for variable, value in service.get("environment", {}).items():
            assert "PASSWORD" not in variable.upper(), (
                f"{name} carries a password in its environment"
            )
            assert "PASSWORD" not in str(value).upper(), (
                f"{name} interpolates a password into {variable}"
            )


def test_the_cairn_service_keeps_the_production_posture() -> None:
    """P-69's posture, expressed in the project rather than in prose."""
    cairn = BASE["services"]["cairn"]
    assert cairn["read_only"] is True
    assert cairn["cap_drop"] == ["ALL"]
    assert cairn["security_opt"] == ["no-new-privileges:true"]
    # I-20's termination contract, and the base's `restart` posture: a
    # crashed instance or a hard-reset host brings it back.
    assert cairn["stop_grace_period"] == "60s"
    assert cairn["restart"] == "always"
    # Bounded, so a runaway cannot consume the host's memory.
    assert cairn["tmpfs"] == ["/tmp:rw,noexec,nosuid,size=256m"]
    # No `user`: the image declares 65532:0 and owns its data directory,
    # which is also what makes a fresh named volume come out writable.
    assert "user" not in cairn
    assert "environment" not in cairn


def test_the_cairn_service_mounts_configuration_and_credentials_read_only() -> None:
    """I-19: both arrive as read-only files, and the data volume is named."""
    cairn = BASE["services"]["cairn"]
    for target, variable in (
        (CONFIG_PATH, "${CAIRN_CONFIG_FILE:?"),
        (CREDENTIALS_PATH, "${CAIRN_CREDENTIALS_DIR:?"),
    ):
        mount = _mount(cairn, target)
        assert mount["type"] == "bind"
        assert mount["read_only"] is True
        assert mount["source"].startswith(variable)

    data = _mount(cairn, CAIRN_DATA_PATH)
    assert data["type"] == "volume"
    assert data["source"] == "cairn-data"
    assert data.get("read_only") is not True


def test_the_data_volumes_are_project_prefixed() -> None:
    """No explicit ``name``, so two instances cannot share one volume.

    An explicit name would be one more thing to change per instance, and
    forgetting it would put two instances on one catalogue — which the
    lease refuses, but far later than it needed to.
    """
    for name, definition in BASE["volumes"].items():
        assert definition in (None, {}), f"{name} names itself explicitly"


def test_the_cairn_healthcheck_uses_the_image_it_already_has() -> None:
    """P-69: the slim image ships no curl and grows none for a probe."""
    healthcheck = BASE["services"]["cairn"]["healthcheck"]
    assert healthcheck["test"][:3] == ["CMD", "python", "-c"]
    assert "/health/ready" in healthcheck["test"][3]


def test_the_example_configuration_names_the_mounted_paths() -> None:
    """The example configuration points at the paths the project mounts."""
    from_compose = yaml.safe_load(
        (COMPOSE_DIR / "config.example.yaml").read_text(encoding="utf-8")
    )
    assert from_compose["paths"] == {
        "data": CAIRN_DATA_PATH,
        "credentials": CREDENTIALS_PATH,
    }


# One-shot init containers: a one-shot that comes back is a loop.
ONE_SHOTS = {"secret-init", "garden-secret-init", "store-secret-init"}


def _assert_restart_posture(services: dict[str, Any], where: str) -> None:
    for name, service in services.items():
        expected = "no" if name in ONE_SHOTS else "always"
        assert service.get("restart") == expected, (where, name, service.get("restart"))


def test_long_running_services_always_restart() -> None:
    # A provider's hard reset must bring every service back without an
    # operator, including one stopped before the reset.
    _assert_restart_posture(
        _project(
            "compose.yaml",
            "compose.edge.yaml",
            "compose.postgres.yaml",
        )["services"],
        "deploy/compose",
    )


def test_installer_rendered_services_always_restart(tmp_path: Path) -> None:
    from cairn_install.docker_assets import render_compose

    rendered = render_compose(
        image="cairn.local/cairn@sha256:" + "0" * 64,
        port=8080,
        root=tmp_path,
        instance_id="11111111-1111-4111-8111-111111111111",
        run_id="22222222-2222-4222-8222-222222222222",
        garden_image="cairn.local/garden@sha256:" + "1" * 64,
        postgres_image="postgres@sha256:" + "2" * 64,
    )
    services = yaml.safe_load(rendered)["services"]
    assert {"cairn", "garden", "postgres"} <= set(services)
    _assert_restart_posture(services, "installer compose")


def test_no_shipped_source_keeps_unless_stopped() -> None:
    sources = [
        *COMPOSE_DIR.glob("*.yaml"),
        *(REPOSITORY / "src" / "cairn_install").glob("*.py"),
    ]
    offenders = [
        p.name for p in sources if "unless-stopped" in p.read_text(encoding="utf-8")
    ]
    assert offenders == []
