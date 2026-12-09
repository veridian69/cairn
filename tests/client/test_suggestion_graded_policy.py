"""Composed graded housekeeping must survive the strict public client boundary."""

import asyncio
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
from asgi_lifespan import LifespanManager
from test_arrival_briefing import memory_support as memory_support
from test_memory_cli import inventory, invoke, profile

from cairn.authority import recall_pipeline
from cairn.authority.memory_types import GRADED_RELEVANT_POLICY, RELEVANT_POLICY
from cairn.catalogue.audit import Classification, Scope, ScopeSegment
from cairn.catalogue.sqlite import read_connection
from cairn.client.memory import MemoryClient
from cairn.client.suggestion_validation import validate_suggestions
from cairn.projection.graphiti import GraphitiIndex
from cairn.projection.memory import MemoryIndex
from cairn.projection.semantic_evidence import (
    SEARCH_POLICY,
    FactGrade,
    PartitionGrades,
    SemanticEvidence,
    SemanticEvidenceError,
    local_body_fingerprint,
    local_representation_sha256,
    query_sha256,
)
from cairn.runtime.composition import build_application
from cairn.runtime.config import DeliveryConfig

SCOPE = Scope("acme", (ScopeSegment("repository", "cairn"),))
GRADED = "lexical-graded/v4; relevant_only: word overlap or semantic membership"
# What a lexical-graded/v3 server, which counted content tokens, discloses.
EARLIER_CONTENT_GRADED = (
    "lexical-graded/v3; relevant_only: content-token overlap or semantic membership"
)
# What a server from before the content-token rule discloses.
EARLIER = (
    "lexical-age/v1: distinct token overlap + 0.5 semantic membership "
    "+ 0.25/(1+age_days/30); semantic limit 256"
    "; relevant_only: score > 0.25; no age cutoff or reinforcement"
)
EARLIER_GRADED = (
    "lexical-graded/v2; relevant_only: lexical overlap or semantic membership"
)
UNAVAILABLE = RELEVANT_POLICY + "; semantic-unavailable"
# What a fused/v1 server discloses for suggest, which always recalls
# with relevant_only: words and vectors, or words alone and degraded.
FUSED_GRADED = recall_pipeline.policy(
    (recall_pipeline.BODY_WORDS, recall_pipeline.BODY_VECTORS),
    words_count=False,
    lookup_tier=False,
    relevant_only=True,
    degraded=False,
)
FUSED_UNAVAILABLE = recall_pipeline.policy(
    (recall_pipeline.BODY_WORDS,),
    words_count=True,
    lookup_tier=False,
    relevant_only=True,
    degraded=True,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize(
    "policy,degraded,accepted",
    [
        (RELEVANT_POLICY, False, True),
        (RELEVANT_POLICY, True, True),
        (GRADED, False, True),
        (GRADED, True, True),  # Last policy, accumulated degradation across roots.
        (UNAVAILABLE, True, True),
        (UNAVAILABLE, False, False),
        (None, False, True),
        (None, True, False),
        (EARLIER, False, True),
        (EARLIER_GRADED, False, True),
        (EARLIER_CONTENT_GRADED, False, True),
        (EARLIER_CONTENT_GRADED, True, True),
        (EARLIER_CONTENT_GRADED + "; semantic-unavailable", True, False),
        (EARLIER + "; semantic-unavailable", True, True),
        (EARLIER + "; semantic-unavailable", False, False),
        ("lexical-graded/v2", False, False),
        ("lexical-graded/v3", False, False),
        ("lexical-graded/v4", False, False),
        (GRADED + "; semantic-unavailable", True, False),
        (GRADED + " ", False, False),
        (
            "lexical-graded/v3; relevant_only: lexical overlap or semantic membership",
            False,
            False,
        ),
        (
            "lexical-graded/v4; relevant_only: content-token overlap or semantic membership",
            False,
            False,
        ),
        ("unknown", False, False),
        # The literal fused strings this server's suggest produces.
        (
            "fused/v1: body words (BM25 k1 1.2 b 0.75, scope statistics), "
            "body vectors (grade rank, depth 256); RRF k 60; ties newest then id; "
            "relevant_only: word, identifier or semantic-member match",
            False,
            True,
        ),
        (
            "fused/v1: body words (content-token count); RRF k 60; ties newest "
            "then id; relevant_only: word, identifier or semantic-member match"
            "; semantic-unavailable",
            True,
            True,
        ),
        (FUSED_UNAVAILABLE, False, False),
        (FUSED_GRADED + " ", False, False),
        ("fused/v1", False, False),
        # Suggest never recalls without relevant_only.
        (
            recall_pipeline.policy(
                (recall_pipeline.BODY_WORDS,),
                words_count=True,
                lookup_tier=False,
                relevant_only=False,
                degraded=False,
            ),
            False,
            False,
        ),
    ],
)
def test_exact_policy_admission_and_degradation_consistency(
    policy: str | None, degraded: bool, accepted: bool
) -> None:
    packet = dict(
        items=[],
        budget_consumed=0,
        budget_exhausted=False,
        semantic_degraded=degraded,
        policy=policy,
    )
    roots = (UUID("11111111-1111-4111-8111-111111111111"),)
    if accepted:
        result = validate_suggestions(
            packet, scope=SCOPE, observation=None, fact_ids=roots, budget=65536, limit=8
        )
        assert result.policy == policy and result.semantic_degraded is degraded
    else:
        with pytest.raises(ValueError):
            validate_suggestions(
                packet,
                scope=SCOPE,
                observation=None,
                fact_ids=roots,
                budget=65536,
                limit=8,
            )


class ControlledV5(MemoryIndex, GraphitiIndex):
    """Real projection state and composition gate; no provider/driver construction."""

    def __init__(self, mode: str, empty: bool) -> None:
        MemoryIndex.__init__(self)
        self.mode, self.empty, self.calls = mode, empty, 0

    def search_with_evidence(
        self, query: str, limit: int, partition_keys: tuple[str, ...]
    ) -> SemanticEvidence:
        self.calls += 1
        if self.mode == "degraded" or (self.mode == "mixed" and self.calls % 2 == 1):
            raise SemanticEvidenceError()
        parts: list[PartitionGrades] = []
        identities: list[UUID] = []
        with self._lock:
            for key in partition_keys:
                grades = tuple(
                    FactGrade(identity, key, local_body_fingerprint(state.body), 0.9)
                    for identity, state in self._facts.items()
                    if not self.empty and state.partition_key == key
                )
                identities.extend(grade.fact_id for grade in grades)
                parts.append(PartitionGrades(key, True, len(grades), grades))
        return SemanticEvidence(
            query_sha256(query),
            local_representation_sha256(),
            SEARCH_POLICY,
            tuple(identities),
            tuple(parts),
        )


class ReadTrace(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.paths: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        assert "Idempotency-Key" not in request.headers
        return await self.inner.handle_async_request(request)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "input_kind,empty,mode",
    [
        (kind, empty, mode)
        for kind in ("observation", "selected")
        for empty in (False, True)
        for mode in ("healthy", "degraded")
    ]
    + [("selected-multi", False, "mixed")],
)
async def test_composed_v5_rest_client_cli_suggestions_remain_read_only(
    tmp_path: Path,
    memory_support: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    input_kind: str,
    empty: bool,
    mode: str,
) -> None:
    instance = memory_support.Instance(tmp_path)
    instance.config = instance.config.model_copy(
        update={"delivery": DeliveryConfig(interval_seconds=1)}
    )
    _, token = instance.add_actor()
    index = ControlledV5(mode, empty)
    monkeypatch.setattr(
        index,
        "_graphiti",
        SimpleNamespace(
            embedder=SimpleNamespace(
                config=SimpleNamespace(
                    embedding_dim=1024, embedding_model="text-embedding-3-small"
                )
            )
        ),
        raising=False,
    )
    assert index.memory_evidence_source() is index
    app = build_application(instance.config, clock=instance.clock, index_adapter=index)
    async with (
        LifespanManager(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as http,
    ):
        api = memory_support.Api(http, token)
        first = (await api.remember("Build uses port 8123."))["result"]["fact_ids"][0]
        second = None
        if not empty:
            second = (await api.remember("Build uses port 8123."))["result"][
                "fact_ids"
            ][0]
        for _ in range(300):
            with read_connection(instance.data_path) as connection:
                if (
                    connection.execute(
                        "SELECT count(*) FROM projection_outbox"
                    ).fetchone()[0]
                    == 0
                ):
                    break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("controlled projection did not drain")
        body: dict[str, Any] = (
            {"observation": "quartz" if empty else "Build uses port 8123."}
            if input_kind == "observation"
            else {
                "fact_ids": [first, second]
                if input_kind == "selected-multi"
                else [first]
            }
        )
        before = inventory(instance)
        raw = await api.call(
            "suggest",
            {
                "scope": memory_support.SCOPE,
                "expected_instance_id": str(instance.config.instance_id),
                **body,
            },
        )
        expected_policy = FUSED_UNAVAILABLE if mode == "degraded" else FUSED_GRADED
        # The earlier constant still names the v4 string a v4 server sends.
        assert GRADED_RELEVANT_POLICY == GRADED
        assert raw["policy"] == expected_policy
        assert raw["semantic_degraded"] is (mode != "healthy")
        assert bool(raw["items"]) is not empty
        assert inventory(instance) == before
        trace = ReadTrace(http._transport)
        async with httpx.AsyncClient(
            transport=trace,
            base_url=http.base_url,
            headers={"Authorization": f"Bearer {token}"},
        ) as client_http:
            client = MemoryClient(
                client_http,
                scope=SCOPE,
                classification=Classification.INTERNAL,
                expected_instance_id=instance.config.instance_id,
            )
            result = await client.suggest(
                observation=body.get("observation"),
                fact_ids=tuple(UUID(value) for value in body.get("fact_ids", [])),
            )
            assert result.policy == expected_policy
            assert result.semantic_degraded is (mode != "healthy")
            assert bool(result.items) is not empty
            assert inventory(instance) == before
            path = profile(tmp_path, instance, token, str(http.base_url).rstrip("/"))
            profile_data = json.loads(path.read_text())
            profile_data.pop("session_id")
            path.write_text(json.dumps(profile_data))
            code, cli = await invoke(path, "suggest", body, trace)
            assert code == 0, cli
            assert cli["result"]["policy"] == expected_policy
            assert cli["result"]["semantic_degraded"] is (mode != "healthy")
            assert bool(cli["result"]["items"]) is not empty
        # CLI preflight precedes MemoryClient's own instance handshake.
        assert trace.paths == [
            "/memory/v2/diagnose",
            "/memory/v2/suggest",
            "/memory/v2/diagnose",
            "/memory/v2/diagnose",
            "/memory/v2/suggest",
        ]
        assert inventory(instance) == before


@pytest.mark.parametrize("policy", sorted(recall_pipeline.fused_policies()))
def test_every_fused_relevant_only_policy_is_accepted_with_consistent_flags(
    policy: str,
) -> None:
    roots = (UUID("11111111-1111-4111-8111-111111111111"),)
    for degraded in (False, True):
        packet = dict(
            items=[],
            budget_consumed=0,
            budget_exhausted=False,
            semantic_degraded=degraded,
            policy=policy,
        )
        if policy.endswith("; semantic-unavailable") and not degraded:
            with pytest.raises(ValueError):
                validate_suggestions(
                    packet,
                    scope=SCOPE,
                    observation=None,
                    fact_ids=roots,
                    budget=65536,
                    limit=8,
                )
            continue
        result = validate_suggestions(
            packet, scope=SCOPE, observation=None, fact_ids=roots, budget=65536, limit=8
        )
        assert result.policy == policy and result.semantic_degraded is degraded
