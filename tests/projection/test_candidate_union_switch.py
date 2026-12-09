"""The search-time switch that leaves Graphiti's candidates out of the union.

The recall baseline measures what Graphiti's episode and edge searches add
to recall by running the same projected index with and without them. Off
means the search is not issued at all: the arm must not depend on it
succeeding. Cairn's own pooled and clause-unit searches, and the grades,
are the same either way.
"""

import asyncio
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from cairn.projection.graphiti import GraphitiIndex

PARTITION = "acme\n[]"
EPISODE = UUID(int=1)
EDGE_ONLY = (UUID(int=2), UUID(int=3))
POOLED = UUID(int=301)
CLAUSE_UNIT = UUID(int=302)


@pytest.fixture
def controlled(monkeypatch: pytest.MonkeyPatch) -> tuple[GraphitiIndex, list[str]]:
    events: list[str] = []

    class Driver:
        def clone(self, database: str) -> Any:
            return self

    class Embedder:
        config = SimpleNamespace(
            embedding_model="text-embedding-3-small", embedding_dim=1024
        )

        async def create_batch(self, texts: list[str]) -> list[list[float]]:
            events.append("embed")
            return [[1.0] + [0.0] * 1023]

    async def graph_search(*args: Any, **kwargs: Any) -> Any:
        events.append("graph")
        return SimpleNamespace(
            episodes=[SimpleNamespace(uuid=str(EPISODE))],
            # The pooled identity also arrives by an edge: it must survive
            # the switch, because Cairn's own search still finds it.
            edges=[
                SimpleNamespace(episodes=[str(value) for value in EDGE_ONLY]),
                SimpleNamespace(episodes=[str(POOLED)]),
            ],
        )

    index = object.__new__(GraphitiIndex)
    monkeypatch.setattr(
        index,
        "_graphiti",
        SimpleNamespace(embedder=Embedder(), search_with_vector=graph_search),
        raising=False,
    )
    monkeypatch.setattr(index, "_driver", Driver(), raising=False)
    monkeypatch.setattr(index, "_search_bound", asyncio.Semaphore(2), raising=False)
    monkeypatch.setattr(
        index, "_init_owner", SimpleNamespace(admit=lambda: None), raising=False
    )
    monkeypatch.setattr(index, "_search_driver_leases", {}, raising=False)
    monkeypatch.setattr(
        index, "_call", lambda coroutine, **kwargs: asyncio.run(coroutine)
    )

    class Pooled:
        representation = index._fact_vector_index().representation

        async def preflight(self, *args: Any) -> None:
            events.append("pooled-preflight")

        async def search(self, *args: Any) -> list[str]:
            events.append("pooled-search")
            return [str(POOLED)]

    class ClauseUnits:
        async def preflight(self, *args: Any) -> None:
            events.append("unit-preflight")

        async def search(self, *args: Any) -> Any:
            events.append("unit-search")
            return 1, ((str(CLAUSE_UNIT), "a" * 64, 0.75),)

    monkeypatch.setattr(index, "_fact_vector_index", lambda: Pooled())
    monkeypatch.setattr(index, "_fact_unit_index", lambda: ClauseUnits(), raising=False)
    return index, events


def test_the_default_is_todays_union(controlled: Any) -> None:
    index, events = controlled
    assert index.graphiti_candidates is True
    assert index.search("plain query", 5, (PARTITION,)) == (
        EPISODE,
        *EDGE_ONLY,
        POOLED,
    )
    evidence = index.search_with_evidence("plain query", 5, (PARTITION,))
    assert evidence.candidate_ids == (EPISODE, *EDGE_ONLY, POOLED, CLAUSE_UNIT)
    assert events.count("graph") == 2


def test_off_issues_no_graphiti_search_and_keeps_cairns_own(controlled: Any) -> None:
    index, events = controlled
    index.set_graphiti_candidates(False)
    assert index.graphiti_candidates is False
    assert index.search("plain query", 5, (PARTITION,)) == (POOLED,)
    evidence = index.search_with_evidence("plain query", 5, (PARTITION,))
    assert evidence.candidate_ids == (POOLED, CLAUSE_UNIT)
    assert "graph" not in events
    # Everything else ran exactly as it does with the switch on.
    assert events == [
        "pooled-preflight",
        "embed",
        "pooled-search",
        "pooled-preflight",
        "unit-preflight",
        "embed",
        "pooled-search",
        "unit-search",
    ]


def test_the_grades_are_equal_in_both_modes(controlled: Any) -> None:
    index, _ = controlled
    on = index.search_with_evidence("plain query", 5, (PARTITION,))
    index.set_graphiti_candidates(False)
    off = index.search_with_evidence("plain query", 5, (PARTITION,))
    assert on.partitions == off.partitions
    assert on.partitions[0].grades[0].fact_id == CLAUSE_UNIT
    assert (on.query_sha256, on.representation_sha256, on.search_policy) == (
        off.query_sha256,
        off.representation_sha256,
        off.search_policy,
    )


def test_off_does_not_depend_on_graphitis_search_succeeding(
    controlled: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    index, _ = controlled

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("graph search unavailable")

    monkeypatch.setattr(index._graphiti, "search_with_vector", broken)
    index.set_graphiti_candidates(False)
    assert index.search("plain query", 5, (PARTITION,)) == (POOLED,)


def test_the_switch_can_be_turned_back_on(controlled: Any) -> None:
    index, events = controlled
    index.set_graphiti_candidates(False)
    index.set_graphiti_candidates(True)
    assert index.search("plain query", 5, (PARTITION,))[0] == EPISODE
    assert events.count("graph") == 1
