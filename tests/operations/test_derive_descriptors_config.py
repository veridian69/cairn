"""The ``descriptor_provider:`` block: read by ``cairn derive-descriptors``
only, under the ``semantic:`` block's rules for endpoints and files."""

from pathlib import Path

import pytest

from cairn.runtime.config import ConfigError, load_config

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


def _load(tmp_path: Path, block: str) -> object:
    path = tmp_path / "config.yaml"
    path.write_text(BASE + block, encoding="utf-8")
    return load_config(path)


def test_absent_block_is_none_and_not_dumped(tmp_path: Path) -> None:
    config = _load(tmp_path, "")
    assert config.descriptor_provider is None  # type: ignore[attr-defined]
    assert "descriptor_provider" not in config.model_dump()  # type: ignore[attr-defined]


def test_block_loads_and_canonicalises(tmp_path: Path) -> None:
    config = _load(
        tmp_path,
        "descriptor_provider:\n"
        "  base_url: https://Models.Example.org:443/v1/\n"
        "  model: small-model-1\n"
        "  credential_file: descriptor-key\n"
        "  tls_ca_file: descriptor-ca.pem\n",
    )
    provider = config.descriptor_provider  # type: ignore[attr-defined]
    assert provider.base_url == "https://models.example.org/v1"
    assert provider.model == "small-model-1"
    assert provider.credential_file == "descriptor-key"


@pytest.mark.parametrize(
    ("block", "code", "field"),
    [
        (
            "  base_url: https://example.org/v1?x=1\n  model: m\n",
            "descriptor_provider_endpoint_invalid",
            "descriptor_provider.base_url",
        ),
        (
            "  base_url: https://example.org/v1/chat/completions\n  model: m\n",
            "descriptor_provider_endpoint_invalid",
            "descriptor_provider.base_url",
        ),
        (
            "  base_url: http://models.example.org/v1\n  model: m\n",
            "descriptor_provider_http_requires_loopback",
            "descriptor_provider.base_url",
        ),
        (
            "  base_url: http://127.0.0.1:8080/v1\n  model: m\n"
            "  credential_file: key\n",
            "descriptor_provider_http_forbids_credentials",
            "descriptor_provider.credential_file",
        ),
        (
            "  base_url: http://127.0.0.1:8080/v1\n  model: m\n  tls_ca_file: ca\n",
            "descriptor_provider_http_forbids_ca",
            "descriptor_provider.tls_ca_file",
        ),
        (
            "  base_url: https://example.org/v1\n  model: 'bad model'\n",
            "descriptor_provider_identifier_invalid",
            "descriptor_provider.model",
        ),
        (
            "  base_url: https://example.org/v1\n  model: m\n"
            "  credential_file: openai-api-key\n",
            "descriptor_provider_file_invalid",
            "descriptor_provider.credential_file",
        ),
        (
            "  base_url: https://example.org/v1\n  model: m\n"
            "  credential_file: ../escape\n",
            "descriptor_provider_file_invalid",
            "descriptor_provider.credential_file",
        ),
    ],
)
def test_refusals_are_closed_and_name_the_field(
    tmp_path: Path, block: str, code: str, field: str
) -> None:
    with pytest.raises(ConfigError) as caught:
        _load(tmp_path, "descriptor_provider:\n" + block)
    assert caught.value.code == code
    assert caught.value.field == field


def test_unknown_field_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as caught:
        _load(
            tmp_path,
            "descriptor_provider:\n  base_url: https://example.org/v1\n"
            "  model: m\n  temperature: 0\n",
        )
    assert caught.value.code == "unknown_field"
