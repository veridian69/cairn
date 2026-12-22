"""The memory MCP server tells clients its conventions."""

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest
from mcp.types import LATEST_PROTOCOL_VERSION
from memory_support import REALM, SCOPE, Api, Instance, serve

from cairn import __version__
from cairn.runtime.config import McpConfig
from cairn.transports.memory import contracts
from cairn.transports.memory.contracts import MANIFEST_NAME, packaged_bytes
from cairn.transports.memory.instructions import (
    REALM_PLACEHOLDER,
    SCOPE_DESCRIPTION,
    TEMPLATE,
    connector_instructions,
)
from cairn.transports.memory.models import RememberFactBody

DOC = Path(__file__).parents[3] / "docs/operations/browser-connectors.md"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _doc_block() -> str:
    section = DOC.read_text().split("## Connector instructions\n", 1)[1]
    match = re.search(r"^```text\n(.*?)\n```$", section, re.DOTALL | re.MULTILINE)
    assert match is not None
    return match.group(1)


def test_the_connector_doc_carries_the_server_text() -> None:
    # The private doc names the deployed realm; the public one keeps the
    # placeholder. Either way the rest of the block is the server's text.
    block = _doc_block()
    realm = re.search(r'"realm": "([^"]+)"', block)
    assert realm is not None
    assert block == TEMPLATE.replace(REALM_PLACEHOLDER, realm.group(1))


def test_instructions_name_the_configured_realm_only() -> None:
    assert connector_instructions(None) is None
    text = connector_instructions("acme")
    assert text is not None
    assert '{"realm": "acme", "segments": []}' in text
    assert REALM_PLACEHOLDER not in text


def test_every_scope_parameter_in_the_manifest_carries_the_hint() -> None:
    tools = json.loads(packaged_bytes(MANIFEST_NAME))["tools"]
    scoped = [t for t in tools if "scope" in t["inputSchema"]["properties"]]
    assert scoped
    for tool in scoped:
        assert tool["inputSchema"]["properties"]["scope"]["description"] == (
            SCOPE_DESCRIPTION
        )


def test_the_manifest_carries_the_instruction_template() -> None:
    # With the realm unsubstituted: the realm is deployment configuration.
    manifest = json.loads(packaged_bytes(MANIFEST_NAME))
    assert manifest["instructions"] == TEMPLATE
    assert REALM_PLACEHOLDER in manifest["instructions"]


def test_a_changed_template_changes_the_manifest_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The packaged manifest is what ``mcp_contract_digest`` hashes, and a
    # contract test pins it to this render: a template edit fails that test
    # until the manifest is regenerated, and the digest then moves.
    monkeypatch.setattr(contracts, "TEMPLATE", TEMPLATE + "\n- One more rule.")
    changed = contracts.render_document(mcp=True).encode()
    assert changed != packaged_bytes(MANIFEST_NAME)
    assert (
        hashlib.sha256(changed).digest()
        != hashlib.sha256(packaged_bytes(MANIFEST_NAME)).digest()
    )


async def _initialize(instance: Instance) -> dict[str, Any]:
    _, token = instance.add_actor()
    async with serve(instance) as http:
        response = await http.post(
            "/memory/v2/mcp",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            },
        )
    result = response.json()["result"]
    assert isinstance(result, dict)
    return result


@pytest.mark.anyio
async def test_initialize_returns_the_instructions_for_the_configured_realm(
    tmp_path: Path,
) -> None:
    instance = Instance(tmp_path)
    instance.config = instance.config.model_copy(
        update={"mcp": McpConfig(instructions_realm=REALM)}
    )

    result = await _initialize(instance)

    assert result["instructions"] == connector_instructions(REALM)
    # The served text is the manifest's, with the realm filled in.
    manifest = json.loads(packaged_bytes(MANIFEST_NAME))
    assert result["instructions"] == manifest["instructions"].replace(
        REALM_PLACEHOLDER, REALM
    )


@pytest.mark.anyio
async def test_initialize_sends_no_instructions_without_a_realm(
    tmp_path: Path,
) -> None:
    result = await _initialize(Instance(tmp_path))

    assert "instructions" not in result


@pytest.mark.anyio
async def test_initialize_reports_the_product_version(tmp_path: Path) -> None:
    result = await _initialize(Instance(tmp_path))

    assert result["serverInfo"] == {"name": "cairn-memory", "version": __version__}


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_valid_to_does_what_its_description_says(
    tmp_path: Path, transport: str
) -> None:
    schema = RememberFactBody.model_json_schema()["properties"]["valid_to"]
    example = re.search(r"such as (\S+)\.", schema["description"])
    assert example is not None
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        identities = {}
        for body, valid_to in (
            ("Crane permit runs for now.", example.group(1)),
            ("Crane permit ran out.", "2020-01-31T00:00:00Z"),
        ):
            saved = await api.remember(
                body, facts=[{"body": body, "valid_to": valid_to}]
            )
            assert saved.get("outcome") == "committed", saved
            identities[body] = saved["result"]["fact_ids"][0]
        found = await api.call("recall", {"scope": SCOPE, "query": "crane permit"})
        assert [hit["body"] for hit in found["hits"]] == ["Crane permit runs for now."]
        kept = await api.call(
            "history",
            {"scope": SCOPE, "fact_id": identities["Crane permit ran out."]},
        )
        assert "Crane permit ran out." in json.dumps(kept)
        refused = await api.remember(
            "x", facts=[{"body": "x", "valid_to": "2027-01-31"}]
        )
        assert refused["failure"]["code"] == "invalid_request"
