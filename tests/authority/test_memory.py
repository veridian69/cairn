"""Real catalogue acceptance of the separately versioned shared memory authority."""

import json
import logging
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from support import catalogue_rows, catalogue_scan
from support.catalogue_fixture import Catalogue
from support.store import catalogue_store
from test_retrieval import (
    _AGENT_ID,
    _CORRELATION_ID,
    _DATA_GRANT_ID,
    _INSTANCE_ID,
    _NOW,
    _OUTSIDER_ID,
    _SCOPE,
    _SIBLING_JOB,
    _agent_actor,
    _authority,
    _ingest_facts,
    _ingest_with_evidence,
    _insert_grant,
    _invalidate_fact,
    _outsider_actor,
    _revoke_row,
    _rows,
    _seed_agent,
    _seed_catalogue,
    _seed_outsider,
)

from cairn.authority import memory, memory_types, recall_pipeline
from cairn.authority.credentials import GrantOperation
from cairn.authority.custody import (
    FactDraft,
    IngestedProvenance,
    PromotedProvenance,
    SourceType,
)
from cairn.authority.housekeeping_types import Suggest
from cairn.authority.memory_codec import memory_value
from cairn.authority.memory_page_types import RecallPage
from cairn.authority.memory_pages import CairnMemoryPages
from cairn.authority.mutations import (
    IngestAssertion,
    InvalidateFacts,
    PromoteFacts,
    Supersede,
    SupersedingIngested,
)
from cairn.authority.recall_snapshots import SnapshotStore
from cairn.catalogue.audit import Classification, Scope, TrustClass
from cairn.catalogue.store import StoreError
from cairn.catalogue.transactions import (
    CatalogueTransactions,
    Committed,
    MutationOutcome,
    Rejected,
    Replayed,
)
from cairn.catalogue.verification import (
    VerificationReport,
    verify_store,
)
from cairn.projection.partition import canonical_segments_json
from cairn.runtime.logging import LogEvent
from cairn.screening import SecretScreen


def _memory(path: Path, *, now: datetime = _NOW) -> memory.CairnMemory:
    return memory.CairnMemory(
        catalogue_store(path),
        CatalogueTransactions(
            catalogue_store(path),
            writer_gate=threading.Lock(),
            clock=lambda: now,
            uuid_factory=uuid4,
        ),
        lambda: now,
        uuid4,
        SecretScreen(),
    )


def _seed(path: Path) -> None:
    _seed_catalogue(path)
    _seed_agent(path, segments=())


def _recall(
    path: Path,
    query: str = "memory",
    *,
    now: datetime = _NOW,
    scope: Scope = _SCOPE,
    budget: int = 16384,
) -> memory.RecallResult:
    result = _memory(path, now=now).recall(
        _agent_actor(),
        memory.Recall(scope, query, budget, relevant_only=False),
        correlation_id=_CORRELATION_ID,
    )

    assert isinstance(result, memory.RecallResult)
    return result


def _verify(catalogue: Catalogue, path: Path) -> VerificationReport:
    """Run the offline verifier on the catalogue at ``path``."""

    return verify_store(catalogue_store(path), _INSTANCE_ID)


def _schema_version(catalogue: Catalogue) -> int:
    return catalogue.schema_version


def test_candidates_are_attributed_and_strong_cues_resurface_old_memory(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    old = _ingest_facts(
        tmp_path,
        bodies=("quartz calibration failed approach",),
        requested_trust=TrustClass.CANDIDATE,
    )[0]
    now = _NOW + timedelta(days=100)
    recent = _ingest_facts(
        tmp_path,
        bodies=("ordinary memory",),
        now=now,
        requested_trust=TrustClass.CANDIDATE,
    )[0]
    result = _recall(tmp_path, "quartz calibration", now=now)
    assert isinstance(result, memory.RecallResult)
    assert [h.fact.fact_id for h in result.hits] == [old, recent]
    assert result.hits[0].source_principal_id == _AGENT_ID
    assert result.hits[0].source_type == SourceType.AGENT_CLAIM
    assert result.hits[0].fact.trust == TrustClass.CANDIDATE
    assert _recall(tmp_path, "memory", now=now).hits[0].fact.fact_id == recent


def _attribution_reads(sent: catalogue_scan.Sent) -> list[tuple[object, ...]]:
    return [
        params
        for sql, params in sent.statements
        if params
        and "FROM assertions WHERE assertion_id" in sql
        and "source_type" in sql
    ]


@pytest.mark.parametrize("unique", [400, 401])
def test_recall_batches_unique_assertions_across_the_chunk_boundary(
    catalogue: Catalogue, tmp_path: Path, unique: int
) -> None:
    _seed(tmp_path)
    _seed_outsider(tmp_path)
    first, second = _ingest_facts(tmp_path, bodies=("shared source", "second fact"))
    ((assertion_id,),) = _rows(tmp_path, "SELECT assertion_id FROM assertions")
    assert isinstance(assertion_id, str)
    shared = (IngestedProvenance(UUID(assertion_id)), _AGENT_ID, SourceType.AGENT_CLAIM)
    expected = {first: shared, second: shared}
    with catalogue_rows.write(tmp_path) as connection:
        for index in range(unique - 1):
            assertion, fact = uuid4(), uuid4()
            owner, source_type = (
                (_OUTSIDER_ID, SourceType.VERIFIED_CHECK)
                if index == 0
                else (_AGENT_ID, SourceType.AGENT_CLAIM)
            )
            expected[fact] = (IngestedProvenance(assertion), owner, source_type)
            connection.execute(
                "INSERT INTO assertions (assertion_id, realm_id, scope_segments, classification, "
                "source_type, principal_id, recorded_at) "
                "SELECT ?, realm_id, scope_segments, classification, ?, ?, "
                "recorded_at FROM assertions WHERE assertion_id = ?",
                (str(assertion), source_type.value, str(owner), assertion_id),
            )
            # A distinct body each: equal bodies by one writer fold.
            body = f"shared source {index}"
            connection.execute(
                "INSERT INTO facts (fact_id, realm_id, scope_segments, body, trust, classification, "
                "assertion_id, recorded_at) SELECT ?, realm_id, scope_segments, ?, trust, "
                "classification, ?, recorded_at FROM facts WHERE fact_id = ?",
                (
                    str(fact),
                    # PostgreSQL stores the body as UTF-8 octets.
                    (body.encode()),
                    str(assertion),
                    str(first),
                ),
            )
    with catalogue_scan.recording(tmp_path) as sent:
        result = _recall(tmp_path, budget=1048576)
    assert {
        hit.fact.fact_id: (
            hit.fact.provenance,
            hit.source_principal_id,
            hit.source_type,
        )
        for hit in result.hits
    } == expected
    assert not result.budget_exhausted
    # First, ranking's writer read for folding: the assertions of the first
    # SELECTION_DEPTH facts in order, one statement, each assertion once.
    writer_read, *reads = _attribution_reads(sent)
    assert len(set(writer_read)) == len(writer_read) <= recall_pipeline.SELECTION_DEPTH
    assert list(map(len, reads)) == ([400] if unique == 400 else [400, 1])
    assert len({identity for read in reads for identity in read}) == unique


def test_recall_preserves_missing_and_hidden_assertion_disclosure(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path, segments=())
    (missing,) = _ingest_facts(tmp_path, bodies=("missing source",))
    (hidden,) = _ingest_facts(tmp_path, bodies=("hidden source",))
    before = {hit.fact.fact_id: hit for hit in _recall(tmp_path).hits}
    missing_origin = before[missing].fact.provenance
    hidden_origin = before[hidden].fact.provenance
    assert isinstance(missing_origin, IngestedProvenance)
    assert isinstance(hidden_origin, IngestedProvenance)
    name = catalogue.name_of(tmp_path)
    assert name is not None
    with catalogue.tamper(name, "data") as connection:
        connection.execute(
            "DELETE FROM assertions WHERE assertion_id = ?",
            (str(missing_origin.assertion_id),),
        )
        connection.execute(
            "UPDATE assertions SET scope_segments = ? WHERE assertion_id = ?",
            (
                canonical_segments_json((_SIBLING_JOB,)),
                str(hidden_origin.assertion_id),
            ),
        )
    after = {hit.fact.fact_id: hit for hit in _recall(tmp_path).hits}
    assert after == {
        missing: replace(before[missing], source_principal_id=None, source_type=None),
        hidden: replace(
            before[hidden],
            fact=replace(before[hidden].fact, provenance=None),
            source_principal_id=None,
            source_type=None,
        ),
    }


def test_correction_history_preserves_reason_and_current_recall_excludes_old(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    old, new = _ingest_facts(tmp_path, bodies=("old memory", "corrected memory"))
    changed = _authority(tmp_path).invalidate(
        _agent_actor(),
        InvalidateFacts((old,), "measurement corrected", new),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(changed, Committed)
    assert [h.fact.fact_id for h in _recall(tmp_path).hits] == [new]
    with catalogue_scan.recording(tmp_path) as sent:
        history = _memory(tmp_path).history(
            _agent_actor(),
            memory_types.History(_SCOPE, new),
            correlation_id=_CORRELATION_ID,
        )
    assert isinstance(history, memory.MemoryHistory)
    assert {f.fact.fact_id for f in history.facts} == {old, new}
    assert all(f.source_principal_id == _AGENT_ID for f in history.facts)
    assert all(f.source_type is SourceType.AGENT_CLAIM for f in history.facts)
    assert list(map(len, _attribution_reads(sent))) == [1, 1]
    assert history.corrections[0].reason == "measurement corrected"
    assert history.corrections[0].principal_id == _AGENT_ID


def test_disagreement_resolution_and_replay_preserve_owners_and_facts(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    (left, right), evidence = _ingest_with_evidence(
        tmp_path, bodies=("left memory", "right memory")
    )
    command = memory.Disagree(
        _SCOPE, left, right, Classification.INTERNAL, "measurements differ"
    )
    service = _memory(tmp_path)
    key = uuid4()
    outcome = service.disagree(
        _agent_actor(), command, idempotency_key=key, correlation_id=_CORRELATION_ID
    )
    assert isinstance(outcome, Committed)
    assert isinstance(
        service.disagree(
            _agent_actor(), command, idempotency_key=key, correlation_id=_CORRELATION_ID
        ),
        Replayed,
    )
    recalled = _recall(tmp_path)
    assert recalled.disagreements[0].principal_id == _AGENT_ID
    resolution = service.resolve(
        _agent_actor(),
        memory.Resolve(
            _SCOPE,
            outcome.value.relationship_id,
            evidence,
            left,
            "verified measurement",
        ),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(resolution, Committed)
    assert _recall(tmp_path).resolutions[0].selected_fact_id == left
    assert len(_rows(tmp_path, "SELECT * FROM fact_invalidations")) == 0
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute(
            "INSERT INTO grant_revocations VALUES (?, ?, ?, ?)",
            (
                str(_DATA_GRANT_ID),
                "2026-08-05T10:11:12.123456Z",
                str(_AGENT_ID),
                "test",
            ),
        )
    assert isinstance(
        service.disagree(
            _agent_actor(), command, idempotency_key=key, correlation_id=_CORRELATION_ID
        ),
        Rejected,
    )


def test_hidden_sibling_correction_identity_and_reason_are_not_disclosed(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    visible = _ingest_facts(tmp_path, bodies=("visible memory",))[0]
    hidden = _ingest_facts(
        tmp_path, bodies=("hidden memory",), scope=Scope(_SCOPE.realm, (_SIBLING_JOB,))
    )[0]
    result = _authority(tmp_path).invalidate(
        _agent_actor(),
        InvalidateFacts((visible,), "hidden explanation", hidden),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, Committed)
    history = _memory(tmp_path).history(
        _agent_actor(),
        memory_types.History(_SCOPE, visible),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(history, memory.MemoryHistory)
    assert history.corrections == ()
    assert str(hidden) not in repr(history)
    assert "hidden explanation" not in repr(history)


def _disagree(
    path: Path,
    left: UUID,
    right: UUID,
    *,
    classification: Classification = Classification.INTERNAL,
    reason: str = "independent disagreement",
) -> MutationOutcome[memory.RelationshipRecorded]:
    command = memory.Disagree(
        _SCOPE,
        left,
        right,
        classification,
        reason,
    )
    return _memory(path).disagree(
        _agent_actor(), command, idempotency_key=uuid4(), correlation_id=_CORRELATION_ID
    )


def test_history_joins_both_disagreement_endpoints(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("left memory", "right memory"))
    assert isinstance(_disagree(tmp_path, left, right), Committed)
    history = _memory(tmp_path).history(
        _agent_actor(),
        memory_types.History(_SCOPE, left),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(history, memory.MemoryHistory)
    assert {f.fact.fact_id for f in history.facts} == {left, right}
    assert len(history.disagreements) == 1


def test_a_trust_filter_cannot_make_one_disagreement_endpoint_appear_settled(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    left = _ingest_facts(tmp_path, bodies=("validated memory",))[0]
    right = _ingest_facts(
        tmp_path, bodies=("candidate memory",), requested_trust=TrustClass.CANDIDATE
    )[0]
    assert isinstance(_disagree(tmp_path, left, right), Committed)
    result = _memory(tmp_path).recall(
        _agent_actor(),
        memory.Recall(
            _SCOPE, "memory", trust_filters=frozenset({TrustClass.VALIDATED})
        ),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, memory.RecallResult)
    assert [hit.fact.fact_id for hit in result.hits] == [left]
    assert result.hits[0].has_disagreement
    assert result.hits[0].disagreement_context_incomplete
    assert result.disagreements == ()


def test_tight_budget_preserves_facts_and_marks_omitted_disagreement_context(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("left memory", "right memory"))
    solo_cost = _recall(tmp_path).budget_consumed
    assert isinstance(_disagree(tmp_path, left, right), Committed)
    result = _recall(tmp_path, budget=solo_cost)
    assert {hit.fact.fact_id for hit in result.hits} == {left, right}
    assert all(
        hit.has_disagreement and hit.disagreement_context_incomplete
        for hit in result.hits
    )
    assert result.disagreements == ()
    assert result.budget_exhausted


def test_cross_scope_disagreement_and_low_classification_are_refused(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("left", "right"))
    sibling = _ingest_facts(
        tmp_path, bodies=("sibling",), scope=Scope(_SCOPE.realm, (_SIBLING_JOB,))
    )[0]
    assert isinstance(_disagree(tmp_path, left, sibling), Rejected)
    assert isinstance(
        _disagree(tmp_path, left, right, classification=Classification.PUBLIC), Rejected
    )
    assert _rows(tmp_path, "SELECT * FROM memory_disagreements") == []


def test_secret_reasons_and_queries_never_reach_custody_or_audit(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("left", "right"))
    material = "MIIEowIBAAKCAQEAx7Rk2Pq9vT4mZc8LwYh1NbXs5Dfa0Ge"
    secret = f"-----BEGIN RSA PRIVATE KEY----- {material}"
    assert isinstance(_disagree(tmp_path, left, right, reason=secret), Rejected)
    assert isinstance(
        _memory(tmp_path).recall(
            _agent_actor(),
            memory.Recall(_SCOPE, secret),
            correlation_id=_CORRELATION_ID,
        ),
        Rejected,
    )
    assert _rows(tmp_path, "SELECT * FROM memory_disagreements") == []
    audit = repr(_rows(tmp_path, "SELECT * FROM audit_events"))
    assert secret not in audit and material not in audit


def test_recall_does_not_disclose_future_invalidation(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    identity = _ingest_facts(tmp_path, bodies=("memory",))[0]
    result = _authority(tmp_path, now=_NOW + timedelta(days=1)).invalidate(
        _agent_actor(),
        InvalidateFacts((identity,), "future correction", None),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, Committed)
    assert _recall(tmp_path).hits[0].fact.invalidated_at is None


def test_history_byte_budget_bounds_reasons_as_well_as_bodies(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("left memory", "right memory"))
    assert isinstance(_disagree(tmp_path, left, right, reason="x" * 4096), Committed)
    result = _memory(tmp_path).history(
        _agent_actor(),
        memory_types.History(_SCOPE, left, budget=1500),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, memory.MemoryHistory)
    assert result.budget_consumed <= 1500
    assert result.budget_exhausted
    assert result.disagreements == ()


def test_semantic_membership_surfaces_synonyms_without_using_uuid_order(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    from test_retrieval import _ScriptedIndex

    _seed(tmp_path)
    old = _ingest_facts(tmp_path, bodies=("automobile engine",))[0]
    now = _NOW + timedelta(days=100)
    new = _ingest_facts(tmp_path, bodies=("garden flowers",), now=now)[0]
    service = _memory(tmp_path, now=now)
    service._index = _ScriptedIndex((old,))
    result = service.recall(
        _agent_actor(),
        memory.Recall(_SCOPE, "car", relevant_only=False),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, memory.RecallResult)
    assert [f.fact.fact_id for f in result.hits] == [old, new]
    assert not result.semantic_degraded


def test_semantic_failure_is_explicit_with_authoritative_fallback(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    from test_retrieval import _ScriptedIndex

    class BrokenIndex(_ScriptedIndex):
        def search(
            self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
        ) -> tuple[UUID, ...]:
            raise RuntimeError("provider failed")

    _seed(tmp_path)
    identity = _ingest_facts(tmp_path, bodies=("memory",))[0]
    service = _memory(tmp_path)
    service._index = BrokenIndex()
    result = service.recall(
        _agent_actor(), memory.Recall(_SCOPE, "memory"), correlation_id=_CORRELATION_ID
    )
    assert isinstance(result, memory.RecallResult)
    assert result.semantic_degraded
    assert result.hits[0].fact.fact_id == identity


def test_resolution_requires_visible_evidence_and_promotion_authority(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    from test_retrieval import (
        _OUTSIDER_ID,
        _insert_grant,
        _outsider_actor,
        _seed_outsider,
    )

    from cairn.authority.credentials import GrantOperation

    _seed(tmp_path)
    (left, right), evidence = _ingest_with_evidence(tmp_path, bodies=("left", "right"))
    outcome = _disagree(tmp_path, left, right)
    assert isinstance(outcome, Committed)
    _seed_outsider(tmp_path)
    _insert_grant(
        tmp_path,
        grant_id=uuid4(),
        principal_id=_OUTSIDER_ID,
        operations=frozenset({GrantOperation.RETRIEVE, GrantOperation.INGEST}),
    )
    command = memory.Resolve(
        _SCOPE, outcome.value.relationship_id, evidence, None, "no winner"
    )
    assert isinstance(
        _memory(tmp_path).resolve(
            _outsider_actor(),
            command,
            idempotency_key=uuid4(),
            correlation_id=_CORRELATION_ID,
        ),
        Rejected,
    )
    bad = memory.Resolve(
        _SCOPE, outcome.value.relationship_id, uuid4(), None, "no winner"
    )
    assert isinstance(
        _memory(tmp_path).resolve(
            _agent_actor(), bad, idempotency_key=uuid4(), correlation_id=_CORRELATION_ID
        ),
        Rejected,
    )


def test_competing_resolutions_remain_attributed_without_mutating_truth(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    (left, right), evidence = _ingest_with_evidence(tmp_path, bodies=("left", "right"))
    outcome = _disagree(tmp_path, left, right)
    assert isinstance(outcome, Committed)
    for selected in (left, right, None):
        result = _memory(tmp_path).resolve(
            _agent_actor(),
            memory.Resolve(
                _SCOPE,
                outcome.value.relationship_id,
                evidence,
                selected,
                "independent finding",
            ),
            idempotency_key=uuid4(),
            correlation_id=_CORRELATION_ID,
        )
        assert isinstance(result, Committed)
    recalled = _recall(tmp_path)
    assert {r.selected_fact_id for r in recalled.resolutions} == {left, right, None}
    assert len(recalled.hits) == 2


def test_memory_relationships_pass_offline_verification(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    (left, right), evidence = _ingest_with_evidence(tmp_path, bodies=("left", "right"))
    outcome = _disagree(tmp_path, left, right)
    assert isinstance(outcome, Committed)
    assert isinstance(
        _memory(tmp_path).resolve(
            _agent_actor(),
            memory.Resolve(
                _SCOPE, outcome.value.relationship_id, evidence, left, "verified"
            ),
            idempotency_key=uuid4(),
            correlation_id=_CORRELATION_ID,
        ),
        Committed,
    )
    assert _verify(catalogue, tmp_path).schema_version == _schema_version(catalogue)


# The competing revocation of a race, the test's own statement, sent
# through the catalogue's store and registered for it (Catalogue.extend).
_REVOKE_AT_GATE = "INSERT INTO grant_revocations VALUES (?, ?, ?, ?)"
_SITE = "tests/authority/test_memory.py"


def test_replay_is_reauthorised_inside_transaction_after_concurrent_revocation(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    from test_mutations import _GrantRaceTransactions

    catalogue.extend([_REVOKE_AT_GATE], _SITE)
    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("left", "right"))
    service = _memory(tmp_path)
    command = memory.Disagree(_SCOPE, left, right, Classification.INTERNAL, "different")
    key = uuid4()
    assert isinstance(
        service.disagree(
            _agent_actor(), command, idempotency_key=key, correlation_id=_CORRELATION_ID
        ),
        Committed,
    )

    # What each firing cost in admissions of the fixture's stores: one
    # write transaction on PostgreSQL, where every admission is counted.
    fires: list[int] = []

    def revoke_at_gate(data_path: Path) -> None:
        before = catalogue.admissions
        with catalogue_store(data_path).write() as connection:
            connection.execute(
                _REVOKE_AT_GATE,
                (
                    str(_DATA_GRANT_ID),
                    "2026-08-05T10:11:12.123456Z",
                    str(_AGENT_ID),
                    "test",
                ),
            )
            connection.commit()
        fires.append(catalogue.admissions - before)

    service._transactions = _GrantRaceTransactions(
        catalogue_store(tmp_path),
        writer_gate=threading.Lock(),
        clock=lambda: _NOW,
        uuid_factory=uuid4,
        interfere=revoke_at_gate,
        data_path=tmp_path,
    )
    outcome = service.disagree(
        _agent_actor(), command, idempotency_key=key, correlation_id=_CORRELATION_ID
    )
    assert fires == [(1)]
    assert isinstance(outcome, Rejected)
    assert len(_rows(tmp_path, "SELECT * FROM memory_disagreements")) == 1


def test_offline_verifier_rejects_memory_classification_downgrade(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    from cairn.catalogue.verification import VerificationError

    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("left", "right"))
    assert isinstance(_disagree(tmp_path, left, right), Committed)
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute(
            "INSERT INTO memory_disagreements SELECT ?, realm_id, scope_segments, left_fact_id, right_fact_id, 'public', principal_id, reason, recorded_at, mutation_id FROM memory_disagreements",
            (str(uuid4()),),
        )
    with pytest.raises(VerificationError, match="memory_reference_invalid"):
        _verify(catalogue, tmp_path)


def test_promoted_chain_shares_the_visible_origin_assertion(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    (source,), evidence = _ingest_with_evidence(tmp_path, bodies=("promotable memory",))
    chain = [source]
    for _ in range(2):
        result = _authority(tmp_path).promote(
            _agent_actor(),
            PromoteFacts((chain[-1],), evidence, None, None, "reviewed finding"),
            idempotency_key=uuid4(),
            correlation_id=_CORRELATION_ID,
        )
        assert isinstance(result, Committed), result
        ((_, derived),) = result.value.promotions
        chain.append(derived)

    with catalogue_scan.recording(tmp_path) as sent:
        hits = {hit.fact.fact_id: hit for hit in _recall(tmp_path).hits}
    assert set(hits) == set(chain)
    for source, derived in pairwise(chain):
        assert hits[derived].fact.provenance == PromotedProvenance(
            source, _AGENT_ID, evidence
        )
    assert all(hit.source_principal_id == _AGENT_ID for hit in hits.values())
    assert all(hit.source_type is SourceType.AGENT_CLAIM for hit in hits.values())
    # The first read is ranking's writer read for folding: only the source
    # fact is ingested, so it alone has an asserting writer.
    assert list(map(len, _attribution_reads(sent))) == [1] + ([1])


def test_promoted_fact_remains_readable_without_hidden_source_provenance(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    (source,), evidence = _ingest_with_evidence(tmp_path, bodies=("promotable memory",))
    result = _authority(tmp_path).promote(
        _agent_actor(),
        PromoteFacts(
            (source,),
            evidence,
            Scope(_SCOPE.realm, ()),
            Classification.INTERNAL,
            "broader published finding",
        ),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, Committed)
    recalled = _recall(tmp_path, scope=Scope(_SCOPE.realm, ()))
    assert len(recalled.hits) == 1
    assert recalled.hits[0].fact.provenance is None
    assert recalled.hits[0].source_principal_id is None
    assert recalled.hits[0].source_type is None
    assert str(source) not in repr(recalled)
    assert str(evidence) not in repr(recalled)


def test_history_does_not_follow_a_future_correction_link(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("old", "future replacement"))
    result = _authority(tmp_path, now=_NOW + timedelta(days=1)).invalidate(
        _agent_actor(),
        InvalidateFacts((left,), "future reason", right),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, Committed)
    history = _memory(tmp_path).history(
        _agent_actor(),
        memory_types.History(_SCOPE, left),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(history, memory.MemoryHistory)
    assert [f.fact.fact_id for f in history.facts] == [left]
    assert history.corrections == ()


def _disagreed_twice_with_one_key(
    path: Path,
) -> MutationOutcome[memory.RelationshipRecorded]:
    """One disagreement committed, then the same key sent with a changed
    reason; the second outcome."""
    _seed(path)
    left, right = _ingest_facts(path, bodies=("left", "right"))
    service = _memory(path)
    key = uuid4()
    command = memory.Disagree(
        _SCOPE, left, right, Classification.INTERNAL, "original reason"
    )
    result = service.disagree(
        _agent_actor(), command, idempotency_key=key, correlation_id=_CORRELATION_ID
    )
    assert isinstance(result, Committed)
    changed = memory.Disagree(
        _SCOPE, left, right, Classification.INTERNAL, "different reason"
    )
    return service.disagree(
        _agent_actor(), changed, idempotency_key=key, correlation_id=_CORRELATION_ID
    )


def test_relationship_rows_are_immutable_and_key_conflicts_write_nothing(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """The product's part, on both backends. The rows' immutability
    the catalogue trigger suite checks immutability. The serving role holds
    neither DELETE nor UPDATE on the table, so the privilege refuses first,
    and the trigger is tests/catalogue/test_pg_triggers.py's."""
    conflict = _disagreed_twice_with_one_key(tmp_path)
    assert isinstance(conflict, Rejected)
    assert conflict.failure.code.value == "idempotency_conflict"
    assert len(_rows(tmp_path, "SELECT * FROM memory_disagreements")) == 1


def test_history_has_a_hard_record_bound_even_with_repeated_resolutions(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    (left, right), evidence = _ingest_with_evidence(tmp_path, bodies=("left", "right"))
    outcome = _disagree(tmp_path, left, right)
    assert isinstance(outcome, Committed)
    for _ in range(130):
        assert isinstance(
            _memory(tmp_path).resolve(
                _agent_actor(),
                memory.Resolve(
                    _SCOPE, outcome.value.relationship_id, evidence, None, "unresolved"
                ),
                idempotency_key=uuid4(),
                correlation_id=_CORRELATION_ID,
            ),
            Committed,
        )
    history = _memory(tmp_path).history(
        _agent_actor(),
        memory_types.History(_SCOPE, left, budget=1048576),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(history, memory.MemoryHistory)
    assert (
        sum(
            map(
                len,
                (
                    history.facts,
                    history.corrections,
                    history.disagreements,
                    history.resolutions,
                ),
            )
        )
        <= 128
    )
    assert history.budget_exhausted


def test_semantic_order_is_ignored_and_recall_does_not_reinforce_usage(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    from test_retrieval import _ScriptedIndex

    _seed(tmp_path)
    # Distinct bodies: equal ones by one writer would fold. Each shares
    # one token with the query and both are members, so ids decide.
    left, right = _ingest_facts(
        tmp_path, bodies=("matching memory left", "matching memory right")
    )
    service = _memory(tmp_path)
    service._index = _ScriptedIndex((right, left))
    command = memory.Recall(_SCOPE, "memory")
    first = service.recall(_agent_actor(), command, correlation_id=_CORRELATION_ID)
    assert isinstance(first, memory.RecallResult)
    assert [hit.fact.fact_id for hit in first.hits] == sorted((left, right), key=str)
    assert service._index.calls[0][1] == 256
    service._index = _ScriptedIndex((left, right))
    second = service.recall(_agent_actor(), command, correlation_id=_CORRELATION_ID)
    assert isinstance(second, memory.RecallResult)
    assert second == first


def test_offline_verification_accepts_audit_clock_advancing_after_request_start(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("left", "right"))
    service = _memory(tmp_path)
    service._transactions._clock = lambda: _NOW + timedelta(seconds=1)
    result = service.disagree(
        _agent_actor(),
        memory.Disagree(_SCOPE, left, right, Classification.INTERNAL, "different"),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, Committed)
    assert _verify(catalogue, tmp_path).schema_version == _schema_version(catalogue)


def test_hidden_correction_fan_in_does_not_change_disclosed_history_or_exhaustion(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    visible = _ingest_facts(tmp_path, bodies=("visible memory",))[0]
    for size in (100, 30):
        hidden = _ingest_facts(
            tmp_path,
            bodies=tuple("hidden memory" for _ in range(size)),
            scope=Scope(_SCOPE.realm, (_SIBLING_JOB,)),
        )
        result = _authority(tmp_path).invalidate(
            _agent_actor(),
            InvalidateFacts(hidden, "hidden explanation", visible),
            idempotency_key=uuid4(),
            correlation_id=_CORRELATION_ID,
        )
        assert isinstance(result, Committed)
    history = _memory(tmp_path).history(
        _agent_actor(),
        memory_types.History(_SCOPE, visible),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(history, memory.MemoryHistory)
    assert [f.fact.fact_id for f in history.facts] == [visible]
    assert history.corrections == ()
    assert not history.budget_exhausted


def test_duplicate_large_disagreements_cannot_remove_readable_facts(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("left memory", "right memory"))
    for _ in range(4):
        assert isinstance(
            _disagree(tmp_path, left, right, reason="x" * 4096), Committed
        )
    result = _recall(tmp_path)
    assert {hit.fact.fact_id for hit in result.hits} == {left, right}
    assert all(
        hit.has_disagreement and hit.disagreement_context_incomplete
        for hit in result.hits
    )
    assert result.budget_exhausted
    assert result.budget_consumed <= 16384


def test_long_disagreement_chain_preserves_ranked_facts_with_explicit_context(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    identities = _ingest_facts(
        tmp_path, bodies=tuple(f"memory {index}" for index in range(20))
    )
    for left, right in zip(identities, identities[1:], strict=False):
        assert isinstance(_disagree(tmp_path, left, right), Committed)
    result = _recall(tmp_path, budget=2000)
    assert result.hits
    assert result.hits[0].fact.fact_id == identities[0]
    assert any(hit.disagreement_context_incomplete for hit in result.hits)
    selected = {hit.fact.fact_id for hit in result.hits}
    assert all(
        link.left_fact_id in selected and link.right_fact_id in selected
        for link in result.disagreements
    )
    assert result.budget_consumed <= 2000


def test_relationship_discovery_has_a_hard_cap_and_exact_incomplete_flags(
    catalogue: Catalogue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("left memory", "right memory"))
    for _ in range(130):
        assert isinstance(
            _disagree(tmp_path, left, right, reason="different"), Committed
        )
    from cairn.authority.gate import Fetch, fetch_from
    from cairn.catalogue.store import StoreConnection

    original = fetch_from
    materialised: list[int] = []

    def observe(connection: StoreConnection) -> Fetch:
        fetch = original(connection)

        def measured(
            sql: str, parameters: Sequence[object]
        ) -> tuple[tuple[object, ...], ...]:
            rows = fetch(sql, parameters)
            if "FROM memory_disagreements" in sql and "reason" in sql:
                materialised.append(len(rows))
            return rows

        return measured

    monkeypatch.setattr(memory, "fetch_from", observe)
    result = _recall(tmp_path, budget=1048576)
    assert materialised and max(materialised) <= 129
    assert len(result.hits) == 2
    assert len(result.disagreements) + len(result.resolutions) <= 128
    assert all(
        hit.has_disagreement and hit.disagreement_context_incomplete
        for hit in result.hits
    )
    assert result.budget_exhausted


def test_hidden_disagreement_does_not_set_disclosure_flags(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    from test_retrieval import (
        _OUTSIDER_ID,
        _insert_grant,
        _outsider_actor,
        _seed_outsider,
    )

    from cairn.authority.credentials import GrantOperation

    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("left memory", "right memory"))
    assert isinstance(
        _disagree(tmp_path, left, right, classification=Classification.RESTRICTED),
        Committed,
    )
    _seed_outsider(tmp_path)
    _insert_grant(
        tmp_path,
        grant_id=uuid4(),
        principal_id=_OUTSIDER_ID,
        read_clearance=Classification.INTERNAL,
        operations=frozenset({GrantOperation.RETRIEVE}),
    )
    result = _memory(tmp_path).recall(
        _outsider_actor(),
        memory.Recall(_SCOPE, "memory"),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, memory.RecallResult)
    assert len(result.hits) == 2
    assert all(
        not hit.has_disagreement and not hit.disagreement_context_incomplete
        for hit in result.hits
    )
    assert not result.budget_exhausted


def test_recorded_disagreement_flag_survives_resolution_when_context_complete(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    (left, right), evidence = _ingest_with_evidence(
        tmp_path, bodies=("left memory", "right memory")
    )
    disagreement = _disagree(tmp_path, left, right)
    assert isinstance(disagreement, Committed)
    assert isinstance(
        _memory(tmp_path).resolve(
            _agent_actor(),
            memory.Resolve(
                _SCOPE, disagreement.value.relationship_id, evidence, left, "verified"
            ),
            idempotency_key=uuid4(),
            correlation_id=_CORRELATION_ID,
        ),
        Committed,
    )
    result = _recall(tmp_path)
    assert len(result.disagreements) == len(result.resolutions) == 1
    assert all(
        hit.has_disagreement and not hit.disagreement_context_incomplete
        for hit in result.hits
    )


@pytest.mark.parametrize("replay", [False, True])
def test_expiry_is_checked_at_transaction_time_for_fresh_and_replayed_writes(
    catalogue: Catalogue,
    tmp_path: Path,
    replay: bool,
) -> None:
    from test_mutations import _GrantRaceTransactions

    path = tmp_path / str(replay)
    path.mkdir()
    _seed(path)
    left, right = _ingest_facts(path, bodies=("left", "right"))
    command = memory.Disagree(_SCOPE, left, right, Classification.INTERNAL, "different")
    key = uuid4()
    now = [_NOW]
    service = _memory(path)
    if replay:
        assert isinstance(
            service.disagree(
                _agent_actor(),
                command,
                idempotency_key=key,
                correlation_id=_CORRELATION_ID,
            ),
            Committed,
        )

    fired: list[Path] = []

    def advance(_path: Path) -> None:
        fired.append(_path)
        now[0] = _NOW.replace(year=2027)

    service._clock = lambda: now[0]
    service._transactions = _GrantRaceTransactions(
        catalogue_store(path),
        writer_gate=threading.Lock(),
        clock=lambda: now[0],
        uuid_factory=uuid4,
        interfere=advance,
        data_path=path,
    )
    outcome = service.disagree(
        _agent_actor(), command, idempotency_key=key, correlation_id=_CORRELATION_ID
    )
    assert fired == [path]
    assert isinstance(outcome, Rejected)
    assert len(_rows(path, "SELECT * FROM memory_disagreements")) == int(replay)


def test_relationship_timestamp_is_the_fresh_transaction_instant(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    from test_mutations import _GrantRaceTransactions

    from cairn.catalogue.timestamps import canonical_timestamp

    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("left", "right"))
    now = [_NOW]
    service = _memory(tmp_path)

    fired: list[Path] = []

    def advance(_path: Path) -> None:
        fired.append(_path)
        now[0] = _NOW + timedelta(hours=1)

    service._clock = lambda: now[0]
    service._transactions = _GrantRaceTransactions(
        catalogue_store(tmp_path),
        writer_gate=threading.Lock(),
        clock=lambda: now[0],
        uuid_factory=uuid4,
        interfere=advance,
        data_path=tmp_path,
    )
    result = service.disagree(
        _agent_actor(),
        memory.Disagree(_SCOPE, left, right, Classification.INTERNAL, "different"),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert fired == [tmp_path]
    assert isinstance(result, Committed)
    assert _rows(tmp_path, "SELECT recorded_at FROM memory_disagreements") == [
        (canonical_timestamp(now[0]),)
    ]
    assert result.audit_receipt.recorded_at == now[0]


def test_hidden_resolution_does_not_make_disagreement_context_incomplete(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    from test_retrieval import (
        _OUTSIDER_ID,
        _insert_grant,
        _outsider_actor,
        _seed_outsider,
    )

    from cairn.authority.credentials import GrantOperation

    _seed(tmp_path)
    left, right = _ingest_facts(tmp_path, bodies=("left memory", "right memory"))
    _, evidence = _ingest_with_evidence(
        tmp_path,
        bodies=("restricted evidence",),
        classification=Classification.RESTRICTED,
    )
    disagreement = _disagree(tmp_path, left, right)
    assert isinstance(disagreement, Committed)
    resolution = _memory(tmp_path).resolve(
        _agent_actor(),
        memory.Resolve(
            _SCOPE,
            disagreement.value.relationship_id,
            evidence,
            left,
            "restricted conclusion",
        ),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(resolution, Committed)
    _seed_outsider(tmp_path)
    _insert_grant(
        tmp_path,
        grant_id=uuid4(),
        principal_id=_OUTSIDER_ID,
        read_clearance=Classification.INTERNAL,
        operations=frozenset({GrantOperation.RETRIEVE}),
    )
    result = _memory(tmp_path).recall(
        _outsider_actor(),
        memory.Recall(_SCOPE, "memory"),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, memory.RecallResult)
    assert len(result.hits) == 2 and len(result.disagreements) == 1
    assert result.resolutions == ()
    assert all(
        hit.has_disagreement and not hit.disagreement_context_incomplete
        for hit in result.hits
    )
    assert not result.budget_exhausted


def _damage_body(catalogue: Catalogue, path: Path, *facts: UUID) -> None:
    """A stored body that is not valid UTF-8, as disk damage or a
    write from outside Cairn leaves it."""
    name = catalogue.name_of(path)
    assert name is not None
    with catalogue.tamper(name, "data") as connection:
        for fact in facts:
            connection.execute(
                "UPDATE facts SET body = ? WHERE fact_id = ?", (b"\xff", str(fact))
            )


def test_recall_leaves_out_a_damaged_body_and_counts_it(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """The other facts of the scope still answer, for a query that matches
    and one that does not ask for matches, and the count is in no other."""
    _seed(tmp_path)
    good, damaged = (
        _ingest_facts(tmp_path, bodies=(body,))[0]
        for body in ("quartz calibration", "quartz damage")
    )
    assert _recall(tmp_path, "quartz").omitted.unreadable == 0
    _damage_body(catalogue, tmp_path, damaged)
    for result in (
        _recall(tmp_path, "quartz"),
        _recall(tmp_path, "unrelated"),
        _brief(tmp_path, "quartz"),
    ):
        assert [hit.fact.fact_id for hit in result.hits] == [good]
        assert result.omitted == memory_types.RecallOmitted(unreadable=1)
        assert not result.budget_exhausted
        assert memory_value(result.omitted)["unreadable"] == 1  # type: ignore[index]
    reader, logger = _memory(tmp_path), Mock()
    reader._logger = logger
    reader.recall(
        _agent_actor(),
        memory.Recall(_SCOPE, "quartz", 16384),
        correlation_id=_CORRELATION_ID,
    )
    # The operator is told, once and without the fact's identity.
    logger.emit.assert_called_once_with(
        LogEvent.FACT_BODY_UNREADABLE,
        level=logging.WARNING,
        transport=None,
        correlation_id=_CORRELATION_ID,
    )
    # A read of the fact itself still fails, and does not say it is absent.
    with pytest.raises(StoreError, match="^store_value_unreadable$"):
        _memory(tmp_path).history(
            _agent_actor(),
            memory_types.History(_SCOPE, damaged, 16384),
            correlation_id=_CORRELATION_ID,
        )


def _brief(path: Path, query: str) -> memory.RecallResult:
    result = _memory(path).recall(
        _agent_actor(),
        memory.Recall(_SCOPE, query, 16384, detail="brief"),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, memory.RecallResult)
    return result


def test_the_unreadable_count_covers_only_facts_the_caller_may_read(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """A damaged fact above the caller's clearance, in a sibling scope, not
    yet valid, invalidated or of a trust class not asked for is not told."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, segments=(), read_clearance=Classification.INTERNAL)
    hidden = (
        *_ingest_facts(
            tmp_path, bodies=("above",), classification=Classification.RESTRICTED
        ),
        *_ingest_facts(
            tmp_path, bodies=("beside",), scope=Scope(_SCOPE.realm, (_SIBLING_JOB,))
        ),
        *_ingest_facts(
            tmp_path, bodies=("later",), valid_from=_NOW + timedelta(days=1)
        ),
        *_ingest_facts(
            tmp_path, bodies=("other",), requested_trust=TrustClass.CANDIDATE
        ),
    )
    (gone,) = _ingest_facts(tmp_path, bodies=("gone",))
    _invalidate_fact(tmp_path, gone, now=_NOW)
    _damage_body(catalogue, tmp_path, *hidden, gone)
    result = _memory(tmp_path).recall(
        _agent_actor(),
        memory.Recall(
            _SCOPE,
            "anything",
            16384,
            frozenset({TrustClass.VALIDATED}),
            relevant_only=False,
        ),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, memory.RecallResult)
    assert result.hits == () and result.omitted == memory_types.RecallOmitted()
    # Without the filter the one of the other class is counted.
    assert _recall(tmp_path).omitted.unreadable == 1


def test_a_damaged_origin_leaves_its_promoted_fact_readable_and_attributed(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Attribution needs the origin's provenance, not its body."""
    _seed(tmp_path)
    (origin,), evidence = _ingest_with_evidence(tmp_path, bodies=("quartz origin",))
    outcome = _authority(tmp_path).promote(
        _agent_actor(),
        PromoteFacts((origin,), evidence, Scope(_SCOPE.realm, ()), None, "checked"),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(outcome, Committed)
    promoted = outcome.value.promotions[0][1]
    whole = {hit.fact.fact_id: hit for hit in _recall(tmp_path, "quartz").hits}
    _damage_body(catalogue, tmp_path, origin)
    (hit,) = _recall(tmp_path, "quartz").hits
    assert hit.fact.fact_id == promoted
    assert hit.source_principal_id == whole[promoted].source_principal_id is not None
    # So does the history of the promoted fact; the origin's own still fails.
    shown = _memory(tmp_path).history(
        _agent_actor(),
        memory_types.History(_SCOPE, promoted, 16384),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(shown, memory_types.MemoryHistory)
    assert promoted in {fact.fact.fact_id for fact in shown.facts}


def _naming(
    path: Path, kind: str, other: UUID, named: UUID, link: UUID, evidence: UUID
) -> Callable[[], object]:
    """One operation by the outsider that names ``named``."""
    actor, reader = _outsider_actor(), _memory(path)
    key: dict[str, Any] = {"correlation_id": _CORRELATION_ID}
    if kind == "history":
        return lambda: reader.history(actor, memory_types.History(_SCOPE, named), **key)
    if kind == "suggest":
        return lambda: reader.suggest(
            actor, Suggest(_SCOPE, fact_ids=(other, named)), **key
        )
    key["idempotency_key"] = uuid4()
    if kind == "disagree":
        return lambda: reader.disagree(
            actor,
            memory.Disagree(_SCOPE, other, named, Classification.INTERNAL, "differs"),
            **key,
        )
    if kind == "resolve":
        return lambda: reader.resolve(
            actor, memory.Resolve(_SCOPE, link, evidence, other, "settled"), **key
        )
    authority = _authority(path)
    if kind == "promote":
        return lambda: authority.promote(
            actor,
            PromoteFacts((other, named), evidence, _SCOPE, None, "checked"),
            **key,
        )
    return lambda: authority.invalidate(
        actor, InvalidateFacts((other, named), "withdrawn", None), **key
    )


def _damageable(path: Path) -> tuple[UUID, UUID, UUID, UUID]:
    """Two facts, their disagreement and their evidence, by the agent, and
    an outsider with every operation at the scope, cleared for internal."""
    _seed(path)
    (other, named), evidence = _ingest_with_evidence(path, bodies=("one", "two"))
    link = _disagree(path, other, named)
    assert isinstance(link, Committed)
    _seed_outsider(path)
    _insert_grant(
        path,
        grant_id=uuid4(),
        principal_id=_OUTSIDER_ID,
        read_clearance=Classification.INTERNAL,
    )
    return other, named, link.value.relationship_id, evidence


def _hide(catalogue: Catalogue, path: Path, fact: UUID, how: str) -> None:
    name = catalogue.name_of(path)
    assert name is not None
    column, value = (
        ("classification", "restricted")
        if how == "restricted"
        else ("scope_segments", canonical_segments_json((_SIBLING_JOB,)))
    )
    with catalogue.tamper(name, "data") as connection:
        connection.execute(
            f"UPDATE facts SET {column} = ? WHERE fact_id = ?", (value, str(fact))
        )


def _answer(path: Path, operation: Callable[[], object]) -> tuple[object, ...]:
    """What an operation answers, records and asks the database. Of its audit
    events only what every event has of its own is left out."""
    select = "SELECT event_id, canonical_event FROM audit_events"
    before = {row[0] for row in _rows(path, select)}
    with catalogue_scan.recording(path) as sent:
        outcome = operation()
    events = [
        json.loads(cast(bytes, event))
        for identity, event in _rows(path, select)
        if identity not in before
    ]
    assert events
    events.sort(key=lambda event: event["sequence"])
    for event in events:
        for own in ("event_id", "sequence", "previous_hash"):
            del event[own]
    return (
        outcome,
        events,
        [text for text, _ in sent.statements],
        [values for text, values in sent.statements if "FROM facts" in text],
    )


def _refusal(path: Path, operation: Callable[[], object]) -> tuple[object, ...]:
    """``_answer`` of a refused operation, without its receipt."""
    outcome, *rest = _answer(path, operation)
    assert isinstance(outcome, Rejected)
    return (outcome.failure, *rest)


@pytest.mark.parametrize(
    ("kind", "how"),
    [
        *(
            (kind, how)
            for kind in ("history", "suggest", "disagree", "resolve", "promote")
            for how in ("sibling", "restricted")
        ),
        # An invalidate grant has no clearance, so only the scope hides here.
        ("invalidate", "sibling"),
    ],
)
def test_damage_to_a_fact_the_caller_may_not_read_is_not_told(
    catalogue: Catalogue, tmp_path: Path, kind: str, how: str
) -> None:
    """The answer, the audit event and the statements are those for the same
    fact with its body intact."""
    other, named, link, evidence = _damageable(tmp_path)
    _hide(catalogue, tmp_path, named, how)
    operation = _naming(tmp_path, kind, other, named, link, evidence)
    intact = _refusal(tmp_path, operation)
    _damage_body(catalogue, tmp_path, named)
    assert _refusal(tmp_path, operation) == intact


@pytest.mark.parametrize(
    "kind", ["history", "suggest", "disagree", "resolve", "promote"]
)
def test_a_damaged_fact_the_caller_may_read_still_fails_the_read(
    catalogue: Catalogue, tmp_path: Path, kind: str
) -> None:
    other, named, link, evidence = _damageable(tmp_path)
    _damage_body(catalogue, tmp_path, named)
    with pytest.raises(StoreError, match="^store_value_unreadable$"):
        _naming(tmp_path, kind, other, named, link, evidence)()


def test_a_damaged_fact_is_invalidated_with_its_batch(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    other, named, link, evidence = _damageable(tmp_path)
    _damage_body(catalogue, tmp_path, named)
    outcome = _naming(tmp_path, "invalidate", other, named, link, evidence)()
    assert isinstance(outcome, Committed)
    assert {
        row[0] for row in _rows(tmp_path, "SELECT fact_id FROM fact_invalidations")
    } == {str(other), str(named)}


def test_an_author_corrects_its_own_damaged_fact(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Without an invalidate grant, and even where the replacement is damaged
    too: neither rule judges a body."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, segments=())
    old, new = _ingest_facts(
        tmp_path, bodies=("old", "new"), requested_trust=TrustClass.CANDIDATE
    )
    _revoke_row(tmp_path, _DATA_GRANT_ID)
    _insert_grant(
        tmp_path,
        grant_id=uuid4(),
        operations=frozenset({GrantOperation.RETRIEVE, GrantOperation.INGEST}),
    )
    _damage_body(catalogue, tmp_path, old, new)
    outcome = _authority(tmp_path).invalidate(
        _agent_actor(),
        InvalidateFacts((old,), "replaced", new),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
        expected_scope=_SCOPE,
        allow_own_supersession=True,
    )
    assert isinstance(outcome, Committed)


def test_a_damaged_replacement_does_not_block_an_ordinary_invalidation(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    other, named, _, _ = _damageable(tmp_path)
    _damage_body(catalogue, tmp_path, named)
    outcome = _authority(tmp_path).invalidate(
        _outsider_actor(),
        InvalidateFacts((other,), "replaced", named),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(outcome, Committed)


def test_a_new_fact_supersedes_a_damaged_one(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    other, named, _, _ = _damageable(tmp_path)
    _damage_body(catalogue, tmp_path, named)
    outcome = _authority(tmp_path).ingest(
        _agent_actor(),
        IngestAssertion(
            _SCOPE,
            Classification.INTERNAL,
            SourceType.AGENT_CLAIM,
            (FactDraft("three", None, None),),
        ),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
        supersedes=(Supersede((other, named), "replaced"),),
    )
    assert isinstance(outcome, Committed)


def _corrected(
    catalogue: Catalogue, path: Path
) -> tuple[Callable[[], object], Callable[[], None], UUID]:
    """A history of a fact that another replaced, what damages the reason of
    that correction, and the replacement."""
    other, named, _, _ = _damageable(path)
    outcome = _authority(path).invalidate(
        _agent_actor(),
        InvalidateFacts((other,), "replaced", named),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(outcome, Committed)

    def damage() -> None:
        name = catalogue.name_of(path)
        assert name is not None
        with catalogue.tamper(name, "data") as connection:
            connection.execute(
                "UPDATE fact_invalidations SET reason = ? WHERE fact_id = ?",
                (b"\xff", str(other)),
            )

    def history() -> object:
        return _memory(path).history(
            _outsider_actor(),
            memory_types.History(_SCOPE, other, 16384),
            correlation_id=_CORRELATION_ID,
        )

    return history, damage, named


@pytest.mark.parametrize("how", ["sibling", "restricted"])
def test_a_damaged_reason_of_a_hidden_correction_is_withheld_with_it(
    catalogue: Catalogue, tmp_path: Path, how: str
) -> None:
    history, damage, replacement = _corrected(catalogue, tmp_path)
    _hide(catalogue, tmp_path, replacement, how)
    intact = _answer(tmp_path, history)
    shown = intact[0]
    assert isinstance(shown, memory_types.MemoryHistory)
    assert len(shown.facts) == 1 and shown.corrections == ()
    damage()
    assert _answer(tmp_path, history) == intact


def test_a_damaged_reason_the_caller_may_read_still_fails_history(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    history, damage, _ = _corrected(catalogue, tmp_path)
    shown = history()
    assert isinstance(shown, memory_types.MemoryHistory)
    assert [correction.reason for correction in shown.corrections] == ["replaced"]
    damage()
    with pytest.raises(StoreError, match="^store_value_unreadable$"):
        history()


@pytest.mark.parametrize("may_read", [True, False])
@pytest.mark.parametrize("damaged", [1, 3])
def test_a_repeated_remember_answers_the_same_once_its_facts_are_damaged(
    catalogue: Catalogue, tmp_path: Path, may_read: bool, damaged: int
) -> None:
    """Its answer holds no body, so there is no damage to tell, and an author
    who may no longer read its facts learns of none."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, segments=())
    key = uuid4()

    def remember() -> object:
        outcome = _authority(tmp_path).ingest(
            _agent_actor(),
            IngestAssertion(
                _SCOPE,
                Classification.INTERNAL,
                SourceType.AGENT_CLAIM,
                tuple(FactDraft(body, None, None) for body in ("a", "b", "c")),
            ),
            idempotency_key=key,
            correlation_id=_CORRELATION_ID,
            reauthorise_at_commit=True,
            index_facts=True,
        )
        assert isinstance(outcome, Committed | Replayed)
        assert isinstance(outcome.value, SupersedingIngested)
        assert sorted(cast(tuple[int, ...], outcome.value.fact_indexes)) == [0, 1, 2]
        return outcome.value

    first = remember()
    assert isinstance(first, SupersedingIngested)
    if not may_read:
        _revoke_row(tmp_path, _DATA_GRANT_ID)
        _insert_grant(
            tmp_path, grant_id=uuid4(), operations=frozenset({GrantOperation.INGEST})
        )
    intact = _answer(tmp_path, remember)
    assert intact[0] == first
    _damage_body(catalogue, tmp_path, *first.fact_ids[:damaged])
    assert _answer(tmp_path, remember) == intact


@pytest.mark.parametrize("may_read", [False, True])
def test_the_damaged_reason_of_a_disagreement_is_told_only_to_its_readers(
    catalogue: Catalogue, tmp_path: Path, may_read: bool
) -> None:
    """Both facts are in the history through a correction; the disagreement
    between them was recorded in a scope the caller may not read, or not."""
    history, _, _ = _corrected(catalogue, tmp_path)
    name = catalogue.name_of(tmp_path)
    assert name is not None

    def change(column: str, value: object) -> None:
        with catalogue.tamper(name, "data") as connection:
            changed = connection.execute(
                f"UPDATE memory_disagreements SET {column} = ?", (value,)
            )
            assert changed.rowcount == 1

    if not may_read:
        change("scope_segments", canonical_segments_json((_SIBLING_JOB,)))
    intact = _answer(tmp_path, history)
    shown = intact[0]
    assert isinstance(shown, memory_types.MemoryHistory)
    assert (len(shown.facts), len(shown.disagreements)) == (2, int(may_read))
    change("reason", b"\xff")
    if may_read:
        left_out = history()
        assert isinstance(left_out, memory_types.MemoryHistory)
        assert left_out.corrections == shown.corrections
        assert left_out.disagreements == () and not left_out.budget_exhausted
        assert [f.disagreement_context_incomplete for f in left_out.facts] == [True] * 2
    else:
        assert _answer(tmp_path, history) == intact


_LINK_READS = ("recall", "recall-page", "suggest-observation", "suggest-fact")


def _link_read(path: Path, read: str, fact: UUID, logger: Mock) -> Any:
    """What ``read`` answers the outsider about the two facts of
    ``_damageable``."""
    reader = _memory(path)
    reader._logger = logger
    kwargs: dict[str, Any] = {"correlation_id": _CORRELATION_ID}
    if read == "recall":
        command = memory.Recall(_SCOPE, "one two", 16384)
        return reader.recall(_outsider_actor(), command, **kwargs)
    if read == "recall-page":
        pages = CairnMemoryPages(reader, SnapshotStore())
        return pages.recall_page(
            _outsider_actor(), RecallPage(_SCOPE, "one two"), **kwargs
        )
    asked = (
        Suggest(_SCOPE, observation="one two")
        if read == "suggest-observation"
        else Suggest(_SCOPE, fact_ids=(fact,))
    )
    return reader.suggest(_outsider_actor(), asked, **kwargs)


@pytest.mark.parametrize("read", _LINK_READS)
@pytest.mark.parametrize("text", ["disagreement", "resolution"])
@pytest.mark.parametrize("may_read", [True, False])
def test_one_damaged_link_fails_no_read_and_is_told_only_to_its_readers(
    catalogue: Catalogue, tmp_path: Path, read: str, text: str, may_read: bool
) -> None:
    other, _, link, evidence = _damageable(tmp_path)
    settled = _memory(tmp_path).resolve(
        _outsider_actor(),
        memory.Resolve(_SCOPE, link, evidence, other, "settled"),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(settled, Committed)
    damaged = link if text == "disagreement" else settled.value.relationship_id
    name = catalogue.name_of(tmp_path)
    assert name is not None

    def change(column: str, value: object) -> None:
        with catalogue.tamper(name, "data") as connection:
            changed = connection.execute(
                f"UPDATE memory_{text}s SET {column} = ? WHERE relationship_id = ?",
                (value, str(damaged)),
            )
            assert changed.rowcount == 1

    logger = Mock()

    def answer() -> Any:
        return _link_read(tmp_path, read, other, logger)

    if not may_read:
        change("classification", "restricted")
    answer()  # The first use of a store sends the store's own checks too.
    intact = _answer(tmp_path, answer)
    change("reason", b"\xff")
    if not may_read:
        assert _answer(tmp_path, answer) == intact
        assert logger.mock_calls == []
        return
    shown: Any = intact[0]
    result = answer()
    # The operator is told which, with no text of it.
    assert logger.emit.call_args_list
    for logged in logger.emit.call_args_list:
        assert logged == (
            (LogEvent.RELATIONSHIP_REASON_UNREADABLE,),
            {
                "level": logging.WARNING,
                "transport": None,
                "correlation_id": _CORRELATION_ID,
                "relationship_id": damaged,
            },
        )
    if read.startswith("suggest"):
        kept = [s for s in shown.items if s.kind != "related_disagreement"]
        assert len(kept) < len(shown.items)
        if text == "disagreement":
            assert [s.kind for s in result.items] == [s.kind for s in kept]
        flags = [f for s in result.items for f in s.facts]
    else:
        assert len(result.hits) == len(shown.hits) == 2
        assert len(shown.disagreements) == len(shown.resolutions) == 1
        assert len(result.disagreements) == int(text == "resolution")
        assert result.resolutions == () and not result.budget_exhausted
        flags = [getattr(hit, "memory", hit) for hit in result.hits]
        if read == "recall-page":
            assert result.context_incomplete and not shown.context_incomplete
    # A suggestion for one fact can have been the disagreement alone.
    assert flags or (read, text) == ("suggest-fact", "disagreement")
    assert all(f.disagreement_context_incomplete for f in flags)


def test_a_damaged_link_takes_its_place_within_the_record_limit(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Else a history cut at the limit would not say so."""
    other, named, _, _ = _damageable(tmp_path)
    for _ in range(2):
        assert isinstance(_disagree(tmp_path, other, named), Committed)

    def history() -> memory_types.MemoryHistory:
        result = _memory(tmp_path).history(
            _outsider_actor(),
            memory_types.History(_SCOPE, other, 16384),
            correlation_id=_CORRELATION_ID,
            _record_limit=4,
        )
        assert isinstance(result, memory_types.MemoryHistory)
        return result

    whole = history()
    assert (len(whole.facts), len(whole.disagreements)) == (2, 2)
    assert whole.budget_exhausted
    name = catalogue.name_of(tmp_path)
    assert name is not None
    with catalogue.tamper(name, "data") as connection:
        connection.execute(
            "UPDATE memory_disagreements SET reason = ? WHERE relationship_id = ?",
            (b"\xff", str(whole.disagreements[0].relationship_id)),
        )
    cut = history()
    assert cut.disagreements == whole.disagreements[1:]
    assert cut.budget_exhausted


@pytest.mark.parametrize("damaged", [False, True])
def test_a_repeated_remember_without_a_kept_hash_leaves_only_a_damaged_fact_unproved(
    catalogue: Catalogue, tmp_path: Path, damaged: bool
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, segments=())
    key = uuid4()

    def remember() -> SupersedingIngested:
        outcome = _authority(tmp_path).ingest(
            _agent_actor(),
            IngestAssertion(
                _SCOPE,
                Classification.INTERNAL,
                SourceType.AGENT_CLAIM,
                tuple(FactDraft(body, None, None) for body in ("a", "b", "c")),
            ),
            idempotency_key=key,
            correlation_id=_CORRELATION_ID,
            reauthorise_at_commit=True,
            index_facts=True,
        )
        assert isinstance(outcome, Committed | Replayed)
        assert isinstance(outcome.value, SupersedingIngested)
        return outcome.value

    first = remember()
    assert first.fact_indexes is not None and None not in first.fact_indexes
    name = catalogue.name_of(tmp_path)
    assert name is not None
    with catalogue.tamper(name, "data") as connection:
        lost = connection.execute(
            "DELETE FROM text_hashes WHERE fact_id = ?", (str(first.fact_ids[0]),)
        )
        assert lost.rowcount == 1
    if damaged:
        _damage_body(catalogue, tmp_path, first.fact_ids[0])
    expected = (None, *first.fact_indexes[1:]) if damaged else first.fact_indexes
    assert remember() == replace(first, fact_indexes=expected)
