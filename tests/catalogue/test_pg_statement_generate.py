"""The statement registry's generator entry point (plan slice 3, "PR C
addendum: the statement registry"). Run by ``support.pg_statements``'s
``generate`` command, which fails unless this test ran and passed; it
skips unless its option is given. Before any registry exists the command
bootstraps, so this module reads no artefact at import.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from support import pg_statements as tool


@pytest.mark.postgres
def test_generate(pytestconfig: pytest.Config, postgres_database: Any) -> None:
    directory = pytestconfig.getoption(tool.GENERATE_OPTION)
    if directory is None:
        pytest.skip(f"the generator runs with {tool.GENERATE_OPTION}=DIR")
    import psycopg

    entries = tool.capture_entries(Path(directory))
    shapes = tool.generation_shapes(entries)
    with psycopg.connect(postgres_database.conninfo().reveal()) as connection:
        document, refused = tool.build_document(connection, shapes)
    unexpected = {
        json.dumps(list(s.segments)): f"{r.rule}: {r.detail}"
        for s, r in refused.items()
    }
    print(json.dumps(unexpected, indent=1), file=sys.stderr)
    assert unexpected == {}
    tool.REGISTRY_PATH.write_text(tool.dump(document), encoding="utf-8")
