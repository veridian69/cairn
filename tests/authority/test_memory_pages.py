"""Initial recall-page selection and page assembly over real catalogues."""

import threading
from collections.abc import Callable, Mapping
from dataclasses import fields, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
import test_retrieval as support
from support import catalogue_rows, catalogue_scan
from support.catalogue_fixture import Catalogue
from support.store import catalogue_store
from support.store_scopes import Scopes, TrackedStore
from test_memory import (
    _REVOKE_AT_GATE,
    _attribution_reads,
    _damage_body,
    _memory,
    _seed,
    _verify,
)
from test_memory import _SITE as _REVOKE_SITE
from test_retrieval import (
    _AGENT_ID,
    _CORRELATION_ID,
    _DATA_GRANT_ID,
    _NOW,
    _OUTSIDER_ID,
    _SCOPE,
    _SECOND_GRANT_ID,
    _TASK,
    _agent_actor,
    _authority,
    _ingest_facts,
    _ingest_with_evidence,
    _insert_grant,
    _last_realm_event,
    _outsider_actor,
    _seed_outsider,
)
from test_semantic_ranking import (
    NOW as GRADED_NOW,
)
from test_semantic_ranking import (
    QUERY,
    EvidenceSource,
    corrupt,
    graded_memory,
    packet,
    required_module,
    seed_state,
)
from test_source_time import _ingest, _promote_with_restricted_evidence

from cairn.authority import (
    lexical,
    memory,
    memory_pages,
    recall_pipeline,
    source_time,
)
from cairn.authority.credentials import CLEARANCE_ORDER, GrantOperation
from cairn.authority.custody import FactDraft, SourceType
from cairn.authority.gate import Actor, Fetch
from cairn.authority.housekeeping import READ_BYTES
from cairn.authority.housekeeping_types import Suggest, SuggestionResult
from cairn.authority.memory import CairnMemory, _json
from cairn.authority.memory_codec import memory_value
from cairn.authority.memory_page_types import (
    ContinuationUnavailable,
    Order,
    PageBudgetTooSmall,
    PagedMemoryFact,
    PageRejected,
    RecallContinue,
    RecallPage,
    RecallPageResult,
    TimeBasis,
)
from cairn.authority.memory_pages import CairnMemoryPages
from cairn.authority.memory_types import (
    MAX_SOURCE_PRINCIPALS,
    SEMANTIC_UNAVAILABLE,
    Disagree,
    Recall,
    RecallResult,
)
from cairn.authority.mutations import (
    CairnAuthority,
    IngestAssertion,
    InvalidateFacts,
    PromoteFacts,
)
from cairn.authority.recall_snapshots import TTL, Snapshot, SnapshotStore
from cairn.authority.retrieval import RetrievedFact, _load_facts
from cairn.catalogue import postgres_store
from cairn.catalogue.audit import (
    AuditEvent,
    ChainKind,
    Classification,
    Outcome,
    Scope,
    TrustClass,
    parse_canonical_audit_bytes,
)
from cairn.catalogue.store import CatalogueStore, StoreError
from cairn.catalogue.transactions import (
    CatalogueTransactions,
    Committed,
    FailureCode,
    Rejected,
    RetryClass,
    StableFailure,
)
from cairn.projection.semantic_evidence import (
    PG_RECALL_SEARCH_POLICY,
    PartitionGrades,
    SemanticEvidence,
    local_representation_sha256,
    query_sha256,
)
from cairn.runtime.logging import LogEvent
from cairn.screening import SecretScreen
from cairn.transports.v1.wire import failure_envelope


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


# Graded recall without relevant_only: BM25 body words fused with vectors.
_GRADED = _fused(
    recall_pipeline.BODY_WORDS, recall_pipeline.BODY_VECTORS, relevant_only=False
)

# Grants are created at _NOW, so fixtures ingest at or after _NOW and read at _AT.
_AT = _NOW + timedelta(days=1)


def _pages(
    path: Path, store: SnapshotStore | None = None, *, now: datetime = _AT
) -> CairnMemoryPages:
    return CairnMemoryPages(_memory(path, now=now), store or SnapshotStore())


def _page(
    path: Path,
    command: RecallPage,
    store: SnapshotStore | None = None,
    *,
    now: datetime = _AT,
) -> RecallPageResult:
    result = _pages(path, store, now=now).recall_page(
        _agent_actor(), command, correlation_id=_CORRELATION_ID
    )
    assert isinstance(result, RecallPageResult), result
    return result


def _ids(result: RecallPageResult) -> list[UUID]:
    return [hit.memory.fact.fact_id for hit in result.hits]


def test_relevance_matches_legacy_order_and_excludes_recency_only(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    old = _ingest_facts(tmp_path, bodies=("quartz calibration approach",))[0]
    later = _NOW + timedelta(days=100)
    _ingest_facts(tmp_path, bodies=("unrelated lunch",), now=later)
    result = _page(tmp_path, RecallPage(_SCOPE, "quartz calibration"), now=later)
    assert _ids(result) == [old]
    assert result.ordering.time_basis is None
    assert result.hits[0].ordering_time_basis is None


def test_ungraded_relevance_matches_legacy_order_and_scores(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=("alpha", "alpha beta", "tie one", "tie two"))
    _ingest_facts(tmp_path, bodies=("alpha beta gamma",), now=_NOW + timedelta(hours=1))
    _ingest_facts(tmp_path, bodies=("unrelated",), now=_NOW + timedelta(hours=2))
    query = "alpha beta gamma tie"
    legacy = _memory(tmp_path, now=_AT).recall(
        _agent_actor(),
        Recall(_SCOPE, query, relevant_only=False),
        correlation_id=_CORRELATION_ID,
    )
    result = _page(tmp_path, RecallPage(_SCOPE, query, relevant_only=False))
    assert isinstance(legacy, RecallResult) and len(legacy.hits) == 6
    assert _ids(result) == [h.fact.fact_id for h in legacy.hits]
    assert [h.memory for h in result.hits] == list(legacy.hits)
    assert result.policy == legacy.policy


def test_newest_selects_from_the_whole_match_set_before_limits(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    for day in range(30):
        _ingest_facts(
            tmp_path, bodies=(f"deploy note {day}",), now=_NOW + timedelta(days=day)
        )
    newest = _ingest_facts(
        tmp_path, bodies=("deploy note newest",), now=_NOW + timedelta(days=40)
    )[0]
    at = _NOW + timedelta(days=41)
    result = _page(
        tmp_path,
        RecallPage(_SCOPE, "deploy", Order.NEWEST, TimeBasis.RECORDED, limit=3),
        now=at,
    )
    assert _ids(result)[0] == newest and len(result.hits) == 3
    assert result.facts_remaining and result.next_cursor is not None


def test_source_order_uses_observed_time_not_import_time(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    ancient, _ = _ingest(
        tmp_path, "release plan alpha", observed_at=_NOW - timedelta(days=900)
    )
    recent, _ = _ingest(
        tmp_path, "release plan beta", observed_at=_NOW - timedelta(days=2)
    )
    undated, _ = _ingest(tmp_path, "release plan gamma", observed_at=None)
    result = _page(tmp_path, RecallPage(_SCOPE, "release plan", Order.NEWEST))
    assert _ids(result) == [recent, ancient, undated]
    assert [h.source_time_status.value for h in result.hits] == [
        "available",
        "available",
        "unavailable",
    ]


def test_whole_record_prefix_stops_and_never_skips(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    small = _ingest_facts(
        tmp_path, bodies=("budget x",), now=_NOW + timedelta(minutes=2)
    )[0]
    _ingest_facts(
        tmp_path, bodies=("budget " + "y" * 3000,), now=_NOW + timedelta(minutes=1)
    )
    _ingest_facts(tmp_path, bodies=("budget z",), now=_NOW)
    first = _page(
        tmp_path,
        RecallPage(_SCOPE, "budget", Order.NEWEST, TimeBasis.RECORDED, budget=1500),
    )
    assert _ids(first) == [small]
    assert first.budget_exhausted and first.facts_remaining and first.next_cursor


def test_byte_cut_precedes_malformed_promotion_after_the_first_misfit(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    support._seed_catalogue(tmp_path, catalogue=catalogue)
    support._seed_agent(tmp_path, segments=())
    (source,), evidence = _ingest_with_evidence(tmp_path, bodies=("budget origin",))
    promoted = _authority(tmp_path).promote(
        _agent_actor(),
        PromoteFacts((source,), evidence, None, None, "verified finding"),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(promoted, Committed)
    _ingest_facts(
        tmp_path, bodies=("budget " + "y" * 3000,), now=_NOW + timedelta(minutes=1)
    )
    (small,) = _ingest_facts(
        tmp_path, bodies=("budget x",), now=_NOW + timedelta(minutes=2)
    )
    name = catalogue.name_of(tmp_path)
    assert name is not None
    with catalogue.tamper(name, "data") as connection:
        connection.execute(
            "UPDATE evidence_records SET recorded_at = ? WHERE evidence_id = ?",
            ("2026-02-30T00:00:00.000000Z", str(evidence)),
        )

    page = _page(
        tmp_path,
        RecallPage(_SCOPE, "budget", Order.NEWEST, TimeBasis.RECORDED, budget=1500),
    )
    assert _ids(page) == [small]
    assert page.budget_exhausted and page.facts_remaining


def _unreadable_fact(
    monkeypatch: pytest.MonkeyPatch, identity: UUID
) -> list[tuple[Fetch, tuple[UUID, ...]]]:
    """Fail each load of the fact alone, and record candidate loads. A
    damaged body no longer fails one; a store fault still does."""
    loads: list[tuple[Fetch, tuple[UUID, ...]]] = []

    def unreadable(
        fetch: Fetch, fact_ids: tuple[UUID, ...]
    ) -> tuple[tuple[RetrievedFact, ...], frozenset[UUID], tuple[RetrievedFact, ...]]:
        loads.append((fetch, fact_ids))
        if fact_ids == (identity,):
            raise StoreError("store_value_unreadable")
        return _load_facts(fetch, fact_ids)

    monkeypatch.setattr(memory, "_load_facts", unreadable)
    monkeypatch.setattr(memory_pages, "_load_facts", unreadable)
    return loads


def test_byte_cut_precedes_unreadable_promotion_parent(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path)
    scope = Scope(_SCOPE.realm, ())
    (parent,), evidence = _ingest_with_evidence(tmp_path, bodies=("budget origin",))
    promoted = _authority(tmp_path).promote(
        _agent_actor(),
        PromoteFacts((parent,), evidence, scope, Classification.INTERNAL, "verified"),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(promoted, Committed)
    (oversized,) = _ingest_facts(
        tmp_path,
        bodies=("budget " + "y" * 3000,),
        scope=scope,
        now=_NOW + timedelta(minutes=1),
    )
    (small,) = _ingest_facts(
        tmp_path,
        bodies=("budget x",),
        scope=scope,
        now=_NOW + timedelta(minutes=2),
    )
    snapshots = SnapshotStore()
    service = _pages(tmp_path, snapshots)
    command = RecallPage(scope, "budget", Order.NEWEST, TimeBasis.RECORDED, budget=1500)
    cid = uuid4()
    base = service.recall_page(_agent_actor(), command, correlation_id=cid)
    assert isinstance(base, RecallPageResult)
    assert base.next_cursor is not None
    (base_event,) = _events(tmp_path, cid)

    loads = _unreadable_fact(monkeypatch, parent)
    page = service.recall_page(_agent_actor(), command, correlation_id=cid)
    assert isinstance(page, RecallPageResult)
    assert replace(page, next_cursor=base.next_cursor) == base
    assert _ids(page) == [small] and page.budget_exhausted and page.facts_remaining
    assert page.next_cursor is not None
    located = snapshots.resolve(page.next_cursor, _AT)
    assert located is not None
    snapshot, position = located
    assert snapshot.fact_ids[position] == oversized
    parent_reads = [ids for _, ids in loads if parent in ids]
    assert parent_reads == ([(parent,)])
    _, event = _events(tmp_path, cid)
    assert event.draft == base_event.draft
    assert event.draft.outcome is Outcome.ALLOW
    assert event.draft.reason_code == "memory_read_completed"
    assert event.draft.affected_fact_ids == (small,)


def test_first_record_too_large_is_refused_with_exact_minimum(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=("budget " + "y" * 3000,))
    store = SnapshotStore()
    result = _pages(tmp_path, store).recall_page(
        _agent_actor(),
        RecallPage(_SCOPE, "budget", budget=200),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, PageRejected)
    assert isinstance(result.detail, PageBudgetTooSmall)
    assert result.failure.code.value == "invalid_request"
    assert 200 < result.detail.minimum_budget <= 1_048_576
    assert store.usage() == (0, 0)
    retry = _page(
        tmp_path, RecallPage(_SCOPE, "budget", budget=result.detail.minimum_budget)
    )
    assert len(retry.hits) == 1


def test_single_page_result_allocates_no_snapshot(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=("solo memory",))
    store = SnapshotStore()
    result = _page(tmp_path, RecallPage(_SCOPE, "solo"), store)
    assert result.next_cursor is None and result.snapshot_expires_at is None
    assert not result.facts_remaining and store.usage() == (0, 0)
    assert result.snapshot_created_at == _AT


def test_budget_consumed_is_canonical_sum_of_disclosed_records(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=("ünïcödé memory", "plain memory"))
    result = _page(tmp_path, RecallPage(_SCOPE, "memory"))
    disclosed = [*result.hits, *result.disagreements, *result.resolutions]
    assert result.budget_consumed == sum(len(_json(memory_value(r))) for r in disclosed)


def test_explicit_time_basis_with_relevance_is_refused(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    result = _pages(tmp_path).recall_page(
        _agent_actor(),
        RecallPage(_SCOPE, "x", Order.RELEVANCE, TimeBasis.SOURCE),
        correlation_id=_CORRELATION_ID,
    )
    assert (
        isinstance(result, Rejected) and result.failure.code.value == "invalid_request"
    )


def test_newest_spans_every_ancestor_partition(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    root = Scope(_SCOPE.realm, ())
    _ingest_facts(tmp_path, bodies=("deploy root old",), scope=root)
    _ingest_facts(tmp_path, bodies=("deploy job mid",), now=_NOW + timedelta(minutes=1))
    newest = _ingest_facts(
        tmp_path,
        bodies=("deploy root new",),
        scope=root,
        now=_NOW + timedelta(minutes=2),
    )[0]
    result = _page(
        tmp_path,
        RecallPage(_SCOPE, "deploy", Order.NEWEST, TimeBasis.RECORDED, limit=1),
    )
    assert _ids(result) == [newest]


def test_disagreement_across_a_page_boundary_is_flagged_not_dropped(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    left = _ingest_facts(
        tmp_path, bodies=("port is 8123",), now=_NOW + timedelta(minutes=1)
    )[0]
    right = _ingest_facts(tmp_path, bodies=("port is 9000",))[0]
    # disagree needs both facts recorded at or before its clock (F3).
    outcome = _memory(tmp_path, now=_AT).disagree(
        _agent_actor(),
        Disagree(_SCOPE, left, right, Classification.INTERNAL, "ports differ"),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(outcome, Committed)
    split = _page(
        tmp_path,
        RecallPage(_SCOPE, "port", Order.NEWEST, TimeBasis.RECORDED, limit=1),
    )
    assert split.hits[0].memory.has_disagreement
    assert split.hits[0].memory.disagreement_context_incomplete
    assert split.context_incomplete and split.disagreements == ()
    together = _page(
        tmp_path,
        RecallPage(_SCOPE, "port", Order.NEWEST, TimeBasis.RECORDED, limit=2),
    )
    assert len(together.disagreements) == 1 and not together.context_incomplete


def test_audit_failure_releases_the_unpublished_snapshot(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=("audit a", "audit b", "audit c"))
    store = SnapshotStore()
    pages = _pages(tmp_path, store)

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("audit unavailable")

    pages._memory._audit_read = broken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        pages.recall_page(
            _agent_actor(),
            RecallPage(_SCOPE, "audit", limit=1),
            correlation_id=_CORRELATION_ID,
        )
    assert store.usage() == (0, 0)


@pytest.mark.parametrize("limit", [0, 101])
def test_limit_bounds_are_refused(
    catalogue: Catalogue, tmp_path: Path, limit: int
) -> None:
    _seed(tmp_path)
    result = _pages(tmp_path).recall_page(
        _agent_actor(),
        RecallPage(_SCOPE, "x", limit=limit),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, Rejected)


def test_selection_horizon_is_reported(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cairn.authority.memory_pages as pages

    monkeypatch.setattr(pages, "SNAPSHOT_CAPACITY", 3)
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=tuple(f"horizon {i}" for i in range(5)))
    store = SnapshotStore()
    result = _page(tmp_path, RecallPage(_SCOPE, "horizon", limit=2), store)
    assert not result.selection_complete
    assert result.next_cursor is not None
    located = store.resolve(result.next_cursor, _AT)
    assert located is not None
    snapshot, position = located
    assert position == 2
    assert len(snapshot.fact_ids) == len(snapshot.scores) == 3
    assert len(snapshot.source_available) == 3


def test_published_snapshot_freezes_scores_and_source_projection(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    ancient, _ = _ingest(
        tmp_path, "release plan alpha", observed_at=_NOW - timedelta(days=900)
    )
    recent, _ = _ingest(
        tmp_path, "release plan beta", observed_at=_NOW - timedelta(days=2)
    )
    undated, _ = _ingest(tmp_path, "release plan gamma", observed_at=None)
    store = SnapshotStore()
    result = _page(
        tmp_path, RecallPage(_SCOPE, "release plan", Order.NEWEST, limit=1), store
    )
    assert result.next_cursor is not None and result.selection_complete
    assert result.snapshot_created_at == _AT
    assert result.snapshot_expires_at == _AT + TTL
    located = store.resolve(result.next_cursor, _AT)
    assert located is not None
    snapshot, position = located
    assert position == 1
    assert (
        snapshot.created_at == _AT and snapshot.binding.time_basis is TimeBasis.SOURCE
    )
    assert snapshot.fact_ids == (recent, ancient, undated)
    assert snapshot.source_available == (True, True, False)
    assert snapshot.scores[0] == result.hits[0].memory.relevance_score


def test_recall_page_opens_an_admission_and_a_disclosure_read(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page starts two explicit reads, even with semantics disabled."""
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=("snapshot view",))
    service = _pages(tmp_path)
    assert service._memory._semantic_evidence is None
    store = type(catalogue_store(tmp_path))
    original_read = store.read
    reads: list[int] = []

    def counted(self: Any, *args: Any, **kwargs: Any) -> Any:
        reads.append(1)
        return original_read(self, *args, **kwargs)

    monkeypatch.setattr(store, "read", counted)
    recorder = catalogue_scan.recording(tmp_path)
    with recorder as sent:
        result = service.recall_page(
            _agent_actor(),
            RecallPage(_SCOPE, "snapshot"),
            correlation_id=_CORRELATION_ID,
        )
    assert isinstance(result, RecallPageResult)
    assert reads == [1, 1]
    begun = [
        text
        for text, _ in sent.statements
        if text.startswith(postgres_store._BEGIN_READ)
    ]
    assert len(begun) == 2


@pytest.mark.parametrize("kind", ["distinct", "tie"])
def test_graded_relevance_matches_legacy_order_and_frozen_scores(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")
    document = packet(api, old, recent)
    if kind == "tie":
        # Equal integer units: legacy breaks the tie by recency, then UUID.
        grades = document.partitions[1].grades
        document = replace(
            document,
            partitions=(
                document.partitions[0],
                replace(
                    document.partitions[1],
                    grades=(
                        replace(grades[0], score=0.8000001),
                        replace(grades[1], score=0.8000002),
                    ),
                ),
            ),
        )
    source = EvidenceSource(document)
    service = graded_memory(tmp_path, source)
    legacy = service.recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY, relevant_only=False, budget=65536),
        correlation_id=support._CORRELATION_ID,
    )
    result = CairnMemoryPages(service, SnapshotStore()).recall_page(
        support._agent_actor(),
        RecallPage(support._SCOPE, QUERY, relevant_only=False, budget=65536),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(legacy, RecallResult) and isinstance(result, RecallPageResult)
    assert _ids(result) == [h.fact.fact_id for h in legacy.hits]
    assert _ids(result) == ([old, recent] if kind == "distinct" else [recent, old])
    assert [h.memory for h in result.hits] == list(legacy.hits)
    # By hand: two active lists (body words, which nothing matches, and body
    # vectors); the vector ranks 1 and 2 give 61 / (2 * 61) and 61 / (2 * 62)
    # in millionths, rounded half up. The tie falls to the newer fact.
    assert [h.memory.relevance_score for h in result.hits] == [0.5, 0.491935]
    assert result.policy == _GRADED and not result.semantic_degraded
    assert source.calls == 2


@pytest.mark.parametrize("failure", ["timeout", "coverage", "eligible-body"])
def test_semantic_failure_keeps_marked_lexical_fallback_without_retry(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """An embedding or packet failure falls back to words. A stale fingerprint drops one grade."""
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")
    document = packet(api, old, recent)
    if failure == "eligible-body":
        stale = replace(document.partitions[1].grades[0], fingerprint="0" * 64)
        document = replace(
            document,
            partitions=(
                document.partitions[0],
                replace(
                    document.partitions[1],
                    grades=(stale, document.partitions[1].grades[1]),
                ),
            ),
        )
    elif failure == "coverage":
        document = corrupt(document, failure)

    class FailingSource(EvidenceSource):
        def search_with_evidence(
            self, query: str, limit: int, partition_keys: tuple[str, ...]
        ) -> Any:
            found = super().search_with_evidence(query, limit, partition_keys)
            if failure == "timeout":
                raise TimeoutError("private provider explanation")
            return found

    class NoLegacy(support._ScriptedIndex):
        attempts = 0

        def search(
            self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
        ) -> tuple[UUID, ...]:
            self.attempts += 1
            return (old, recent)

    source = FailingSource(document)
    legacy = NoLegacy()
    service = graded_memory(tmp_path, source)
    service._index = legacy
    command = RecallPage(support._SCOPE, QUERY, relevant_only=False)
    result = CairnMemoryPages(service, SnapshotStore()).recall_page(
        support._agent_actor(), command, correlation_id=support._CORRELATION_ID
    )
    baseline = CairnMemoryPages(
        _memory(tmp_path, now=GRADED_NOW), SnapshotStore()
    ).recall_page(
        support._agent_actor(), command, correlation_id=support._CORRELATION_ID
    )
    assert isinstance(result, RecallPageResult)
    assert isinstance(baseline, RecallPageResult)
    assert source.calls == 1 and legacy.attempts == 0
    if failure == "eligible-body":
        assert not result.semantic_degraded
        assert [
            (h.memory.fact.fact_id, h.memory.relevance_score) for h in result.hits
        ] == [
            # Body words (no fact shares a token) and body vectors (recent
            # alone graded), L 2: 10^6 * 61/2 * 1/61 = 500,000 units; old
            # lost its grade and its membership, so holds no rank.
            (recent, 0.5),
            (old, 0.0),
        ]
        return
    assert result.hits == baseline.hits
    assert result.budget_consumed == baseline.budget_consumed
    assert not baseline.semantic_degraded
    assert result.semantic_degraded
    assert result.policy == baseline.policy + SEMANTIC_UNAVAILABLE
    assert "private" not in repr(result)


def test_relevant_only_fallback_policy_is_marked(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")

    class Timeout(EvidenceSource):
        def search_with_evidence(
            self, query: str, limit: int, partition_keys: tuple[str, ...]
        ) -> Any:
            super().search_with_evidence(query, limit, partition_keys)
            raise TimeoutError

    service = graded_memory(tmp_path, Timeout(packet(api, old, recent)))
    result = CairnMemoryPages(service, SnapshotStore()).recall_page(
        support._agent_actor(),
        RecallPage(support._SCOPE, QUERY),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(result, RecallPageResult)
    assert result.policy == _fused(
        recall_pipeline.BODY_WORDS, relevant_only=True, degraded=True
    )
    assert result.semantic_degraded


def _continue(
    path: Path,
    store: SnapshotStore,
    cursor: str | None,
    *,
    budget: int = 16384,
    limit: int = 20,
    actor: Actor | None = None,
    scope: Scope = _SCOPE,
    now: datetime = _AT,
) -> RecallPageResult | Rejected | PageRejected:
    assert cursor is not None
    return _pages(path, store, now=now).recall_continue(
        actor or _agent_actor(),
        RecallContinue(scope, cursor, budget, limit),
        correlation_id=_CORRELATION_ID,
    )


def _deploy_notes(path: Path, count: int = 7) -> list[UUID]:
    return [
        _ingest_facts(
            path, bodies=(f"deploy note {i}",), now=_NOW + timedelta(minutes=i)
        )[0]
        for i in range(count)
    ]


def test_continuation_request_carries_exactly_scope_cursor_budget_limit() -> None:
    assert [f.name for f in fields(RecallContinue)] == [
        "scope",
        "cursor",
        "budget",
        "limit",
    ]


def test_pages_traverse_snapshot_without_loss_or_duplication(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    expected = list(reversed(_deploy_notes(tmp_path)))
    store = SnapshotStore()
    with catalogue_scan.recording(tmp_path) as sent:
        page = _page(
            tmp_path,
            RecallPage(_SCOPE, "deploy", Order.NEWEST, TimeBasis.RECORDED, limit=3),
            store,
        )
        seen = _ids(page)
        while page.next_cursor is not None:
            result = _continue(tmp_path, store, page.next_cursor, limit=3)
            assert isinstance(result, RecallPageResult)
            page = result
            seen += _ids(page)
    assert seen == expected and not page.facts_remaining
    sizes = [min(3, len(expected) - index) for index in range(0, len(expected), 3)]
    # recall-page does not fold, so ranking reads no writers.
    assert list(map(len, _attribution_reads(sent))) == (sizes)


def test_replayed_cursor_returns_same_page_and_interned_token(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _deploy_notes(tmp_path)
    store = SnapshotStore()
    first = _page(tmp_path, RecallPage(_SCOPE, "deploy", limit=2), store)
    a = _continue(tmp_path, store, first.next_cursor, limit=2)
    usage = store.usage()
    b = _continue(tmp_path, store, first.next_cursor, limit=2)
    assert isinstance(a, RecallPageResult) and isinstance(b, RecallPageResult)
    assert a.next_cursor is not None
    assert _ids(a) == _ids(b) and a.next_cursor == b.next_cursor
    assert store.usage() == usage


def test_invalidated_fact_is_omitted_on_continuation(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    notes = list(reversed(_deploy_notes(tmp_path, 4)))
    store = SnapshotStore()
    first = _page(
        tmp_path,
        RecallPage(_SCOPE, "deploy", Order.NEWEST, TimeBasis.RECORDED, limit=2),
        store,
    )
    invalidated = _authority(tmp_path, now=_AT).invalidate(
        _agent_actor(),
        InvalidateFacts((notes[2],), "wrong", None),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(invalidated, Committed)
    rest = _continue(tmp_path, store, first.next_cursor, limit=2)
    assert isinstance(rest, RecallPageResult)
    assert _ids(rest) == [notes[3]] and rest.next_cursor is None
    assert not rest.facts_remaining
    disclosed = [*rest.hits, *rest.disagreements, *rest.resolutions]
    assert rest.budget_consumed == sum(len(_json(memory_value(r))) for r in disclosed)


def test_foreign_wrong_scope_and_invented_cursors_are_indistinguishable(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    _seed_outsider(tmp_path)
    _insert_grant(tmp_path, grant_id=_SECOND_GRANT_ID, principal_id=_OUTSIDER_ID)
    _deploy_notes(tmp_path)
    store = SnapshotStore()
    cursor = _page(tmp_path, RecallPage(_SCOPE, "deploy", limit=2), store).next_cursor
    refusals = [
        _continue(tmp_path, store, cursor, actor=_outsider_actor()),
        _continue(
            tmp_path,
            store,
            cursor,
            scope=Scope(_SCOPE.realm, (*_SCOPE.segments, _TASK)),
        ),
        _continue(tmp_path, store, "A" * 43),
        _continue(tmp_path, store, cursor, now=_AT + timedelta(seconds=301)),
    ]
    for refusal in refusals:
        assert isinstance(refusal, PageRejected)
        assert refusal.detail == ContinuationUnavailable()
        assert refusal.failure.code.value == "invalid_request"
        assert isinstance(refusals[0], PageRejected)
        assert refusal.failure.safe_message == refusals[0].failure.safe_message


def _downgrade_clearance(path: Path) -> None:
    with catalogue_rows.write(path) as connection:
        connection.execute(
            "INSERT INTO grant_revocations VALUES (?, ?, ?, ?)",
            (
                str(_DATA_GRANT_ID),
                "2026-08-05T10:11:12.123456Z",
                str(_AGENT_ID),
                "test",
            ),
        )
    _insert_grant(
        path,
        grant_id=_SECOND_GRANT_ID,
        segments=(),
        read_clearance=Classification.INTERNAL,
    )


def test_source_order_continuation_refused_after_clearance_change(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    _promote_with_restricted_evidence(tmp_path, _NOW - timedelta(days=5))
    _deploy_notes(tmp_path, 3)
    store = SnapshotStore()
    first = _page(
        tmp_path,
        RecallPage(
            _SCOPE, "promotable deploy", Order.OLDEST, relevant_only=False, limit=1
        ),
        store,
    )
    assert first.next_cursor is not None
    _downgrade_clearance(tmp_path)
    refused = _continue(tmp_path, store, first.next_cursor)
    assert isinstance(refused, PageRejected)
    assert refused.detail == ContinuationUnavailable()


def test_ceiling_change_refuses_before_the_changed_fact_is_reached(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """R5: the ceiling binding refuses on its own; the availability bits only
    cover facts a page actually projects."""
    _seed(tmp_path)
    for day in (10, 9, 8):
        _ingest(tmp_path, f"deploy {day}", observed_at=_NOW - timedelta(days=day))
    _promote_with_restricted_evidence(tmp_path, _NOW - timedelta(days=5))
    store = SnapshotStore()
    query = RecallPage(
        _SCOPE, "promotable deploy", Order.OLDEST, relevant_only=False, limit=1
    )
    first = _page(tmp_path, query, store)
    assert first.next_cursor is not None
    unchanged = _continue(tmp_path, store, first.next_cursor, limit=1)
    assert isinstance(unchanged, RecallPageResult)
    _downgrade_clearance(tmp_path)
    refused = _continue(tmp_path, store, first.next_cursor, limit=1)
    assert isinstance(refused, PageRejected)
    assert refused.detail == ContinuationUnavailable()


def test_source_order_continuation_refused_when_clock_steps_back(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    _deploy_notes(tmp_path, 3)
    store = SnapshotStore()
    first = _page(tmp_path, RecallPage(_SCOPE, "deploy", Order.OLDEST, limit=1), store)
    refused = _continue(
        tmp_path, store, first.next_cursor, now=_AT - timedelta(seconds=1)
    )
    assert isinstance(refused, PageRejected)
    assert refused.detail == ContinuationUnavailable()


def test_source_order_continuation_refused_when_an_origin_becomes_available(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """R5/F1 (both reviews): promotion admits named evidence without checking its
    recorded_at, so a promoted fact can cite evidence recorded after itself. At
    creation the origin is unavailable; later it becomes available. The spec refuses
    either direction of change, so the stored availability bit must trip."""
    _seed(tmp_path)
    t1, t2, t3, t4 = (_NOW + timedelta(minutes=m) for m in (1, 2, 3, 4))
    source, _ = _ingest(
        tmp_path, "release plan source", observed_at=_NOW - timedelta(days=3)
    )
    _, evidence = _ingest_with_evidence(tmp_path, bodies=("later proof",), now=t3)
    _ingest_facts(tmp_path, bodies=("release plan filler",), now=t1)
    promoted = _authority(tmp_path, now=t2).promote(
        _agent_actor(),
        PromoteFacts(
            (source,),
            evidence,
            Scope(_SCOPE.realm, ()),
            Classification.INTERNAL,
            "published",
        ),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(promoted, Committed)
    store = SnapshotStore()
    first = _page(
        tmp_path,
        RecallPage(_SCOPE, "release plan", Order.OLDEST, limit=1),
        store,
        now=t2,
    )
    assert first.next_cursor is not None
    refused = _continue(tmp_path, store, first.next_cursor, now=t4)
    assert isinstance(refused, PageRejected)
    assert refused.detail == ContinuationUnavailable()


def test_recorded_order_continuation_survives_clearance_change(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    _deploy_notes(tmp_path, 4)
    store = SnapshotStore()
    first = _page(
        tmp_path,
        RecallPage(_SCOPE, "deploy", Order.NEWEST, TimeBasis.RECORDED, limit=2),
        store,
    )
    _downgrade_clearance(tmp_path)
    assert isinstance(_continue(tmp_path, store, first.next_cursor), RecallPageResult)


def test_too_small_continuation_keeps_cursor_usable(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=("budget small",), now=_NOW + timedelta(minutes=1))
    _ingest_facts(tmp_path, bodies=("budget " + "y" * 3000,))
    store = SnapshotStore()
    first = _page(
        tmp_path,
        RecallPage(_SCOPE, "budget", Order.NEWEST, TimeBasis.RECORDED, limit=1),
        store,
    )
    small = _continue(tmp_path, store, first.next_cursor, budget=300)
    assert isinstance(small, PageRejected)
    assert isinstance(small.detail, PageBudgetTooSmall)
    retry = _continue(
        tmp_path, store, first.next_cursor, budget=small.detail.minimum_budget
    )
    assert isinstance(retry, RecallPageResult) and len(retry.hits) == 1


def test_too_small_continuation_precedes_unreadable_lookahead(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path)
    (unreadable,) = _ingest_facts(tmp_path, bodies=("budget oldest",))
    # Equal bodies by one writer: recall would fold them, recall-page must
    # not, or the snapshot this test needs would shrink.
    invalidated = [
        _ingest_facts(
            tmp_path,
            bodies=("budget invalidated",) * count,
            now=_NOW + timedelta(minutes=1),
        )
        for count in (100, 27)
    ]
    (remaining,) = _ingest_facts(
        tmp_path, bodies=("budget remaining",), now=_NOW + timedelta(minutes=2)
    )
    _ingest_facts(tmp_path, bodies=("budget first",), now=_NOW + timedelta(minutes=3))
    service = _pages(tmp_path)
    first = service.recall_page(
        _agent_actor(),
        RecallPage(_SCOPE, "budget", Order.NEWEST, TimeBasis.RECORDED, limit=1),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(first, RecallPageResult) and first.next_cursor is not None
    for batch in invalidated:
        result = _authority(tmp_path, now=_AT).invalidate(
            _agent_actor(),
            InvalidateFacts(batch, "wrong", None),
            idempotency_key=uuid4(),
            correlation_id=_CORRELATION_ID,
        )
        assert isinstance(result, Committed)
    command = RecallContinue(_SCOPE, first.next_cursor, budget=1)
    cid = uuid4()
    base = service.recall_continue(_agent_actor(), command, correlation_id=cid)
    assert isinstance(base, PageRejected)
    assert (
        isinstance(base.detail, PageBudgetTooSmall) and base.detail.minimum_budget > 1
    )
    (base_event,) = _events(tmp_path, cid)

    loads = _unreadable_fact(monkeypatch, unreadable)
    page = service.recall_continue(_agent_actor(), command, correlation_id=cid)
    assert page == base
    first_read, *lookahead_reads = loads
    fetch, chunk = first_read
    assert len(chunk) == 128 and chunk[0] == remaining
    assert lookahead_reads == [(fetch, (unreadable,)), first_read]
    _, event = _events(tmp_path, cid)
    assert event.draft == base_event.draft
    assert event.draft.outcome is Outcome.DENY
    assert event.draft.reason_code == "page_budget_too_small"
    assert event.draft.affected_fact_ids == ()


def test_continuation_never_calls_the_semantic_provider(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _deploy_notes(tmp_path)
    store = SnapshotStore()
    pages = _pages(tmp_path, store)
    first = pages.recall_page(
        _agent_actor(),
        RecallPage(_SCOPE, "deploy", limit=2),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(first, RecallPageResult) and first.next_cursor is not None

    class Exploding:
        def search_with_evidence(self, *args: object) -> object:
            raise AssertionError("continuation must not call the provider")

    pages._memory._semantic_evidence = Exploding()  # type: ignore[assignment]
    result = pages.recall_continue(
        _agent_actor(),
        RecallContinue(_SCOPE, first.next_cursor),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, RecallPageResult)


def test_continuation_returns_frozen_scores_never_recomputed(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """R10: a recomputation would differ. Fused scores have no time term, so
    a newer matching fact, which moves every rank below it, is what would
    change them; the continuation must still return the frozen ones."""
    _seed(tmp_path)
    _deploy_notes(tmp_path, 4)
    store = SnapshotStore()
    first = _page(tmp_path, RecallPage(_SCOPE, "deploy", limit=2), store)
    assert first.next_cursor is not None
    located = store.resolve(first.next_cursor, _AT)
    assert located is not None
    snapshot, position = located
    later = _AT + timedelta(seconds=200)
    _ingest_facts(tmp_path, bodies=("deploy freeze",), now=later)
    rest = _continue(tmp_path, store, first.next_cursor, now=later)
    assert isinstance(rest, RecallPageResult) and len(rest.hits) == 2
    frozen = [h.memory.relevance_score for h in rest.hits]
    assert frozen == list(snapshot.scores[position:])
    fresh = _page(tmp_path, RecallPage(_SCOPE, "deploy", limit=5), now=later)
    recomputed = {h.memory.fact.fact_id: h.memory.relevance_score for h in fresh.hits}
    assert all(recomputed[i] != s for i, s in zip(_ids(rest), frozen, strict=True))


class _VanishingStore(SnapshotStore):
    """Loses the snapshot just before the next position token is interned."""

    def token_for(self, snapshot: Snapshot, position: int, now: datetime) -> str | None:
        self.discard(snapshot)
        return super().token_for(snapshot, position, now)


def test_continuation_without_internable_cursor_never_claims_completion(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """R12: the page is returned, still reporting facts remaining."""
    _seed(tmp_path)
    _deploy_notes(tmp_path, 5)
    store = _VanishingStore()
    first = _page(
        tmp_path,
        RecallPage(_SCOPE, "deploy", Order.NEWEST, TimeBasis.RECORDED, limit=2),
        store,
    )
    result = _continue(tmp_path, store, first.next_cursor, limit=2)
    assert isinstance(result, RecallPageResult) and len(result.hits) == 2
    assert result.facts_remaining and result.next_cursor is None
    assert store.usage() == (0, 0)


def test_snapshot_capacity_refusal_is_audited_and_allocates_nothing(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    _deploy_notes(tmp_path, 3)
    store = SnapshotStore(per_process=0)
    result = _pages(tmp_path, store).recall_page(
        _agent_actor(),
        RecallPage(_SCOPE, "deploy", limit=1),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, Rejected) and not isinstance(result, PageRejected)
    assert result.failure.code is FailureCode.DEPENDENCY_UNAVAILABLE
    assert result.failure.retry is RetryClass.AFTER_DELAY
    assert result.failure.correlation_id == _CORRELATION_ID
    event = _last_realm_event(tmp_path).draft
    assert event.action_code == "memory-recall-page"
    assert event.outcome is Outcome.DENY
    assert event.reason_code == "recall_page_capacity"
    assert event.requested_scope == _SCOPE
    assert store.usage() == (0, 0)


def _budget_notes(path: Path) -> tuple[UUID, UUID, UUID]:
    """Newest first under recorded order: small visible, large restricted, then a
    mid-sized visible fact."""
    mid = _ingest_facts(path, bodies=("budget " + "z" * 600,))[0]
    large = _ingest_facts(
        path,
        bodies=("budget " + "y" * 3000,),
        now=_NOW + timedelta(minutes=1),
        classification=Classification.RESTRICTED,
    )[0]
    small = _ingest_facts(path, bodies=("budget x",), now=_NOW + timedelta(minutes=2))[
        0
    ]
    return small, large, mid


def _hide(path: Path, facts: tuple[UUID, ...], how: str) -> None:
    """Hide restricted facts by a clearance downgrade, or invalidate them."""
    if how == "clearance":
        _downgrade_clearance(path)
        return
    invalidated = _authority(path, now=_AT).invalidate(
        _agent_actor(),
        InvalidateFacts(facts, "wrong", None),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(invalidated, Committed)


@pytest.mark.parametrize("how", ["clearance", "invalidated"])
def test_hidden_next_fact_does_not_set_minimum_budget(
    catalogue: Catalogue, tmp_path: Path, how: str
) -> None:
    _seed(tmp_path)
    small, large, mid = _budget_notes(tmp_path)
    store = SnapshotStore()
    first = _page(
        tmp_path,
        RecallPage(_SCOPE, "budget", Order.NEWEST, TimeBasis.RECORDED, limit=1),
        store,
    )
    assert _ids(first) == [small] and first.next_cursor is not None
    visible = _continue(tmp_path, store, first.next_cursor, budget=300)
    assert isinstance(visible, PageRejected)
    assert isinstance(visible.detail, PageBudgetTooSmall)
    assert visible.detail.minimum_budget > 3000  # the large fact, while visible
    _hide(tmp_path, (large,), how)
    hidden = _continue(tmp_path, store, first.next_cursor, budget=300)
    assert isinstance(hidden, PageRejected)
    assert isinstance(hidden.detail, PageBudgetTooSmall)
    minimum = hidden.detail.minimum_budget
    retry = _continue(tmp_path, store, first.next_cursor, budget=minimum)
    assert isinstance(retry, RecallPageResult) and _ids(retry) == [mid]
    assert minimum == len(_json(memory_value(retry.hits[0]))) < 3000


def _ordered_notes(path: Path) -> list[UUID]:
    """Newest first under recorded order: two visible, then two restricted."""
    return list(
        reversed(
            [
                _ingest_facts(
                    path,
                    bodies=(f"deploy note {i}",),
                    now=_NOW + timedelta(minutes=i),
                    classification=(
                        Classification.RESTRICTED if i < 2 else Classification.INTERNAL
                    ),
                )[0]
                for i in range(4)
            ]
        )
    )


@pytest.mark.parametrize("how", ["clearance", "invalidated"])
def test_hidden_facts_after_the_limit_do_not_count_as_remaining(
    catalogue: Catalogue, tmp_path: Path, how: str
) -> None:
    _seed(tmp_path)
    notes = _ordered_notes(tmp_path)
    store = SnapshotStore()
    first = _page(
        tmp_path,
        RecallPage(_SCOPE, "deploy", Order.NEWEST, TimeBasis.RECORDED, limit=1),
        store,
    )
    assert _ids(first) == notes[:1] and first.next_cursor is not None
    before = _continue(tmp_path, store, first.next_cursor, limit=1)
    assert isinstance(before, RecallPageResult) and before.facts_remaining
    _hide(tmp_path, tuple(notes[2:]), how)
    rest = _continue(tmp_path, store, first.next_cursor, limit=1)
    assert isinstance(rest, RecallPageResult) and _ids(rest) == [notes[1]]
    assert not rest.facts_remaining and rest.next_cursor is None


@pytest.mark.parametrize("how", ["clearance", "invalidated"])
@pytest.mark.parametrize("budget", [1, 16384])
def test_continuation_over_only_hidden_facts_is_complete(
    catalogue: Catalogue, tmp_path: Path, how: str, budget: int
) -> None:
    _seed(tmp_path)
    notes = _ordered_notes(tmp_path)
    store = SnapshotStore()
    first = _page(
        tmp_path,
        RecallPage(_SCOPE, "deploy", Order.NEWEST, TimeBasis.RECORDED, limit=2),
        store,
    )
    assert _ids(first) == notes[:2] and first.next_cursor is not None
    _hide(tmp_path, tuple(notes[2:]), how)
    rest = _continue(tmp_path, store, first.next_cursor, budget=budget)
    assert isinstance(rest, RecallPageResult)
    assert rest.hits == () and rest.budget_consumed == 0
    assert not rest.facts_remaining and rest.next_cursor is None


# --- PostgreSQL slice 6, design note 3: read boundaries (PR 6.4a) ------------
#
# An initial recall or first page runs read A (admission), the index step
# with no read open, then read D (disclosure), which re-evaluates grant and
# clearance at the same now and governs everything disclosed and audited.
# Writes between the reads come from a separately authorised writer W on its
# own store, never the tracked one, so they cannot disturb the counts; the
# double records each receipt or exception and re-raises nothing, and the
# test asserts the exact list after the request returns.

_REQUEST_CID = UUID("88888888-0000-4888-8888-000000000001")
_WRITER_CID = UUID("88888888-0000-4888-8888-000000000002")
_WRITER_ID = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
_WRITER_CREDENTIAL_ID = UUID("cccccccc-dddd-4ccc-8ccc-cccccccccccc")
_WRITER_GRANT_ID = UUID("eeeeeeee-3333-4eee-8eee-eeeeeeeeeeee")
_REQUEST_SEED, _WRITER_SEED = 0x62000000, 0x63000000
_REVOKED_AT = "2026-08-05T10:11:12.123456Z"
_DENIED = "The requested operation is not authorised."

type _Outcome = RecallResult | RecallPageResult | Rejected | PageRejected


class _ReadHookStore(TrackedStore):
    """A tracked store that runs ``meanwhile`` as its second ``read()`` is
    entered, before it delegates: between the reads, with no source."""

    def __init__(
        self,
        inner: CatalogueStore,
        scopes: Scopes,
        meanwhile: Callable[[], None] | None,
    ) -> None:
        super().__init__(inner, scopes)
        self._entered = 0
        self._meanwhile = meanwhile

    def read(self) -> Any:
        self._entered += 1
        if self._entered == 2 and self._meanwhile is not None:
            self._meanwhile()
        return super().read()


class _ProbedLegacy(support._ProbedIndex):
    """The legacy index double: records the reads open, runs W's writes."""

    def __init__(
        self,
        scopes: Scopes,
        results: tuple[UUID, ...],
        meanwhile: Callable[[], None] | None,
        fail: bool,
    ) -> None:
        super().__init__(scopes, results, meanwhile)
        self.fail = fail

    def search(
        self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
    ) -> tuple[UUID, ...]:
        found = super().search(query, limit, partition_keys)
        if self.fail:
            raise RuntimeError("provider failed")
        return found


class _ProbedSource(EvidenceSource):
    """The semantic evidence double, probed as ``_ProbedLegacy`` is."""

    def __init__(
        self,
        document: Any,
        scopes: Scopes,
        meanwhile: Callable[[], None] | None,
        fail: bool,
    ) -> None:
        super().__init__(document)
        self.scopes, self.meanwhile, self.fail = scopes, meanwhile, fail

    def search_with_evidence(
        self, query: str, limit: int, partition_keys: tuple[str, ...]
    ) -> Any:
        self.scopes.at_index.append(self.scopes.reads)
        if self.meanwhile is not None:
            self.meanwhile()
        found = super().search_with_evidence(query, limit, partition_keys)
        if self.fail:
            raise TimeoutError("provider timed out")
        return found


def _tracked(
    path: Path,
    scopes: Scopes,
    *,
    now: datetime,
    source: str,
    results: tuple[UUID, ...] = (),
    document: Any = None,
    meanwhile: Callable[[], None] | None = None,
    fail: bool = False,
    snapshots: SnapshotStore | None = None,
) -> CairnMemoryPages:
    """Recall and pages whose store and transactions' store are one tracked
    store, with source S (semantic evidence), L (legacy index) or N
    (neither). W's writes run in the double, or with N as read D begins."""
    store = cast(
        CatalogueStore,
        _ReadHookStore(
            catalogue_store(path), scopes, meanwhile if source == "N" else None
        ),
    )
    memory = CairnMemory(
        store,
        CatalogueTransactions(
            store,
            writer_gate=threading.Lock(),
            clock=lambda: now,
            uuid_factory=support._uuid_seq(_REQUEST_SEED + 0x80000),
        ),
        lambda: now,
        support._uuid_seq(_REQUEST_SEED),
        SecretScreen(),
        _ProbedLegacy(scopes, results, meanwhile, fail) if source == "L" else None,
        semantic_evidence=(
            _ProbedSource(document, scopes, meanwhile, fail) if source == "S" else None
        ),
    )
    return CairnMemoryPages(memory, snapshots or SnapshotStore())


def _ask(
    pages: CairnMemoryPages,
    entry: str,
    query: str,
    *,
    budget: int = 16384,
    limit: int = 20,
) -> _Outcome:
    if entry == "recall":
        return pages._memory.recall(
            _agent_actor(),
            Recall(_SCOPE, query, budget, relevant_only=False),
            correlation_id=_REQUEST_CID,
        )
    return pages.recall_page(
        _agent_actor(),
        RecallPage(_SCOPE, query, relevant_only=False, budget=budget, limit=limit),
        correlation_id=_REQUEST_CID,
    )


def _hits(result: _Outcome) -> list[tuple[UUID, float]]:
    assert isinstance(result, RecallResult | RecallPageResult), result
    facts = [h.memory if isinstance(h, PagedMemoryFact) else h for h in result.hits]
    return [(f.fact.fact_id, f.relevance_score) for f in facts]


def _seed_writer(path: Path) -> None:
    support._insert_principal(path, _WRITER_ID, label="writer")
    support._insert_credential(path, _WRITER_CREDENTIAL_ID, _WRITER_ID)
    _insert_grant(
        path,
        grant_id=_WRITER_GRANT_ID,
        principal_id=_WRITER_ID,
        segments=(),
        # promote too: W withdraws validated facts, which needs it (v2.0.2).
        operations=frozenset(
            {
                GrantOperation.INGEST,
                GrantOperation.INVALIDATE,
                GrantOperation.PROMOTE,
            }
        ),
    )


def _revoke(path: Path, grant: UUID, *, by: UUID = _AGENT_ID) -> None:
    """The fixture's registered revocation statement, on a store of its own,
    recorded as revoked by ``by``: W between the reads, else the fixture's
    usual revoker."""
    with catalogue_store(path).write() as connection:
        connection.execute(_REVOKE_AT_GATE, (str(grant), _REVOKED_AT, str(by), "test"))
        connection.commit()


def _writes(
    path: Path,
    receipts: list[object],
    now: datetime,
    *,
    revoke: UUID | None = None,
    invalidate: UUID | None = None,
    ingest: tuple[str, Classification] | None = None,
) -> Callable[[], None]:
    """W's writes, in this order, each receipt or exception recorded."""

    def act() -> None:
        writer = CairnAuthority(
            catalogue_store(path),
            CatalogueTransactions(
                catalogue_store(path),
                writer_gate=threading.Lock(),
                clock=lambda: now,
                uuid_factory=support._uuid_seq(_WRITER_SEED + 0x80000),
            ),
            clock=lambda: now,
            uuid_factory=support._uuid_seq(_WRITER_SEED),
            exact_evidence_enabled=True,
            screen=SecretScreen(),
        )
        actor = Actor(principal_id=_WRITER_ID, credential_id=_WRITER_CREDENTIAL_ID)
        try:
            if revoke is not None:
                _revoke(path, revoke, by=_WRITER_ID)
                receipts.append(("revoked", revoke))
            if invalidate is not None:
                receipts.append(
                    writer.invalidate(
                        actor,
                        InvalidateFacts((invalidate,), "superseded meanwhile", None),
                        idempotency_key=UUID("99999999-0000-4999-8999-000000000001"),
                        correlation_id=_WRITER_CID,
                    )
                )
            if ingest is not None:
                body, classification = ingest
                receipts.append(
                    writer.ingest(
                        actor,
                        IngestAssertion(
                            scope=_SCOPE,
                            classification=classification,
                            source_type=SourceType.AGENT_CLAIM,
                            facts=(
                                FactDraft(body=body, valid_from=None, valid_to=None),
                            ),
                            requested_trust=TrustClass.CANDIDATE,
                            evidence_payload=None,
                        ),
                        idempotency_key=UUID("99999999-0000-4999-8999-000000000002"),
                        correlation_id=_WRITER_CID,
                    )
                )
        except Exception as error:  # recorded, asserted outside the handler
            receipts.append(error)

    return act


def _events(path: Path, cid: UUID | None = None) -> list[AuditEvent]:
    rows = support._rows(
        path, "SELECT canonical_event FROM audit_events ORDER BY chain_kind, sequence"
    )
    events = [parse_canonical_audit_bytes(bytes(cast(bytes, r[0]))) for r in rows]
    return [e for e in events if cid is None or e.draft.correlation_id == cid]


def _committed_facts(receipts: list[object]) -> tuple[UUID, ...]:
    """The fact ids of the one ingest receipt, asserting it committed."""
    committed = [r for r in receipts if isinstance(r, Committed)]
    assert len(committed) == 1
    return cast(tuple[UUID, ...], committed[0].value.fact_ids)


def _assert_denied(path: Path, result: _Outcome) -> AuditEvent:
    """The T2 denial: ``authorisation_denied``, retry never, and among the
    request's events exactly one, an instance-chain DENY with no grant."""
    assert isinstance(result, Rejected) and not isinstance(result, PageRejected)
    assert failure_envelope(result.failure) == failure_envelope(
        StableFailure(
            FailureCode.AUTHORISATION_DENIED, _DENIED, _REQUEST_CID, RetryClass.NEVER
        )
    )
    (event,) = _events(path, _REQUEST_CID)
    assert event.draft.chain_kind is ChainKind.INSTANCE
    assert event.draft.outcome is Outcome.DENY
    assert event.draft.reason_code == "memory_authorisation_denied"
    assert event.draft.grant_id is None
    return event


_T1_REFUSED_IN_A = ("no-grant", "budget", "screen", "invalid-query")


_T1_BOTH = [
    ("allow", "L"),
    ("allow", "N"),
    ("allow", "S"),
    ("raises", "S"),
    ("raises", "L"),
    *[(case, source) for case in _T1_REFUSED_IN_A for source in ("S", "L")],
    *[("refused-in-d", source) for source in ("S", "L", "N")],
]
_T1_PAGE_ONLY = [
    (case, source)
    for case in ("too-small", "capacity", "cursor")
    for source in ("S", "L", "N")
]


@pytest.mark.parametrize(
    ("entry", "case", "source"),
    [
        *[(entry, *row) for entry in ("recall", "page") for row in _T1_BOTH],
        *[("page", *row) for row in _T1_PAGE_ONLY],
    ],
)
def test_t1_reads_at_the_index_and_at_the_write(
    catalogue: Catalogue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    case: str,
    source: str,
) -> None:
    """T1: read A, then the index with no read open, then read D only if A
    allowed, and every write with none open; never two scopes at once."""
    catalogue.extend([_REVOKE_AT_GATE], _REVOKE_SITE)
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")
    _seed_writer(tmp_path)
    if case == "no-grant":
        _revoke(tmp_path, _DATA_GRANT_ID)
    receipts: list[object] = []
    scopes = Scopes()
    pages = _tracked(
        tmp_path,
        scopes,
        now=GRADED_NOW,
        source=source,
        results=(old, recent),
        document=packet(api, old, recent),
        meanwhile=_writes(
            tmp_path,
            receipts,
            GRADED_NOW,
            revoke=_DATA_GRANT_ID,
            ingest=("orbital note", Classification.INTERNAL),
        )
        if case == "refused-in-d"
        else None,
        fail=case == "raises",
        snapshots=SnapshotStore(per_process=0) if case == "capacity" else None,
    )
    query = {"screen": support._PEM_QUERY, "invalid-query": ""}.get(case, QUERY)
    result = _ask(
        pages,
        entry,
        query,
        budget={"budget": 0, "too-small": 1}.get(case, 16384),
        limit=1 if case in ("capacity", "cursor") else 20,
    )

    refused_in_a = case in _T1_REFUSED_IN_A
    index_asked = source != "N" and not refused_in_a
    assert scopes.at_index == ([0] if index_asked else [])
    assert scopes.opened == (1 if refused_in_a else 2)
    assert scopes.at_write == [0]
    assert scopes.most == 1
    graded = source == "S" and case != "raises"
    ranked = [old, recent] if graded else [recent, old]
    if case in ("allow", "raises"):
        assert [identity for identity, _ in _hits(result)] == ranked
        assert isinstance(result, RecallResult | RecallPageResult)
        assert result.semantic_degraded is (case == "raises")
        # The policy names the active lists: the legacy index's members
        # (no grades) make the vector list active as the staged source's
        # grades do; the suffix is said only for a configured source (S).
        vectors = graded or (source == "L" and case == "allow")
        assert result.policy == (
            _GRADED
            if vectors
            else _fused(
                recall_pipeline.BODY_WORDS,
                relevant_only=False,
                degraded=case == "raises" and source == "S",
            )
        )
    elif case == "cursor":
        assert [identity for identity, _ in _hits(result)] == ranked[:1]
        assert isinstance(result, RecallPageResult) and result.next_cursor is not None
    elif case == "too-small":
        assert isinstance(result, PageRejected)
        assert isinstance(result.detail, PageBudgetTooSmall)
    elif case == "capacity":
        assert isinstance(result, Rejected)
        assert result.failure.code is FailureCode.DEPENDENCY_UNAVAILABLE
    elif case == "refused-in-d":
        _assert_denied(tmp_path, result)
        assert receipts[0] == ("revoked", _DATA_GRANT_ID)
        assert len(receipts) == 2 and isinstance(receipts[1], Committed)
    else:
        assert isinstance(result, Rejected)
        assert (
            result.failure.code
            is {
                "no-grant": FailureCode.AUTHORISATION_DENIED,
                "budget": FailureCode.INVALID_REQUEST,
                "screen": FailureCode.SECRET_REJECTED,
                "invalid-query": FailureCode.INVALID_REQUEST,
            }[case]
        )
    if case != "refused-in-d":
        assert receipts == []


@pytest.mark.parametrize("source", ["S", "L", "N"])
def test_t1_suggest_reads_at_the_index_and_at_the_writes(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """T1, suggest by observation: its first read, recall's A and D, its
    final read; recall's allow, then suggest's."""
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")
    scopes = Scopes()
    pages = _tracked(
        tmp_path,
        scopes,
        now=GRADED_NOW,
        source=source,
        results=(old, recent),
        document=packet(api, old, recent),
    )
    result = pages._memory.suggest(
        _agent_actor(), Suggest(_SCOPE, observation=QUERY), correlation_id=_REQUEST_CID
    )
    assert isinstance(result, SuggestionResult)
    assert scopes.opened == 4
    assert scopes.at_index == ([] if source == "N" else [0])
    assert scopes.at_write == [0, 0]
    assert scopes.most == 1


@pytest.mark.parametrize("budget", [1, 16384], ids=["omitted", "selected"])
def test_suggest_rechecks_predecessors_on_the_earlier_copy_of_a_recalled_fact(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget: int
) -> None:
    catalogue.extend([_REVOKE_AT_GATE], _REVOKE_SITE)
    support._seed_catalogue(tmp_path)
    support._seed_agent(tmp_path, segments=(), read_clearance=Classification.INTERNAL)
    first, second, target = _ingest_facts(
        tmp_path,
        bodies=("quartz first", "quartz second", "quartz current"),
        requested_trust=TrustClass.CANDIDATE,
    )
    (restricted,) = _ingest_facts(
        tmp_path,
        bodies=("quartz restricted",),
        classification=Classification.RESTRICTED,
        requested_trust=TrustClass.CANDIDATE,
    )
    assert isinstance(
        _authority(tmp_path).invalidate(
            _agent_actor(),
            InvalidateFacts((restricted,), "superseded", target),
            idempotency_key=uuid4(),
            correlation_id=_CORRELATION_ID,
        ),
        Committed,
    )
    reader = _memory(tmp_path, now=_AT)
    recall = reader.recall
    buffered: list[tuple[UUID, ...]] = []

    def temporarily_broader(*args: Any, **kwargs: Any) -> RecallResult | Rejected:
        first_recall = not buffered
        if first_recall:
            _insert_grant(
                tmp_path,
                grant_id=_SECOND_GRANT_ID,
                segments=(),
                operations=frozenset({GrantOperation.RETRIEVE}),
            )
        result = recall(*args, **kwargs)
        if first_recall:
            _revoke(tmp_path, _SECOND_GRANT_ID)
        assert isinstance(result, RecallResult)
        (copy,) = [hit for hit in result.hits if hit.fact.fact_id == target]
        buffered.append(copy.supersedes)
        return result

    monkeypatch.setattr(reader, "recall", temporarily_broader)
    cid = uuid4()
    refused = reader.suggest(
        _agent_actor(),
        Suggest(_SCOPE, fact_ids=(first, second), budget=budget),
        correlation_id=cid,
    )
    assert buffered == [(restricted,), ()]
    assert isinstance(refused, Rejected)
    assert refused.failure.code is FailureCode.AUTHORISATION_DENIED
    assert str(restricted) not in str(refused)
    drafts = [event.draft for event in _events(tmp_path, cid)]
    assert sum(draft.action_code == "memory-recall" for draft in drafts) == 2
    assert sum(draft.action_code == "memory-history" for draft in drafts) == 2
    assert all(not draft.referenced_fact_ids for draft in drafts)


@pytest.mark.parametrize("entry", ["recall", "history"])
def test_suggest_rechecks_predecessors_when_nested_budget_omits_the_fact(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    catalogue.extend([_REVOKE_AT_GATE], _REVOKE_SITE)
    support._seed_catalogue(tmp_path)
    support._seed_agent(tmp_path, segments=(), read_clearance=Classification.INTERNAL)
    reader = _memory(tmp_path, now=_AT)
    actor = _agent_actor()
    sample = "sampleword"
    _ingest_facts(tmp_path, bodies=(sample,), requested_trust=TrustClass.CANDIDATE)
    calibration = reader.recall(
        actor, Recall(_SCOPE, sample), correlation_id=_CORRELATION_ID
    )
    assert isinstance(calibration, RecallResult)
    overhead = calibration.budget_consumed - len(sample)
    query = "quartz"
    # The wrapper and predecessor UUID cost more than the 16 spare bytes.
    body = query + " " + "w" * (READ_BYTES - overhead - len(query) - 1 - 16)
    (target,) = _ingest_facts(
        tmp_path, bodies=(body,), requested_trust=TrustClass.CANDIDATE
    )
    (restricted,) = _ingest_facts(
        tmp_path,
        bodies=("obsolete " + "g" * 8100,),
        classification=Classification.RESTRICTED,
        requested_trust=TrustClass.CANDIDATE,
    )
    assert isinstance(
        _authority(tmp_path).invalidate(
            actor,
            InvalidateFacts((restricted,), "superseded", target),
            idempotency_key=uuid4(),
            correlation_id=_CORRELATION_ID,
        ),
        Committed,
    )
    if entry == "recall":
        recalled = reader.recall(
            actor, Recall(_SCOPE, query, READ_BYTES), correlation_id=_CORRELATION_ID
        )
        assert isinstance(recalled, RecallResult)
        assert [hit.fact.fact_id for hit in recalled.hits] == [target]
        suggest = Suggest(_SCOPE, observation=query)
    else:
        history = reader.history(
            actor,
            memory.History(_SCOPE, target, READ_BYTES),
            correlation_id=_CORRELATION_ID,
        )
        assert isinstance(history, memory.MemoryHistory)
        assert [hit.fact.fact_id for hit in history.facts] == [target]
        suggest = Suggest(_SCOPE, fact_ids=(target,))

    nested = getattr(reader, entry)

    def temporarily_broader(
        *args: Any, **kwargs: Any
    ) -> RecallResult | memory.MemoryHistory:
        _insert_grant(
            tmp_path,
            grant_id=_SECOND_GRANT_ID,
            segments=(),
            operations=frozenset({GrantOperation.RETRIEVE}),
        )
        result = nested(*args, **kwargs)
        _revoke(tmp_path, _SECOND_GRANT_ID)
        assert isinstance(result, RecallResult | memory.MemoryHistory)
        assert not (result.hits if isinstance(result, RecallResult) else result.facts)
        assert result.budget_exhausted
        return result

    monkeypatch.setattr(reader, entry, temporarily_broader)
    refused = reader.suggest(actor, suggest, correlation_id=uuid4())
    assert isinstance(refused, Rejected)
    assert refused.failure.code is FailureCode.AUTHORISATION_DENIED
    assert str(restricted) not in str(refused)


@pytest.mark.parametrize("entry", ["recall", "page", "continue", "history", "suggest"])
def test_read_audit_separates_emitted_predecessor_ids_from_fact_bodies(
    catalogue: Catalogue, tmp_path: Path, entry: str
) -> None:
    support._seed_catalogue(tmp_path)
    support._seed_agent(tmp_path, segments=(), read_clearance=Classification.INTERNAL)

    def ingest(
        body: str, classification: Classification = Classification.INTERNAL
    ) -> UUID:
        (identity,) = _ingest_facts(
            tmp_path,
            bodies=(body,),
            classification=classification,
            requested_trust=TrustClass.CANDIDATE,
        )
        return identity

    query = "quartz cedar"
    small, large = ingest(query), ingest("quartz " + "q" * 1600)
    visible, omitted = ingest("old " + "r" * 1600), ingest("old other")
    hidden = ingest("old secret design", Classification.RESTRICTED)
    for old, replacement in ((visible, small), (hidden, small), (omitted, large)):
        assert isinstance(
            _authority(tmp_path).invalidate(
                _agent_actor(),
                InvalidateFacts((old,), "superseded", replacement),
                idempotency_key=uuid4(),
                correlation_id=_CORRELATION_ID,
            ),
            Committed,
        )
    actor = _agent_actor()
    reader = _memory(tmp_path, now=_AT)
    pages = CairnMemoryPages(reader, SnapshotStore())
    cid = uuid4()
    if entry == "recall":
        recall = reader.recall(actor, Recall(_SCOPE, query, 1024), correlation_id=cid)
        assert isinstance(recall, RecallResult) and recall.budget_exhausted
        disclosed = recall.hits
    elif entry in ("page", "continue"):
        page = pages.recall_page(
            actor, RecallPage(_SCOPE, query, budget=1024), correlation_id=cid
        )
        assert isinstance(page, RecallPageResult) and page.next_cursor is not None
        if entry == "continue":
            page = pages.recall_continue(
                actor,
                RecallContinue(_SCOPE, page.next_cursor, 4096),
                correlation_id=cid,
            )
            assert isinstance(page, RecallPageResult)
        disclosed = tuple(hit.memory for hit in page.hits)
    elif entry == "history":
        history = reader.history(
            actor, memory.History(_SCOPE, small, 1024), correlation_id=cid
        )
        assert isinstance(history, memory.MemoryHistory) and history.budget_exhausted
        disclosed = history.facts
    else:
        suggestion = reader.suggest(
            actor, Suggest(_SCOPE, observation=query, budget=1024), correlation_id=cid
        )
        assert isinstance(suggestion, SuggestionResult) and suggestion.budget_exhausted
        disclosed = tuple(fact for item in suggestion.items for fact in item.facts)

    expected_body, expected_reference = (
        (large, omitted) if entry == "continue" else (small, visible)
    )
    assert [(hit.fact.fact_id, hit.supersedes) for hit in disclosed] == [
        (expected_body, (expected_reference,))
    ]
    event = _last_realm_event(tmp_path).draft
    assert event.correlation_id == cid
    assert event.action_code == "memory-" + (
        "recall-page" if entry in ("page", "continue") else entry
    )
    assert event.affected_fact_ids == (expected_body,)
    assert event.referenced_fact_ids == (expected_reference,)
    if entry == "suggest":
        (nested,) = [
            candidate.draft
            for candidate in _events(tmp_path, cid)
            if candidate.draft.action_code == "memory-recall"
        ]
        assert nested.referenced_fact_ids == ()
    _verify(catalogue, tmp_path)


def _t2_run(
    path: Path,
    entry: str,
    source: str,
    *,
    revoke: bool,
    ingest: bool,
    before: bool = False,
) -> tuple[_Outcome, UUID, list[object], int, SnapshotStore]:
    """T2's fixture and request: one covering grant G, F1 matching the
    query; W's writes between the reads (or G revoked before, for the
    ungranted caller's refusal in A). Gives the outcome, F1, W's receipts,
    the audit events the request and W appended, and the snapshot store."""
    path.mkdir()
    _seed(path)
    _seed_writer(path)
    (f1,) = _ingest_facts(path, bodies=("quartz alpha",))
    if before:
        _revoke(path, _DATA_GRANT_ID)
    receipts: list[object] = []
    snapshots = SnapshotStore()
    events = len(_events(path))
    pages = _tracked(
        path,
        Scopes(),
        now=_AT,
        source=source,
        results=(f1,),
        meanwhile=_writes(
            path,
            receipts,
            _AT,
            revoke=_DATA_GRANT_ID if revoke else None,
            ingest=("quartz beta", Classification.INTERNAL) if ingest else None,
        ),
        snapshots=snapshots,
    )
    result = _ask(pages, entry, "quartz")
    return result, f1, receipts, len(_events(path)) - events, snapshots


@pytest.mark.parametrize("entry", ["recall", "page"])
@pytest.mark.parametrize("source", ["L", "N"])
def test_t2_revocation_and_ingest_between_the_reads_are_refused(
    catalogue: Catalogue, tmp_path: Path, entry: str, source: str
) -> None:
    """T2: G is revoked, then W ingests a matching F2 recorded at
    now, after admission and before disclosure. D refuses as an ungranted
    caller is refused in A, byte for byte. With L the writes run in the
    index call; with N, as the second read is entered."""
    catalogue.extend([_REVOKE_AT_GATE], _REVOKE_SITE)
    both, _, receipts, appended, snapshots = _t2_run(
        tmp_path / "both", entry, source, revoke=True, ingest=True
    )
    reference, _, unused, _, _ = _t2_run(
        tmp_path / "reference", entry, source, revoke=False, ingest=False, before=True
    )
    assert unused == []
    denial = _assert_denied(tmp_path / "both", both)
    expected = _assert_denied(tmp_path / "reference", reference)
    assert isinstance(both, Rejected) and isinstance(reference, Rejected)
    assert failure_envelope(both.failure).model_dump_json() == (
        failure_envelope(reference.failure).model_dump_json()
    )
    assert (denial.draft, denial.recorded_at) == (expected.draft, expected.recorded_at)
    assert receipts[0] == ("revoked", _DATA_GRANT_ID)
    assert len(receipts) == 2
    _committed_facts(receipts)
    (written,) = _events(tmp_path / "both", _WRITER_CID)
    assert (written.draft.outcome, written.draft.reason_code) == (
        Outcome.ALLOW,
        "assertion_ingested",
    )
    # The request's DENY and W's ALLOW: the fixture revocation appends none.
    assert appended == 2
    assert snapshots.usage() == (0, 0)

    # Controls. The ingest alone: D is fresh, so it discloses F2 beside F1
    # (a read held across the index would show F1 alone).
    allowed, f1, receipts, appended, _ = _t2_run(
        tmp_path / "ingest", entry, source, revoke=False, ingest=True
    )
    assert len(receipts) == 1
    (f2,) = _committed_facts(receipts)
    # The index's membership bonus puts F1 first with L; recency, F2 with N.
    expected_hits = [f1, f2] if source == "L" else [f2, f1]
    assert [identity for identity, _ in _hits(allowed)] == expected_hits
    (event,) = _events(tmp_path / "ingest", _REQUEST_CID)
    assert (event.draft.outcome, event.draft.grant_id) == (
        Outcome.ALLOW,
        _DATA_GRANT_ID,
    )
    assert event.draft.affected_fact_ids == tuple(sorted((f1, f2), key=str))
    assert appended == 2
    # The revocation alone: the same denial.
    revoked, _, receipts, appended, _ = _t2_run(
        tmp_path / "revoke", entry, source, revoke=True, ingest=False
    )
    assert receipts == [("revoked", _DATA_GRANT_ID)]
    assert isinstance(revoked, Rejected)
    assert failure_envelope(revoked.failure) == failure_envelope(reference.failure)
    denial = _assert_denied(tmp_path / "revoke", revoked)
    assert (denial.draft, denial.recorded_at) == (expected.draft, expected.recorded_at)
    assert appended == 1


@pytest.mark.parametrize("entry", ["recall", "page"])
@pytest.mark.parametrize("variant", ["clearance", "narrowed"])
def test_t3_clearance_lowered_or_scope_narrowed_between_the_reads(
    catalogue: Catalogue, tmp_path: Path, entry: str, variant: str
) -> None:
    """T3: G1 (restricted) is revoked in the index call while G2 (internal)
    still covers the scope, and W ingests a restricted F3. D's ceiling and
    grant govern: neither R0 nor F3 is disclosed and the allow names G2. A
    first page of one over two visible facts publishes a cursor bound to
    internal's ceiling. Narrowed: G2 covers only a sibling, so D refuses."""
    catalogue.extend([_REVOKE_AT_GATE], _REVOKE_SITE)
    support._seed_catalogue(tmp_path)
    support._seed_agent(tmp_path)  # G1: restricted, on the request scope
    _insert_grant(
        tmp_path,
        grant_id=_SECOND_GRANT_ID,
        segments=(
            _SCOPE.segments if variant == "clearance" else (support._SIBLING_JOB,)
        ),
        read_clearance=Classification.INTERNAL,
    )
    _seed_writer(tmp_path)
    (r0,) = _ingest_facts(
        tmp_path, bodies=("quartz secret",), classification=Classification.RESTRICTED
    )
    internal = _ingest_facts(tmp_path, bodies=("quartz one", "quartz two"))
    receipts: list[object] = []
    snapshots = SnapshotStore()
    pages = _tracked(
        tmp_path,
        Scopes(),
        now=_AT,
        source="L",
        results=(r0, *internal),
        meanwhile=_writes(
            tmp_path,
            receipts,
            _AT,
            revoke=_DATA_GRANT_ID,
            ingest=("quartz three", Classification.RESTRICTED),
        ),
        snapshots=snapshots,
    )
    result = _ask(pages, entry, "quartz", limit=1)
    assert receipts[0] == ("revoked", _DATA_GRANT_ID)
    assert len(receipts) == 2
    _committed_facts(receipts)
    if variant == "narrowed":
        _assert_denied(tmp_path, result)
        assert snapshots.usage() == (0, 0)
        return
    expected = sorted(internal, key=str)[: 1 if entry == "page" else 2]
    assert [identity for identity, _ in _hits(result)] == expected
    (event,) = _events(tmp_path, _REQUEST_CID)
    assert (event.draft.outcome, event.draft.grant_id) == (
        Outcome.ALLOW,
        _SECOND_GRANT_ID,
    )
    assert event.draft.affected_fact_ids == tuple(sorted(expected, key=str))
    if entry == "page":
        assert isinstance(result, RecallPageResult) and result.next_cursor is not None
        located = snapshots.resolve(result.next_cursor, _AT)
        assert located is not None
        assert located[0].binding.ceiling == CLEARANCE_ORDER[Classification.INTERNAL]
        # Assembly filters by clearance again, so only the frozen selection
        # shows that selection itself used D's ceiling.
        assert located[0].fact_ids == tuple(sorted(internal, key=str))


class _StagedSource:
    """A staged source that finds nothing, and runs ``meanwhile`` as it
    scores: once the disclosure read's snapshot is open."""

    def __init__(self, meanwhile: Callable[[], None]) -> None:
        self.meanwhile = meanwhile

    def prepare_evidence(
        self,
        query: str,
        limit: int,
        partition_keys: tuple[str, ...],
        *,
        queue: bool = True,
    ) -> object:
        return query, partition_keys

    def scored_evidence(
        self, connection: object, prepared: object, **_: object
    ) -> object:
        self.meanwhile()
        return prepared

    def admitted_evidence(
        self,
        scored: object,
        admitted: frozenset[UUID],
        recorded: Mapping[UUID, datetime] | None = None,
    ) -> SemanticEvidence:
        query, keys = cast(tuple[str, tuple[str, ...]], scored)
        return SemanticEvidence(
            query_sha256(query),
            local_representation_sha256(),
            PG_RECALL_SEARCH_POLICY,
            (),
            tuple(PartitionGrades(key, True, 0, ()) for key in keys),
        )


@pytest.mark.parametrize("change", ["none", "revoked", "narrowed", "lowered", "hidden"])
def test_a_too_small_first_page_tells_no_size_the_recheck_would_exclude(
    catalogue: Catalogue, tmp_path: Path, change: str
) -> None:
    """The first record exceeds the budget while authority changes after the
    disclosure read's snapshot opened. Revoked, or left with a grant beside
    the scope, the caller is refused as an ungranted one is, with no size.
    With a lower clearance the size is that of the first record it may still
    read, or none when there is no such record."""
    catalogue.extend([_REVOKE_AT_GATE], _REVOKE_SITE)
    support._seed_catalogue(tmp_path)
    support._seed_agent(tmp_path)  # restricted, on the request scope
    if change in ("narrowed", "lowered", "hidden"):
        _insert_grant(
            tmp_path,
            grant_id=_SECOND_GRANT_ID,
            segments=(
                (support._SIBLING_JOB,) if change == "narrowed" else _SCOPE.segments
            ),
            read_clearance=Classification.INTERNAL,
        )
    _ingest_facts(
        tmp_path,
        bodies=("quartz vein, the longer record",),
        classification=Classification.RESTRICTED,
    )
    if change != "hidden":
        _ingest_facts(tmp_path, bodies=("quartz",))
    command = RecallPage(_SCOPE, "quartz vein", relevant_only=False, budget=16384)
    before = len(_json(memory_value(_page(tmp_path, command).hits[0])))

    done: list[UUID] = []

    def meanwhile() -> None:
        if change != "none":
            _revoke(tmp_path, _DATA_GRANT_ID)
        done.append(_DATA_GRANT_ID)

    memory = _memory(tmp_path, now=_AT)
    memory._semantic_evidence = cast(Any, _StagedSource(meanwhile))
    snapshots = SnapshotStore()
    result = CairnMemoryPages(memory, snapshots).recall_page(
        _agent_actor(), replace(command, budget=1), correlation_id=_REQUEST_CID
    )

    assert len(done) == 1
    assert snapshots.usage() == (0, 0)
    if change in ("revoked", "narrowed"):
        _assert_denied(tmp_path, result)
        return
    (event,) = _events(tmp_path, _REQUEST_CID)
    if change == "hidden":
        assert isinstance(result, RecallPageResult) and result.hits == ()
        assert not result.budget_exhausted and not result.facts_remaining
        assert event.draft.outcome is Outcome.ALLOW
        return
    assert isinstance(result, PageRejected)
    if change == "none":
        assert result.detail == PageBudgetTooSmall(before)
    else:
        # The size a request made wholly after the change is told.
        after = len(_json(memory_value(_page(tmp_path, command).hits[0])))
        assert result.detail == PageBudgetTooSmall(after) and after != before
    assert event.draft.reason_code == "page_budget_too_small"


@pytest.mark.parametrize("entry", ["recall", "page"])
def test_t4_facts_invalidated_or_added_between_the_reads_with_valid_evidence(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """T4: valid evidence grades F1 and F5. Between the reads W invalidates
    F1 at now and ingests F4, which matches the query lexically and is in
    neither the evidence's membership nor its grades. D drops F1 without an
    evidence error, and F4 ranks by its lexical overlap alone. A first page
    of one publishes its selection: page assembly admits each fact again,
    so only the frozen snapshot shows that selection itself dropped F1."""
    api = required_module("cairn.projection.semantic_evidence")
    f1, f5, _ = seed_state(tmp_path, monkeypatch, "unknown")
    _seed_writer(tmp_path)
    receipts: list[object] = []
    snapshots = SnapshotStore()
    body = "orbital instrument log"
    assert lexical.overlap(body, QUERY) == 2
    pages = _tracked(
        tmp_path,
        Scopes(),
        now=GRADED_NOW,
        source="S",
        document=packet(api, f1, f5),
        meanwhile=_writes(
            tmp_path,
            receipts,
            GRADED_NOW,
            invalidate=f1,
            ingest=(body, Classification.INTERNAL),
        ),
        snapshots=snapshots,
    )
    result = _ask(pages, entry, QUERY, limit=1)
    assert [type(r) for r in receipts] == [Committed, Committed]
    (f4,) = _committed_facts(receipts[1:])
    assert isinstance(result, RecallResult | RecallPageResult)
    assert result.policy == _GRADED and not result.semantic_degraded
    # Lists: body words (BM25; F4 alone shares the query's two tokens) and
    # body vectors (F5 alone graded). L 2, each first in one list:
    # 10^6 * 61/2 * 1/61 = 500,000 units each; the tie goes to the newer, F4.
    ranked = [(f4, 0.5), (f5, 0.5)]
    assert _hits(result) == (ranked[:1] if entry == "page" else ranked)
    if entry == "page":
        assert isinstance(result, RecallPageResult) and result.next_cursor is not None
        located = snapshots.resolve(result.next_cursor, GRADED_NOW)
        assert located is not None
        assert located[0].fact_ids == (f4, f5)
        assert located[0].scores == (0.5, 0.5)


def test_t5_continuation_after_revocation_is_refused(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """T5: a published cursor continues once; after the only covering
    grant is revoked the next continuation is refused, with no page."""
    catalogue.extend([_REVOKE_AT_GATE], _REVOKE_SITE)
    _seed(tmp_path)
    _deploy_notes(tmp_path, 3)
    store = SnapshotStore()
    first = _page(tmp_path, RecallPage(_SCOPE, "deploy", limit=1), store)
    assert first.next_cursor is not None
    pages = _pages(tmp_path, store)
    second = pages.recall_continue(
        _agent_actor(),
        RecallContinue(_SCOPE, first.next_cursor, limit=1),
        correlation_id=UUID("88888888-0000-4888-8888-000000000003"),
    )
    assert isinstance(second, RecallPageResult) and second.next_cursor is not None
    assert len(second.hits) == 1
    _revoke(tmp_path, _DATA_GRANT_ID)
    refused = pages.recall_continue(
        _agent_actor(),
        RecallContinue(_SCOPE, second.next_cursor, limit=1),
        correlation_id=_REQUEST_CID,
    )
    _assert_denied(tmp_path, refused)


def test_a_damaged_body_is_in_no_page_and_the_selection_says_incomplete(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """One damaged when the first page is built, one after it."""
    _seed(tmp_path)
    facts = [_ingest_facts(tmp_path, bodies=(f"quartz {n}",))[0] for n in range(4)]
    whole = _page(tmp_path, RecallPage(_SCOPE, "quartz"))
    assert set(_ids(whole)) == set(facts) and whole.selection_complete
    _damage_body(catalogue, tmp_path, facts[0])
    for order in Order:
        page = _page(tmp_path, RecallPage(_SCOPE, "quartz", order=order))
        assert set(_ids(page)) == set(facts[1:]) and not page.selection_complete
    store = SnapshotStore()
    first = _page(tmp_path, RecallPage(_SCOPE, "quartz", limit=1), store)
    left = [fact for fact in facts[1:] if fact not in _ids(first)]
    _damage_body(catalogue, tmp_path, left[0])
    assert first.next_cursor is not None
    rest = _pages(tmp_path, store).recall_continue(
        _agent_actor(),
        RecallContinue(_SCOPE, first.next_cursor),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(rest, RecallPageResult)
    assert _ids(rest) == left[1:] and not rest.selection_complete


def test_a_continuation_that_passes_a_newly_damaged_body_says_incomplete(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """The selection was complete when its first page was built. A page that
    ends before the damaged fact has left nothing out, and does not say so."""
    _seed(tmp_path)
    for n in range(4):
        _ingest_facts(tmp_path, bodies=(f"quartz {n}",))
    whole = _ids(_page(tmp_path, RecallPage(_SCOPE, "quartz")))
    store = SnapshotStore()
    page = _page(tmp_path, RecallPage(_SCOPE, "quartz", limit=1), store)
    assert page.selection_complete
    _damage_body(catalogue, tmp_path, whole[3])
    pages, logger = _pages(tmp_path, store), Mock()
    pages._memory._logger = logger
    for identity, complete in ((whole[1], True), (whole[2], False)):
        assert page.next_cursor is not None and not logger.emit.called
        turned = pages.recall_continue(
            _agent_actor(),
            RecallContinue(_SCOPE, page.next_cursor, limit=1),
            correlation_id=_CORRELATION_ID,
        )
        assert isinstance(turned, RecallPageResult)
        assert _ids(turned) == [identity] and turned.selection_complete is complete
        page = turned
    assert page.next_cursor is None
    assert [call.args for call in logger.emit.call_args_list] == [
        (LogEvent.FACT_BODY_UNREADABLE,)
    ]


# --- the author filter, for recall and recall-page alike -------------------


def _rows_of_writer(path: Path) -> list[UUID]:
    """The live facts the writer asserted itself."""
    return [
        UUID(cast(str, row[0]))
        for row in support._rows(
            path,
            "SELECT f.fact_id FROM facts f JOIN assertions a "
            "ON a.assertion_id = f.assertion_id "
            f"WHERE a.principal_id = '{_WRITER_ID}'",
        )
    ]


def _invalidate_now(path: Path, fact: UUID) -> None:
    support._invalidate_fact(path, fact, now=_NOW)


def _note(
    path: Path,
    body: str,
    *,
    by_writer: bool = False,
    classification: Classification = Classification.INTERNAL,
    now: datetime = _NOW,
) -> UUID:
    actor = (
        Actor(principal_id=_WRITER_ID, credential_id=_WRITER_CREDENTIAL_ID)
        if by_writer
        else _agent_actor()
    )
    outcome = _authority(path, now=now).ingest(
        actor,
        IngestAssertion(
            scope=_SCOPE,
            classification=classification,
            source_type=SourceType.AGENT_CLAIM,
            facts=(FactDraft(body=body, valid_from=None, valid_to=None),),
            requested_trust=TrustClass.CANDIDATE,
            evidence_payload=None,
        ),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(outcome, Committed)
    return outcome.value.fact_ids[0]


def _promoted(
    path: Path, origin: UUID, evidence: UUID, target: Scope | None = None
) -> UUID:
    outcome = _authority(path).promote(
        _agent_actor(),
        PromoteFacts(
            (origin,),
            evidence,
            target or Scope(_SCOPE.realm, ()),
            Classification.INTERNAL,
            "published",
        ),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(outcome, Committed)
    return outcome.value.promotions[0][1]


def _by(path: Path, query: str, *authors: UUID, **options: Any) -> RecallResult:
    result = _memory(path, now=_AT).recall(
        _agent_actor(),
        Recall(_SCOPE, query, source_principals=frozenset(authors), **options),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, RecallResult)
    return result


def _hit_ids(result: RecallResult) -> list[UUID]:
    return [hit.fact.fact_id for hit in result.hits]


@pytest.mark.parametrize("relevant_only", [True, False])
def test_an_authors_facts_are_found_by_id_though_no_body_names_the_author(
    catalogue: Catalogue, tmp_path: Path, relevant_only: bool
) -> None:
    _seed(tmp_path)
    _seed_writer(tmp_path)
    own = _note(tmp_path, "quartz oven feedback on the third firing")
    theirs = _note(tmp_path, "quartz kiln feedback on the glaze", by_writer=True)
    evidence = _ingest_with_evidence(tmp_path, bodies=("a firing record",))[1]
    # A promoted fact keeps the author of the assertion it came from.
    promoted = _promoted(
        tmp_path, _note(tmp_path, "quartz tile feedback", by_writer=True), evidence
    )
    wanted = {theirs, promoted}

    def answers(*authors: UUID) -> list[set[UUID]]:
        page = _page(
            tmp_path,
            RecallPage(
                _SCOPE,
                "quartz feedback",
                relevant_only=relevant_only,
                source_principals=frozenset(authors),
            ),
        )
        found = _by(tmp_path, "quartz feedback", *authors, relevant_only=relevant_only)
        for hit in (*found.hits, *(paged.memory for paged in page.hits)):
            assert not authors or hit.source_principal_id in authors
        assert found.omitted.not_returned == 0
        return [set(_hit_ids(found)), set(_ids(page))]

    for found in answers(_WRITER_ID):
        assert wanted <= found and own not in found
    for found in answers(_AGENT_ID):
        assert own in found and not wanted & found
    assert answers(_AGENT_ID, _WRITER_ID) == answers()
    assert all(wanted | {own} <= found for found in answers())


def test_an_unknown_a_silent_and_a_hidden_author_give_one_answer(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """The same result, warnings and counts, the same audit record but for
    its identity and place in the chain, the same log and the same reads."""
    _seed(tmp_path)
    _seed_writer(tmp_path)
    _seed_outsider(tmp_path)
    evidence = _ingest_with_evidence(
        tmp_path, bodies=("sealed",), classification=Classification.RESTRICTED
    )[1]
    # The writer's facts are readable, but the caller may not see that they
    # are the writer's: the promotion rests on restricted evidence.
    hidden, broken = (
        _promoted(tmp_path, _note(tmp_path, body, by_writer=True), evidence)
        for body in ("quartz glaze", "quartz damage")
    )
    for origin in _rows_of_writer(tmp_path):
        _invalidate_now(tmp_path, origin)
    # A readable fact whose own assertion is above the caller's clearance.
    veiled = _note(tmp_path, "quartz veil", by_writer=True)
    # The outsider wrote only what the caller may not read.
    silent = _note(tmp_path, "quartz secret", classification=Classification.RESTRICTED)
    with catalogue.tamper(str(catalogue.name_of(tmp_path)), "data") as connection:
        connection.execute(
            "UPDATE assertions SET principal_id = ? WHERE assertion_id = "
            "(SELECT assertion_id FROM facts WHERE fact_id = ?)",
            (str(_OUTSIDER_ID), str(silent)),
        )
        connection.execute(
            "UPDATE assertions SET classification = 'restricted' "
            "WHERE assertion_id = "
            "(SELECT assertion_id FROM facts WHERE fact_id = ?)",
            (str(veiled),),
        )
    _damage_body(catalogue, tmp_path, broken)
    _downgrade_clearance(tmp_path)

    # Without the filter the caller sees the facts, no author and the damage.
    plain = _by(tmp_path, "quartz")
    assert {h.fact.fact_id: h.source_principal_id for h in plain.hits} == {
        hidden: None,
        veiled: None,
    }
    assert plain.omitted.unreadable == 1

    def observed(author: UUID) -> list[Any]:
        memory_, logger = _memory(tmp_path, now=_AT), Mock()
        memory_._logger = logger
        pages, cid = CairnMemoryPages(memory_, SnapshotStore()), uuid4()
        seen: list[Any] = []
        with catalogue_scan.recording(tmp_path) as sent:
            for relevant_only in (True, False):
                for intent in (None, "history", "lookup"):
                    for budget in (1, 16384):
                        seen.append(
                            memory_.recall(
                                _agent_actor(),
                                Recall(
                                    _SCOPE,
                                    "quartz",
                                    budget,
                                    relevant_only=relevant_only,
                                    intent=intent,
                                    source_principals=frozenset({author}),
                                ),
                                correlation_id=cid,
                            )
                        )
                seen.append(
                    pages.recall_page(
                        _agent_actor(),
                        RecallPage(
                            _SCOPE,
                            "quartz",
                            relevant_only=relevant_only,
                            source_principals=frozenset({author}),
                        ),
                        correlation_id=cid,
                    )
                )
        assert all(
            isinstance(found, (RecallResult, RecallPageResult)) and not found.hits
            for found in seen
        )
        events = [
            replace(
                event,
                event_id=_CORRELATION_ID,
                draft=replace(event.draft, correlation_id=_CORRELATION_ID),
                sequence=2,
                previous_hash=bytes(32),
            )
            for event in _events(tmp_path, cid)
        ]
        assert len(events) == len(seen)
        reads = [sql for sql, _ in sent.statements if sql.startswith("SELECT")]
        # Nor is the list sent to the database: a bound identity would show in
        # its logs, and could let its work differ.
        assert all(str(author) not in map(str, bound) for _, bound in sent.statements)
        assert not logger.emit.called and reads
        return [seen, events, reads]

    unknown = observed(uuid4())
    assert observed(_OUTSIDER_ID) == unknown
    assert observed(_WRITER_ID) == unknown


def test_a_long_promotion_chain_is_read_once_however_many_facts_share_it(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path)
    _seed_writer(tmp_path)
    evidence = _ingest_with_evidence(tmp_path, bodies=("a firing record",))[1]
    origin = _note(tmp_path, "quartz glaze", by_writer=True)
    chain = [_promoted(tmp_path, origin, evidence, _SCOPE)]
    for _ in range(7):
        chain.append(_promoted(tmp_path, chain[-1], evidence, _SCOPE))
    read: list[UUID] = []

    def counted(fetch: Any, ids: tuple[UUID, ...]) -> Any:
        read.extend(ids)
        return _load_facts(fetch, ids)

    monkeypatch.setattr(source_time, "_load_facts", counted)
    # The origin is a candidate, so with this filter it is not among the facts.
    for trust, unread in ((frozenset({TrustClass.VALIDATED}), [origin]), ((), [])):
        for author, found in ((_WRITER_ID, True), (_AGENT_ID, False)):
            read.clear()
            with catalogue_scan.recording(tmp_path) as sent:
                hits = _by(
                    tmp_path,
                    "quartz",
                    author,
                    trust_filters=frozenset(trust),
                    budget=65536,
                ).hits
            assert bool(hits) is found
            assert read == unread
            proofs = "SELECT evidence_id, realm_id, scope_segments, classification"
            assert sum(sql.startswith(proofs) for sql, _ in sent.statements) == 1


def test_unreadable_counts_only_the_listed_authors_damage(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _seed_writer(tmp_path)
    kept = _note(tmp_path, "quartz glaze", by_writer=True)
    damaged = [_note(tmp_path, f"quartz damage {n}", by_writer=n > 0) for n in range(3)]
    _damage_body(catalogue, tmp_path, *damaged)
    for authors, count in (
        ((_AGENT_ID,), 1),
        ((_WRITER_ID,), 2),
        ((_AGENT_ID, _WRITER_ID), 3),
        ((), 3),
        ((uuid4(),), 0),
    ):
        found = _by(tmp_path, "quartz", *authors)
        assert found.omitted.unreadable == count
        assert found.omitted.not_returned == 0
        page = _page(
            tmp_path,
            RecallPage(_SCOPE, "quartz", source_principals=frozenset(authors)),
        )
        assert page.selection_complete is (count == 0)
        expected = [kept] if _WRITER_ID in authors or not authors else []
        assert _hit_ids(found) == _ids(page) == expected


def test_other_authors_facts_take_no_byte_budget_and_no_count(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _seed_writer(tmp_path)
    wanted = _note(tmp_path, "one note that says quartz once", by_writer=True)
    alone = _by(tmp_path, "quartz", _WRITER_ID)
    for n in range(8):
        _note(tmp_path, f"quartz {n}", now=_AT)
    budget = alone.budget_consumed
    assert wanted not in _hit_ids(_by(tmp_path, "quartz", budget=budget))
    crowded = _by(tmp_path, "quartz", _WRITER_ID, budget=budget)
    assert crowded == alone and _hit_ids(crowded) == [wanted]


def test_every_page_keeps_the_author_filter_of_the_first(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _seed_writer(tmp_path)
    notes = [
        _note(
            tmp_path,
            f"deploy note {n}",
            by_writer=n % 2 == 0,
            now=_NOW + timedelta(minutes=n),
        )
        for n in range(10)
    ]
    store = SnapshotStore()
    page = _page(
        tmp_path,
        RecallPage(
            _SCOPE,
            "deploy",
            Order.OLDEST,
            TimeBasis.RECORDED,
            limit=2,
            source_principals=frozenset({_WRITER_ID}),
        ),
        store,
    )
    seen = _ids(page)
    while page.next_cursor is not None:
        located = store.resolve(page.next_cursor, _AT)
        assert located is not None
        assert located[0].binding.source_principals == {_WRITER_ID}
        turned = _continue(tmp_path, store, page.next_cursor, limit=2)
        assert isinstance(turned, RecallPageResult)
        page = turned
        seen += _ids(page)
    assert seen == notes[::2] and not page.facts_remaining


def test_a_later_page_drops_a_fact_whose_author_became_hidden(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Listed under a filter, it would name the author its record withholds."""
    _seed(tmp_path)
    _seed_writer(tmp_path)
    evidence = _ingest_with_evidence(
        tmp_path, bodies=("sealed",), classification=Classification.RESTRICTED
    )[1]
    origin = _note(tmp_path, "deploy deploy deploy", by_writer=True)
    promoted = _promoted(tmp_path, origin, evidence)
    _invalidate_now(tmp_path, origin)
    first = _note(tmp_path, "deploy", by_writer=True, now=_AT)
    for authors, expected in (((_WRITER_ID,), []), ((), [promoted])):
        store = SnapshotStore()
        page = _page(
            tmp_path,
            RecallPage(
                _SCOPE,
                "deploy",
                Order.NEWEST,
                TimeBasis.RECORDED,
                limit=1,
                source_principals=frozenset(authors),
            ),
            store,
        )
        assert _ids(page) == [first] and page.facts_remaining
        if authors:
            _downgrade_clearance(tmp_path)
            assert page.next_cursor is not None
            turned = _continue(tmp_path, store, page.next_cursor)
            assert isinstance(turned, RecallPageResult)
            assert _ids(turned) == expected
    # Without the filter the fact is still listed, its author withheld.
    (listed,) = (h for h in _by(tmp_path, "deploy").hits if h.fact.fact_id == promoted)
    assert listed.source_principal_id is None


@pytest.mark.parametrize(
    "authors",
    [
        [_AGENT_ID],
        frozenset({str(_AGENT_ID)}),
        frozenset(UUID(int=n) for n in range(MAX_SOURCE_PRINCIPALS + 1)),
    ],
)
def test_the_authority_refuses_an_ill_formed_author_filter(
    catalogue: Catalogue, tmp_path: Path, authors: Any
) -> None:
    _seed(tmp_path)
    for result in (
        _memory(tmp_path).recall(
            _agent_actor(),
            Recall(_SCOPE, "quartz", source_principals=authors),
            correlation_id=_CORRELATION_ID,
        ),
        _pages(tmp_path).recall_page(
            _agent_actor(),
            RecallPage(_SCOPE, "quartz", source_principals=authors),
            correlation_id=_CORRELATION_ID,
        ),
    ):
        assert isinstance(result, Rejected)
        assert result.failure.code is FailureCode.INVALID_REQUEST
        assert _last_realm_event(tmp_path).draft.reason_code == "invalid_query"


def test_history_folding_and_lookup_see_only_the_listed_authors_facts(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _seed_writer(tmp_path)
    old = _note(tmp_path, "the quartz oven ran at 400 degrees", by_writer=True)
    new = _note(tmp_path, "the quartz oven runs at 450 degrees")
    outcome = _authority(tmp_path).invalidate(
        _agent_actor(),
        InvalidateFacts((old,), "superseded", new),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(outcome, Committed)

    def history(*authors: UUID) -> RecallResult:
        return _by(tmp_path, "quartz oven", *authors, intent="history")

    # A replaced fact is returned after its replacement only if a listed
    # author wrote it too; the replacement still names it in supersedes.
    assert _hit_ids(history()) == [new, old]
    assert _hit_ids(history(_AGENT_ID, _WRITER_ID)) == [new, old]
    assert _hit_ids(history(_AGENT_ID)) == [new]
    assert history(_AGENT_ID).hits[0].supersedes == (old,)
    # Its author is not the replacement's: nothing current is theirs.
    assert history(_WRITER_ID).hits == ()

    twins = {
        by_writer: {
            _note(tmp_path, "kettle 4.7.1 descaled today", by_writer=by_writer)
            for _ in range(2)
        }
        for by_writer in (True, False)
    }
    other = _note(tmp_path, "kettle colour chart", by_writer=True)
    found = _by(tmp_path, "kettle 4.7.1", _WRITER_ID)
    assert found.intent == "lookup"
    (top, second) = _hit_ids(found)
    assert {top, *found.omitted.folded} == twins[True] and second == other
    assert found.omitted.not_returned == 1
    assert found.hits[0].relevance_score >= 0.5 >= found.hits[1].relevance_score
