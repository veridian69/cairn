"""Default cue filtering over real catalogue facts; scripted index is not semantics."""

from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from support.catalogue_fixture import Catalogue
from test_memory import _disagree, _memory, _seed
from test_retrieval import (
    _CORRELATION_ID,
    _NOW,
    _SCOPE,
    _SIBLING_JOB,
    _agent_actor,
    _ingest_facts,
    _ScriptedIndex,
)

from cairn.authority.memory_types import Recall, RecallResult
from cairn.catalogue.audit import Scope
from cairn.catalogue.transactions import Committed, FailureCode, Rejected


def test_default_removes_same_scope_clutter_and_false_restores_it(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    target = _ingest_facts(tmp_path, bodies=("quartz calibration baseline",))[0]
    clutter = _ingest_facts(
        tmp_path,
        bodies=tuple(f"maintenance rota cupboard {i}" for i in range(24)),
    )
    service = _memory(tmp_path)
    baseline = service.recall(
        _agent_actor(),
        Recall(_SCOPE, "quartz", budget=65536, relevant_only=False),
        correlation_id=_CORRELATION_ID,
    )
    filtered = service.recall(
        _agent_actor(),
        Recall(_SCOPE, "quartz", budget=65536),
        correlation_id=_CORRELATION_ID,
    )
    explicit_true = service.recall(
        _agent_actor(),
        Recall(_SCOPE, "quartz", budget=65536, relevant_only=True),
        correlation_id=_CORRELATION_ID,
    )
    assert Recall(_SCOPE, "quartz").relevant_only is True
    assert isinstance(baseline, RecallResult)
    assert isinstance(filtered, RecallResult)
    assert filtered == explicit_true
    assert {hit.fact.fact_id for hit in baseline.hits} == {target, *clutter}
    assert baseline.hits[0].fact.fact_id == target
    # Fused scores (RRF, k 60): the target holds rank 1 in the only active
    # list, body words, so 10^6 * 61/61 units; the clutter holds no rank.
    assert baseline.hits[0].relevance_score == 1.0
    assert all(hit.relevance_score == 0.0 for hit in baseline.hits[1:])
    assert [hit.fact.fact_id for hit in filtered.hits] == [target]
    assert filtered.hits[0] == baseline.hits[0]
    assert filtered.budget_consumed < baseline.budget_consumed
    assert not filtered.budget_exhausted
    assert filtered.policy != baseline.policy


@pytest.mark.parametrize(
    "query", ["unconnected nebula", "automobile servicing cadence", " !!! "]
)
def test_no_cue_returns_zero_without_claiming_budget_exhaustion(
    catalogue: Catalogue,
    tmp_path: Path,
    query: str,
) -> None:
    _seed(tmp_path)
    _ingest_facts(
        tmp_path,
        bodies=("Vehicle maintenance occurs fortnightly.",)
        + tuple(f"cupboard rota {i}" for i in range(24)),
    )
    result = _memory(tmp_path).recall(
        _agent_actor(),
        Recall(_SCOPE, query, budget=1, relevant_only=True),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, RecallResult)
    assert result.hits == ()
    assert result.disagreements == ()
    assert result.resolutions == ()
    assert result.budget_consumed == 0
    assert not result.budget_exhausted


def test_common_words_alone_neither_keep_nor_rank_a_fact_without_vectors(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    # "is", "in" and "of" are shared by nearly every fact. With no semantic
    # source, relevant_only needs a shared content token, as lexical-age/v2
    # did (each path keeps its earlier reach), and ranking counts
    # content tokens too, so common words neither keep nor rank a fact.
    _seed(tmp_path)
    quince, kiln = _ingest_facts(
        tmp_path,
        bodies=(
            "The quince is in the larder, out of the sun.",
            "Maren runs kiln three.",
        ),
    )
    service = _memory(tmp_path)
    query = "Who is in charge of Kiln Three?"
    filtered = service.recall(
        _agent_actor(),
        Recall(_SCOPE, query, relevant_only=True),
        correlation_id=_CORRELATION_ID,
    )
    ranked = service.recall(
        _agent_actor(),
        Recall(_SCOPE, query, relevant_only=False),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(filtered, RecallResult) and isinstance(ranked, RecallResult)
    assert [hit.fact.fact_id for hit in filtered.hits] == [kiln]
    assert [hit.fact.fact_id for hit in ranked.hits] == [kiln, quince]
    # Body words is the only list; kiln is rank 1 (10^6 * 61/61 units) and
    # quince, sharing no content token, holds no rank.
    assert [hit.relevance_score for hit in filtered.hits] == [1.0]
    assert [hit.relevance_score for hit in ranked.hits] == [1.0, 0.0]


def test_word_forms_and_whole_identifiers_decide_the_order(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    other, wanted = _ingest_facts(
        tmp_path,
        bodies=(
            "Chart 1.5.0 was pinned on stage nine at 5 o'clock.",
            "The blackbox probe on stage two runs chart 0.5.9.",
        ),
    )
    result = _memory(tmp_path).recall(
        _agent_actor(),
        Recall(_SCOPE, "which probes run chart 0.5.9", relevant_only=True),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, RecallResult)
    assert [hit.fact.fact_id for hit in result.hits] == [wanted, other]
    # probe, run, chart and 0.5.9 against chart alone: 0, 5 and 9 match
    # nothing. One identifier key and four content tokens read as a lookup.
    # Lists: identifiers (wanted, rank 1) and body words (wanted 1, other 2),
    # L 2. wanted: 10^6 * 61/2 * (1/61 + 1/61) = 10^6, shown in the first
    # tier as 500,000 + 10^6 // 2. other: round(10^6 * 61/2 * 1/62) =
    # 491,935, shown halved as 245,967.
    assert [hit.relevance_score for hit in result.hits] == [1.0, 0.245967]


def test_old_strong_cue_survives_filter_and_small_budget(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    old = _ingest_facts(tmp_path, bodies=("amber calibration baseline",))[0]
    now = _NOW + timedelta(days=100)
    _ingest_facts(
        tmp_path,
        bodies=tuple(f"current maintenance rota {i}" for i in range(24)),
        now=now,
    )
    result = _memory(tmp_path, now=now).recall(
        _agent_actor(),
        Recall(_SCOPE, "AMBER calibration", budget=1000, relevant_only=True),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, RecallResult)
    assert [hit.fact.fact_id for hit in result.hits] == [old]
    assert result.hits[0].fact.recorded_at == _NOW
    # Rank 1 in body words, the only active list: 10^6 * 61/61. Fused scores
    # carry no time term, so a hundred days of age cost it nothing.
    assert result.hits[0].relevance_score == 1.0
    assert not result.budget_exhausted


def test_controlled_index_membership_retains_old_no_overlap_match_and_reconciles_scope(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """This proves membership handling, not real semantic retrieval quality."""
    _seed(tmp_path)
    target = _ingest_facts(
        tmp_path, bodies=("Vehicle maintenance occurs fortnightly.",)
    )[0]
    sibling = _ingest_facts(
        tmp_path,
        bodies=("Unrelated sibling material",),
        scope=Scope(_SCOPE.realm, (_SIBLING_JOB,)),
    )[0]
    now = _NOW + timedelta(days=100)
    _ingest_facts(
        tmp_path,
        bodies=tuple(f"cupboard rota {i}" for i in range(24)),
        now=now,
    )
    service = _memory(tmp_path, now=now)
    service._index = _ScriptedIndex((sibling, UUID(int=999), target))
    result = service.recall(
        _agent_actor(),
        Recall(_SCOPE, "automobile servicing cadence", relevant_only=True),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, RecallResult)
    assert [hit.fact.fact_id for hit in result.hits] == [target]
    # Lists: body words (active, but no fact shares a token) and body
    # vectors with members and no grades, every member at rank 1. L 2:
    # 10^6 * 61/2 * 1/61 = 500,000 units.
    assert result.hits[0].relevance_score == 0.5
    assert not result.semantic_degraded


def test_index_failure_keeps_lexical_cue_and_drops_uncued_fallback(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    class UnavailableIndex(_ScriptedIndex):
        def search(
            self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
        ) -> tuple[UUID, ...]:
            raise RuntimeError("synthetic unavailable index")

    _seed(tmp_path)
    target = _ingest_facts(tmp_path, bodies=("quartz calibration",))[0]
    _ingest_facts(tmp_path, bodies=("unrelated cupboard rota",))
    service = _memory(tmp_path)
    service._index = UnavailableIndex()
    result = service.recall(
        _agent_actor(),
        Recall(_SCOPE, "quartz", relevant_only=True),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, RecallResult)
    assert [hit.fact.fact_id for hit in result.hits] == [target]
    assert result.semantic_degraded


def test_filtered_disagreement_endpoint_still_reports_missing_context(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    left = _ingest_facts(tmp_path, bodies=("archive retention seven days",))[0]
    right = _ingest_facts(tmp_path, bodies=("keep records for thirty days",))[0]
    assert isinstance(_disagree(tmp_path, left, right), Committed)
    result = _memory(tmp_path).recall(
        _agent_actor(),
        Recall(_SCOPE, "archive retention", relevant_only=True),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, RecallResult)
    assert [hit.fact.fact_id for hit in result.hits] == [left]
    assert result.hits[0].has_disagreement
    assert result.hits[0].disagreement_context_incomplete
    assert result.disagreements == ()


@pytest.mark.parametrize("value", [None, 0, 1, "false"])
def test_relevant_only_requires_an_actual_boolean(
    catalogue: Catalogue, tmp_path: Path, value: Any
) -> None:
    _seed(tmp_path)
    result = _memory(tmp_path).recall(
        _agent_actor(),
        Recall(_SCOPE, "quartz", relevant_only=value),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.INVALID_REQUEST


def test_empty_query_is_still_rejected_with_filter_enabled(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    result = _memory(tmp_path).recall(
        _agent_actor(),
        Recall(_SCOPE, "", relevant_only=True),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.INVALID_REQUEST
