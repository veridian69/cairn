"""Descriptor validation and advice on both memory transports."""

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


def _last_event(instance: Instance) -> tuple[object, ...]:
    """The last audit event written: by the writing transaction (requests
    here are served one at a time, so transaction ids follow commit order),
    then by the row's place in the append-only table."""
    row = instance.rows(
        "SELECT chain_kind, action_code, reason_code FROM audit_events "
        "ORDER BY xmin::text::bigint DESC, ctid DESC LIMIT 1"
    )[0]
    return tuple(row)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_empty_descriptor_lists_are_plain_and_a_bad_shape_precedes_standing(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor(operations=["ingest", "retrieve"], label="writer")
    _, stranger = instance.add_actor(operations=[], label="stranger")
    async with serve(instance) as http:
        api = Api(http, token, transport)
        plain = await api.remember("The quartz oven runs at 450 degrees.")
        empty = await api.call(
            "remember",
            _facts("The kiln is in hall B.", questions=[], identifiers=[]),
            key=str(uuid4()),
        )
        advised = await api.call(
            "remember",
            {**_facts("The furnace has two doors.", questions=[]), "advise": True},
            key=str(uuid4()),
        )
        described = await api.call(
            "remember",
            {
                **_facts("The furnace vents north.", questions=["Where does it vent?"]),
                "advise": True,
            },
            key=str(uuid4()),
        )
        # Advice is opt-in: without advise the result has no advice field.
        for remembered in (plain, empty):
            assert remembered["outcome"] == "committed"
            result = remembered["result"]
            assert set(result) == {"fact_ids", "fact_indexes"}
        assert advised["outcome"] == "committed"
        assert advised["result"]["advice"] == [
            {
                "fact_id": advised["result"]["fact_ids"][0],
                "codes": ["descriptors_absent"],
            }
        ]
        assert described["outcome"] == "committed"
        assert described["result"]["advice"] == []

        for caller in (api, Api(http, stranger, transport)):
            bad = await caller.call(
                "remember", _facts("Body.", subject=""), key=str(uuid4())
            )
            assert bad["failure"]["code"] == "invalid_request"
            assert _last_event(instance) == (
                "instance",
                "ingest",
                "invalid_descriptors",
            )

        recalled = await api.call("recall", {"scope": SCOPE, "query": "kiln"})
        assert [hit["body"] for hit in recalled["hits"]] == ["The kiln is in hall B."]

    assert instance.rows("SELECT count(*) FROM fact_descriptors") == [(1,)]
    assert instance.rows("SELECT count(*) FROM facts") == [(4,)]


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize(
    ("first", "retry"),
    [
        ({"advise": True}, {}),
        ({"advise": True}, {"advise": False}),
        ({}, {"advise": True}),
    ],
)
async def test_a_retry_with_another_advise_replays_the_stored_result(
    tmp_path: Path, transport: str, first: dict[str, bool], retry: dict[str, bool]
) -> None:
    """advise is outside the idempotency digest: changing it on a retry is
    neither a conflict nor a second write, and the first result stands."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor(operations=["ingest"], label="writer")
    body = _facts("The quartz oven runs at 450 degrees.")
    key = str(uuid4())
    async with serve(instance) as http:
        api = Api(http, token, transport)
        saved = await api.call("remember", {**body, **first}, key=key)
        again = await api.call("remember", {**body, **retry}, key=key)
    assert saved["outcome"] == "committed"
    assert ("advice" in saved["result"]) is bool(first)
    assert again["outcome"] == "replayed"
    assert again["result"] == saved["result"]
    assert instance.rows("SELECT count(*) FROM facts") == [(1,)]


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
            assert _last_event(instance) == (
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
        assert _last_event(instance) == (
            "instance",
            "invalidate",
            "invalid_supersedes",
        )
