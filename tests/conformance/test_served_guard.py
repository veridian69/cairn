"""The harness's own guard, on a real served instance (plan slice 4, PR D,
Step 6b): which store blocks count as the test's.

A conformance scenario on PostgreSQL runs against a server that owns the
database, and the catalogue fixture fails a case whose server entered no
store block for the test (``support.served``). The test here is the other
side of that rule: a server that is started, does its own work and is
never called has entered blocks, and none of them is the test's.
"""

from pathlib import Path

import anyio
import pytest
from conftest import Instance, serve
from support.catalogue_fixture import Catalogue

from cairn.projection.memory import MemoryIndex


@pytest.mark.anyio
async def test_a_server_started_and_never_called_is_not_driven(
    tmp_path: Path, transport: str, catalogue: Catalogue
) -> None:
    """With an index, the server's delivery worker makes a pass as soon as
    the start has completed, and that pass enters a write block of the
    server's store. No operation is called. On PostgreSQL the handle has
    counted the worker's block and counted nothing for the test: the mark
    ``serve`` sets is entered after the lifespan has started, so the
    worker does not inherit it. The inventory marks this test
    ``sends-nothing``, and the fixture holds it to that at teardown: were
    the worker's block taken for the test's, both this assertion and the
    fixture would fail it."""
    instance = Instance(
        tmp_path, "GUARD-STARTED", catalogue=catalogue, index=MemoryIndex()
    )
    async with serve(instance, transport):
        handle = instance.handle
        if handle is not None:
            with anyio.fail_after(30):
                while handle.entries == 0:  # noqa: ASYNC110 - a count, not an event
                    await anyio.sleep(0.01)
    if catalogue.backend == "postgres":
        assert handle is not None
        assert handle.entries >= 1
        assert handle.driven == 0
    else:
        assert handle is None
