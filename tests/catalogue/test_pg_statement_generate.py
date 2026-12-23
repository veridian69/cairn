"""The registry generator invoked by ``support.pg_statements generate-pg``.

Importing this test does not require an existing registry.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from support import pg_statements as tool
from support.tamper import connect as pg_connect


def _report(given: str | None) -> Path | None:
    return None if given is None else Path(given)


@pytest.mark.postgres
def test_generate(pytestconfig: pytest.Config, postgres_database: Any) -> None:

    directory = pytestconfig.getoption(tool.PG_GENERATE_OPTION)
    if directory is None:
        pytest.skip(f"the generator runs with {tool.PG_GENERATE_OPTION}=DIR")
    output = pytestconfig.getoption(tool.OUTPUT_OPTION)
    assert output is not None, f"{tool.PG_GENERATE_OPTION} needs {tool.OUTPUT_OPTION}"
    with pg_connect(postgres_database.conninfo()) as connection:
        document = tool.generate_postgres(connection, Path(directory))
    try:
        packaged = json.loads(tool.REGISTRY_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        packaged = {"statements": []}
    tool.checked_removals(
        packaged,
        document,
        accept=pytestconfig.getoption(tool.ACCEPT_REMOVALS_OPTION),
        report=_report(pytestconfig.getoption(tool.REPORT_OPTION)),
    )
    Path(output).write_text(tool.dump(document), encoding="utf-8")
