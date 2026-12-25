"""The second memory MCP address, with the short tool list."""

import json
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from memory_support import REALM, SCOPE, Instance, serve

from cairn.runtime.config import McpConfig
from cairn.transports.memory.contracts import MANIFEST_NAME, packaged_bytes

FULL = "/memory/v2/mcp"
EVERYDAY = "/memory/v2/mcp/everyday"
SIX = {"recall", "recall-page", "remember", "correct", "history", "diagnose"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def _post(
    http: AsyncClient, token: str, path: str, method: str, params: dict[str, Any]
) -> dict[str, Any]:
    response = await http.post(
        path,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    frame = response.json()
    assert isinstance(frame, dict)
    return frame


@pytest.mark.anyio
async def test_each_address_lists_its_tools(tmp_path: Path) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        full = await _post(http, token, FULL, "tools/list", {})
        short = await _post(http, token, EVERYDAY, "tools/list", {})
    published = json.loads(packaged_bytes(MANIFEST_NAME))["tools"]
    assert full["result"]["tools"] == published
    expected = [
        {key: value for key, value in tool.items() if key != "outputSchema"}
        for tool in published
        if tool["name"] in SIX
    ]
    assert len(expected) == len(SIX)
    assert short["result"]["tools"] == expected


@pytest.mark.anyio
async def test_the_short_list_works_and_refuses_the_rest(tmp_path: Path) -> None:
    instance = Instance(tmp_path)
    instance.config = instance.config.model_copy(
        update={"mcp": McpConfig(instructions_realm=REALM)}
    )
    _, token = instance.add_actor()
    call = {
        "name": "remember",
        "arguments": {
            "scope": SCOPE,
            "classification": "internal",
            "idempotency_key": "7f4f9f0c-6e0a-4b52-9a11-0d3f6a2f5b11",
            "facts": [{"body": "The kiln fires at noon."}],
        },
    }
    async with serve(instance) as http:
        saved = await _post(http, token, EVERYDAY, "tools/call", call)
        assert saved["result"]["structuredContent"]["outcome"] == "committed"
        # One store and one dispatch behind both addresses.
        again = await _post(http, token, FULL, "tools/call", call)
        assert again["result"]["structuredContent"]["outcome"] == "replayed"
        found = await _post(
            http,
            token,
            EVERYDAY,
            "tools/call",
            {"name": "recall", "arguments": {"scope": SCOPE, "query": "kiln fires"}},
        )
        hits = found["result"]["structuredContent"]["hits"]
        assert [hit["body"] for hit in hits] == ["The kiln fires at noon."]
        listed = {
            "name": "proposal-list",
            "arguments": {
                "scope": SCOPE,
                "expected_instance_id": str(instance.config.instance_id),
            },
        }
        refused = await _post(http, token, EVERYDAY, "tools/call", listed)
        unknown = await _post(
            http, token, EVERYDAY, "tools/call", {"name": "nothing", "arguments": {}}
        )
        for frame in (refused, unknown):
            frame["error"]["data"]["failure"].pop("correlation_id", None)
        assert refused["error"] == unknown["error"]
        served = await _post(http, token, FULL, "tools/call", listed)
        assert not served["result"].get("isError"), served


@pytest.mark.anyio
async def test_the_short_address_keeps_the_boundary_refusals(tmp_path: Path) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        assert (await http.post(EVERYDAY, json={})).status_code == 401
        assert (
            await http.get(EVERYDAY, headers={"Authorization": f"Bearer {token}"})
        ).status_code == 405
        assert (
            await http.post(
                EVERYDAY + "/", headers={"Authorization": f"Bearer {token}"}
            )
        ).status_code == 404
