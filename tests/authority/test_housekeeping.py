"""Read-only suggestions from real authorised catalogue memory, never actions."""

from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import test_retrieval as h
from support import catalogue_rows
from support.catalogue_fixture import Catalogue
from test_memory import _memory, _seed
from test_retrieval import (
    _CORRELATION_ID,
    _SCOPE,
    _agent_actor,
    _authority,
    _ingest_facts,
    _rows,
)

from cairn.authority import recall_pipeline
from cairn.authority.housekeeping_types import Suggest, SuggestionResult
from cairn.authority.memory import CairnMemory
from cairn.authority.memory_page_types import RecallPage, RecallPageResult
from cairn.authority.memory_pages import CairnMemoryPages
from cairn.authority.memory_types import (
    Recall,
    RecallResult,
)
from cairn.authority.mutations import InvalidateFacts
from cairn.authority.recall_snapshots import SnapshotStore
from cairn.catalogue.audit import Classification, Scope
from cairn.catalogue.transactions import Committed, Rejected
from cairn.projection.delivery import DeliveryReport, deliver_projection_outbox
from cairn.projection.embedding import EmbeddingError
from cairn.projection.models import TEST_EMBEDDING_SPACE
from cairn.projection.pg_index import PostgresIndex, build_deterministic_embedding


def _fused(*lists: str, relevant_only: bool, degraded: bool = False) -> str:
    """A fused/v1 policy string, by its active lists: the words list
    counts content tokens exactly when no vector list is active."""
    return recall_pipeline.policy(
        lists,
        words_count=recall_pipeline.BODY_VECTORS not in lists,
        lookup_tier=False,
        relevant_only=relevant_only,
        degraded=degraded,
    )


def _suggest(path: Path, **kwargs: object) -> Any:
    service = _memory(path)
    assert hasattr(service, "suggest"), "CairnMemory.suggest is not implemented"

    return service.suggest(
        _agent_actor(),
        Suggest(_SCOPE, **kwargs),  # type: ignore[arg-type]
        correlation_id=_CORRELATION_ID,
    )


def test_exact_duplicate_is_evidence_not_an_automatic_mutation(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    identity = _ingest_facts(
        tmp_path, bodies=("quartz calibration uses reference Q7",)
    )[0]
    before = {
        table: _rows(tmp_path, f"SELECT * FROM {table}")
        for table in ("facts", "fact_invalidations", "projection_outbox")
    }
    result = _suggest(tmp_path, observation="quartz calibration uses reference Q7")
    assert not isinstance(result, Rejected)
    assert len(result.items) == 1
    suggestion = result.items[0]
    assert suggestion.kind == "exact_duplicate"
    assert suggestion.match_basis == "exact_body"
    assert [fact.fact.fact_id for fact in suggestion.facts] == [identity]
    assert result.semantic_degraded is (catalogue.backend == "sqlite")
    for table, rows in before.items():
        assert _rows(tmp_path, f"SELECT * FROM {table}") == rows


def test_similar_but_distinct_claim_remains_an_unverified_candidate(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=("quartz calibration uses reference Q8",))
    result = _suggest(tmp_path, observation="quartz calibration uses reference Q7")
    assert not isinstance(result, Rejected)
    assert [item.kind for item in result.items] == ["possible_duplicate"]
    assert result.items[0].match_basis == "retrieval_candidate"


def test_suggest_selects_its_candidates_through_recall_s_ranking(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """The ranking before fusion put the crane fact first (three shared content
    tokens against two). The fused ranking reads this observation as a
    lookup and puts the identifier match first, so with limit 1 suggest now
    names the release fact."""
    _seed(tmp_path)
    release, _crane = _ingest_facts(
        tmp_path,
        bodies=(
            "Release 4.2.1 shipped on Monday.",
            "The harbour crane release lifts the harbour gate.",
        ),
    )
    observation = "harbour crane release 4.2.1"
    assert recall_pipeline.read_query(observation) == "lookup"
    result = _suggest(tmp_path, observation=observation, limit=1)
    assert not isinstance(result, Rejected)
    assert [[f.fact.fact_id for f in item.facts] for item in result.items] == [
        [release]
    ]


def test_irrelevant_memory_is_not_a_duplicate_suggestion(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=("gardening tomatoes",))
    result = _suggest(tmp_path, observation="quartz calibration")
    assert not isinstance(result, Rejected)
    assert result.items == ()


def test_selected_fact_never_suggests_itself_as_a_duplicate(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    identity = _ingest_facts(tmp_path, bodies=("quartz calibration",))[0]
    result = _suggest(tmp_path, fact_ids=(identity,))
    assert not isinstance(result, Rejected)
    assert result.items == ()


def test_selected_correction_requires_real_history_and_keeps_both_facts(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    old, new = _ingest_facts(tmp_path, bodies=("quartz Q7", "quartz Q8"))
    outcome = _authority(tmp_path).invalidate(
        _agent_actor(),
        InvalidateFacts((old,), "reference changed", new),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(outcome, Committed)
    result = _suggest(tmp_path, fact_ids=(old,))
    assert not isinstance(result, Rejected)
    corrections = [item for item in result.items if item.kind == "possible_correction"]
    assert len(corrections) == 1
    assert {item.fact.fact_id for item in corrections[0].facts} == {old, new}
    assert corrections[0].corrections[0].reason == "reference changed"
    assert not any(item.kind == "exact_duplicate" for item in result.items)


def test_tiny_result_budget_reports_omission_without_truncating_fact(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=("quartz calibration",))
    result = _suggest(tmp_path, observation="quartz calibration", budget=1)
    assert not isinstance(result, Rejected)
    assert result.items == ()
    assert result.budget_consumed == 0
    assert result.budget_exhausted is True


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"observation": ""},
        {"observation": "x" * 4097},
        {"observation": "quartz", "fact_ids": (uuid4(),)},
        {"fact_ids": tuple(uuid4() for _ in range(9))},
        {"observation": "quartz", "limit": 0},
        {"observation": "quartz", "budget": 65537},
    ],
)
def test_invalid_input_is_a_typed_audited_refusal(
    catalogue: Catalogue, tmp_path: Path, arguments: dict[str, object]
) -> None:
    _seed(tmp_path)
    before = len(_rows(tmp_path, "SELECT event_id FROM audit_events"))
    result = _suggest(tmp_path, **arguments)
    assert isinstance(result, Rejected)
    assert len(_rows(tmp_path, "SELECT event_id FROM audit_events")) == before + 1


def test_private_candidate_cap_precedes_fact_expansion(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=tuple(f"quartz reference {n}" for n in range(20)))
    original = CairnMemory._fact
    expanded = []

    def counting(self, fetch, fact, *args, **kwargs):  # type: ignore[no-untyped-def]
        expanded.append(fact.fact_id)
        return original(self, fetch, fact, *args, **kwargs)

    monkeypatch.setattr(CairnMemory, "_fact", counting)
    result = _memory(tmp_path).recall(
        _agent_actor(),
        Recall(_SCOPE, "quartz", relevant_only=True),
        correlation_id=_CORRELATION_ID,
        _candidate_limit=3,
        _include_relationships=False,
    )
    assert isinstance(result, RecallResult)
    assert len(expanded) == 3
    assert len(result.hits) == 3
    assert result.budget_exhausted is True


@pytest.mark.parametrize("lower_clearance", [False, True])
def test_final_disclosure_rechecks_revocation_and_clearance(
    catalogue: Catalogue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lower_clearance: bool,
) -> None:
    _seed(tmp_path)
    _ingest_facts(
        tmp_path,
        bodies=("quartz calibration",),
        classification=Classification.RESTRICTED,
    )
    original = CairnMemory.recall

    def changed(self: CairnMemory, *args: Any, **kwargs: Any) -> Any:
        result = original(self, *args, **kwargs)
        with catalogue_rows.write(tmp_path) as connection:
            connection.execute(
                "INSERT INTO grant_revocations VALUES (?, ?, ?, ?)",
                (str(h._DATA_GRANT_ID), h._TS, str(h._AGENT_ID), "test"),
            )
        if lower_clearance:
            h._insert_grant(
                tmp_path,
                grant_id=uuid4(),
                segments=(),
                read_clearance=Classification.INTERNAL,
            )
        return result

    monkeypatch.setattr(CairnMemory, "recall", changed)
    result = _suggest(tmp_path, observation="quartz calibration")
    assert isinstance(result, Rejected)


def test_current_duplicate_cannot_survive_invalidation_during_selection(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path)
    identity = _ingest_facts(tmp_path, bodies=("quartz calibration",))[0]
    original = CairnMemory.recall

    def changed(self: CairnMemory, *args: Any, **kwargs: Any) -> Any:
        result = original(self, *args, **kwargs)
        outcome = _authority(tmp_path).invalidate(
            _agent_actor(),
            InvalidateFacts((identity,), "new measurement", None),
            idempotency_key=uuid4(),
            correlation_id=_CORRELATION_ID,
        )
        assert isinstance(outcome, Committed)
        return result

    monkeypatch.setattr(CairnMemory, "recall", changed)
    assert isinstance(_suggest(tmp_path, observation="quartz calibration"), Rejected)


def test_hidden_selected_root_is_checked_even_when_output_budget_is_exhausted(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    visible = _ingest_facts(tmp_path, bodies=("quartz calibration",))[0]
    hidden = _ingest_facts(
        tmp_path,
        bodies=("hidden quartz",),
        scope=Scope(_SCOPE.realm, (h._SIBLING_JOB,)),
    )[0]
    assert isinstance(
        _suggest(tmp_path, fact_ids=(visible, hidden), budget=1), Rejected
    )


def test_hidden_siblings_do_not_change_suggestion_metadata(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=("quartz calibration",))
    before = _suggest(tmp_path, observation="quartz calibration")
    _ingest_facts(
        tmp_path,
        bodies=("quartz calibration",),
        scope=Scope(_SCOPE.realm, (h._SIBLING_JOB,)),
    )
    after = _suggest(tmp_path, observation="quartz calibration")
    assert before == after


def test_recorded_disagreement_is_read_only_evidence(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    from cairn.authority.memory import Disagree

    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("quartz Q7", "quartz Q8"))
    outcome = _memory(tmp_path).disagree(
        _agent_actor(),
        Disagree(
            _SCOPE, left, right, Classification.INTERNAL, "different measurements"
        ),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(outcome, Committed)
    result = _suggest(tmp_path, fact_ids=(left,))
    assert not isinstance(result, Rejected)
    links = [item for item in result.items if item.kind == "related_disagreement"]
    assert len(links) == 1
    assert links[0].disagreements[0].relationship_id == outcome.value.relationship_id
    observation = _suggest(tmp_path, observation="quartz")
    assert not isinstance(observation, Rejected)
    observed_links = [
        item for item in observation.items if item.kind == "related_disagreement"
    ]
    assert len(observed_links) == 1
    assert (
        observed_links[0].disagreements[0].relationship_id
        == outcome.value.relationship_id
    )
    assert {f.fact.fact_id for f in observed_links[0].facts} == {left, right}


def test_old_current_fact_is_still_an_exact_duplicate(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    identity = _ingest_facts(tmp_path, bodies=("quartz calibration",))[0]
    result = _memory(tmp_path, now=h._NOW + timedelta(days=100)).suggest(
        _agent_actor(),
        Suggest(_SCOPE, observation="quartz calibration"),
        correlation_id=_CORRELATION_ID,
    )
    assert not isinstance(result, Rejected)
    assert result.items[0].kind == "exact_duplicate"
    assert result.items[0].facts[0].fact.fact_id == identity


def test_controlled_index_routes_candidates_without_proving_equivalence(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    identity = _ingest_facts(tmp_path, bodies=("automobile engine",))[0]
    service = _memory(tmp_path)
    service._index = h._ScriptedIndex((identity,))
    result = service.suggest(
        _agent_actor(),
        Suggest(_SCOPE, observation="car"),
        correlation_id=_CORRELATION_ID,
    )
    assert not isinstance(result, Rejected)
    assert result.semantic_degraded is False
    assert result.items[0].kind == "possible_duplicate"
    assert result.items[0].match_basis == "retrieval_candidate"


def _attach_semantic_index(
    catalogue: Catalogue,
    service: CairnMemory,
    identities: tuple[UUID, ...],
    indexed_count: int,
    failing_query: str | None,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    if catalogue.backend == "sqlite":
        legacy = h._ScriptedIndex(identities[:indexed_count])
        search = legacy.search

        def legacy_search(
            query: str, limit: int, partitions: tuple[str, ...]
        ) -> tuple[UUID, ...]:
            if query == failing_query:
                raise EmbeddingError("embedding_unavailable")
            return search(query, limit, partitions)

        monkeypatch.setattr(legacy, "search", legacy_search)
        service._index = legacy
        return

    embedding = build_deterministic_embedding("test")
    create_batch = embedding.query.create_batch

    async def query_batch(texts: list[str]) -> list[list[float]]:
        if failing_query is not None and failing_query in texts:
            raise EmbeddingError("embedding_unavailable")
        return await create_batch(texts)

    monkeypatch.setattr(embedding.query, "create_batch", query_batch)
    index = PostgresIndex(service._transactions, embedding, space=TEST_EMBEDDING_SPACE)
    request.addfinalizer(index.close)
    report = deliver_projection_outbox(
        service._transactions, index, clock=service._clock, limit=indexed_count
    )
    assert report == DeliveryReport(indexed_count, 0, len(identities) - indexed_count)
    service._index = index
    service._semantic_evidence = index


@pytest.mark.parametrize(
    ("indexed_count", "fails"),
    [(0, False), (2, False), (1, False), (2, True)],
    ids=["semantic-off", "healthy", "partially-indexed", "whole-attempt-fails"],
)
def test_semantic_degradation_matches_recall_and_page(
    catalogue: Catalogue,
    tmp_path: Path,
    indexed_count: int,
    fails: bool,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    _seed(tmp_path)
    query = "quartz calibration"
    identities = _ingest_facts(
        tmp_path, bodies=(query, "quartz inspection"), deliver=False
    )
    service = _memory(tmp_path)
    if indexed_count:
        _attach_semantic_index(
            catalogue,
            service,
            identities,
            indexed_count,
            query if fails else None,
            monkeypatch,
            request,
        )
    actor = _agent_actor()
    recalled = service.recall(
        actor, Recall(_SCOPE, query, relevant_only=True), correlation_id=_CORRELATION_ID
    )
    page = CairnMemoryPages(service, SnapshotStore()).recall_page(
        actor, RecallPage(_SCOPE, query), correlation_id=_CORRELATION_ID
    )
    suggested = service.suggest(
        actor, Suggest(_SCOPE, observation=query), correlation_id=_CORRELATION_ID
    )
    assert isinstance(recalled, RecallResult)
    assert isinstance(page, RecallPageResult)
    assert isinstance(suggested, SuggestionResult)
    assert len(recalled.hits) == len(page.hits) == len(suggested.items) == 2
    assert recalled.semantic_degraded is page.semantic_degraded is fails
    sqlite = catalogue.backend == "sqlite"
    assert suggested.semantic_degraded is (fails or (sqlite and indexed_count == 0))
    # The policy names the lists that were active. Any surviving vector
    # answer makes the vector list active on either backend; before fusion
    # SQLite's policy said lexical-age here.
    policy = _fused(recall_pipeline.BODY_WORDS, relevant_only=True)
    if indexed_count and not fails:
        policy = _fused(
            recall_pipeline.BODY_WORDS, recall_pipeline.BODY_VECTORS, relevant_only=True
        )
    elif not sqlite and indexed_count:
        policy = _fused(recall_pipeline.BODY_WORDS, relevant_only=True, degraded=True)
    assert recalled.policy == page.policy == suggested.policy == policy


@pytest.mark.parametrize("fail_first", [True, False], ids=["fail-first", "fail-last"])
def test_suggest_reports_degradation_from_any_recall(
    catalogue: Catalogue,
    tmp_path: Path,
    fail_first: bool,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    _seed(tmp_path)
    failing_query, healthy_query = "quartz calibration", "quartz inspection"
    failed = _ingest_facts(tmp_path, bodies=(failing_query,), deliver=False)[0]
    healthy = _ingest_facts(tmp_path, bodies=(healthy_query,), deliver=False)[0]
    queries = (
        (failing_query, healthy_query) if fail_first else (healthy_query, failing_query)
    )
    identities = {failing_query: failed, healthy_query: healthy}
    roots = tuple(identities[query] for query in queries)
    service = _memory(tmp_path)
    _attach_semantic_index(
        catalogue, service, roots, len(roots), failing_query, monkeypatch, request
    )
    actor = _agent_actor()
    policies = []
    for query in queries:
        recalled = service.recall(
            actor,
            Recall(_SCOPE, query, relevant_only=True),
            correlation_id=_CORRELATION_ID,
        )
        assert isinstance(recalled, RecallResult)
        assert recalled.semantic_degraded is (query == failing_query)
        policies.append(recalled.policy)
    suggested = service.suggest(
        actor, Suggest(_SCOPE, fact_ids=roots), correlation_id=_CORRELATION_ID
    )
    assert isinstance(suggested, SuggestionResult)
    assert suggested.semantic_degraded
    assert len(suggested.items) == 2
    assert suggested.policy == policies[-1]


def test_each_selected_duplicate_comparison_keeps_both_attributed_endpoints(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    identities = _ingest_facts(tmp_path, bodies=("quartz calibration",) * 3)
    first, second, other = identities
    result = _suggest(tmp_path, fact_ids=(first, second), limit=16)
    assert not isinstance(result, Rejected)
    pairs = {
        tuple(f.fact.fact_id for f in item.facts)
        for item in result.items
        if item.kind == "exact_duplicate"
    }
    assert (first, other) in pairs and (second, other) in pairs
    assert all(len(pair) == 2 and pair[0] != pair[1] for pair in pairs)


def test_historical_root_is_retained_without_claiming_a_current_duplicate(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    old, current = _ingest_facts(tmp_path, bodies=("quartz calibration",) * 2)
    assert isinstance(
        _authority(tmp_path).invalidate(
            _agent_actor(),
            InvalidateFacts((old,), "older claim retired", None),
            idempotency_key=uuid4(),
            correlation_id=_CORRELATION_ID,
        ),
        Committed,
    )
    result = _suggest(tmp_path, fact_ids=(old,))
    assert not isinstance(result, Rejected)
    assert len(result.items) == 1
    comparison = result.items[0]
    assert comparison.kind == "possible_duplicate"
    assert [fact.fact.fact_id for fact in comparison.facts] == [old, current]
    assert comparison.facts[0].fact.invalidated_at is not None


def test_comparison_budget_admits_both_endpoints_or_neither(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    first, _ = _ingest_facts(tmp_path, bodies=("quartz calibration",) * 2)
    complete = _suggest(tmp_path, fact_ids=(first,))
    assert not isinstance(complete, Rejected) and len(complete.items) == 1
    limited = _suggest(tmp_path, fact_ids=(first,), budget=complete.budget_consumed - 1)
    assert not isinstance(limited, Rejected)
    assert limited.items == ()
    assert limited.budget_consumed == 0 and limited.budget_exhausted


def test_the_policy_strings_used_here_are_pinned_literally() -> None:
    """The expected policies above come from the production formatter;
    these literals make a change to its text fail here too."""
    assert _fused(recall_pipeline.BODY_WORDS, relevant_only=True) == (
        "fused/v1: body words (content-token count); RRF k 60; ties "
        "newest then id; relevant_only: word, identifier or "
        "semantic-member match"
    )
    assert _fused(
        recall_pipeline.BODY_WORDS, recall_pipeline.BODY_VECTORS, relevant_only=True
    ) == (
        "fused/v1: body words (BM25 k1 1.2 b 0.75, scope "
        "statistics), body vectors (grade rank, depth 256); RRF k "
        "60; ties newest then id; relevant_only: word, identifier or "
        "semantic-member match"
    )
    assert _fused(recall_pipeline.BODY_WORDS, relevant_only=True, degraded=True) == (
        "fused/v1: body words (content-token count); RRF k 60; ties "
        "newest then id; relevant_only: word, identifier or "
        "semantic-member match; semantic-unavailable"
    )
