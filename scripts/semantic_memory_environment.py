"""Explicit test-provider inputs for an isolated semantic evaluator process.

Does not discover configuration, launch providers or authenticate credentials.
The caller must pass the returned environment only to its dedicated child;
never print it or write it into an evidence report.
"""

import re
from collections.abc import Mapping


class EnvironmentError(ValueError):
    """Only closed, input-free failure codes leave this boundary."""


def provider_environment_from_variable(
    name: str, inherited: Mapping[str, str]
) -> dict[str, str]:
    """Read only the named variable; inherit no ambient service config.

    The name is the caller's to record. The value goes nowhere but the
    returned environment."""
    if re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", name) is None:
        raise EnvironmentError("test_provider_key_name_invalid")
    if name not in inherited:
        raise EnvironmentError("test_provider_key_unavailable")
    return _child_environment(inherited[name].strip(), inherited)


def _child_environment(key: str, inherited: Mapping[str, str]) -> dict[str, str]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{24,4096}", key):
        raise EnvironmentError("test_provider_key_invalid")
    environment = {
        name: inherited[name]
        for name in ("PATH", "LANG", "LC_ALL", "TZ")
        if name in inherited
    }
    environment.update(
        OPENAI_API_KEY=key,
        OTEL_SDK_DISABLED="true",
        PYTHONUNBUFFERED="1",
    )
    return environment
