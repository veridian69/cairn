"""The ``dreaming.statements`` block: the operator's approval for the serving
process to send fact text to the descriptor provider."""

from pathlib import Path

import pytest

from cairn.runtime.config import CairnConfig, ConfigError, load_config

BASE = """\
schema_version: cairn.config/v1
instance_id: 11111111-1111-4111-8111-111111111111
mode: test
http:
  host: 127.0.0.1
  port: 8000
paths:
  data: /tmp/cairn-test/data
  credentials: /tmp/cairn-test/credentials
store:
  host: 127.0.0.1
  port: 5432
  database: cairn
  user: cairn_app
  password_file: /tmp/cairn-test/credentials/app
  sslrootcert: /tmp/cairn-test/credentials/ca.crt
"""
PROVIDER = (
    "descriptor_provider:\n  base_url: https://Models.Example.org/v1\n  model: m\n"
)
VECTORS = "semantic:\n  enabled: true\n  statement_vectors: true\n"
PRINCIPAL = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def _block(**changed: object) -> str:
    fields: dict[str, object] = {
        "realm": "acme",
        "principal": PRINCIPAL,
        "send_to": "models.example.org",
        "monthly_requests": 300,
    } | changed
    lines = "".join(
        f"    {name}: {value}\n" for name, value in fields.items() if value is not None
    )
    return "dreaming:\n  statements:\n" + lines


def _load(tmp_path: Path, text: str) -> CairnConfig:
    path = tmp_path / "config.yaml"
    path.write_text(BASE + text, encoding="utf-8")
    return load_config(path)


def test_the_block_loads_with_its_defaults(tmp_path: Path) -> None:
    config = _load(tmp_path, PROVIDER + VECTORS + _block(send_to="Models.Example.ORG"))
    assert config.dreaming is not None and config.dreaming.statements is not None
    statements = config.dreaming.statements
    assert (statements.nightly_requests, statements.monthly_requests) == (24, 300)
    # The report stays off: each step is asked for by itself.
    assert config.dreaming.report is False
    assert (
        "statements"
        not in _load(tmp_path, "dreaming:\n  report: true\n").model_dump()["dreaming"]
    )


@pytest.mark.parametrize(
    ("text", "code", "field"),
    [
        (
            VECTORS + _block(),
            "dreaming_statements_require_provider",
            "dreaming.statements",
        ),
        (
            PROVIDER + VECTORS + _block(send_to="other.example.org"),
            "dreaming_statements_provider_not_acknowledged",
            "dreaming.statements.send_to",
        ),
        (
            PROVIDER + _block(),
            "dreaming_statements_require_statement_vectors",
            "dreaming.statements",
        ),
        (
            PROVIDER + "semantic:\n  enabled: true\n" + _block(),
            "dreaming_statements_require_statement_vectors",
            "dreaming.statements",
        ),
        (
            PROVIDER
            + "semantic:\n  enabled: false\n  statement_vectors: true\n"
            + _block(),
            "dreaming_statements_require_statement_vectors",
            "dreaming.statements",
        ),
    ],
)
def test_what_the_block_needs_beside_it(
    tmp_path: Path, text: str, code: str, field: str
) -> None:
    with pytest.raises(ConfigError) as caught:
        _load(tmp_path, text)
    assert (caught.value.code, caught.value.field) == (code, field)


@pytest.mark.parametrize(
    ("changed", "field"),
    [
        ({"monthly_requests": None}, "dreaming.statements.monthly_requests"),
        ({"monthly_requests": 0}, "dreaming.statements.monthly_requests"),
        ({"nightly_requests": 0}, "dreaming.statements.nightly_requests"),
        ({"nightly_requests": "'24'"}, "dreaming.statements.nightly_requests"),
        ({"realm": None}, "dreaming.statements.realm"),
        ({"realm": "Acme"}, "dreaming.statements.realm"),
        ({"principal": None}, "dreaming.statements.principal"),
        ({"principal": "spike"}, "dreaming.statements.principal"),
        ({"send_to": None}, "dreaming.statements.send_to"),
    ],
)
def test_a_malformed_or_missing_setting_names_its_field(
    tmp_path: Path, changed: dict[str, object], field: str
) -> None:
    with pytest.raises(ConfigError) as caught:
        _load(tmp_path, PROVIDER + VECTORS + _block(**changed))
    assert caught.value.field == field


def test_an_unknown_setting_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as caught:
        _load(tmp_path, PROVIDER + VECTORS + _block(include_restricted="true"))
    assert caught.value.code == "unknown_field"
