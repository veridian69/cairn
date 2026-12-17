"""Own supersession over both memory transports: an agent with only ``retrieve`` and
``ingest`` supersedes its own stale note, and nothing more."""

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from memory_support import SCOPE, Api, Instance, serve


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_agent_supersedes_own_stale_note_but_nothing_else(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, spike_token = instance.add_actor(
        operations=["ingest", "retrieve"], label="spike"
    )
    _, val_token = instance.add_actor(operations=["ingest", "retrieve"], label="val")
    async with serve(instance) as http:
        spike = Api(http, spike_token, transport)
        val = Api(http, val_token, transport)

        async def remember(api: Api, body: str) -> str:
            return str((await api.remember(body))["result"]["fact_ids"][0])

        stale = await remember(spike, "Progress: merged, not yet deployed.")
        current = await remember(spike, "Progress: merged and deployed.")
        theirs = await remember(val, "Val's note about the deployment.")

        async def correct(api: Api, body: dict[str, Any]) -> dict[str, Any]:
            return await api.call(
                "correct",
                {"scope": SCOPE, "reason": "Superseded by current state.", **body},
                key=str(uuid4()),
            )

        refusals: tuple[tuple[Api, dict[str, Any]], ...] = (
            (spike, {"fact_ids": [theirs]}),
            (val, {"fact_ids": [stale]}),
            (spike, {"fact_ids": [theirs], "superseded_by": current}),
            (spike, {"fact_ids": [stale], "superseded_by": theirs}),
            (val, {"fact_ids": [stale], "superseded_by": theirs}),
        )
        for api, body in refusals:
            denied = await correct(api, body)
            assert denied["failure"]["code"] == "authorisation_denied"

        changed = await correct(spike, {"fact_ids": [stale], "superseded_by": current})
        assert changed["outcome"] == "committed"
        # I-106: its own mistaken candidate, withdrawn with no replacement.
        mistake = await remember(spike, "Progress: deployed to the wrong host.")
        withdrawn = await correct(spike, {"fact_ids": [mistake]})
        assert withdrawn["outcome"] == "committed"
        recalled = await val.call(
            "recall",
            {"scope": SCOPE, "query": "deployed", "trust_filters": ["candidate"]},
        )
        live = {hit["fact_id"] for hit in recalled["hits"]}
        assert stale not in live and current in live
        assert mistake not in live
        retained = await val.call("history", {"scope": SCOPE, "fact_id": mistake})
        assert retained["corrections"][0]["superseded_by"] is None
        history = await val.call("history", {"scope": SCOPE, "fact_id": current})
        assert {fact["fact_id"] for fact in history["facts"]} >= {stale, current}
