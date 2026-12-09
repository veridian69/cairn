"""remember with descriptors over both memory transports, on the SQLite
store the transport harness serves (``memory_support``): a plain remember
is unchanged and carries no advice; a bad descriptor shape is refused
before standing; well-formed descriptors are refused with
``not_supported_on_sqlite`` and nothing is saved. The PostgreSQL side,
storage, advice and history, is ``tests/authority/test_remember_descriptors.py``.
"""

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from memory_support import SCOPE, Api, Instance, serve


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _facts(body: str, **extra: Any) -> dict[str, Any]:
    return {
        "scope": SCOPE,
        "classification": "internal",
        "facts": [{"body": body, **extra}],
    }


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_descriptors_on_sqlite(tmp_path: Path, transport: str) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor(operations=["ingest", "retrieve"], label="spike")
    _, stranger = instance.add_actor(operations=[], label="stranger")
    async with serve(instance) as http:
        api = Api(http, token, transport)
        plain = await api.remember("The quartz oven runs at 450 degrees.")
        assert plain["outcome"] == "committed"
        assert set(plain["result"]) == {"assertion_id", "fact_ids", "evidence_id"}

        well_formed = _facts(
            "The kiln is in hall B.",
            subject="the kiln's location",
            questions=["Where is the kiln?"],
            identifiers=["hall B"],
        )
        refused = await api.call("remember", well_formed, key=str(uuid4()))
        assert refused["failure"]["code"] == "invalid_request"
        assert "detail" not in refused["failure"]

        # Empty lists mean none: an ordinary remember.
        empty = await api.call(
            "remember",
            _facts("The kiln is in hall B.", questions=[], identifiers=[]),
            key=str(uuid4()),
        )
        assert empty["outcome"] == "committed"
        assert "advice" not in empty["result"]

        # A bad shape is refused before standing, so a caller without any
        # grant gets the same public refusal.
        for caller in (api, Api(http, stranger, transport)):
            bad = await caller.call(
                "remember", _facts("Body.", subject=""), key=str(uuid4())
            )
            assert bad["failure"]["code"] == "invalid_request"

        recalled = await api.call("recall", {"scope": SCOPE, "query": "kiln"})
        assert [hit["body"] for hit in recalled["hits"]] == ["The kiln is in hall B."]


def _last_event(path: Path) -> tuple[object, ...]:
    from cairn.catalogue.sqlite import _open_write_connection

    with _open_write_connection(path, create=False) as connection:
        row = connection.execute(
            "SELECT chain_kind, action_code, reason_code FROM audit_events "
            "ORDER BY recorded_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
    return tuple(row)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_descriptor_of_the_wrong_type_takes_the_shape_path(
    tmp_path: Path, transport: str
) -> None:
    """Review I4: a wrong type is refused as a bad bound is, before
    standing as an instance-chain invalid_descriptors denial, and after the
    supersedes shape, which still wins."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor(operations=["ingest", "retrieve"], label="spike")
    async with serve(instance) as http:
        api = Api(http, token, transport)
        for wrong in ({"subject": 1}, {"questions": "one"}, {"identifiers": [1]}):
            refused = await api.call(
                "remember", _facts("Body.", **wrong), key=str(uuid4())
            )
            assert refused["failure"]["code"] == "invalid_request"
            assert _last_event(instance.data_path) == (
                "instance",
                "ingest",
                "invalid_descriptors",
            )
        both = await api.call(
            "remember",
            _facts("Body.", subject=1, supersede_reason="No targets."),
            key=str(uuid4()),
        )
        assert both["failure"]["code"] == "invalid_request"
        assert _last_event(instance.data_path) == (
            "instance",
            "invalidate",
            "invalid_supersedes",
        )
