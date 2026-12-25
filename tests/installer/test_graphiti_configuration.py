"""A configuration written for Cairn 2.x carries a ``graphiti:`` block, which
Cairn 3 refuses at load. The installer refuses to rewrite one by name rather
than stopping on the owned-file hash with nothing to say why."""

from __future__ import annotations

from pathlib import Path

import pytest

from cairn_install.core import InstallError, refuse_graphiti_configuration
from cairn_install.docker_assets import render_config

CAIRN_2_TAIL = "attic:\n  enabled: true\ngraphiti:\n  enabled: false\n"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o644)
    return path


def test_a_cairn_2_configuration_is_refused_by_name(tmp_path: Path) -> None:
    config = _write(
        tmp_path / "root" / "config.yaml",
        "schema_version: cairn.config/v1\n" + CAIRN_2_TAIL,
    )

    with pytest.raises(InstallError) as refused:
        refuse_graphiti_configuration(config)

    assert refused.value.code == "graphiti_removed"
    assert str(config) in str(refused.value)
    assert "Cairn 2.x" in str(refused.value)


@pytest.mark.parametrize("present", [False, True])
def test_an_absent_or_current_configuration_is_not_refused(
    tmp_path: Path, present: bool
) -> None:
    config = tmp_path / "root" / "config.yaml"
    if present:
        _write(config, render_config("11111111-1111-4111-8111-111111111111", "local"))
    refuse_graphiti_configuration(config)


def test_a_nested_graphiti_word_is_not_a_block(tmp_path: Path) -> None:
    config = _write(
        tmp_path / "root" / "config.yaml",
        "schema_version: cairn.config/v1\nmcp:\n  instructions_realm: graphiti\n",
    )
    refuse_graphiti_configuration(config)


def test_the_rendered_configurations_carry_no_graphiti_block() -> None:
    assert "graphiti" not in render_config(
        "11111111-1111-4111-8111-111111111111", "local"
    )
