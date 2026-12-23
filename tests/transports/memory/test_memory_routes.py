import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from memory_support import SCOPE, Api, Instance, serve
from support.memory_catalogue import composed_at
from support.served import driving

from cairn.projection.memory import MemoryIndex
from cairn.runtime.composition import build_application


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_attributed_remember_recall_and_history(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    author, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        key = str(uuid4())
        remembered = await api.remember(
            "The catalogue is the source of record.", key=key
        )
        assert remembered["outcome"] == "committed", remembered
        assert (await api.remember("The catalogue is the source of record.", key=key))[
            "outcome"
        ] == "replayed"
        recall = await api.call("recall", {"scope": SCOPE, "query": "catalogue"})
        hit = recall["hits"][0]
        assert hit["source_principal_id"] == str(author)
        assert hit["source_type"] == "agent-claim"
        assert hit["trust"] == "candidate"
        assert hit["body"] == "The catalogue is the source of record."
        history = await api.call("history", {"scope": SCOPE, "fact_id": hit["fact_id"]})
        assert history["facts"][0]["fact_id"] == hit["fact_id"]


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_recall_with_a_synchronous_index_reports_no_query_embedding_wait(
    tmp_path: Path, transport: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A synchronous index searches without waiting for a query embedding."""

    class Searched(MemoryIndex):
        def search(
            self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
        ) -> tuple[UUID, ...]:
            searches.append(query)
            return super().search(query, limit, partition_keys)

    searches: list[str] = []
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    application, handle = composed_at(
        instance.data_path,
        lambda: build_application(
            instance.config, clock=instance.clock, index_adapter=Searched()
        ),
    )
    async with (
        LifespanManager(application),
        AsyncClient(
            transport=ASGITransport(app=application), base_url="http://127.0.0.1"
        ) as http,
    ):
        with driving(handle):
            api = Api(http, token, transport)
            await api.remember("The catalogue is the source of record.")
            recalled = await api.call("recall", {"scope": SCOPE, "query": "catalogue"})
    assert len(recalled["hits"]) == 1, recalled
    assert searches == ["catalogue"]
    err = capsys.readouterr().err.splitlines()
    lines = [json.loads(line) for line in err if line.startswith("{")]
    assert [set(o) for o in lines if o.get("operation") == "memory_recall"] == [
        {"correlation_id", "duration_ms", "event", "operation"}
        | {"outcome_code", "time", "transport"}
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_recall_without_relevant_only_returns_only_matching_memories(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        match = await api.remember("The catalogue is the source of record.")
        other = await api.remember("The maintenance rota hangs in the cupboard.")
        assert match["outcome"] == other["outcome"] == "committed"
        default = await api.call("recall", {"scope": SCOPE, "query": "catalogue"})
        unfiltered = await api.call(
            "recall", {"scope": SCOPE, "query": "catalogue", "relevant_only": False}
        )
        matching = match["result"]["fact_ids"]
        assert [hit["fact_id"] for hit in default["hits"]] == matching
        assert {hit["fact_id"] for hit in unfiltered["hits"]} == {
            *matching,
            *other["result"]["fact_ids"],
        }


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_relationships_resolution_correction_and_scope_isolation(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    author, token = instance.add_actor()
    _, outsider = instance.add_actor(
        segments=[{"kind": "repository", "identifier": "sibling"}]
    )
    async with serve(instance) as http:
        api = Api(http, token, transport)
        first = await api.remember(
            "Batch size should be 32.", evidence_payload="A controlled benchmark."
        )
        second = await api.remember("Batch size should be 64.")
        left, right = first["result"]["fact_ids"][0], second["result"]["fact_ids"][0]
        disagreement = await api.call(
            "disagree",
            {
                "scope": SCOPE,
                "left_fact_id": left,
                "right_fact_id": right,
                "classification": "internal",
                "reason": "Competing measurements.",
            },
            key=str(uuid4()),
        )
        did = disagreement["result"]["relationship_id"]
        resolved = await api.call(
            "resolve",
            {
                "scope": SCOPE,
                "disagreement_id": did,
                "evidence_id": first["result"]["evidence_id"],
                "selected_fact_id": left,
                "reason": "The controlled benchmark favours 32.",
            },
            key=str(uuid4()),
        )
        assert resolved["outcome"] == "committed", resolved
        recalled = await api.call("recall", {"scope": SCOPE, "query": "batch"})
        assert recalled["disagreements"][0]["principal_id"] == str(author)
        assert recalled["resolutions"][0]["selected_fact_id"] == left
        await api.call(
            "correct",
            {
                "fact_ids": [left],
                "reason": "Updated measurement.",
                "superseded_by": right,
            },
            key=str(uuid4()),
        )
        history = await api.call("history", {"scope": SCOPE, "fact_id": left})
        assert history["corrections"][0]["superseded_by"] == right
        denied = await Api(http, outsider, transport).call(
            "history", {"scope": SCOPE, "fact_id": left}
        )
        assert denied["failure"]["code"] == "authorisation_denied"
        assert left not in str(denied)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_secrets_and_authority_fields_are_refused(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor(operations=["ingest", "retrieve"])
    async with serve(instance) as http:
        api = Api(http, token, transport)
        for field in ["source_type", "requested_trust", "source_principal_id"]:
            refused = await api.remember("A candidate.", **{field: "validated"})
            assert refused["failure"]["code"] == "invalid_request"
        for body in [
            {"scope": SCOPE, "query": "AKIATTD4UVLFC705B0VV"},
            {
                "scope": {
                    "realm": "acme",
                    "segments": [
                        {"kind": "repository", "identifier": "AKIATTD4UVLFC705B0VV"}
                    ],
                },
                "query": "safe",
            },
        ]:
            refused = await api.call("recall", body)
            assert refused["failure"]["code"] == "secret_rejected", refused
            assert "AKIATTD4UVLFC705B0VV" not in str(refused)
        refused = await api.call(
            "recall", {"scope": SCOPE, "query": "safe"}, key=str(uuid4())
        )
        assert refused["failure"]["detail"]["rule"] == "idempotency_key_forbidden"
        # Another principal's candidate: its own it may withdraw (I-106).
        _, other = instance.add_actor(operations=["ingest", "retrieve"], label="other")
        first = await Api(http, other, transport).remember("A candidate.")
        refused = await api.call(
            "correct",
            {
                "fact_ids": first["result"]["fact_ids"],
                "reason": "Cannot self-authorise.",
            },
            key=str(uuid4()),
        )
        assert refused["failure"]["code"] == "authorisation_denied"
