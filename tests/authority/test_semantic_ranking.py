"""Task 1 graded authority mechanics; no embedding-quality claim.

No numerical half-ties, representation dimensions or provider quality assertions.
The planned local_representation_sha256() supplies the shared recipe identity;
these tests do not independently choose a representation dimension.
Missing seams fail at explicit capability assertions, not collection imports.
"""

import hashlib
import importlib
import importlib.util
import inspect
import itertools
import json
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import FrozenInstanceError, replace
from datetime import timedelta
from functools import partial
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import test_retrieval as support
from support import catalogue_rows, catalogue_scan
from support.catalogue_fixture import Catalogue
from support.store import catalogue_store
from test_memory import _memory

from cairn.authority import recall_pipeline
from cairn.authority.memory import CairnMemory
from cairn.authority.memory_codec import memory_value
from cairn.authority.memory_page_types import (
    PagedMemoryFact,
    PageRejected,
    RecallPage,
    RecallPageResult,
)
from cairn.authority.memory_pages import CairnMemoryPages
from cairn.authority.memory_types import (
    Recall,
    RecallResult,
)
from cairn.authority.recall_snapshots import SnapshotStore
from cairn.catalogue import postgres_store
from cairn.catalogue.audit import Classification, Scope, TrustClass
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import Rejected
from cairn.projection.partition import canonical_partition, canonical_segments_json
from cairn.projection.semantic_evidence import SemanticEvidenceSource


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


# Graded recall without relevant_only.
_GRADED_UNFILTERED = _fused(
    recall_pipeline.BODY_WORDS, recall_pipeline.BODY_VECTORS, relevant_only=False
)
# The legacy index answers members and no grades, so the vector list is
# active even when it names nothing, and body words use BM25.
_LEGACY_INDEX_POLICY = _fused(
    recall_pipeline.BODY_WORDS, recall_pipeline.BODY_VECTORS, relevant_only=True
)

QUERY = "orbital instrument"
OLD_BODY = "quartz calibration baseline"
NEW_BODY = "cupboard maintenance rota"
EXCLUDED_BODY = "private excluded specimen"
NOW = support._NOW + timedelta(days=100)
PARTITION = canonical_partition(
    support._SCOPE.realm, canonical_segments_json(support._SCOPE.segments)
)
PARTITIONS = (canonical_partition(support._SCOPE.realm, "[]"), PARTITION)


def required_module(name: str) -> ModuleType:
    assert importlib.util.find_spec(name) is not None, f"RED Task 1: missing {name}"
    return importlib.import_module(name)


def test_shared_recipe_and_unicode_bindings_have_independent_golden_bytes() -> None:
    api = required_module("cairn.projection.semantic_evidence")
    assert api.local_representation_recipe() == {
        "version": "cairn.fact-local-vector/v5",
        "model": "text-embedding-3-small",
        "dimension": 1024,
        "dimension_truncation": "leading dimensions",
        "encoding": "UTF-8 strict; no normalisation; retain all whitespace",
        "unit_min_bytes": 32,
        "unit_max_bytes": 512,
        "line_boundaries": "CRLF as one delimiter; lone CR; lone LF; boundary after delimiter",
        "sentence_boundaries": ".!?,;: and U+3002 U+FF01 U+FF1F; boundary after punctuation only before whitespace or body end",
        "whitespace": "U+0009..000D U+001C..001F U+0020 U+0085 U+00A0 U+1680 U+2000..200A U+2028 U+2029 U+202F U+205F U+3000",
        "split": "earliest boundary >= start+32 and <= start+512; else greatest scalar boundary <= start+512; body end is boundary; final tail <32 allowed; no overlap",
        "dedup": "per fact exact full UTF-8 text; first occurrence slot order; retain all occurrence spans",
        "max_body_bytes": 65536,
        "max_unit_refs": 2048,
        "max_vectors": 2048,
        "max_embedded_bytes": 65536,
        "base_chunk_bytes": 2048,
        "max_base_chunks": 33,
        "max_total_embedded_bytes": 131072,
        "batch_texts": 32,
        "batch_bytes": 16384,
        "vector": "L2 unit; float32 quantisation",
        "pool": "local distinct units only; legacy bases only, unchanged cairn.fact-vector/v1",
    }
    assert api.SEARCH_POLICY == "cairn.fact-local-search/v5"
    assert (
        api.local_representation_sha256()
        == "8dc6d82b0e86630b9529e1735ea037d9583f55a99384f5558b49b022cabb1229"
    )
    assert (
        api.local_body_fingerprint("e\u0301雪\r\n")
        == "794ffb5b36f68e3bc9ce5c830e71fb2a79d387da46caec705d7f8e08756a4863"
    )
    assert (
        api.query_sha256("雪\r\nx")
        == "9895907f1c0dc7528e362be78e3eb77963ea36df7e7fb2fad91be1821a2e0a60"
    )
    recipe = api.local_representation_recipe()
    recipe.clear()
    assert api.local_representation_sha256() == (
        "8dc6d82b0e86630b9529e1735ea037d9583f55a99384f5558b49b022cabb1229"
    )
    assert api.local_body_fingerprint("é") != api.local_body_fingerprint("e\u0301")


@pytest.mark.parametrize(
    "helper,value",
    [
        ("query_sha256", "\ud800"),
        ("local_body_fingerprint", "\ud800"),
        ("query_sha256", "x" * 8193),
        ("local_body_fingerprint", "x" * 65537),
    ],
    ids=["query-unicode", "body-unicode", "query-overflow", "body-overflow"],
)
def test_shared_binding_rejects_invalid_input_without_echo(
    helper: str, value: str
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    with pytest.raises(api.SemanticEvidenceError) as error:
        getattr(api, helper)(value)
    assert str(error.value) == "semantic_evidence_invalid"


def binding(representation: str, body: str) -> str:
    # Independently reconstruct the existing exact-body binding recipe; no vectors.
    return hashlib.sha256(
        json.dumps(
            {
                "representation": representation,
                "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


class EvidenceSource:
    """Only the external advice is scripted; admission/ranking/catalogue are real."""

    def __init__(self, packet: Any) -> None:
        self.packet = packet
        self.calls = 0

    def search_with_evidence(
        self, query: str, limit: int, partition_keys: tuple[str, ...]
    ) -> Any:
        assert (query, limit, partition_keys) == (QUERY, 256, PARTITIONS)
        self.calls += 1
        return self.packet


def packet(
    api: ModuleType,
    old: UUID,
    recent: UUID,
    excluded: UUID | None = None,
    *,
    stale: bool = False,
) -> Any:
    representation = api.local_representation_sha256()
    grades = [
        api.FactGrade(old, PARTITION, binding(representation, OLD_BODY), 0.8),
        api.FactGrade(recent, PARTITION, binding(representation, NEW_BODY), 0.61),
    ]
    if excluded is not None:
        grades.append(
            api.FactGrade(
                excluded,
                PARTITION,
                binding(
                    representation, "stale private specimen" if stale else EXCLUDED_BODY
                ),
                0.9,
            )
        )
    return api.SemanticEvidence(
        query_sha256=hashlib.sha256(QUERY.replace("\n", " ").encode()).hexdigest(),
        representation_sha256=representation,
        search_policy="cairn.fact-local-search/v5",
        candidate_ids=tuple(grade.fact_id for grade in grades),
        partitions=(
            api.PartitionGrades(PARTITIONS[0], True, 0, ()),
            api.PartitionGrades(PARTITION, True, len(grades), tuple(grades)),
        ),
    )


def graded_memory(path: Path, source: SemanticEvidenceSource) -> CairnMemory:
    assert "semantic_evidence" in inspect.signature(CairnMemory).parameters, (
        "RED Task 1: CairnMemory lacks explicit semantic_evidence injection"
    )
    existing = _memory(path, now=NOW)
    return CairnMemory(
        catalogue_store(path),
        existing._transactions,
        existing._clock,
        existing._uuid_factory,
        existing._screen,
        semantic_evidence=source,
    )


def seed_state(
    path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> tuple[UUID, UUID, UUID | None]:
    # Isolated real catalogues have identical visible IDs/evidence/dates. Reset only
    # the existing test helper's ID generator, scoped to this setup invocation.
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    with monkeypatch.context() as scoped:
        scoped.setattr(support, "_UUID_SEEDS", itertools.count(0x70000000, 0x00100000))
        support._seed_catalogue(path, realms=(support._REALM, support._OTHER_REALM))
        support._seed_agent(path, segments=(), read_clearance=Classification.INTERNAL)
        support._insert_grant(
            path,
            grant_id=UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd"),
            realm_id=support._OTHER_REALM,
            segments=(),
            read_clearance=Classification.INTERNAL,
        )
        old = support._ingest_facts(path, bodies=(OLD_BODY,))[0]
        recent = support._ingest_facts(path, bodies=(NEW_BODY,), now=NOW)[0]
        if state == "unknown":
            return old, recent, None
        scope = (
            Scope(support._OTHER_REALM, support._SCOPE.segments)
            if state == "foreign"
            else support._SCOPE
        )
        excluded = support._ingest_facts(
            path,
            bodies=(EXCLUDED_BODY,),
            scope=scope,
            classification=Classification.RESTRICTED
            if state == "hidden"
            else Classification.INTERNAL,
            valid_from=NOW + timedelta(days=1) if state == "future" else None,
            valid_to=NOW if state == "expired" else None,
        )[0]
        if state == "superseded":
            support._invalidate_fact(path, excluded, now=NOW)
        return old, recent, excluded


@pytest.mark.parametrize("candidate_limit", [None, 1], ids=["all", "one"])
def test_older_higher_grade_beats_newer_distractor_before_candidate_limit(
    catalogue: Catalogue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    candidate_limit: int | None,
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")
    source = EvidenceSource(packet(api, old, recent))
    result = graded_memory(tmp_path, source).recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY, budget=65536, relevant_only=False),
        correlation_id=support._CORRELATION_ID,
        _candidate_limit=candidate_limit,
    )
    assert isinstance(result, RecallResult)
    assert [hit.fact.fact_id for hit in result.hits] == (
        [old, recent] if candidate_limit is None else [old]
    )
    # Lists: body words (no body shares a query token) and body vectors
    # (old 0.8 rank 1, recent 0.61 rank 2). L 2: 10^6 * 61/2 * 1/61 =
    # 500,000 and round(10^6 * 61/2 * 1/62) = 491,935 units.
    assert [hit.relevance_score for hit in result.hits] == (
        [0.5, 0.491935] if candidate_limit is None else [0.5]
    )
    assert result.policy == _GRADED_UNFILTERED and not result.semantic_degraded
    assert source.calls == 1


@pytest.mark.parametrize(
    "stale", [False, True], ids=["matching-binding", "stale-binding"]
)
def test_r1_excluded_catalogue_state_cannot_change_visible_recall(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale: bool
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    original_binding = api.body_fingerprint
    bound_bodies: list[str] = []

    def visible_binding(body: str, representation_sha256: str) -> str:
        bound_bodies.append(body)
        return str(original_binding(body, representation_sha256))

    monkeypatch.setattr(api, "body_fingerprint", visible_binding)
    fixed_packet: Any = None
    excluded_id: UUID | None = None
    expected: RecallResult | None = None
    expected_bytes: bytes | None = None
    for state in ("hidden", "foreign", "superseded", "unknown"):
        old, recent, excluded = seed_state(tmp_path / state, monkeypatch, state)
        if fixed_packet is None:
            assert excluded is not None
            excluded_id = excluded
            fixed_packet = packet(api, old, recent, excluded, stale=stale)
        else:
            assert excluded is None or excluded == excluded_id
        source = EvidenceSource(fixed_packet)  # Exactly the same advisory record.
        result = graded_memory(tmp_path / state, source).recall(
            support._agent_actor(),
            Recall(support._SCOPE, QUERY, budget=65536, relevant_only=False),
            correlation_id=support._CORRELATION_ID,
            _candidate_limit=1,
        )
        assert isinstance(result, RecallResult)
        assert [hit.fact.fact_id for hit in result.hits] == [old]
        # Vector rank 1 of two active lists: 10^6 * 61/2 * 1/61 units.
        assert result.hits[0].relevance_score == 0.5
        assert result.policy == _GRADED_UNFILTERED and not result.semantic_degraded
        assert result.budget_exhausted  # Two eligible visible facts, one slot.
        disclosed = json.dumps(
            memory_value(result),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        assert str(excluded_id).encode() not in disclosed
        assert EXCLUDED_BODY.encode() not in disclosed
        if expected is None:
            expected, expected_bytes = result, disclosed
        assert result == expected  # Includes scores, bodies, byte accounting, flags.
        assert disclosed == expected_bytes
        assert source.calls == 1
        assert bound_bodies
        assert EXCLUDED_BODY not in bound_bodies
        bound_bodies.clear()


def test_correction_during_search_cannot_mix_catalogue_views(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")

    class CorrectingSource(EvidenceSource):
        def search_with_evidence(
            self, query: str, limit: int, partition_keys: tuple[str, ...]
        ) -> Any:
            if not self.calls:
                support._invalidate_fact(tmp_path, old, now=NOW)
            return super().search_with_evidence(query, limit, partition_keys)

    service = graded_memory(tmp_path, CorrectingSource(packet(api, old, recent)))
    first = service.recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY),
        correlation_id=support._CORRELATION_ID,
    )
    second = service.recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY),
        correlation_id=support._CORRELATION_ID,
    )
    # The correction commits during the index call, before the disclosure
    # read, which alone decides what is disclosed (PostgreSQL slice 6,
    # design note 3, decision 8).
    assert isinstance(first, RecallResult) and isinstance(second, RecallResult)
    assert [hit.fact.fact_id for hit in first.hits] == [recent]
    assert [hit.fact.fact_id for hit in second.hits] == [recent]
    assert not first.semantic_degraded and not second.semantic_degraded


class HostileTuple(tuple[Any, ...]):
    def __iter__(self) -> Any:
        pytest.fail("container subclass must be rejected before iteration")

    def __len__(self) -> int:
        pytest.fail("container subclass must be rejected before length")


class HostileIterable:
    def __iter__(self) -> Any:
        pytest.fail("lazy advice must never be materialised")


BAD_ENVELOPES = [
    "query",
    "recipe",
    "policy",
    "candidate-string",
    "candidate-subclass",
    "candidate-lazy",
    "partitions-subclass",
    "partitions-lazy",
    "grades-subclass",
    "grades-lazy",
    "count-bool",
    "count-negative",
    "count-overflow",
    "count-mismatch",
    "coverage",
    "missing-partition",
    "duplicate-partition",
    "extra-partition",
    "partition-length",
    "partition-foreign",
    "partition-type",
    "duplicate-grade",
    "grade-bool",
    "grade-int",
    "grade-nan",
    "grade-infinity",
    "grade-negative",
    "grade-overflow",
    "grade-cutoff",
    "grade-id",
    "grade-partition",
    "fingerprint",
]


def corrupt(document: Any, case: str) -> Any:
    partition = document.partitions[1]
    grade = partition.grades[0]
    if case in {"query", "recipe", "policy"}:
        return replace(
            document,
            **{
                {
                    "query": "query_sha256",
                    "recipe": "representation_sha256",
                    "policy": "search_policy",
                }[case]: "a" * 64
            },
        )
    if case.startswith("candidate-"):
        values = {
            "candidate-string": (str(grade.fact_id),),
            "candidate-subclass": HostileTuple(document.candidate_ids),
            "candidate-lazy": HostileIterable(),
        }
        return replace(document, candidate_ids=values[case])
    if case.startswith("partitions-"):
        return replace(
            document,
            partitions=HostileTuple(document.partitions)
            if case.endswith("subclass")
            else HostileIterable(),
        )
    if case.startswith("grades-"):
        partition = replace(
            partition,
            grades=HostileTuple(partition.grades)
            if case.endswith("subclass")
            else HostileIterable(),
        )
    elif case.startswith("count-"):
        partition = replace(
            partition,
            eligible_count={
                "count-bool": True,
                "count-negative": -1,
                "count-overflow": 2**63,
                "count-mismatch": 1,
            }[case],
        )
    elif case == "coverage":
        partition = replace(partition, coverage_valid=False)
    elif case in {"missing-partition", "duplicate-partition", "extra-partition"}:
        values = {
            "missing-partition": (partition,),
            "duplicate-partition": (partition, partition),
            "extra-partition": document.partitions + (partition,),
        }
        return replace(document, partitions=values[case])
    elif case.startswith("partition-"):
        partition = replace(
            partition,
            partition_key={
                "partition-length": "x" * 100_000,
                "partition-foreign": "other",
                "partition-type": 1,
            }[case],
        )
    elif case == "duplicate-grade":
        partition = replace(partition, grades=(grade, grade))
    else:
        if case == "grade-id":
            grade = replace(grade, fact_id=str(grade.fact_id))
        elif case == "grade-partition":
            grade = replace(grade, partition_key=PARTITIONS[0])
        elif case == "fingerprint":
            grade = replace(grade, fingerprint="A" * 64)
        else:
            grade = replace(
                grade,
                score={
                    "grade-bool": True,
                    "grade-int": 1,
                    "grade-nan": float("nan"),
                    "grade-infinity": float("inf"),
                    "grade-negative": -0.1,
                    "grade-overflow": 1.1,
                    "grade-cutoff": 0.6,
                }[case],
            )
        partition = replace(partition, grades=(grade, partition.grades[1]))
    return replace(document, partitions=(document.partitions[0], partition))


@pytest.mark.parametrize("case", BAD_ENVELOPES)
def test_shape_and_resource_validation_precedes_catalogue_binding(case: str) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    ranking = required_module("cairn.authority.semantic_ranking")
    document = packet(api, UUID(int=1, version=4), UUID(int=2, version=4))
    with pytest.raises(api.SemanticEvidenceError):
        ranking.validate(corrupt(document, case), QUERY, PARTITIONS)


def _with_pooled(api: ModuleType, **change: object) -> tuple[Any, Any]:
    """A PostgreSQL recall envelope whose first candidate carries a pooled
    grade, with ``change`` applied to that grade."""
    document = packet(api, UUID(int=1, version=4), UUID(int=2, version=4))
    first = document.candidate_ids[0]
    grade = api.FactGrade(first, PARTITION, "0" * 64, 0.7)
    document = replace(
        document,
        search_policy=api.PG_RECALL_SEARCH_POLICY,
        pooled=(replace(grade, **change),),
    )
    return document, grade


@pytest.mark.parametrize(
    "change",
    [
        {"fact_id": UUID(int=99, version=4)},
        {"fact_id": "not-a-uuid"},
        {"partition_key": "elsewhere"},
        {"fingerprint": "A" * 64},
        {"score": 1.1},
        {"score": float("nan")},
        {"score": 1},
    ],
    ids=["not-a-member", "id", "partition", "fingerprint", "over", "nan", "int"],
)
def test_pooled_grades_are_validated_like_clause_grades(
    change: dict[str, object],
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    ranking = required_module("cairn.authority.semantic_ranking")
    good, _ = _with_pooled(api)
    assert ranking.validate(good, QUERY, PARTITIONS, postgres_recall=True) is good
    bad, _ = _with_pooled(api, **change)
    with pytest.raises(api.SemanticEvidenceError):
        ranking.validate(bad, QUERY, PARTITIONS, postgres_recall=True)


def test_pooled_grades_are_refused_twice_or_outside_postgres_recall() -> None:
    api = required_module("cairn.projection.semantic_evidence")
    ranking = required_module("cairn.authority.semantic_ranking")
    document, grade = _with_pooled(api)
    with pytest.raises(api.SemanticEvidenceError):
        ranking.validate(
            replace(document, pooled=(grade, grade)),
            QUERY,
            PARTITIONS,
            postgres_recall=True,
        )
    with pytest.raises(api.SemanticEvidenceError):
        ranking.validate(
            replace(document, pooled=list(document.pooled)),
            QUERY,
            PARTITIONS,
            postgres_recall=True,
        )
    local = replace(document, search_policy=api.SEARCH_POLICY)
    with pytest.raises(api.SemanticEvidenceError):
        ranking.validate(local, QUERY, PARTITIONS)


def test_only_postgres_recall_says_its_grades_are_raised() -> None:
    api = required_module("cairn.projection.semantic_evidence")
    ranking = required_module("cairn.authority.semantic_ranking")
    document, _ = _with_pooled(api)
    raised = replace(document, raised=True)
    assert ranking.validate(raised, QUERY, PARTITIONS, postgres_recall=True) is raised
    with pytest.raises(api.SemanticEvidenceError):
        ranking.validate(
            replace(document, raised=1), QUERY, PARTITIONS, postgres_recall=True
        )
    local = replace(raised, search_policy=api.SEARCH_POLICY, pooled=())
    with pytest.raises(api.SemanticEvidenceError):
        ranking.validate(local, QUERY, PARTITIONS)


def test_a_blank_query_carries_no_pooled_grade() -> None:
    api = required_module("cairn.projection.semantic_evidence")
    ranking = required_module("cairn.authority.semantic_ranking")
    blank = api.SemanticEvidence(
        api.query_sha256(" "),
        api.local_representation_sha256(),
        api.PG_RECALL_SEARCH_POLICY,
        (),
        (),
    )
    assert ranking.validate(blank, " ", PARTITIONS, postgres_recall=True) is blank
    bad = api.FactGrade(UUID(int=1, version=4), PARTITION, "0" * 64, float("nan"))
    for pooled in ((bad,), ("not a grade",)):
        with pytest.raises(api.SemanticEvidenceError):
            ranking.validate(
                replace(blank, pooled=pooled), " ", PARTITIONS, postgres_recall=True
            )


def test_pooled_grades_are_bounded_per_partition() -> None:
    """256 per partition, as the producer binds them: 257 in one partition
    and none in the other is refused although the aggregate bound (512 for
    two partitions) would admit it."""
    api = required_module("cairn.projection.semantic_evidence")
    ranking = required_module("cairn.authority.semantic_ranking")
    document = packet(api, UUID(int=1, version=4), UUID(int=2, version=4))

    def with_pooled(counts: dict[str, int]) -> Any:
        grades: list[Any] = []
        for key_, count in counts.items():
            base = 1000 * (1 + PARTITIONS.index(key_))
            grades.extend(
                api.FactGrade(UUID(int=base + n, version=4), key_, "0" * 64, 0.5)
                for n in range(count)
            )
        ids = tuple(g.fact_id for g in grades)
        return replace(
            document,
            search_policy=api.PG_RECALL_SEARCH_POLICY,
            candidate_ids=document.candidate_ids + ids,
            pooled=tuple(grades),
        )

    limit = api.GRADE_LIMIT
    for counts in ({PARTITION: limit}, {PARTITION: limit, PARTITIONS[0]: limit}):
        ok = with_pooled(counts)
        assert ranking.validate(ok, QUERY, PARTITIONS, postgres_recall=True) is ok
    with pytest.raises(api.SemanticEvidenceError):
        ranking.validate(
            with_pooled({PARTITION: limit + 1}), QUERY, PARTITIONS, postgres_recall=True
        )


def test_reconcile_pooled_binds_admitted_pooled_grades_like_clause_grades() -> None:
    api = required_module("cairn.projection.semantic_evidence")
    ranking = required_module("cairn.authority.semantic_ranking")
    good, stale, hidden = (UUID(int=n, version=4) for n in (1, 2, 3))
    representation = api.local_representation_sha256()

    def admitted_fact(identity: UUID, body: str) -> Any:
        # reconcile_pooled reads only these three fields.
        return SimpleNamespace(fact_id=identity, scope=support._SCOPE, body=body)

    admitted = {
        good: admitted_fact(good, OLD_BODY),
        stale: admitted_fact(stale, NEW_BODY),
    }
    document = api.SemanticEvidence(
        api.query_sha256(QUERY),
        representation,
        api.PG_RECALL_SEARCH_POLICY,
        (good, stale, hidden),
        (),
        (
            api.FactGrade(good, PARTITION, binding(representation, OLD_BODY), 0.7),
            api.FactGrade(stale, PARTITION, binding(representation, "old"), 0.9),
            # Not admitted: no binding check, no grade, no discard.
            api.FactGrade(hidden, "elsewhere", "0" * 64, 0.99),
        ),
    )
    discard: set[UUID] = set()
    assert ranking.reconcile_pooled(document, admitted, discard) == {good: 0.7}
    assert discard == {stale}
    moved = replace(
        document,
        pooled=(
            api.FactGrade(good, PARTITIONS[0], document.pooled[0].fingerprint, 0.7),
        ),
    )
    with pytest.raises(api.SemanticEvidenceError):
        ranking.reconcile_pooled(moved, admitted, set())


@pytest.mark.parametrize("version", [2, 3, 4], ids=["v2", "v3", "v4"])
def test_shared_v5_refuses_old_source_policy(version: int) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    ranking = required_module("cairn.authority.semantic_ranking")
    document = packet(api, UUID(int=1, version=4), UUID(int=2, version=4))
    with pytest.raises(api.SemanticEvidenceError, match="^semantic_evidence_invalid$"):
        ranking.validate(
            replace(document, search_policy=f"cairn.fact-local-search/v{version}"),
            QUERY,
            PARTITIONS,
        )


def test_shared_v5_source_envelope_is_accepted() -> None:
    api = required_module("cairn.projection.semantic_evidence")
    ranking = required_module("cairn.authority.semantic_ranking")
    document = packet(api, UUID(int=1, version=4), UUID(int=2, version=4))
    assert ranking.validate(document, QUERY, PARTITIONS) is document


@pytest.mark.parametrize("postgres_recall", [False, True])
def test_candidates_are_bounded_at_a_full_pooled_and_graded_set_per_partition(
    postgres_recall: bool,
) -> None:
    """The index binds 256 pooled hits and 256 graded facts per partition at
    most, so with none in both, 512 per partition is the most it returns."""
    api = required_module("cairn.projection.semantic_evidence")
    ranking = required_module("cairn.authority.semantic_ranking")
    partitions = tuple(f"acme\npartition-{i}" for i in range(17))
    candidate_ids = tuple(UUID(int=i + 1, version=4) for i in range(17 * 512))
    document = api.SemanticEvidence(
        api.query_sha256(QUERY),
        api.local_representation_sha256(),
        api.PG_RECALL_SEARCH_POLICY if postgres_recall else api.SEARCH_POLICY,
        candidate_ids,
        tuple(
            api.PartitionGrades(
                key,
                True,
                2**63 - 1,
                tuple(
                    api.FactGrade(candidate_ids[p * 256 + i], key, "0" * 64, 0.8)
                    for i in range(256)
                ),
            )
            for p, key in enumerate(partitions)
        ),
    )
    validate = partial(ranking.validate, postgres_recall=postgres_recall)
    assert validate(document, QUERY, partitions) is document
    for extra in (UUID(int=9999, version=4), candidate_ids[0]):
        with pytest.raises(api.SemanticEvidenceError):
            validate(
                replace(document, candidate_ids=(*candidate_ids, extra)),
                QUERY,
                partitions,
            )
    with pytest.raises(FrozenInstanceError):
        document.search_policy = "changed"
    with pytest.raises(FrozenInstanceError):
        document.partitions[0].grades[0].score = 0.1
    overflow = replace(
        document.partitions[0],
        grades=document.partitions[0].grades + (document.partitions[1].grades[0],),
    )
    with pytest.raises(api.SemanticEvidenceError):
        validate(
            replace(document, partitions=(overflow, *document.partitions[1:])),
            QUERY,
            partitions,
        )


@pytest.mark.parametrize(
    "failure",
    [
        "timeout",
        "eligible-body",
        "eligible-partition",
        "not-member",
        "query",
        "coverage",
        "grade-bool",
    ],
)
def test_failed_enabled_source_discards_all_advice_and_never_calls_legacy(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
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
    elif failure == "eligible-partition":
        grade = replace(document.partitions[1].grades[0], partition_key=PARTITIONS[0])
        document = replace(
            document,
            partitions=(
                replace(document.partitions[0], eligible_count=1, grades=(grade,)),
                replace(
                    document.partitions[1],
                    eligible_count=1,
                    grades=(document.partitions[1].grades[1],),
                ),
            ),
        )
    elif failure == "not-member":
        document = replace(document, candidate_ids=(recent,))
    elif failure != "timeout":
        document = corrupt(document, failure)

    class FailingSource(EvidenceSource):
        def search_with_evidence(
            self, query: str, limit: int, partition_keys: tuple[str, ...]
        ) -> Any:
            result = super().search_with_evidence(query, limit, partition_keys)
            if failure == "timeout":
                raise TimeoutError("private provider explanation")
            return result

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
    # Unfiltered, so that the fallback has records to return: no body shares
    # a word with the query.
    result = service.recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY, relevant_only=False),
        correlation_id=support._CORRELATION_ID,
    )
    baseline = _memory(tmp_path, now=NOW).recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY, relevant_only=False),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(result, RecallResult) and isinstance(baseline, RecallResult)
    assert source.calls == 1 and legacy.attempts == 0
    if failure == "eligible-body":
        # PostgreSQL drops the one stale grade and keeps the answer graded
        # (slice 6, design note 2b, decision 6): the per-grade test is
        # test_one_stale_grade_beside_a_good_one_by_backend.
        assert not result.semantic_degraded
        assert [(h.fact.fact_id, h.relevance_score) for h in result.hits] == [
            (recent, 0.5),
            (old, 0.0),
        ]
        return
    assert result.hits and result.hits == baseline.hits
    assert result.budget_consumed == baseline.budget_consumed
    assert result.budget_exhausted == baseline.budget_exhausted
    assert (
        result.semantic_degraded
        and result.policy == baseline.policy + "; semantic-unavailable"
    )
    assert "private" not in repr(result)


@pytest.mark.parametrize("entry", ["recall", "page"])
@pytest.mark.parametrize("relevant_only", [False, True])
def test_one_stale_grade_beside_a_good_one_by_backend(
    catalogue: Catalogue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    relevant_only: bool,
) -> None:
    """A stale fingerprint drops just that grade while valid grades survive."""
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")
    document = packet(api, old, recent)
    stale, good = document.partitions[1].grades
    document = replace(
        document,
        partitions=(
            document.partitions[0],
            replace(
                document.partitions[1],
                grades=(replace(stale, fingerprint="0" * 64), good),
            ),
        ),
    )
    service = graded_memory(tmp_path, EvidenceSource(document))
    result: RecallResult | RecallPageResult | Rejected | PageRejected
    if entry == "recall":
        result = service.recall(
            support._agent_actor(),
            Recall(support._SCOPE, QUERY, relevant_only=relevant_only),
            correlation_id=support._CORRELATION_ID,
        )
    else:
        result = CairnMemoryPages(service, SnapshotStore()).recall_page(
            support._agent_actor(),
            RecallPage(support._SCOPE, QUERY, relevant_only=relevant_only),
            correlation_id=support._CORRELATION_ID,
        )
    assert isinstance(result, RecallResult | RecallPageResult)
    facts = [
        hit.memory if isinstance(hit, PagedMemoryFact) else hit for hit in result.hits
    ]
    scored = [(fact.fact.fact_id, fact.relevance_score) for fact in facts]
    assert not result.semantic_degraded
    assert result.policy == _fused(
        recall_pipeline.BODY_WORDS,
        recall_pipeline.BODY_VECTORS,
        relevant_only=relevant_only,
    )
    assert "semantic-unavailable" not in result.policy
    assert scored == (
        # Vector rank 1 of two active lists (body words holds nobody):
        # 10^6 * 61/2 * 1/61 = 500,000 units.
        [(recent, 0.5)]
        if relevant_only
        else [
            (recent, 0.5),
            (old, 0.0),
        ]
    )


@pytest.mark.parametrize("query", [QUERY, " \n "])
def test_healthy_empty_advice_is_not_failure_and_age_alone_is_not_relevant(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    seed_state(tmp_path, monkeypatch, "unknown")
    document = api.SemanticEvidence(
        api.query_sha256(query),
        api.local_representation_sha256(),
        api.SEARCH_POLICY,
        (),
        tuple(api.PartitionGrades(p, True, 0, ()) for p in PARTITIONS)
        if query.strip()
        else (),
    )

    class EmptySource:
        def search_with_evidence(
            self, received: str, limit: int, partition_keys: tuple[str, ...]
        ) -> Any:
            assert received == query
            return document

    service = graded_memory(tmp_path, EmptySource())
    result = service.recall(
        support._agent_actor(),
        Recall(support._SCOPE, query, relevant_only=True, budget=1),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(result, RecallResult)
    assert result.hits == () and result.budget_consumed == 0
    assert not result.semantic_degraded and not result.budget_exhausted


def test_a_common_word_keeps_a_fact_only_with_graded_evidence(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each path keeps its earlier reach. With graded
    # evidence relevant_only keeps a body sharing only the raw word "the"
    # with the query, as lexical-graded/v4 did, and it scores 0 because
    # ranking counts content tokens. The legacy members-only index was
    # lexical-age/v2, which needs a shared content token, so it drops it.
    api = required_module("cairn.projection.semantic_evidence")
    seed_state(tmp_path, monkeypatch, "unknown")
    common = support._ingest_facts(tmp_path, bodies=("the larder key",), now=NOW)[0]
    query = "where is the kiln"
    document = api.SemanticEvidence(
        api.query_sha256(query),
        api.local_representation_sha256(),
        api.SEARCH_POLICY,
        (),
        tuple(api.PartitionGrades(p, True, 0, ()) for p in PARTITIONS),
    )

    class EmptySource:
        def search_with_evidence(
            self, received: str, limit: int, partition_keys: tuple[str, ...]
        ) -> Any:
            assert received == query
            return document

    graded = graded_memory(tmp_path, EmptySource()).recall(
        support._agent_actor(),
        Recall(support._SCOPE, query, relevant_only=True),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(graded, RecallResult)
    assert (
        graded.policy
        == _fused(
            recall_pipeline.BODY_WORDS, recall_pipeline.BODY_VECTORS, relevant_only=True
        )
        and not graded.semantic_degraded
    )
    assert [hit.fact.fact_id for hit in graded.hits] == [common]
    assert [hit.relevance_score for hit in graded.hits] == [0.0]
    legacy = _memory(tmp_path, now=NOW)
    legacy._index = support._ScriptedIndex(())
    previous = legacy.recall(
        support._agent_actor(),
        Recall(support._SCOPE, query, relevant_only=True),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(previous, RecallResult)
    assert previous.policy == _LEGACY_INDEX_POLICY and not previous.semantic_degraded
    assert previous.hits == ()


def test_budget_is_applied_to_whole_ranked_records_and_accounts_canonical_bytes(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")
    service = graded_memory(tmp_path, EvidenceSource(packet(api, old, recent)))
    full = service.recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(full, RecallResult)
    size = len(
        json.dumps(
            memory_value(full.hits[0]),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    )
    bounded = service.recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY, budget=size),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(bounded, RecallResult)
    assert bounded.hits == (full.hits[0],)
    assert bounded.budget_consumed == size and bounded.budget_exhausted


@pytest.mark.parametrize("kind", ["endpoint", "quantised", "uuid"])
def test_exact_ties_use_recency_then_uuid_without_changing_relevant_only(
    catalogue: Catalogue, tmp_path: Path, kind: str
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    support._seed_catalogue(tmp_path)
    support._seed_agent(tmp_path, segments=())
    first_body = "orbital" if kind == "endpoint" else OLD_BODY
    old = support._ingest_facts(
        tmp_path, bodies=(first_body,), now=NOW if kind == "uuid" else support._NOW
    )[0]
    recent = support._ingest_facts(tmp_path, bodies=(NEW_BODY,), now=NOW)[0]
    document = packet(api, old, recent)
    grades = document.partitions[1].grades
    if kind == "endpoint":
        grades = (replace(grades[1], score=1.0),)
        document = replace(document, candidate_ids=(recent,))
    else:
        grades = (
            replace(grades[0], score=0.8000001),
            replace(grades[1], score=0.8000002),
        )
    document = replace(
        document,
        partitions=(
            document.partitions[0],
            replace(document.partitions[1], eligible_count=len(grades), grades=grades),
        ),
    )
    result = graded_memory(tmp_path, EvidenceSource(document)).recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY, relevant_only=True),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(result, RecallResult) and not result.semantic_degraded
    assert [hit.fact.fact_id for hit in result.hits] == (
        sorted([old, recent], key=str) if kind == "uuid" else [recent, old]
    )
    # Two active lists. endpoint: recent is first in vectors, old first in
    # body words ("orbital"), 500,000 units each, so recency decides. Else
    # the grades quantise equal and the vector list orders them newest then
    # id, ranks 1 and 2: 500,000 and round(10^6 * 61/2 * 1/62) = 491,935.
    assert [hit.relevance_score for hit in result.hits] == (
        [0.5, 0.5] if kind == "endpoint" else [0.5, 0.491935]
    )


def test_ungraded_members_rank_after_graded_and_a_legacy_index_ranks_members_alike(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")
    document = packet(api, old, recent)
    document = replace(
        document,
        partitions=(
            document.partitions[0],
            replace(
                document.partitions[1],
                eligible_count=1,
                grades=(document.partitions[1].grades[0],),
            ),
        ),
    )
    result = graded_memory(tmp_path, EvidenceSource(document)).recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY, relevant_only=True),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(result, RecallResult)
    # The graded old fact is vector rank 1; the ungraded member takes the
    # shared tail rank G + 1 = 2 (no longer a fixed half bonus). Body words
    # hold neither. L 2: 500,000 and 491,935 units.
    assert [hit.relevance_score for hit in result.hits] == [0.5, 0.491935]
    legacy = _memory(tmp_path, now=NOW)
    index = support._ScriptedIndex((old, recent))
    legacy._index = index
    previous = legacy.recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(previous, RecallResult)
    assert previous.policy == _LEGACY_INDEX_POLICY and not previous.semantic_degraded
    assert [hit.fact.fact_id for hit in previous.hits] == [recent, old]
    assert len(index.calls) == 1


def test_a_repeated_candidate_takes_one_membership_place(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One id listed 256 times leaves the partition's other 255 places: the
    ungraded member listed after it is returned and scored as it is when
    each id is listed once."""
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")
    document = packet(api, old, recent)
    graded = replace(
        document.partitions[1],
        eligible_count=1,
        grades=(document.partitions[1].grades[0],),
    )
    document = replace(document, partitions=(document.partitions[0], graded))
    for candidates in ((old, recent), (*(old,) * 256, recent)):
        source = EvidenceSource(replace(document, candidate_ids=candidates))
        result = graded_memory(tmp_path, source).recall(
            support._agent_actor(),
            Recall(support._SCOPE, QUERY, relevant_only=True),
            correlation_id=support._CORRELATION_ID,
        )
        assert isinstance(result, RecallResult) and not result.semantic_degraded
        assert [(hit.fact.fact_id, hit.relevance_score) for hit in result.hits] == [
            (old, 0.5),
            (recent, 0.491935),
        ]


def test_trust_excluded_stale_grade_is_not_bound_or_degraded(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")
    document = packet(api, old, recent)
    document = replace(
        document,
        partitions=(
            document.partitions[0],
            replace(
                document.partitions[1],
                grades=tuple(
                    replace(grade, fingerprint="0" * 64)
                    for grade in document.partitions[1].grades
                ),
            ),
        ),
    )
    result = graded_memory(tmp_path, EvidenceSource(document)).recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY, trust_filters=frozenset({TrustClass.CANDIDATE})),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(result, RecallResult)
    assert not result.semantic_degraded and result.hits == ()


_REVOKE_READER = (
    "INSERT INTO grant_revocations (grant_id, revoked_at, revoked_by, reason_code) "
    "SELECT grant_id, ?, ?, 'test_revocation' FROM grants WHERE realm_id = ?"
)
# The racing writer's own read, registered for the store
# (``catalogue.extend``: the registry's policy refuses an INSERT that reads
# a table, so the race revokes grant by grant with the statement
# ``revoke_grant`` registers itself).
_REALM_GRANTS = "SELECT grant_id FROM grants WHERE realm_id = ? ORDER BY grant_id"
_REVOKE_ONE = (
    "INSERT INTO grant_revocations (grant_id, revoked_at, revoked_by, reason_code) "
    "VALUES (?, ?, ?, ?)"
)
_SITE = "tests/authority/test_semantic_ranking.py"


def revoke_reader(path: Path) -> None:
    """Every grant of the realm revoked, as a fixture row before the test
    acts."""
    with catalogue_rows.write(path) as connection:
        connection.execute(
            _REVOKE_READER,
            (canonical_timestamp(NOW), str(support._AGENT_ID), support._REALM),
        )


def revoke_reader_racing(catalogue: Catalogue, path: Path) -> int:
    """The same revocation by a competing writer, in one write transaction
    of the catalogue's own store (``catalogue.extend([_REALM_GRANTS],
    _SITE)`` before the first store is built). Gives what it cost in
    admissions of the fixture's stores: one on PostgreSQL, where every
    admission is counted."""
    before = catalogue.admissions
    with catalogue_store(path).write() as connection:
        grants = connection.execute(_REALM_GRANTS, (support._REALM,)).fetchall()
        assert grants
        for (grant_id,) in grants:
            connection.execute(
                _REVOKE_ONE,
                (
                    grant_id,
                    canonical_timestamp(NOW),
                    str(support._AGENT_ID),
                    "test_revocation",
                ),
            )
        connection.commit()
    return catalogue.admissions - before


def test_grant_revocation_during_search_refuses_at_the_disclosure_read(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revocation commits during the index call; the disclosure read
    re-evaluates the grant and refuses (PostgreSQL slice 6, design note 3,
    decision 3). The second recall is refused at admission, before the
    source is asked."""
    api = required_module("cairn.projection.semantic_evidence")
    catalogue.extend([_REALM_GRANTS], _SITE)
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")
    fires: list[int] = []

    class RevokingSource(EvidenceSource):
        def search_with_evidence(
            self, query: str, limit: int, partition_keys: tuple[str, ...]
        ) -> Any:
            fires.append(revoke_reader_racing(catalogue, tmp_path))
            return super().search_with_evidence(query, limit, partition_keys)

    source = RevokingSource(packet(api, old, recent))
    service = graded_memory(tmp_path, source)
    first = service.recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY),
        correlation_id=support._CORRELATION_ID,
    )
    second = service.recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY),
        correlation_id=support._CORRELATION_ID,
    )
    for refused in (first, second):
        assert (
            isinstance(refused, Rejected)
            and refused.failure.code.value == "authorisation_denied"
        )
    assert source.calls == 1
    assert fires == [(1)]


_SNAPSHOT_MODES = (
    "success",
    "source-failure",
    "binding-failure",
    "refused",
    "bad-query",
    "unicode-error",
    "audit-failure",
)
# A refusal and a bad query are denied, and an unencodable query raises,
# without the read audit; every other recall reaches it once.
_UNAUDITED = frozenset({"refused", "bad-query", "unicode-error"})


def _recall_in_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    watched: Callable[[], AbstractContextManager[Callable[[], object]]],
) -> list[object]:
    """The enabled recall of ``mode``, its outcome asserted. ``watched()``
    is entered once the service is built, around the recall alone, and
    gives the check called as the read audit begins; what each call of it
    gave, one per time the audit was reached."""
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")
    source = EvidenceSource(packet(api, old, recent))
    if mode == "refused":
        revoke_reader(tmp_path)
    if mode == "binding-failure":
        source.packet = replace(source.packet, candidate_ids=(recent,))
    if mode == "source-failure":
        source.packet = None
    service = graded_memory(tmp_path, source)
    audit = service._audit_read
    audited: list[object] = []
    query = (
        "" if mode == "bad-query" else "\ud800" if mode == "unicode-error" else QUERY
    )
    with watched() as before_audit:

        def checked_audit(*args: Any, **kwargs: Any) -> None:
            audited.append(before_audit())
            if mode == "audit-failure":
                raise RuntimeError("synthetic audit unavailable")
            audit(*args, **kwargs)

        monkeypatch.setattr(service, "_audit_read", checked_audit)
        if mode in {"unicode-error", "audit-failure"}:
            with pytest.raises((UnicodeError, RuntimeError)):
                service.recall(
                    support._agent_actor(),
                    Recall(support._SCOPE, query),
                    correlation_id=support._CORRELATION_ID,
                )
        else:
            result = service.recall(
                support._agent_actor(),
                Recall(support._SCOPE, query),
                correlation_id=support._CORRELATION_ID,
            )
            assert isinstance(
                result, Rejected if mode in {"bad-query", "refused"} else RecallResult
            )
    return audited


@pytest.mark.parametrize("mode", _SNAPSHOT_MODES)
def test_enabled_read_snapshot_closes_on_success_fallback_refusal_and_exception(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Every store read ends before audit and sends exactly one BEGIN."""
    reads: list[int] = []
    open_reads = [0]
    sent = catalogue_scan.Sent()

    @contextmanager
    def watched() -> Iterator[Callable[[], object]]:
        store = type(catalogue_store(tmp_path))
        original_read = store.read

        def counted(self: Any, *args: Any, **kwargs: Any) -> Any:
            @contextmanager
            def block() -> Iterator[Any]:
                reads.append(1)
                open_reads[0] += 1
                try:
                    with original_read(self, *args, **kwargs) as connection:
                        yield connection
                finally:
                    open_reads[0] -= 1

            return block()

        monkeypatch.setattr(store, "read", counted)
        recorder = catalogue_scan.recording(tmp_path)
        with recorder as recorded:
            sent.statements = recorded.statements
            yield lambda: open_reads[0]

    audited = _recall_in_mode(tmp_path, monkeypatch, mode, watched)
    assert reads and open_reads == [0]
    assert audited == ([] if mode in _UNAUDITED else [0])
    begun = [
        text
        for text, _ in sent.statements
        if text.startswith(postgres_store._BEGIN_READ)
    ]
    assert len(begun) == len(reads)


def test_overbound_excluded_advice_degrades_independently_of_catalogue_state(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    expected: RecallResult | None = None
    fixed: Any = None
    for state in ("hidden", "foreign", "superseded", "unknown"):
        path = tmp_path / state
        old, recent, excluded = seed_state(path, monkeypatch, state)
        if fixed is None:
            assert excluded is not None
            fixed = packet(api, old, recent, excluded, stale=True)
            partition = fixed.partitions[1]
            fixed = replace(
                fixed,
                partitions=(
                    fixed.partitions[0],
                    replace(
                        partition,
                        eligible_count=257,
                        grades=(partition.grades[-1],) * 257,
                    ),
                ),
            )
        result = graded_memory(path, EvidenceSource(fixed)).recall(
            support._agent_actor(),
            Recall(support._SCOPE, QUERY),
            correlation_id=support._CORRELATION_ID,
        )
        assert isinstance(result, RecallResult)
        assert result.semantic_degraded and result.policy.endswith(
            "; semantic-unavailable"
        )
        if expected is None:
            expected = result
        assert result == expected


@pytest.mark.parametrize("state", ["future", "expired"])
def test_world_time_exclusion_precedes_stale_grade_binding(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, excluded = seed_state(tmp_path, monkeypatch, state)
    result = graded_memory(
        tmp_path, EvidenceSource(packet(api, old, recent, excluded, stale=True))
    ).recall(
        support._agent_actor(),
        Recall(support._SCOPE, QUERY),
        correlation_id=support._CORRELATION_ID,
    )
    assert isinstance(result, RecallResult)
    assert [hit.fact.fact_id for hit in result.hits] == [old, recent]
    assert not result.semantic_degraded


def test_grade_order_and_partition_order_do_not_replace_authority_ranking(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = required_module("cairn.projection.semantic_evidence")
    old, recent, _ = seed_state(tmp_path, monkeypatch, "unknown")
    document = packet(api, old, recent)
    reversed_packet = replace(
        document,
        candidate_ids=tuple(reversed(document.candidate_ids)),
        partitions=(
            replace(
                document.partitions[1],
                grades=tuple(reversed(document.partitions[1].grades)),
            ),
            document.partitions[0],
        ),
    )
    responses = [
        graded_memory(tmp_path, EvidenceSource(value)).recall(
            support._agent_actor(),
            Recall(support._SCOPE, QUERY),
            correlation_id=support._CORRELATION_ID,
        )
        for value in (document, reversed_packet)
    ]
    assert isinstance(responses[0], RecallResult)
    assert not responses[0].semantic_degraded
    assert responses[0] == responses[1]


def test_the_policy_strings_used_here_are_pinned_literally() -> None:
    """The expected policies above come from the production formatter;
    these literals make a change to its text fail here too."""
    assert _GRADED_UNFILTERED == (
        "fused/v1: body words (BM25 k1 1.2 b 0.4, scope "
        "statistics), body vectors (grade rank, depth 256); RRF k "
        "60; ties newest then id; no cutoff or reinforcement"
    )
    assert _LEGACY_INDEX_POLICY == (
        "fused/v1: body words (BM25 k1 1.2 b 0.4, scope "
        "statistics), body vectors (grade rank, depth 256); RRF k "
        "60; ties newest then id; relevant_only: word, identifier or "
        "semantic-member match"
    )
