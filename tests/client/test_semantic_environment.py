"""Live evaluation must not inherit productive provider configuration."""

import importlib.util
from pathlib import Path
from typing import Any

import pytest

KEY_ENV = "SLICE7_OPENAI_API_KEY"


def environment() -> Any:
    path = (
        Path(__file__).resolve().parents[2] / "scripts/semantic_memory_environment.py"
    )
    assert path.is_file(), "Semantic environment boundary is missing"
    spec = importlib.util.spec_from_file_location("semantic_environment", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_only_explicit_key_and_allowlisted_process_settings_reach_child() -> None:
    module = environment()
    result = module.provider_environment_from_variable(
        KEY_ENV,
        {
            KEY_ENV: "sk-synthetic-not-a-real-provider-key\n",
            "PATH": "/usr/bin",
            "LANG": "C.UTF-8",
            "OPENAI_API_KEY": "productive-secret",
            "OPENAI_BASE_URL": "https://wrong.invalid",
            "OPENAI_PROJECT_ID": "wrong-project",
            "HTTPS_PROXY": "https://wrong.invalid",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "https://wrong.invalid",
            "PYTHONPATH": "/untrusted",
            "OTHER_SECRET": "hidden",
        },
    )
    assert result["OPENAI_API_KEY"] == "sk-synthetic-not-a-real-provider-key"
    assert result["PATH"] == "/usr/bin"
    assert result["OTEL_SDK_DISABLED"] == "true"
    assert result["PYTHONUNBUFFERED"] == "1"
    assert not set(result) & {
        KEY_ENV,
        "OPENAI_BASE_URL",
        "OPENAI_PROJECT_ID",
        "HTTPS_PROXY",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "PYTHONPATH",
        "OTHER_SECRET",
    }


@pytest.mark.parametrize(
    "value", ["", "dummy", "test-key", "short", "x" * 4097, "two\nlines"]
)
def test_missing_dummy_or_malformed_key_refuses_without_value(value: str) -> None:
    module = environment()
    with pytest.raises(module.EnvironmentError) as caught:
        module.provider_environment_from_variable(KEY_ENV, {KEY_ENV: value})
    assert str(caught.value) == "test_provider_key_invalid"


def test_missing_variable_and_invalid_name_refuse() -> None:
    module = environment()
    with pytest.raises(module.EnvironmentError, match="test_provider_key_unavailable"):
        module.provider_environment_from_variable(KEY_ENV, {})
    with pytest.raises(module.EnvironmentError, match="test_provider_key_name_invalid"):
        module.provider_environment_from_variable(
            "lower_case", {"lower_case": "sk-synthetic-not-a-real-provider-key"}
        )
