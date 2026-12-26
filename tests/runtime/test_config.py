import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from cairn.projection.models import resolve_embedding_recipe
from cairn.runtime.config import (
    GRAPHITI_REMOVED_HINT,
    STORE_REQUIRED_HINT,
    CairnConfig,
    ConfigError,
    DeliveryConfig,
    HttpConfig,
    McpConfig,
    PathConfig,
    load_config,
    resolve_config_path,
)

STORELESS = """\
schema_version: cairn.config/v1
instance_id: 11111111-1111-4111-8111-111111111111
mode: test
http:
  host: 127.0.0.1
  port: 8000
paths:
  data: /tmp/cairn-test/data
  credentials: /tmp/cairn-test/credentials
"""
# A loopback store: Cairn v3 refuses a configuration without one.
CONFIG = (
    STORELESS
    + """\
store:
  host: 127.0.0.1
  port: 5432
  database: cairn
  user: cairn_app
  password_file: /run/secrets/cairn-store-password
  sslmode: disable
"""
)


def write_config(path: Path, contents: str = CONFIG) -> None:
    path.write_text(contents, encoding="utf-8")


def assert_safe_exception_graph(error: ConfigError) -> None:
    assert error.__cause__ is None
    assert error.__context__ is None


def assert_cairn_traceback_omits(error: ConfigError, sentinel: str) -> None:
    traceback = error.__traceback__
    while traceback is not None:
        frame = traceback.tb_frame
        if frame.f_code.co_filename.endswith("/src/cairn/runtime/config.py"):
            assert sentinel not in repr(frame.f_locals)
        traceback = traceback.tb_next


def mutate_model(model: object, field: str, value: object) -> None:
    setattr(model, field, value)


def test_invalid_utf8_retains_no_source_exception(tmp_path: Path) -> None:
    config_path = tmp_path / "decoder-sentinel.yaml"
    config_path.write_bytes(b"\xffdecoder-sentinel")

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == "invalid_encoding"
    assert_safe_exception_graph(raised.value)


def test_invalid_yaml_retains_no_source_exception(tmp_path: Path) -> None:
    config_path = tmp_path / "yaml-sentinel.yaml"
    write_config(config_path, "yaml-sentinel: [\n")

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == "invalid_yaml"
    assert_safe_exception_graph(raised.value)


def test_deeply_nested_yaml_is_a_safe_config_error(tmp_path: Path) -> None:
    config_path = tmp_path / "recursion-sentinel.yaml"
    nested_value = ("[" * 1000) + "0" + ("]" * 1000)
    write_config(config_path, f"recursion-sentinel: {nested_value}\n")

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == "invalid_yaml"
    assert_safe_exception_graph(raised.value)


@pytest.mark.parametrize(
    "value",
    [
        # Each raises another exception inside the YAML constructor.
        "!!int PROBECANARY",
        "!!float PROBECANARY",
        "!!timestamp PROBECANARY",
        "!!bool PROBECANARY",
        "!!map [PROBECANARY]",
        '!!int ""',
        "!!timestamp 2026-99-99",
        # And these need no tag.
        "2026-99-99",
        '"\\U00110000 PROBECANARY"',
        "9" * 5000,
    ],
)
@pytest.mark.parametrize("place", ["store", "value", "key"])
def test_a_value_yaml_cannot_construct_is_a_safe_config_error(
    tmp_path: Path, place: str, value: str
) -> None:
    config_path = tmp_path / "config.yaml"
    if place == "store":
        contents = f"{STORELESS}store: {value}\n"
    elif place == "value":
        contents = CONFIG.replace("port: 8000", f"port: {value}")
    else:
        contents = f"{CONFIG}? {value}\n: 1\n"
    write_config(config_path, contents)

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == "invalid_yaml"
    assert raised.value.field is None
    assert "PROBECANARY" not in str(raised.value)
    assert_safe_exception_graph(raised.value)
    assert_cairn_traceback_omits(raised.value, "PROBECANARY")


def test_a_repeated_integer_key_too_long_to_print_is_a_safe_config_error(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.yaml"
    key = "0x" + "f" * 5000
    write_config(config_path, f"{CONFIG}{key}: 1\n{key}: 2\n")

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == "invalid_yaml"
    assert_safe_exception_graph(raised.value)


def test_rejects_string_port_without_retaining_validation_error(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "pydantic-sentinel.yaml"
    write_config(config_path, CONFIG.replace("port: 8000", 'port: "8000"'))

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == "invalid_config"
    assert raised.value.field == "http.port"
    assert_safe_exception_graph(raised.value)


def test_unreadable_config_retains_no_filesystem_exception(tmp_path: Path) -> None:
    config_path = tmp_path / "filesystem-sentinel.yaml"

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == "config_unreadable"
    assert_safe_exception_graph(raised.value)


def test_loads_strict_v1_config(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    write_config(config_path)

    config = load_config(config_path)

    assert config.instance_id == UUID("11111111-1111-4111-8111-111111111111")
    assert config.mode == "test"
    assert config.http.host == "127.0.0.1"
    assert config.http.port == 8000
    assert config.paths.data == Path("/tmp/cairn-test/data")
    assert config.paths.credentials == Path("/tmp/cairn-test/credentials")


def test_loaded_models_are_frozen(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    write_config(config_path)
    config = load_config(config_path)

    with pytest.raises(ValidationError):
        mutate_model(config, "mode", "production")
    with pytest.raises(ValidationError):
        mutate_model(config.http, "port", 9999)
    with pytest.raises(ValidationError):
        mutate_model(config.paths, "data", Path("/tmp/other"))


def test_rejects_unknown_key_without_echoing_value(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    write_config(config_path, f"{CONFIG}password: super-secret-value\n")

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == "unknown_field"
    assert "super-secret-value" not in str(raised.value)
    assert_safe_exception_graph(raised.value)


@pytest.mark.parametrize("duplicate", [False, True])
def test_rejects_secret_shaped_key_without_retaining_name(
    tmp_path: Path,
    duplicate: bool,
) -> None:
    config_path = tmp_path / "config.yaml"
    secret_key = "password123"
    submitted = f"{secret_key}: first\n"
    if duplicate:
        submitted += f"{secret_key}: second\n"
    write_config(config_path, f"{CONFIG}{submitted}")

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == ("duplicate_key" if duplicate else "unknown_field")
    assert raised.value.field is None
    assert secret_key not in str(raised.value)
    assert secret_key not in repr(raised.value)
    assert_safe_exception_graph(raised.value)


def test_config_error_cairn_traceback_retains_no_submitted_source(
    tmp_path: Path,
) -> None:
    sentinel = "tracebacksecret123"
    config_path = tmp_path / f"{sentinel}.yaml"
    write_config(config_path, f"{CONFIG}{sentinel}: {sentinel}\n")

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == "unknown_field"
    assert_cairn_traceback_omits(raised.value, sentinel)


def test_rejects_duplicate_yaml_key(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    write_config(
        config_path, CONFIG.replace("mode: test", "mode: test\nmode: production")
    )

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == "duplicate_key"
    assert raised.value.field == "mode"
    assert_safe_exception_graph(raised.value)


def test_rejects_relative_data_path(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    write_config(
        config_path,
        CONFIG.replace("data: /tmp/cairn-test/data", "data: relative/data"),
    )

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == "absolute_path_required"
    assert raised.value.field == "paths.data"
    assert_safe_exception_graph(raised.value)


def test_rejects_config_larger_than_256_kib(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_bytes(b"x" * 262145)

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == "config_too_large"
    assert_safe_exception_graph(raised.value)


def test_accepts_valid_config_exactly_256_kib(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    size_limit = 256 * 1024
    encoded_config = CONFIG.encode("utf-8")
    padding = b"#" + (b"x" * (size_limit - len(encoded_config) - 2)) + b"\n"
    payload = encoded_config + padding
    assert len(payload) == 262144
    config_path.write_bytes(payload)

    config = load_config(config_path)

    assert config.instance_id == UUID("11111111-1111-4111-8111-111111111111")


def test_cli_path_precedes_cairn_config_environment(tmp_path: Path) -> None:
    cli_path = tmp_path / "cli.yaml"
    environment_path = tmp_path / "environment.yaml"
    cli_path.touch()
    environment_path.touch()

    result = resolve_config_path(cli_path, {"CAIRN_CONFIG": str(environment_path)})

    assert result == cli_path


def test_no_other_environment_value_changes_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "config.yaml"
    write_config(config_path)
    monkeypatch.setenv("CAIRN_HTTP_PORT", "9999")

    config = load_config(config_path)

    assert config.http.port == 8000


def test_config_without_attic_block_defaults_to_disabled(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    write_config(config_path)

    config = load_config(config_path)

    assert config.attic.enabled is False


def test_config_with_attic_block_parses_enabled(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    write_config(config_path, f"{CONFIG}attic:\n  enabled: true\n")

    config = load_config(config_path)

    assert config.attic.enabled is True


def test_rejects_unknown_key_inside_attic_block(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    write_config(config_path, f"{CONFIG}attic:\n  enabled: true\n  extra: 1\n")

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == "unknown_field"
    assert_safe_exception_graph(raised.value)


def test_rejects_invalid_attic_enabled_and_reports_the_field(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    write_config(config_path, f'{CONFIG}attic:\n  enabled: "yes"\n')

    with pytest.raises(ConfigError) as raised:
        load_config(config_path)

    assert raised.value.code == "invalid_config"
    assert raised.value.field == "attic.enabled"
    assert_safe_exception_graph(raised.value)


def test_delivery_chunk_size_defaults_to_one() -> None:
    assert DeliveryConfig().chunk_size == 1


def test_delivery_chunk_size_rejects_zero() -> None:
    with pytest.raises(ValidationError):
        DeliveryConfig(chunk_size=0)


def test_delivery_chunk_size_rejects_values_above_the_bound() -> None:
    with pytest.raises(ValidationError):
        DeliveryConfig(chunk_size=501)


def test_delivery_chunk_size_accepts_the_bound() -> None:
    assert DeliveryConfig(chunk_size=500).chunk_size == 500


def test_delivery_repair_cap_defaults_to_fifty() -> None:
    assert DeliveryConfig().repair_cap == 50


def test_delivery_repair_cap_rejects_negative_values() -> None:
    with pytest.raises(ValidationError):
        DeliveryConfig(repair_cap=-1)


def test_delivery_repair_cap_rejects_values_above_the_bound() -> None:
    with pytest.raises(ValidationError):
        DeliveryConfig(repair_cap=10001)


def test_delivery_repair_cap_accepts_both_bounds() -> None:
    assert DeliveryConfig(repair_cap=0).repair_cap == 0
    assert DeliveryConfig(repair_cap=10000).repair_cap == 10000


def test_config_with_delivery_block_parses_chunk_size(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    write_config(config_path, f"{CONFIG}delivery:\n  chunk_size: 7\n")

    config = load_config(config_path)

    assert config.delivery.chunk_size == 7


@pytest.mark.parametrize(
    "block",
    [
        "graphiti:\n  enabled: true\n",
        "graphiti:\n  enabled: false\n",
        "graphiti:\n  enabled: false\n  semaphore_limit: 7\n",
        "graphiti:\n",
        "graphiti: null\n",
        "graphiti: {}\n",
    ],
)
def test_a_graphiti_block_is_refused_at_load(tmp_path: Path, block: str) -> None:
    """Cairn v3.0.0 removed Graphiti: any ``graphiti:`` block is
    refused by its own code, named field and fixed hint, never ignored and
    never a generic unknown field."""
    with pytest.raises(ConfigError) as raised:
        load_text(tmp_path, CONFIG + block)
    assert (raised.value.code, raised.value.field) == ("graphiti_removed", "graphiti")
    assert raised.value.hint == GRAPHITI_REMOVED_HINT
    assert "v3.0.0" in str(raised.value) and "PostgreSQL" in str(raised.value)
    assert_safe_exception_graph(raised.value)


def test_a_graphiti_block_is_refused_before_any_other_field(tmp_path: Path) -> None:
    text = CONFIG.replace("mode: test", "mode: nonsense") + (
        "semantic:\n  enabled: true\ngraphiti:\n  enabled: true\n"
    )
    with pytest.raises(ConfigError) as raised:
        load_text(tmp_path, text)
    assert (raised.value.code, raised.value.field) == ("graphiti_removed", "graphiti")


def test_a_graphiti_field_is_refused_for_a_model_built_in_code(tmp_path: Path) -> None:
    with pytest.raises(ValidationError) as raised:
        CairnConfig.model_validate(
            {
                "schema_version": "cairn.config/v1",
                "instance_id": UUID("11111111-1111-4111-8111-111111111111"),
                "mode": "test",
                "http": HttpConfig(host="127.0.0.1", port=8000),
                "paths": PathConfig(data=tmp_path, credentials=tmp_path),
                "graphiti": {"enabled": False},
            }
        )
    assert [error["type"] for error in raised.value.errors()] == ["graphiti_removed"]


def test_no_other_error_carries_a_hint(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as raised:
        load_text(tmp_path, CONFIG + "unknown_block: 1\n")
    assert raised.value.code == "unknown_field"
    assert raised.value.hint is None


def test_mcp_instructions_realm_defaults_to_none() -> None:
    assert McpConfig().instructions_realm is None


def test_mcp_instructions_realm_rejects_an_invalid_realm_id() -> None:
    with pytest.raises(ValidationError):
        McpConfig(instructions_realm="Not A Realm")


def test_config_with_mcp_block_parses_instructions_realm(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    write_config(config_path, f"{CONFIG}mcp:\n  instructions_realm: cairn\n")

    config = load_config(config_path)

    assert config.mcp.instructions_realm == "cairn"


# --- The store block (plan slice 4, PR D, Steps 1 and 2b) ---------------------------

_STORE_DEFAULTS: dict[str, object] = {
    "host": "127.0.0.1",
    "port": 5432,
    "database": "cairn",
    "user": "cairn_app",
    "password_file": "/run/secrets/cairn-store-password",
    "sslmode": "disable",
}


def store_config(extra: str = "", /, **fields: object) -> str:
    """CONFIG with a store block: the defaults above, ``fields`` replacing
    them (None leaves a key out), and ``extra`` top-level lines after."""
    values = {**_STORE_DEFAULTS, **fields}
    lines = [
        f"  {key}: {value!r}" if isinstance(value, str) else f"  {key}: {value}"
        for key, value in values.items()
        if value is not None
    ]
    return STORELESS + "store:\n" + "\n".join(lines) + "\n" + extra


def load_text(tmp_path: Path, contents: str) -> Any:
    config_path = tmp_path / "config.yaml"
    write_config(config_path, contents)
    return load_config(config_path)


@pytest.mark.parametrize("store", ["", "store: null\n", "store:\n"])
def test_a_configuration_without_a_store_is_refused(tmp_path: Path, store: str) -> None:
    sentinel = "storeless-config-sentinel"
    with pytest.raises(ConfigError) as raised:
        load_text(
            tmp_path,
            STORELESS.replace("/tmp/cairn-test/data", f"/tmp/{sentinel}") + store,
        )
    assert (raised.value.code, raised.value.field) == ("store_required", "store")
    assert raised.value.hint == STORE_REQUIRED_HINT
    assert str(raised.value) == (
        f"configuration error: store_required (store): {STORE_REQUIRED_HINT}"
    )
    assert_safe_exception_graph(raised.value)
    assert_cairn_traceback_omits(raised.value, sentinel)


def test_a_removed_graphiti_block_is_named_before_a_missing_store(
    tmp_path: Path,
) -> None:
    with pytest.raises(ConfigError) as raised:
        load_text(tmp_path, STORELESS + "graphiti:\n  enabled: false\n")
    assert raised.value.code == "graphiti_removed"


def test_a_store_block_loads(tmp_path: Path) -> None:
    config = load_text(
        tmp_path,
        store_config(
            host="db.example.org",
            sslmode="verify-full",
            sslrootcert="/etc/cairn/root.crt",
        ),
    )
    store = config.store
    assert store.host == "db.example.org"
    assert store.port == 5432
    assert (store.database, store.user) == ("cairn", "cairn_app")
    assert store.password_file == Path("/run/secrets/cairn-store-password")
    assert store.sslrootcert == Path("/etc/cairn/root.crt")
    assert store.sslmode == "verify-full"


def test_sslmode_defaults_to_verify_full(tmp_path: Path) -> None:
    config = load_text(
        tmp_path, store_config(sslmode=None, sslrootcert="/etc/cairn/root.crt")
    )
    assert config.store.sslmode == "verify-full"


@pytest.mark.parametrize(
    "fields",
    [
        {"host": "127.0.0.2", "sslmode": "disable"},
        {"host": "127.255.255.254", "sslmode": "require"},
        {"host": "::1", "sslmode": "require"},
        {
            "host": "127.0.0.1",
            "sslmode": "verify-ca",
            "sslrootcert": "/etc/cairn/root.crt",
        },
        {
            "host": "10.0.0.5",
            "sslmode": "verify-full",
            "sslrootcert": "/etc/cairn/root.crt",
        },
        {
            "host": "2001:db8::5",
            "sslmode": "verify-full",
            "sslrootcert": "/etc/cairn/root.crt",
        },
    ],
)
def test_accepted_store_blocks(tmp_path: Path, fields: dict[str, object]) -> None:
    assert load_text(tmp_path, store_config(**fields)).store is not None


_REMOTE = {"sslmode": "verify-full", "sslrootcert": "/etc/cairn/root.crt"}


@pytest.mark.parametrize(
    ("fields", "code", "field"),
    [
        # One TCP endpoint, an IP literal or a DNS name, and nothing else.
        ({"host": ""}, "store_host_invalid", "store.host"),
        ({"host": "db1,db2", **_REMOTE}, "store_host_invalid", "store.host"),
        ({"host": "127.0.0.1,10.0.0.5"}, "store_host_invalid", "store.host"),
        ({"host": "/var/run/postgresql"}, "store_host_invalid", "store.host"),
        ({"host": "@cairn"}, "store_host_invalid", "store.host"),
        ({"host": "[::1]"}, "store_host_invalid", "store.host"),
        ({"host": "fe80::1%eth0", **_REMOTE}, "store_host_invalid", "store.host"),
        (
            {"host": "db.example.org:5432", **_REMOTE},
            "store_host_invalid",
            "store.host",
        ),
        ({"host": "-db.example.org", **_REMOTE}, "store_host_invalid", "store.host"),
        ({"host": "db..example.org", **_REMOTE}, "store_host_invalid", "store.host"),
        ({"host": "a" * 254, **_REMOTE}, "store_host_invalid", "store.host"),
        # Loopback is an IP literal in 127.0.0.0/8 or ::1; nothing else.
        ({"host": "localhost"}, "store_tls_required", "store.sslmode"),
        (
            {"host": "localhost", "sslmode": "require"},
            "store_tls_required",
            "store.sslmode",
        ),
        ({"host": "::ffff:127.0.0.1"}, "store_tls_required", "store.sslmode"),
        (
            {"host": "10.0.0.5", "sslmode": "require"},
            "store_tls_required",
            "store.sslmode",
        ),
        (
            {"host": "db.example.org", "sslmode": "verify-ca", "sslrootcert": "/r.crt"},
            "store_tls_required",
            "store.sslmode",
        ),
        # A verified connection names its root certificate.
        (
            {"host": "db.example.org", "sslmode": "verify-full"},
            "store_sslrootcert_required",
            "store.sslrootcert",
        ),
        (
            {"host": "db.example.org", "sslmode": None},
            "store_sslrootcert_required",
            "store.sslrootcert",
        ),
        ({"sslmode": "verify-ca"}, "store_sslrootcert_required", "store.sslrootcert"),
        # Paths, never values.
        (
            {"password_file": "secrets/password"},
            "absolute_path_required",
            "store.password_file",
        ),
        (
            {"sslmode": "verify-full", "sslrootcert": "root.crt"},
            "absolute_path_required",
            "store.sslrootcert",
        ),
        ({"sslmode": "prefer"}, "invalid_config", "store.sslmode"),
        ({"sslmode": "verify_full"}, "invalid_config", "store.sslmode"),
        ({"port": 0}, "invalid_config", "store.port"),
        ({"port": "5432"}, "invalid_config", "store.port"),
        ({"database": "cairn db"}, "invalid_config", "store.database"),
        ({"database": "host=evil"}, "invalid_config", "store.database"),
        ({"user": "cairn'app"}, "invalid_config", "store.user"),
        ({"host": None}, "invalid_config", "store.host"),
        ({"password_file": None}, "invalid_config", "store.password_file"),
    ],
)
def test_store_refusals_are_closed_codes(
    tmp_path: Path, fields: dict[str, object], code: str, field: str
) -> None:
    with pytest.raises(ConfigError) as raised:
        load_text(tmp_path, store_config(**fields))
    assert (raised.value.code, raised.value.field) == (code, field)
    assert_safe_exception_graph(raised.value)


class _Quoted(str):
    """A value written as a YAML double-quoted scalar, escapes and all."""

    def __repr__(self) -> str:
        return json.dumps(str(self))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sslrootcert", "/etc/cairn/root.crt\x00sslmode=disable"),
        ("password_file", "/run/secrets/p\x00"),
        ("password_file", "/run/secrets/p\n"),
        ("database", "cairn\x00"),
        ("user", "cairn_app\t"),
        ("host", "127.0.0.1\x00"),
        ("host", "db.example.org\x7f"),
        ("sslrootcert", "/etc/cairn/root\x85.crt"),
    ],
)
def test_a_control_character_in_a_store_value_is_store_value_invalid(
    tmp_path: Path, field: str, value: str
) -> None:
    """libpq ends a keyword's value at a NUL: a truncated sslrootcert would
    drop every keyword after it from the connection. Refused at load, for
    every string and path of the block, before its other checks."""
    fields: dict[str, object] = {field: _Quoted(value)}
    if field == "sslrootcert":
        fields["sslmode"] = "verify-full"
    with pytest.raises(ConfigError) as raised:
        load_text(tmp_path, store_config(**fields))
    assert (raised.value.code, raised.value.field) == (
        "store_value_invalid",
        f"store.{field}",
    )
    assert_safe_exception_graph(raised.value)


def test_a_password_in_the_store_block_is_refused_without_its_value(
    tmp_path: Path,
) -> None:
    with pytest.raises(ConfigError) as raised:
        load_text(tmp_path, store_config(password="store-password-sentinel"))
    assert raised.value.code == "unknown_field"
    assert raised.value.field is None
    assert "store-password-sentinel" not in str(raised.value)
    assert_safe_exception_graph(raised.value)
    assert_cairn_traceback_omits(raised.value, "store-password-sentinel")


@pytest.mark.parametrize(
    "extra",
    [
        "graphiti:\n  enabled: true\n",
        "graphiti:\n  enabled: false\n",
        "attic:\n  enabled: true\ngraphiti:\n  enabled: true\n",
        "attic:\n  enabled: false\ngraphiti:\n  enabled: false\n",
    ],
)
def test_a_store_with_graphiti_is_refused_at_load(tmp_path: Path, extra: str) -> None:
    """A ``graphiti:`` block is refused with ``store:`` as without it,
    whatever the block or the Attic's setting."""
    with pytest.raises(ConfigError) as raised:
        load_text(tmp_path, store_config(extra))
    assert (raised.value.code, raised.value.field) == ("graphiti_removed", "graphiti")
    assert_safe_exception_graph(raised.value)


def test_a_store_with_the_attic_loads(tmp_path: Path) -> None:
    """Step 2b since slice 5: the Attic is a table of the store's own
    database, so ``attic.enabled`` loads with ``store:``."""
    config = load_text(tmp_path, store_config("attic:\n  enabled: true\n"))
    assert config.store is not None
    assert config.attic.enabled


def test_a_store_with_the_attic_off_loads(tmp_path: Path) -> None:
    config = load_text(tmp_path, store_config("attic:\n  enabled: false\n"))
    assert config.store is not None
    assert not config.attic.enabled


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_semantic_loads_beside_a_store(tmp_path: Path, enabled: str) -> None:
    config = load_text(tmp_path, store_config(f"semantic:\n  enabled: {enabled}\n"))
    assert config.semantic_enabled is (enabled == "true")
    assert config.model_dump()["semantic"] == {"enabled": enabled == "true"}
    assert not load_text(tmp_path, store_config("")).semantic_enabled
    assert not load_text(tmp_path, store_config("semantic: null\n")).semantic_enabled


@pytest.mark.parametrize("setting", ["question_vectors", "statement_vectors"])
@pytest.mark.parametrize("value", ["true", "false"])
def test_question_and_statement_vectors_are_off_unless_set_and_kept_as_given(
    tmp_path: Path, value: str, setting: str
) -> None:
    plain = load_text(tmp_path, store_config("semantic:\n  enabled: true\n"))
    assert plain.semantic is not None and getattr(plain.semantic, setting) is False
    config = load_text(
        tmp_path,
        store_config(f"semantic:\n  enabled: true\n  {setting}: {value}\n"),
    )
    assert config.semantic is not None
    assert getattr(config.semantic, setting) is (value == "true")
    assert config.model_dump()["semantic"] == {
        "enabled": True,
        setting: value == "true",
    }
    with pytest.raises(ConfigError) as refused:
        load_text(
            tmp_path,
            store_config(f'semantic:\n  enabled: true\n  {setting}: "yes"\n'),
        )
    assert refused.value.field == f"semantic.{setting}"


def _compatible_config(omit: str | None = None, /, **overrides: object) -> str:
    semantic: dict[str, object] = {
        "enabled": True,
        "base_url": "https://EMBED.example:443/api/v1/",
        "model": "site/gemma",
        "model_revision": "weights-42",
        "native_dimension": 3072,
        "dimension": 3072,
        "retrieve_similarity_floor": 0.60,
        **overrides,
    }
    if omit is not None:
        del semantic[omit]
    return store_config(
        "semantic:\n"
        + "".join(f"  {key}: {json.dumps(value)}\n" for key, value in semantic.items())
    ).replace("mode: test", "mode: production", 1)


def test_compatible_recipe_resolves_canonical_endpoint_and_response_rule(
    tmp_path: Path,
) -> None:
    config = load_text(
        tmp_path,
        _compatible_config(query_prefix=" question café ", document_prefix="doc: "),
    )
    recipe = resolve_embedding_recipe(config)
    assert recipe.endpoint == "https://embed.example/api/v1/embeddings"
    assert recipe.response_model == "site/gemma"
    assert recipe.dimension == recipe.native_dimension == 3072
    assert recipe.query_prefix == " question café "
    assert recipe.document_prefix == "doc: "
    assert recipe.space == f"cairn.embedding-space/compatible/{recipe.space_sha256}/v1"
    assert json.loads(recipe.canonical_json)["query_prefix"] == " question café "
    assert recipe.sha256 == hashlib.sha256(recipe.canonical_json.encode()).hexdigest()

    provider = json.loads(recipe.canonical_json)
    provider["version"] = "cairn.embedding-provider-recipe/v1"
    del provider["split"], provider["pooling"]
    provider_json = json.dumps(provider, sort_keys=True, separators=(",", ":"))
    assert recipe.space_sha256 == hashlib.sha256(provider_json.encode()).hexdigest()
    assert recipe.space_sha256 != recipe.sha256


def test_only_vector_recipe_changes_change_the_space(tmp_path: Path) -> None:
    def recipe_id(**changes: object) -> str:
        return resolve_embedding_recipe(
            load_text(tmp_path, _compatible_config(**changes))
        ).space

    current = recipe_id()
    assert (
        recipe_id(
            base_url="https://embed.example/api/v1",
            max_batch_texts=1,
            max_batch_bytes=4096,
            credential_file="provider-token",
            tls_ca_file="provider-ca.pem",
            response_model="site/gemma",
        )
        == current
    )
    for changes in (
        {"base_url": "https://other.example/api/v1"},
        {"model": "site/other"},
        {"model_revision": "weights-43"},
        {"response_model": None},
        {"response_model": "alias"},
        {"dimension": 8, "dimension_mode": "leading"},
        {"dimension": 8, "native_dimension": 8},
        {"query_prefix": "q: "},
        {"document_prefix": "d: "},
        {"max_input_bytes": 768},
    ):
        assert recipe_id(**changes) != current


def test_retrieve_floor_changes_neither_space_nor_representation(
    tmp_path: Path,
) -> None:
    baseline = resolve_embedding_recipe(load_text(tmp_path, _compatible_config()))
    changed = resolve_embedding_recipe(
        load_text(tmp_path, _compatible_config(retrieve_similarity_floor=0.85))
    )
    assert baseline.retrieve_similarity_floor == 0.60
    assert changed.retrieve_similarity_floor == 0.85
    assert changed.space == baseline.space
    assert changed.sha256 == baseline.sha256


def test_compatible_retrieve_floor_is_required(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="semantic_provider_field_required"):
        load_text(tmp_path, _compatible_config("retrieve_similarity_floor"))


@pytest.mark.parametrize("floor", [None, 0, -0.1, 1, 1.01, "0.6", True])
def test_compatible_retrieve_floor_refuses_invalid_values(
    tmp_path: Path, floor: object
) -> None:
    with pytest.raises(ConfigError, match="retrieve_similarity_floor"):
        load_text(tmp_path, _compatible_config(retrieve_similarity_floor=floor))


def test_compatible_fields_do_not_replace_the_deterministic_test_recipe(
    tmp_path: Path,
) -> None:
    config = load_text(
        tmp_path, _compatible_config().replace("mode: production", "mode: test")
    )
    assert resolve_embedding_recipe(config).space == "cairn.embedding-space/test/v1"


@pytest.mark.parametrize(
    ("url", "endpoint"),
    [
        ("http://127.65.4.3:80/", "http://127.65.4.3/embeddings"),
        ("http://[0:0:0:0:0:0:0:1]:8080/v1/", "http://[::1]:8080/v1/embeddings"),
        ("https://api.example:10443", "https://api.example:10443/embeddings"),
    ],
)
def test_compatible_literal_endpoints(tmp_path: Path, url: str, endpoint: str) -> None:
    assert (
        resolve_embedding_recipe(
            load_text(tmp_path, _compatible_config(base_url=url))
        ).endpoint
        == endpoint
    )


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("base_url", None, "semantic_endpoint_invalid"),
        ("base_url", "ftp://embed.example", "semantic_endpoint_invalid"),
        (
            "base_url",
            "https://canary:opaque@embed.example/v1",
            "semantic_endpoint_invalid",
        ),
        ("base_url", "https://embed.example/v1?canary", "semantic_endpoint_invalid"),
        ("base_url", "https://embed.example/v1#", "semantic_endpoint_invalid"),
        ("base_url", "https://embed.example/v1//v2", "semantic_endpoint_invalid"),
        ("base_url", "https://embed.example/v1/../v2", "semantic_endpoint_invalid"),
        ("base_url", "https://embed.example/v1/%2e", "semantic_endpoint_invalid"),
        (
            "base_url",
            "https://embed.example/v1/embeddings/",
            "semantic_endpoint_invalid",
        ),
        ("base_url", "https://embed.example:65536/v1", "semantic_endpoint_invalid"),
        ("base_url", "http://localhost/v1", "semantic_http_requires_loopback"),
        ("base_url", "http://192.0.2.1/v1", "semantic_http_requires_loopback"),
        ("model", None, "semantic_provider_field_required"),
        ("model", "invalid canary", "semantic_identifier_invalid"),
        ("model_revision", "m" * 257, "semantic_identifier_invalid"),
        ("response_model", "", "semantic_identifier_invalid"),
        ("document_prefix", "canary\n", "semantic_prefix_invalid"),
        ("query_prefix", "é" * 129, "semantic_prefix_invalid"),
        ("native_dimension", 16001, "invalid_config"),
        ("native_dimension", True, "invalid_config"),
        ("dimension", "3072", "invalid_config"),
        ("dimension", 8, "semantic_dimension_incompatible"),
        ("dimension_mode", "leading", "semantic_dimension_incompatible"),
        ("max_batch_texts", 33, "invalid_config"),
        ("max_input_bytes", 2305, "invalid_config"),
        ("max_batch_bytes", 2047, "semantic_batch_limit_incompatible"),
        ("credential_file", "openai-api-key", "semantic_file_invalid"),
        ("credential_file", "../canary", "semantic_file_invalid"),
        ("tls_ca_file", "/tmp/canary", "semantic_file_invalid"),
        ("query_wait_seconds", 2, "unknown_field"),
        ("batch_timeout_seconds", 10, "unknown_field"),
        ("min_grade", 0.5, "unknown_field"),
    ],
)
def test_compatible_refusals_are_closed(
    tmp_path: Path, field: str, value: object, code: str
) -> None:
    with pytest.raises(ConfigError) as raised:
        load_text(tmp_path, _compatible_config(**{field: value}))
    assert raised.value.code == code
    assert "canary" not in str(raised.value)
    assert_safe_exception_graph(raised.value)
    assert_cairn_traceback_omits(raised.value, "canary")


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        (
            {"base_url": "http://127.0.0.1", "credential_file": "token"},
            "semantic_http_forbids_credentials",
        ),
        (
            {"base_url": "http://127.0.0.1", "tls_ca_file": "ca.pem"},
            "semantic_http_forbids_ca",
        ),
        (
            {"max_input_bytes": 512, "document_prefix": "a"},
            "semantic_input_limit_incompatible",
        ),
    ],
)
def test_compatible_cross_field_refusals(
    tmp_path: Path, changes: dict[str, object], code: str
) -> None:
    with pytest.raises(ConfigError, match=code):
        load_text(tmp_path, _compatible_config(**changes))


def test_a_provider_field_requires_an_explicit_base_url(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="semantic_provider_requires_base_url"):
        load_text(
            tmp_path,
            store_config("semantic:\n  enabled: true\n  response_model: null\n"),
        )


@pytest.mark.parametrize(
    ("text", "code", "field"),
    [
        (
            STORELESS + "semantic:\n  enabled: true\n",
            "store_required",
            "store",
        ),
        (
            STORELESS + "semantic:\n  enabled: false\n",
            "store_required",
            "store",
        ),
        (STORELESS + "semantic:\n", "store_required", "store"),
        (STORELESS + "semantic: null\n", "store_required", "store"),
        (
            STORELESS + "store: null\nsemantic:\n  enabled: true\n",
            "store_required",
            "store",
        ),
        (
            STORELESS + "store: null\nsemantic: null\n",
            "store_required",
            "store",
        ),
        (
            store_config("semantic:\n  enabled: true\ngraphiti:\n  enabled: true\n"),
            "graphiti_removed",
            "graphiti",
        ),
    ],
)
def test_semantic_without_a_store_and_graphiti_with_one_are_refused(
    tmp_path: Path, text: str, code: str, field: str
) -> None:
    with pytest.raises(ConfigError) as raised:
        load_text(tmp_path, text)
    assert (raised.value.code, raised.value.field) == (code, field)
    assert_safe_exception_graph(raised.value)


def test_the_store_refusals_hold_for_a_model_built_in_code() -> None:
    from cairn.runtime.config import StoreConfig

    with pytest.raises(ValidationError):
        StoreConfig(
            host="localhost",
            port=5432,
            database="cairn",
            user="cairn_app",
            password_file=Path("/run/secrets/p"),
            sslmode="disable",
        )
