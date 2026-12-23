"""Module-level proof of the I-77 ``Retrieve`` command (tasks 5 and 6).

Everything here drives the pipeline through ``CairnAuthority.retrieve``
with a scripted index adapter: the adapter is told exactly which candidate
identities to return, so every test states which facts the index *claims*
and asserts what the catalogue actually discloses — the I-79 filters, the
I-82 ordering and budget (including their hypothesis property proofs), the
scope and timing of pending projection work and the ``stale_index`` signal. The
mutation helpers clear the projection outbox afterwards, standing in for a
drained deliverer, so their facts read as indexed; the pending-work tests pass
``deliver=False`` to leave genuine lag behind. The hostile-adapter matrix
through the composed REST application is conformance's (P-46), not this
file's.
"""

import asyncio
import hashlib
import itertools
import json
import logging
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from typing import Any, NoReturn, cast
from unittest.mock import Mock, patch
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st
from support import catalogue_rows
from support.catalogue_fixture import Catalogue
from support.catalogue_rows import utf8
from support.store import catalogue_store
from support.store_scopes import Scopes, TrackedStore

from cairn.authority import lexical, retrieval
from cairn.authority.credentials import GrantOperation, PrincipalKind
from cairn.authority.custody import (
    FactDraft,
    IngestedProvenance,
    PromotedProvenance,
    SourceType,
)
from cairn.authority.gate import GRANT_SELECT, Actor, Fetch, fetch_from
from cairn.authority.grants import GrantRecord
from cairn.authority.mutations import (
    CairnAuthority,
    ExternalEvidenceReference,
    IngestAssertion,
    InvalidateFacts,
    PromoteFacts,
    _scope_shape_failure,
    _sorted_grants,
)
from cairn.authority.retrieval import (
    MAX_BUDGET_BYTES,
    MAX_QUERY_BYTES,
    RetrievalResult,
    Retrieve,
    RetrievedFact,
    UnrecordedRejected,
    _admitted,
    _assemble,
)
from cairn.catalogue.audit import (
    AuditEvent,
    ChainKind,
    Classification,
    Outcome,
    Scope,
    ScopeSegment,
    TrustClass,
    parse_canonical_audit_bytes,
)
from cairn.catalogue.store import (
    CatalogueStore,
    StoreCommitUnknown,
    StoreContention,
    StoreError,
    StoreFenced,
    StoreUnavailable,
)
from cairn.catalogue.transactions import (
    CatalogueTransactions,
    Committed,
    FailureCode,
    Rejected,
    RetryClass,
    StableFailure,
)
from cairn.evidence.adapter import (
    AtticAdapter,
    FetchedPayload,
    PayloadAbsent,
    PayloadCorrupt,
    PayloadStored,
)
from cairn.evidence.attic_common import AtticStorageError
from cairn.evidence.delivery import deliver_evidence_outbox
from cairn.evidence.pg_attic import PostgresAttic
from cairn.operations.metrics import Metrics
from cairn.projection.adapter import (
    FactProjected,
    IndexAdapter,
    ProjectedFactState,
    ProjectionFailed,
    QueryEmbeddingError,
)
from cairn.projection.embedding import QUERY_SECONDS
from cairn.projection.models import EMBEDDING_DIMENSION, TEST_EMBEDDING_SPACE
from cairn.projection.partition import canonical_partition, canonical_segments_json
from cairn.projection.pg_index import (
    DeterministicEmbedder,
    DeterministicEmbedding,
    PostgresIndex,
    PostgresIndexError,
)
from cairn.runtime.logging import LogEvent, SafeLogger, configure_logging
from cairn.screening import POLICY_VERSION, RULES, SecretScreen, audit_reason_code
from cairn.transports.v1.wire import failure_envelope

_INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
_TS = "2026-08-05T10:11:12.123456Z"
_NOW = datetime(2026, 8, 5, 10, 11, 12, 123456, tzinfo=UTC)
_EXPIRED_TS = "2026-08-01T00:00:00.000000Z"
_FUTURE_TS = "2027-01-01T00:00:00.000000Z"
_REALM = "acme"
_OTHER_REALM = "beta"

_JOB = ScopeSegment(kind="job", identifier="job-1")
_SIBLING_JOB = ScopeSegment(kind="job", identifier="job-2")
_TASK = ScopeSegment(kind="task", identifier="task-1")
_SCOPE = Scope(_REALM, (_JOB,))

_AGENT_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
_AGENT_CREDENTIAL_ID = UUID("aaaaaaaa-bbbb-4aaa-8aaa-aaaaaaaaaaaa")
_OUTSIDER_ID = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
_OUTSIDER_CREDENTIAL_ID = UUID("bbbbbbbb-cccc-4bbb-8bbb-bbbbbbbbbbbb")
_DATA_GRANT_ID = UUID("eeeeeeee-1111-4eee-8eee-eeeeeeeeeeee")
_SECOND_GRANT_ID = UUID("eeeeeeee-2222-4eee-8eee-eeeeeeeeeeee")

_CORRELATION_ID = UUID("88888888-8888-4888-8888-888888888888")

_ALL_CLASSIFICATIONS = frozenset(
    {Classification.PUBLIC, Classification.INTERNAL, Classification.RESTRICTED}
)
_DATA_OPERATIONS = frozenset(
    {
        GrantOperation.RETRIEVE,
        GrantOperation.INGEST,
        GrantOperation.PROMOTE,
        GrantOperation.INVALIDATE,
    }
)

_PEM_QUERY = (
    "-----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEAx7Rk2Pq9vT4mZc8LwYh1NbXs5Dfa0Ge"
)

# An identity the catalogue has never seen, for lagging-candidate cases.
_UNKNOWN_FACT_ID = UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")
_UNKNOWN_EVIDENCE_ID = UUID("dddddddd-eeee-4ddd-8ddd-dddddddddddd")

# The one payload every seeded assertion carries, so a scripted Attic can
# answer any fetch with bytes whose digest matches the catalogue's record.
_EVIDENCE_PAYLOAD = b"deterministic test evidence"


# --- harness -----------------------------------------------------------------


class _ScriptedIndex:
    """Returns exactly the candidates a test scripts, and proves the serving
    path never projects or clears."""

    def __init__(self, results: tuple[UUID, ...] = ()) -> None:
        self.results = results
        self.calls: list[tuple[str, int, tuple[str, ...]]] = []

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        raise AssertionError("the serving path must never project")

    def search(
        self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
    ) -> tuple[UUID, ...]:
        self.calls.append((query, limit, partition_keys))
        return self.results

    def clear(self, partition_keys: tuple[str, ...] | None) -> None:
        raise AssertionError("the serving path must never clear")


class _ScriptedAttic:
    """Returns exactly the evidence identities a test scripts, and answers
    every fetch with the one payload the seeded assertions carry — so the
    digest check passes and the scope, clearance and mapping rules are what
    the test is actually exercising. ``store`` is never reached: retrieval
    holds Attic read-only."""

    def __init__(
        self,
        results: tuple[UUID, ...] = (),
        *,
        payload: bytes = _EVIDENCE_PAYLOAD,
        search_raises: bool = False,
    ) -> None:
        self.results = results
        self.payload = payload
        self.search_raises = search_raises
        self.calls: list[tuple[str, int]] = []
        self.fetches: list[UUID] = []

    def store(
        self, evidence_id: UUID, payload: bytes
    ) -> PayloadStored | PayloadCorrupt:
        raise AssertionError("retrieval must never write to Attic")

    def fetch(
        self, evidence_id: UUID
    ) -> FetchedPayload | PayloadAbsent | PayloadCorrupt:
        self.fetches.append(evidence_id)
        return FetchedPayload(payload=self.payload)

    def search(self, query: str, limit: int) -> tuple[UUID, ...]:
        self.calls.append((query, limit))
        if self.search_raises:
            raise AtticStorageError("attic_search_failed")
        return self.results


def _uuid_seq(start: int) -> Callable[[], UUID]:
    counter = itertools.count(start)

    def factory() -> UUID:
        return UUID(f"{next(counter):08x}-0000-4000-8000-000000000000")

    return factory


_KEY_COUNTER = itertools.count(1)


def _next_key() -> UUID:
    return UUID(f"{next(_KEY_COUNTER):08x}-9999-4999-8999-999999999999")


# Each authority takes its own disjoint window of deterministic identities:
# the command factory starts at the window base and the transactions factory
# halfway up, so no two authorities in one test can mint the same event_id.
_UUID_SEEDS = itertools.count(0x20000000, 0x00100000)


def _authority(
    data_path: Path,
    *,
    now: datetime = _NOW,
    index: IndexAdapter | None = None,
    attic: AtticAdapter | None = None,
    metrics: Metrics | None = None,
    logger: SafeLogger | None = None,
) -> CairnAuthority:
    uuid_seed = next(_UUID_SEEDS)
    return CairnAuthority(
        catalogue_store(data_path),
        CatalogueTransactions(
            catalogue_store(data_path),
            writer_gate=threading.Lock(),
            clock=lambda: now,
            uuid_factory=_uuid_seq(uuid_seed + 0x00080000),
        ),
        clock=lambda: now,
        uuid_factory=_uuid_seq(uuid_seed),
        exact_evidence_enabled=True,
        screen=SecretScreen(),
        index=index,
        attic=attic,
        metrics=metrics,
        logger=logger,
    )


def _add_realm(data_path: Path, realm_id: str) -> None:
    with catalogue_rows.write(data_path) as connection:
        connection.execute(
            "INSERT INTO realms (realm_id, created_at) VALUES (?, ?)", (realm_id, _TS)
        )
        connection.execute(
            "INSERT INTO audit_heads "
            "(chain_kind, chain_identity, last_sequence, last_hash) "
            "VALUES ('realm', ?, 0, ?)",
            (realm_id, bytes(32)),
        )


def _seed_catalogue(
    data_path: Path,
    *,
    realms: tuple[str, ...] = (_REALM,),
    catalogue: Catalogue | None = None,
) -> None:
    """With ``catalogue``, the fixture makes the catalogue on both backends,
    so that ``catalogue.tamper`` reaches it by ``catalogue.name_of``."""
    if catalogue is None:
        catalogue_rows.create_at(data_path, _INSTANCE_ID, _NOW)
    else:
        catalogue.create_at(data_path, _INSTANCE_ID, _NOW)
    for realm_id in realms:
        _add_realm(data_path, realm_id)


def _insert_principal(
    data_path: Path,
    principal_id: UUID,
    *,
    label: str,
) -> None:
    with catalogue_rows.write(data_path) as connection:
        connection.execute(
            "INSERT INTO principals (principal_id, kind, label, created_at) "
            "VALUES (?, ?, ?, ?)",
            (str(principal_id), PrincipalKind.WORKLOAD.value, label, _TS),
        )


def _insert_credential(
    data_path: Path,
    credential_id: UUID,
    principal_id: UUID,
) -> None:
    with catalogue_rows.write(data_path) as connection:
        connection.execute(
            "INSERT INTO credentials "
            "(credential_id, principal_id, verifier, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, NULL)",
            (str(credential_id), str(principal_id), bytes(32), _TS),
        )


def _json_column(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _insert_grant(
    data_path: Path,
    *,
    grant_id: UUID = _DATA_GRANT_ID,
    principal_id: UUID = _AGENT_ID,
    realm_id: str = _REALM,
    segments: tuple[ScopeSegment, ...] = (_JOB,),
    operations: frozenset[GrantOperation] = _DATA_OPERATIONS,
    read_clearance: Classification = Classification.RESTRICTED,
    write_classifications: frozenset[Classification] = _ALL_CLASSIFICATIONS,
    expires_at: str | None = _FUTURE_TS,
) -> None:
    with catalogue_rows.write(data_path) as connection:
        connection.execute(
            "INSERT INTO grants (grant_id, principal_id, realm_id, scope_segments, "
            "operations, read_clearance, write_classifications, "
            "delegable_operations, issued_by, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)",
            (
                str(grant_id),
                str(principal_id),
                realm_id,
                _json_column([{"id": s.identifier, "kind": s.kind} for s in segments]),
                _json_column(sorted(op.value for op in operations)),
                read_clearance.value,
                _json_column(sorted(c.value for c in write_classifications)),
                expires_at,
                _TS,
            ),
        )


def _seed_agent(
    data_path: Path,
    *,
    segments: tuple[ScopeSegment, ...] = (_JOB,),
    read_clearance: Classification = Classification.RESTRICTED,
    expires_at: str | None = _FUTURE_TS,
) -> None:
    """A workload principal holding one live grant carrying all four data
    operations, ``retrieve`` included."""
    _insert_principal(data_path, _AGENT_ID, label="agent")
    _insert_credential(data_path, _AGENT_CREDENTIAL_ID, _AGENT_ID)
    _insert_grant(
        data_path,
        segments=segments,
        read_clearance=read_clearance,
        expires_at=expires_at,
    )


def _seed_outsider(data_path: Path) -> None:
    _insert_principal(data_path, _OUTSIDER_ID, label="outsider")
    _insert_credential(data_path, _OUTSIDER_CREDENTIAL_ID, _OUTSIDER_ID)


def _agent_actor() -> Actor:
    return Actor(principal_id=_AGENT_ID, credential_id=_AGENT_CREDENTIAL_ID)


def _retrieved_fact(fact_id: UUID, *, recorded_at: datetime) -> RetrievedFact:
    return RetrievedFact(
        fact_id=fact_id,
        body="body",
        scope=_SCOPE,
        classification=Classification.INTERNAL,
        trust=TrustClass.CANDIDATE,
        provenance=IngestedProvenance(assertion_id=fact_id),
        valid_from=None,
        valid_to=None,
        recorded_at=recorded_at,
        invalidated_at=None,
    )


def _outsider_actor() -> Actor:
    return Actor(principal_id=_OUTSIDER_ID, credential_id=_OUTSIDER_CREDENTIAL_ID)


def _rows(data_path: Path, sql: str) -> list[tuple[object, ...]]:
    return catalogue_rows.rows(data_path, sql)


def _audit_rows(data_path: Path) -> list[tuple[object, ...]]:
    return _rows(
        data_path,
        "SELECT chain_kind, action_kind, action_code, outcome, reason_code "
        "FROM audit_events ORDER BY chain_kind, sequence",
    )


def _last_realm_event(data_path: Path) -> AuditEvent:
    rows = _rows(
        data_path,
        "SELECT canonical_event FROM audit_events "
        "WHERE chain_kind = 'realm' ORDER BY sequence",
    )
    return parse_canonical_audit_bytes(cast(bytes, rows[-1][0]))


def _mark_projection_delivered(data_path: Path) -> None:
    """What a drained deliverer leaves behind: no undelivered rows. The
    mutation helpers below end with this so their facts read as indexed —
    the I-83 tests that need genuine lag skip the helpers' cleanup."""
    with catalogue_rows.write(data_path) as connection:
        connection.execute("DELETE FROM projection_outbox")


def _ingest_facts(
    data_path: Path,
    *,
    bodies: tuple[str, ...],
    now: datetime = _NOW,
    scope: Scope = _SCOPE,
    classification: Classification = Classification.INTERNAL,
    requested_trust: TrustClass = TrustClass.VALIDATED,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    deliver: bool = True,
) -> tuple[UUID, ...]:
    """Facts written through the real ingest path, returned in the receipt's
    sorted order. ``validated`` by default — the retrieval default the tests
    mostly exercise — which requires the evidence payload the shared grant's
    ``promote`` operation makes lawful."""
    command = IngestAssertion(
        scope=scope,
        classification=classification,
        source_type=SourceType.AGENT_CLAIM,
        facts=tuple(
            FactDraft(body=body, valid_from=valid_from, valid_to=valid_to)
            for body in bodies
        ),
        requested_trust=requested_trust,
        evidence_payload=(
            _EVIDENCE_PAYLOAD if requested_trust is TrustClass.VALIDATED else None
        ),
    )
    outcome = _authority(data_path, now=now).ingest(
        _agent_actor(),
        command,
        idempotency_key=_next_key(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(outcome, Committed)
    if deliver:
        _mark_projection_delivered(data_path)
    return outcome.value.fact_ids


def _ingest_with_evidence(
    data_path: Path,
    *,
    bodies: tuple[str, ...],
    scope: Scope = _SCOPE,
    classification: Classification = Classification.INTERNAL,
    now: datetime = _NOW,
) -> tuple[tuple[UUID, ...], UUID]:
    """As ``_ingest_facts``, but also returns the exact-evidence identity
    the assertion created — the identity a P-43 Attic candidate names."""
    command = IngestAssertion(
        scope=scope,
        classification=classification,
        source_type=SourceType.AGENT_CLAIM,
        facts=tuple(
            FactDraft(body=body, valid_from=None, valid_to=None) for body in bodies
        ),
        requested_trust=TrustClass.VALIDATED,
        evidence_payload=_EVIDENCE_PAYLOAD,
    )
    outcome = _authority(data_path, now=now).ingest(
        _agent_actor(),
        command,
        idempotency_key=_next_key(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(outcome, Committed)
    _mark_projection_delivered(data_path)
    assert outcome.value.evidence_id is not None
    return outcome.value.fact_ids, outcome.value.evidence_id


def _invalidate_fact(
    data_path: Path, fact_id: UUID, *, now: datetime, deliver: bool = True
) -> None:
    outcome = _authority(data_path, now=now).invalidate(
        _agent_actor(),
        InvalidateFacts(
            fact_ids=(fact_id,), reason="superseded in test", superseded_by=None
        ),
        idempotency_key=_next_key(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(outcome, Committed)
    if deliver:
        _mark_projection_delivered(data_path)


def _retrieve(
    data_path: Path,
    command: Retrieve,
    *,
    index: IndexAdapter | None,
    now: datetime = _NOW,
    actor: Actor | None = None,
    attic: AtticAdapter | None = None,
    metrics: Metrics | None = None,
    logger: SafeLogger | None = None,
) -> RetrievalResult | Rejected:
    return _authority(
        data_path, now=now, index=index, attic=attic, metrics=metrics, logger=logger
    ).retrieve(actor or _agent_actor(), command, correlation_id=_CORRELATION_ID)


def _command(
    *,
    scope: Scope = _SCOPE,
    query: str = "how did the build go",
    budget: int = 4096,
    trust_filters: frozenset[TrustClass] = frozenset(),
    as_of: datetime | None = None,
) -> Retrieve:
    return Retrieve(
        scope=scope,
        query=query,
        budget=budget,
        trust_filters=trust_filters,
        as_of=as_of,
    )


# === Authorisation and shape =================================================


def test_retrieve_denied_without_a_retrieve_grant(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """The instance chain, by the data-plane rule: an actor with no standing
    may not read — or meter — a realm chain through its own refusal."""
    _seed_catalogue(tmp_path)
    _seed_outsider(tmp_path)
    index = _ScriptedIndex()

    outcome = _retrieve(tmp_path, _command(), index=index)

    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.AUTHORISATION_DENIED
    assert outcome.audit_receipt.chain_kind is ChainKind.INSTANCE
    assert _audit_rows(tmp_path) == [
        ("instance", "data", "retrieve", "deny", "retrieve_grant_not_held")
    ]
    assert index.calls == []


def test_retrieve_denied_for_an_expired_grant(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, expires_at=_EXPIRED_TS)

    outcome = _retrieve(tmp_path, _command(), index=_ScriptedIndex())

    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.AUTHORISATION_DENIED


def test_a_grant_on_an_ancestor_scope_authorises_a_descendant_request(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, segments=())

    outcome = _retrieve(
        tmp_path,
        _command(scope=Scope(_REALM, (_JOB, _TASK))),
        index=_ScriptedIndex(),
    )

    assert isinstance(outcome, RetrievalResult)
    assert outcome.hits == ()


def test_a_grant_on_a_sibling_scope_does_not_authorise(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, segments=(_SIBLING_JOB,))

    outcome = _retrieve(tmp_path, _command(), index=_ScriptedIndex())

    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.AUTHORISATION_DENIED


def test_retrieve_in_an_unknown_realm_is_not_found(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)

    outcome = _retrieve(
        tmp_path, _command(scope=Scope("ghost", (_JOB,))), index=_ScriptedIndex()
    )

    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.NOT_FOUND
    assert _audit_rows(tmp_path) == [
        ("instance", "data", "retrieve", "deny", "realm_not_found")
    ]


def test_a_malformed_scope_is_settled_before_anything_else(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    scope = Scope(_REALM, (_JOB,))
    object.__setattr__(scope, "segments", (_JOB,) * 17)

    outcome = _retrieve(tmp_path, _command(scope=scope), index=_ScriptedIndex())

    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.INVALID_REQUEST
    assert _audit_rows(tmp_path) == [
        ("instance", "data", "retrieve", "deny", "invalid_scope")
    ]


# === The disabled posture (P-48) =============================================


def test_retrieve_without_an_index_is_retrieval_disabled(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """``invalid_request``, never a 503: no retry will ever help, which is
    exactly what the after-delay class would falsely promise."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)

    outcome = _retrieve(tmp_path, _command(), index=None)

    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.INVALID_REQUEST
    assert _audit_rows(tmp_path) == [
        ("realm", "data", "retrieve", "deny", "retrieval_disabled")
    ]


# === Value and limit validation ==============================================


def test_query_bounds_are_enforced_in_bytes(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    index = _ScriptedIndex()

    empty = _retrieve(tmp_path, _command(query=""), index=index)
    assert isinstance(empty, Rejected)
    assert empty.failure.code is FailureCode.INVALID_REQUEST

    # 4097 two-byte characters: 4097 code points, 8194 bytes — the bound is
    # bytes after encoding (I-30), not characters.
    oversize = _retrieve(tmp_path, _command(query="é" * 4097), index=index)
    assert isinstance(oversize, Rejected)
    assert oversize.failure.code is FailureCode.INVALID_REQUEST

    at_bound = _retrieve(tmp_path, _command(query="x" * MAX_QUERY_BYTES), index=index)
    assert isinstance(at_bound, RetrievalResult)

    assert [row[4] for row in _audit_rows(tmp_path) if row[3] == "deny"] == [
        "invalid_query",
        "query_too_large",
    ]
    assert len(index.calls) == 1


def test_a_query_with_no_utf8_form_is_refused_once_the_grant_is_proven(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """A lone surrogate. A caller without the grant is told of the grant."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    index = _ScriptedIndex()
    command = _command(query="private words \ud800")

    outcome = _retrieve(tmp_path, command, index=index)
    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.INVALID_REQUEST

    stranger = Actor(
        principal_id=UUID("99999999-1111-4999-8999-999999999999"),
        credential_id=UUID("99999999-2222-4999-8999-999999999999"),
    )
    denied = _retrieve(tmp_path, command, index=index, actor=stranger)
    assert isinstance(denied, Rejected)
    assert denied.failure.code is FailureCode.AUTHORISATION_DENIED

    assert index.calls == []
    assert {row[4] for row in _audit_rows(tmp_path)} == {
        "invalid_query",
        "retrieve_grant_not_held",
    }


def test_budget_bounds_are_enforced(catalogue: Catalogue, tmp_path: Path) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    index = _ScriptedIndex()

    for budget in (0, -1, MAX_BUDGET_BYTES + 1):
        outcome = _retrieve(tmp_path, _command(budget=budget), index=index)
        assert isinstance(outcome, Rejected)
        assert outcome.failure.code is FailureCode.INVALID_REQUEST

    assert index.calls == []
    assert {row[4] for row in _audit_rows(tmp_path)} == {"invalid_budget"}


def test_a_boolean_budget_is_refused(catalogue: Catalogue, tmp_path: Path) -> None:
    """``True`` is an ``int`` to the interpreter and must not be one here."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)

    outcome = _retrieve(tmp_path, _command(budget=True), index=_ScriptedIndex())

    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.INVALID_REQUEST


def test_a_non_trust_class_filter_member_is_refused(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    filters = cast(frozenset[TrustClass], frozenset({"validated"}))

    outcome = _retrieve(
        tmp_path, _command(trust_filters=filters), index=_ScriptedIndex()
    )

    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.INVALID_REQUEST
    assert _audit_rows(tmp_path) == [
        ("realm", "data", "retrieve", "deny", "invalid_trust_filter")
    ]


@pytest.mark.parametrize(
    "as_of",
    [
        pytest.param(datetime(2026, 8, 5, 10, 0, 0), id="naive"),  # noqa: DTZ001 — the point
        pytest.param(
            datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=1))), id="before-utc"
        ),
        pytest.param(
            datetime(9999, 12, 31, 23, 30, tzinfo=timezone(timedelta(hours=-1))),
            id="after-utc",
        ),
    ],
)
def test_an_unusable_as_of_is_refused(
    catalogue: Catalogue, tmp_path: Path, as_of: datetime
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)

    outcome = _retrieve(
        tmp_path,
        _command(as_of=as_of),
        index=_ScriptedIndex(),
    )

    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.INVALID_REQUEST
    assert _audit_rows(tmp_path) == [
        ("realm", "data", "retrieve", "deny", "invalid_timestamp")
    ]


# === Query screening (I-31) ==================================================


def test_a_secret_bearing_query_is_rejected_before_the_index_is_consulted(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    index = _ScriptedIndex()

    outcome = _retrieve(tmp_path, _command(query=_PEM_QUERY), index=index)

    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.SECRET_REJECTED
    assert outcome.failure.detail is not None
    assert outcome.failure.detail.policy == POLICY_VERSION
    assert outcome.failure.detail.rule in RULES
    assert outcome.failure.detail.field_path == "query"
    assert index.calls == []
    assert _audit_rows(tmp_path) == [
        (
            "realm",
            "data",
            "retrieve",
            "deny",
            audit_reason_code(outcome.failure.detail.rule),
        )
    ]


def test_no_query_text_reaches_the_audit_chain(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """The query is screened caller content (I-31): the allow event records
    scope, grant, disclosed identities and the filter fingerprint — never
    the query, on any outcome."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    needle = "zebra-needle-of-unusual-distinction"

    outcome = _retrieve(tmp_path, _command(query=needle), index=_ScriptedIndex())

    assert isinstance(outcome, RetrievalResult)
    for row in _rows(tmp_path, "SELECT canonical_event FROM audit_events"):
        assert needle.encode() not in cast(bytes, row[0])


# === Fan-out =================================================================


def test_the_index_is_asked_for_the_ancestry_chain_root_through_self(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, segments=())
    index = _ScriptedIndex()
    scope = Scope(_REALM, (_JOB, _TASK))

    outcome = _retrieve(
        tmp_path, _command(scope=scope, query="anything", budget=512), index=index
    )

    assert isinstance(outcome, RetrievalResult)
    assert index.calls == [
        (
            "anything",
            512,
            (
                canonical_partition(_REALM, canonical_segments_json(())),
                canonical_partition(_REALM, canonical_segments_json((_JOB,))),
                canonical_partition(_REALM, canonical_segments_json((_JOB, _TASK))),
            ),
        )
    ]


# === The catalogue read path =================================================


def test_a_reconciled_candidate_is_disclosed_with_its_stored_fields(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (fact_id,) = _ingest_facts(tmp_path, bodies=("the deploy pipeline is green",))

    outcome = _retrieve(
        tmp_path, _command(), index=_ScriptedIndex((fact_id,)), now=_NOW
    )

    assert isinstance(outcome, RetrievalResult)
    assert len(outcome.hits) == 1
    hit = outcome.hits[0]
    assert hit.fact_id == fact_id
    assert hit.body == "the deploy pipeline is green"
    assert hit.scope == _SCOPE
    assert hit.classification is Classification.INTERNAL
    assert hit.trust is TrustClass.VALIDATED
    assert isinstance(hit.provenance, IngestedProvenance)
    assert hit.valid_from is None
    assert hit.valid_to is None
    assert hit.recorded_at == _NOW
    assert hit.invalidated_at is None
    assert outcome.budget_consumed == len(hit.body.encode("utf-8"))
    assert outcome.budget_exhausted is False


def test_a_promoted_fact_disclosed_with_its_promotion_provenance(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (source_id,) = _ingest_facts(
        tmp_path, bodies=("observed once",), requested_trust=TrustClass.CANDIDATE
    )
    promote = _authority(tmp_path).promote(
        _agent_actor(),
        PromoteFacts(
            fact_ids=(source_id,),
            evidence=ExternalEvidenceReference(
                external_uri="https://ci.example.test/run/1",
                payload_digest=bytes(32),
            ),
            target_scope=None,
            target_classification=None,
            reason="verified against the run log",
        ),
        idempotency_key=_next_key(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(promote, Committed)
    _mark_projection_delivered(tmp_path)
    ((_, derived_id),) = promote.value.promotions

    outcome = _retrieve(tmp_path, _command(), index=_ScriptedIndex((derived_id,)))

    assert isinstance(outcome, RetrievalResult)
    assert len(outcome.hits) == 1
    provenance = outcome.hits[0].provenance
    assert isinstance(provenance, PromotedProvenance)
    assert provenance.derived_from == source_id
    assert provenance.promoted_by == _AGENT_ID
    assert provenance.evidence_id == promote.value.evidence_id


def test_an_unknown_candidate_is_discarded_without_a_public_failure(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (fact_id,) = _ingest_facts(tmp_path, bodies=("known",))

    outcome = _retrieve(
        tmp_path, _command(), index=_ScriptedIndex((_UNKNOWN_FACT_ID, fact_id))
    )

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == [fact_id]


def test_a_candidate_whose_stored_row_the_value_layer_refuses_is_discarded(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """The database checks the JSON array but admits malformed segment values
    such as ``[{"id":1,"kind":7}]``, which the value layer refuses. Such a candidate
    cannot be reconciled and is discarded without a public failure; offline
    verification (I-48), not retrieval, owns corruption reporting."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (good_fact,) = _ingest_facts(tmp_path, bodies=("intact fact",))
    hostile_fact = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
    rows = _rows(tmp_path, "SELECT assertion_id FROM assertions")
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute(
            "INSERT INTO facts (fact_id, realm_id, scope_segments, body, trust, "
            "classification, assertion_id, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(hostile_fact),
                _REALM,
                '[{"id":1,"kind":7}]',
                utf8("hostile body"),
                "validated",
                "internal",
                cast(str, rows[0][0]),
                _TS,
            ),
        )

    outcome = _retrieve(
        tmp_path, _command(), index=_ScriptedIndex((hostile_fact, good_fact))
    )

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == [good_fact]


def test_sibling_and_descendant_scope_facts_are_invisible(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """SCOPE-01's inherited-ancestor rule, enforced against the index's own
    claims: a request at ``job-1`` sees realm-root and own-scope facts, and
    neither a sibling's nor a descendant's, whatever the adapter returns."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, segments=())
    (root_fact,) = _ingest_facts(
        tmp_path, bodies=("root fact",), scope=Scope(_REALM, ())
    )
    (own_fact,) = _ingest_facts(tmp_path, bodies=("own fact",))
    (sibling_fact,) = _ingest_facts(
        tmp_path, bodies=("sibling fact",), scope=Scope(_REALM, (_SIBLING_JOB,))
    )
    (descendant_fact,) = _ingest_facts(
        tmp_path, bodies=("descendant fact",), scope=Scope(_REALM, (_JOB, _TASK))
    )

    outcome = _retrieve(
        tmp_path,
        _command(),
        index=_ScriptedIndex((root_fact, own_fact, sibling_fact, descendant_fact)),
    )

    assert isinstance(outcome, RetrievalResult)
    assert {hit.fact_id for hit in outcome.hits} == {root_fact, own_fact}


def test_a_cross_realm_candidate_is_invisible(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path, realms=(_REALM, _OTHER_REALM))
    _seed_agent(tmp_path)
    _insert_grant(
        tmp_path,
        grant_id=_SECOND_GRANT_ID,
        realm_id=_OTHER_REALM,
        segments=(_JOB,),
    )
    (acme_fact,) = _ingest_facts(tmp_path, bodies=("acme fact",))

    outcome = _retrieve(
        tmp_path,
        _command(scope=Scope(_OTHER_REALM, (_JOB,))),
        index=_ScriptedIndex((acme_fact,)),
    )

    assert isinstance(outcome, RetrievalResult)
    assert outcome.hits == ()


def test_trust_defaults_to_validated_and_widens_only_by_explicit_filter(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """TRUST-01 and TRUST-02's shape at module level: candidate and
    failed-approach facts exist and are indexed, and appear only when the
    request names their trust class."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (validated,) = _ingest_facts(tmp_path, bodies=("validated fact",))
    (candidate,) = _ingest_facts(
        tmp_path, bodies=("candidate fact",), requested_trust=TrustClass.CANDIDATE
    )
    (failed,) = _ingest_facts(
        tmp_path,
        bodies=("failed approach fact",),
        requested_trust=TrustClass.FAILED_APPROACH,
    )
    index = _ScriptedIndex((validated, candidate, failed))

    default = _retrieve(tmp_path, _command(), index=index)
    assert isinstance(default, RetrievalResult)
    assert {hit.fact_id for hit in default.hits} == {validated}

    widened = _retrieve(
        tmp_path,
        _command(
            trust_filters=frozenset({TrustClass.CANDIDATE, TrustClass.FAILED_APPROACH})
        ),
        index=index,
    )
    assert isinstance(widened, RetrievalResult)
    assert {hit.fact_id for hit in widened.hits} == {candidate, failed}


def test_the_classification_ceiling_is_the_maximum_across_covering_grants(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """I-80: the ceiling is derived server-side from the live ``retrieve``
    grants covering the request scope — an internal-clearance grant alone
    hides a restricted fact, and a second covering grant with restricted
    clearance admits it, with no caller-supplied field anywhere."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, read_clearance=Classification.INTERNAL)
    (fact_id,) = _ingest_facts(
        tmp_path,
        bodies=("restricted fact",),
        classification=Classification.RESTRICTED,
    )
    index = _ScriptedIndex((fact_id,))

    hidden = _retrieve(tmp_path, _command(), index=index)
    assert isinstance(hidden, RetrievalResult)
    assert hidden.hits == ()

    _insert_grant(
        tmp_path,
        grant_id=_SECOND_GRANT_ID,
        operations=frozenset({GrantOperation.RETRIEVE}),
        read_clearance=Classification.RESTRICTED,
    )
    admitted = _retrieve(tmp_path, _command(), index=index)
    assert isinstance(admitted, RetrievalResult)
    assert [hit.fact_id for hit in admitted.hits] == [fact_id]


def test_a_fact_recorded_after_as_of_is_invisible(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (fact_id,) = _ingest_facts(tmp_path, bodies=("late fact",), now=_NOW)

    outcome = _retrieve(
        tmp_path,
        _command(as_of=_NOW - timedelta(hours=1)),
        index=_ScriptedIndex((fact_id,)),
        now=_NOW + timedelta(hours=1),
    )

    assert isinstance(outcome, RetrievalResult)
    assert outcome.hits == ()


def test_world_validity_is_the_half_open_window(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    valid_from = _NOW + timedelta(hours=1)
    valid_to = _NOW + timedelta(hours=2)
    (fact_id,) = _ingest_facts(
        tmp_path,
        bodies=("windowed fact",),
        now=_NOW,
        valid_from=valid_from,
        valid_to=valid_to,
    )
    index = _ScriptedIndex((fact_id,))
    query_now = _NOW + timedelta(hours=3)

    before = _retrieve(tmp_path, _command(as_of=_NOW), index=index, now=query_now)
    inside = _retrieve(tmp_path, _command(as_of=valid_from), index=index, now=query_now)
    at_end = _retrieve(tmp_path, _command(as_of=valid_to), index=index, now=query_now)

    assert isinstance(before, RetrievalResult) and before.hits == ()
    assert isinstance(inside, RetrievalResult)
    assert [hit.fact_id for hit in inside.hits] == [fact_id]
    assert isinstance(at_end, RetrievalResult) and at_end.hits == ()


def test_point_in_time_recall_of_an_invalidated_fact(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """I-81: invisible at and after its invalidation — including at the
    default query-time ``as_of`` — and visible to an earlier ``as_of``.

    The earlier read discloses no ``invalidated_at``: P-42 admits the field
    only where the invalidation is visible at ``as_of``, and this one was
    recorded an hour after the instant the caller asked about. History
    reads as history, which means it does not read as the present.
    """
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    invalidated_at = _NOW + timedelta(hours=1)
    query_now = _NOW + timedelta(hours=2)
    (fact_id,) = _ingest_facts(tmp_path, bodies=("belief since ended",), now=_NOW)
    _invalidate_fact(tmp_path, fact_id, now=invalidated_at)
    index = _ScriptedIndex((fact_id,))

    at_query_time = _retrieve(tmp_path, _command(), index=index, now=query_now)
    at_invalidation = _retrieve(
        tmp_path, _command(as_of=invalidated_at), index=index, now=query_now
    )
    before = _retrieve(tmp_path, _command(as_of=_NOW), index=index, now=query_now)

    assert isinstance(at_query_time, RetrievalResult)
    assert at_query_time.hits == ()
    assert isinstance(at_invalidation, RetrievalResult)
    assert at_invalidation.hits == ()
    assert isinstance(before, RetrievalResult)
    assert [hit.fact_id for hit in before.hits] == [fact_id]
    assert before.hits[0].invalidated_at is None


def test_a_historical_hit_never_discloses_a_later_invalidation(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """P-42: a point-in-time read learns nothing recorded after the instant
    it asked about.

    The catalogue holds the invalidation throughout — the same fact is
    correctly withheld from a query at or after it — so what this pins is
    the disclosure boundary rather than the filter: the row exists, the
    filter reads it, and the wire does not carry it.
    """
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    invalidated_at = _NOW + timedelta(hours=1)
    (fact_id,) = _ingest_facts(tmp_path, bodies=("retracted later",), now=_NOW)
    _invalidate_fact(tmp_path, fact_id, now=invalidated_at)
    index = _ScriptedIndex((fact_id,))

    # Every as_of strictly before the invalidation, including the last
    # instant that still precedes it.
    for as_of in (_NOW, invalidated_at - timedelta(microseconds=1)):
        result = _retrieve(
            tmp_path,
            _command(as_of=as_of),
            index=index,
            now=invalidated_at + timedelta(hours=1),
        )

        assert isinstance(result, RetrievalResult)
        assert [hit.fact_id for hit in result.hits] == [fact_id]
        assert result.hits[0].invalidated_at is None


# === Ordering, budget and duplicates =========================================


def test_hits_are_ordered_by_recorded_at_ascending(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    times = [_NOW + timedelta(minutes=offset) for offset in (0, 1, 2)]
    facts = [
        _ingest_facts(tmp_path, bodies=(f"fact {n}",), now=times[n])[0]
        for n in range(3)
    ]

    outcome = _retrieve(
        tmp_path,
        _command(),
        index=_ScriptedIndex((facts[2], facts[0], facts[1])),
        now=_NOW + timedelta(hours=1),
    )

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == facts


def test_same_instant_hits_tie_break_on_fact_identity(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    # One assertion, two facts: identical recorded_at by construction. The
    # receipt is sorted by string identity — the I-82 tiebreak order.
    fact_ids = _ingest_facts(tmp_path, bodies=("first body", "second body"))

    outcome = _retrieve(
        tmp_path, _command(), index=_ScriptedIndex(tuple(reversed(fact_ids)))
    )

    assert isinstance(outcome, RetrievalResult)
    assert tuple(hit.fact_id for hit in outcome.hits) == fact_ids


def test_budget_assembly_stops_at_the_first_fact_that_does_not_fit(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """I-82: whole facts in deterministic order until the *next* would not
    fit — a later, smaller fact is not smuggled past the one that stopped
    assembly, or the result would depend on body sizes rather than order."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    times = [_NOW + timedelta(minutes=offset) for offset in (0, 1, 2)]
    first = _ingest_facts(tmp_path, bodies=("a" * 10,), now=times[0])[0]
    second = _ingest_facts(tmp_path, bodies=("b" * 20,), now=times[1])[0]
    third = _ingest_facts(tmp_path, bodies=("c" * 5,), now=times[2])[0]
    index = _ScriptedIndex((first, second, third))
    query_now = _NOW + timedelta(hours=1)

    truncated = _retrieve(tmp_path, _command(budget=16), index=index, now=query_now)
    assert isinstance(truncated, RetrievalResult)
    assert [hit.fact_id for hit in truncated.hits] == [first]
    assert truncated.budget_consumed == 10
    assert truncated.budget_exhausted is True

    exact = _retrieve(tmp_path, _command(budget=35), index=index, now=query_now)
    assert isinstance(exact, RetrievalResult)
    assert [hit.fact_id for hit in exact.hits] == [first, second, third]
    assert exact.budget_consumed == 35
    assert exact.budget_exhausted is False


def test_the_budget_counts_encoded_bytes_and_never_splits_a_fact(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    # Two characters, four UTF-8 bytes: a character-counting budget would
    # disclose it under a budget of three.
    (fact_id,) = _ingest_facts(tmp_path, bodies=("éé",))

    outcome = _retrieve(tmp_path, _command(budget=3), index=_ScriptedIndex((fact_id,)))

    assert isinstance(outcome, RetrievalResult)
    assert outcome.hits == ()
    assert outcome.budget_consumed == 0
    assert outcome.budget_exhausted is True


def test_duplicate_candidates_collapse_to_one_hit(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (fact_id,) = _ingest_facts(tmp_path, bodies=("once only",))

    outcome = _retrieve(
        tmp_path, _command(), index=_ScriptedIndex((fact_id, fact_id, fact_id))
    )

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == [fact_id]
    assert outcome.budget_consumed == len("once only")


# === The read's own audit event ==============================================


def test_a_successful_retrieve_appends_the_allow_event_and_nothing_else(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """The read-audit-events precedent on the data plane: one durable allow
    event naming scope, grant and the disclosed identities, a fingerprint of
    the filter parameters — and no idempotency record, because a read has no
    idempotency key to record."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    fact_ids = _ingest_facts(tmp_path, bodies=("first body", "second body"))
    as_of = _NOW + timedelta(minutes=30)
    command = _command(
        trust_filters=frozenset({TrustClass.VALIDATED}), as_of=as_of, budget=4096
    )
    idempotency_rows_before = _rows(
        tmp_path, "SELECT COUNT(*) FROM idempotency_records"
    )

    outcome = _retrieve(
        tmp_path,
        command,
        index=_ScriptedIndex(tuple(reversed(fact_ids))),
        now=_NOW + timedelta(hours=1),
    )

    assert isinstance(outcome, RetrievalResult)
    event = _last_realm_event(tmp_path)
    assert event.draft.action_code == "retrieve"
    assert event.draft.reason_code == "retrieval_completed"
    assert event.draft.grant_id == _DATA_GRANT_ID
    assert event.draft.requested_scope == _SCOPE
    assert event.draft.affected_fact_ids == fact_ids
    assert event.draft.idempotency_key is None
    expected_fingerprint = hashlib.sha256(
        b"cairn.retrieve.request/v1\x00"
        + json.dumps(
            {
                "as_of": "2026-08-05T10:41:12.123456Z",
                "budget": 4096,
                "trust_filters": ["validated"],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).digest()
    assert event.draft.safe_request_fingerprint == expected_fingerprint
    rows = _rows(tmp_path, "SELECT COUNT(*) FROM idempotency_records")
    assert rows == idempotency_rows_before


# === Pending projection work ====================================================


def _assert_pending_does_not_block(
    data_path: Path,
    outcome: RetrievalResult | Rejected,
    index: _ScriptedIndex,
) -> None:
    """Pending work still allows a retrieval and an index search."""
    retrieves = [row for row in _audit_rows(data_path) if row[2] == "retrieve"]
    assert isinstance(outcome, RetrievalResult)
    assert len(index.calls) == 1
    assert retrieves == [("realm", "data", "retrieve", "allow", "retrieval_completed")]


def test_undelivered_relevant_projection_work(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """Catalogue words find a fact whose projection has not yet been delivered."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (fact_id,) = _ingest_facts(tmp_path, bodies=("not yet projected",), deliver=False)
    index = _ScriptedIndex()

    outcome = _retrieve(tmp_path, _command(query="projected"), index=index)

    _assert_pending_does_not_block(tmp_path, outcome, index)
    if isinstance(outcome, RetrievalResult):
        assert [hit.fact_id for hit in outcome.hits] == [fact_id]


def test_pending_work_for_a_sibling_scope_does_not_block(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, segments=())
    (own_fact,) = _ingest_facts(tmp_path, bodies=("own fact",))
    _ingest_facts(
        tmp_path,
        bodies=("sibling fact",),
        scope=Scope(_REALM, (_SIBLING_JOB,)),
        deliver=False,
    )

    outcome = _retrieve(tmp_path, _command(), index=_ScriptedIndex((own_fact,)))

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == [own_fact]


def test_pending_ancestor_scope_work_and_a_descendant_request(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """Pending projection at the realm root still permits descendant retrieval."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, segments=())
    _ingest_facts(
        tmp_path, bodies=("root fact",), scope=Scope(_REALM, ()), deliver=False
    )
    index = _ScriptedIndex()

    outcome = _retrieve(tmp_path, _command(), index=index)

    _assert_pending_does_not_block(tmp_path, outcome, index)
    if isinstance(outcome, RetrievalResult):
        assert outcome.hits == ()


def test_pending_work_created_after_as_of_does_not_block(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """A row queued after the moment the caller asks about cannot make that
    moment's answer stale: I-83 bounds the check at or before ``as_of``."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (old_fact,) = _ingest_facts(tmp_path, bodies=("old fact",), now=_NOW)
    late = _NOW + timedelta(hours=1)
    _ingest_facts(tmp_path, bodies=("late fact",), now=late, deliver=False)

    outcome = _retrieve(
        tmp_path,
        _command(as_of=_NOW + timedelta(minutes=30)),
        index=_ScriptedIndex((old_fact,)),
        now=late + timedelta(minutes=1),
    )

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == [old_fact]


def test_an_undelivered_invalidation(catalogue: Catalogue, tmp_path: Path) -> None:
    """The catalogue hides the withdrawn fact the index still names."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (fact_id,) = _ingest_facts(tmp_path, bodies=("soon retracted",))
    _invalidate_fact(tmp_path, fact_id, now=_NOW + timedelta(minutes=5), deliver=False)
    index = _ScriptedIndex((fact_id,))

    outcome = _retrieve(
        tmp_path,
        _command(),
        index=index,
        now=_NOW + timedelta(minutes=10),
    )

    _assert_pending_does_not_block(tmp_path, outcome, index)
    if isinstance(outcome, RetrievalResult):
        assert outcome.hits == ()


# === stale_index observability (P-47) ========================================


def test_an_unknown_candidate_raises_the_stale_index_signal(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Operator signal, never a wire failure: the metric increments, the log
    event carries only the candidate UUID and the correlation id, and the
    response is served normally from the surviving candidates."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (fact_id,) = _ingest_facts(tmp_path, bodies=("intact fact",))
    metrics = Metrics()
    stream = StringIO()
    logger = configure_logging(stream)

    outcome = _retrieve(
        tmp_path,
        _command(),
        index=_ScriptedIndex((_UNKNOWN_FACT_ID, fact_id)),
        metrics=metrics,
        logger=logger,
    )

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == [fact_id]
    assert b"cairn_stale_index_total 1.0" in metrics.render()[0]
    lines = stream.getvalue().splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload == {
        "candidate_id": str(_UNKNOWN_FACT_ID),
        "correlation_id": str(_CORRELATION_ID),
        "event": "stale_index_candidate",
        "time": payload["time"],
    }


def test_discarded_but_present_candidates_raise_no_signal(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """P-47's line: lagging, invalidated, out-of-scope and trust-filtered
    candidates are ordinary I-79 discards — no metric, no log, nothing a
    caller or operator could mistake for corruption."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, segments=())
    (sibling_fact,) = _ingest_facts(
        tmp_path, bodies=("sibling fact",), scope=Scope(_REALM, (_SIBLING_JOB,))
    )
    (candidate_fact,) = _ingest_facts(
        tmp_path, bodies=("candidate fact",), requested_trust=TrustClass.CANDIDATE
    )
    (invalidated_fact,) = _ingest_facts(tmp_path, bodies=("ended fact",))
    _invalidate_fact(tmp_path, invalidated_fact, now=_NOW + timedelta(minutes=1))
    metrics = Metrics()
    stream = StringIO()
    logger = configure_logging(stream)

    outcome = _retrieve(
        tmp_path,
        _command(),
        index=_ScriptedIndex((sibling_fact, candidate_fact, invalidated_fact)),
        now=_NOW + timedelta(minutes=2),
        metrics=metrics,
        logger=logger,
    )

    assert isinstance(outcome, RetrievalResult)
    assert outcome.hits == ()
    assert b"cairn_stale_index_total 0.0" in metrics.render()[0]
    assert stream.getvalue() == ""


def test_a_value_layer_refused_row_is_not_the_stale_index_signal(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """Its identity exists, so what it evidences is catalogue corruption,
    which offline verification (I-48) owns — not index corruption."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    _ingest_facts(tmp_path, bodies=("anchor fact",))
    hostile_fact = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
    rows = _rows(tmp_path, "SELECT assertion_id FROM assertions")
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute(
            "INSERT INTO facts (fact_id, realm_id, scope_segments, body, trust, "
            "classification, assertion_id, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(hostile_fact),
                _REALM,
                '[{"id":1,"kind":7}]',
                utf8("hostile body"),
                "validated",
                "internal",
                cast(str, rows[0][0]),
                _TS,
            ),
        )
    metrics = Metrics()
    stream = StringIO()
    logger = configure_logging(stream)

    outcome = _retrieve(
        tmp_path,
        _command(),
        index=_ScriptedIndex((hostile_fact,)),
        metrics=metrics,
        logger=logger,
    )

    assert isinstance(outcome, RetrievalResult)
    assert outcome.hits == ()
    assert b"cairn_stale_index_total 0.0" in metrics.render()[0]
    assert stream.getvalue() == ""


# === Determinism =============================================================


def test_the_result_is_independent_of_the_adapter_candidate_order(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    times = [_NOW + timedelta(minutes=offset) for offset in (0, 1, 2)]
    facts = [
        _ingest_facts(tmp_path, bodies=(f"fact number {n}",), now=times[n])[0]
        for n in range(3)
    ]
    query_now = _NOW + timedelta(hours=1)
    command = _command(budget=30)

    first = _retrieve(
        tmp_path,
        command,
        index=_ScriptedIndex((facts[2], facts[0], facts[1])),
        now=query_now,
    )
    second = _retrieve(
        tmp_path,
        command,
        index=_ScriptedIndex((facts[1], facts[2], facts[0], facts[0])),
        now=query_now,
    )

    assert isinstance(first, RetrievalResult)
    assert isinstance(second, RetrievalResult)
    assert first == second


# === Property proofs (I-79 narrowing, I-82 assembly) =========================

_PROPERTY_INSTANTS = st.datetimes(
    min_value=datetime(2024, 1, 1),
    max_value=datetime(2030, 1, 1),
    timezones=st.just(UTC),
)
_PROPERTY_SEGMENTS = st.lists(
    st.sampled_from((_JOB, _SIBLING_JOB, _TASK)), max_size=3
).map(tuple)


@st.composite
def _property_facts(draw: st.DrawFn) -> RetrievedFact:
    recorded_at = draw(_PROPERTY_INSTANTS)
    return RetrievedFact(
        fact_id=draw(st.uuids(version=4)),
        body=draw(st.text(min_size=1, max_size=24)),
        scope=Scope(_REALM, draw(_PROPERTY_SEGMENTS)),
        classification=draw(st.sampled_from(Classification)),
        trust=draw(st.sampled_from(TrustClass)),
        provenance=IngestedProvenance(assertion_id=draw(st.uuids(version=4))),
        valid_from=draw(st.none() | _PROPERTY_INSTANTS),
        valid_to=draw(st.none() | _PROPERTY_INSTANTS),
        recorded_at=recorded_at,
        invalidated_at=draw(st.none() | _PROPERTY_INSTANTS),
    )


@given(
    fact=_property_facts(),
    request_segments=_PROPERTY_SEGMENTS,
    as_of=_PROPERTY_INSTANTS,
    narrow_trust=st.frozensets(st.sampled_from(TrustClass)),
    extra_trust=st.frozensets(st.sampled_from(TrustClass)),
    narrow_ceiling=st.integers(min_value=0, max_value=2),
    ceiling_raise=st.integers(min_value=0, max_value=2),
)
def test_no_filter_ever_widens_output(
    fact: RetrievedFact,
    request_segments: tuple[ScopeSegment, ...],
    as_of: datetime,
    narrow_trust: frozenset[TrustClass],
    extra_trust: frozenset[TrustClass],
    narrow_ceiling: int,
    ceiling_raise: int,
) -> None:
    """Trust filters and the clearance ceiling only ever narrow: a fact
    admitted under the stricter configuration is admitted under every
    weaker one, so no filter combination can surface a fact that a
    stricter request would have withheld."""
    scope = Scope(_REALM, request_segments)
    wide_trust = narrow_trust | extra_trust
    wide_ceiling = min(narrow_ceiling + ceiling_raise, 2)

    if _admitted(fact, scope, narrow_ceiling, narrow_trust, as_of):
        assert _admitted(fact, scope, wide_ceiling, wide_trust, as_of)


@given(
    facts=st.lists(_property_facts(), max_size=12, unique_by=lambda fact: fact.fact_id),
    budget=st.integers(min_value=1, max_value=120),
)
def test_budget_assembly_is_deterministic_and_never_splits_a_fact(
    facts: list[RetrievedFact], budget: int
) -> None:
    """I-82 as properties: assembly is a pure function of the admitted set
    and the budget — input order is irrelevant — its hits are exactly a
    prefix of the deterministic order, every disclosed body is counted
    whole, the total never exceeds the budget, and the exhausted flag is
    exactly "something admitted was withheld for budget"."""
    hits, consumed, exhausted = _assemble(facts, budget)
    again = _assemble(list(reversed(facts)), budget)

    assert (hits, consumed, exhausted) == again
    ordered = sorted(facts, key=lambda fact: (fact.recorded_at, str(fact.fact_id)))
    assert list(hits) == ordered[: len(hits)]
    assert consumed == sum(len(hit.body.encode("utf-8")) for hit in hits)
    assert consumed <= budget
    assert exhausted == (len(hits) < len(facts))
    if exhausted:
        blocking = ordered[len(hits)]
        assert consumed + len(blocking.body.encode("utf-8")) > budget


# === The Attic retrieval modality (P-43) =====================================


def test_evidence_01_an_attic_hit_maps_to_the_facts_of_its_assertion(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """`EVIDENCE-01`: an authorised exact-evidence hit at the requested
    scope is returned as the facts of its assertion, with their catalogue
    provenance — and never as payload bytes, which I-77's closed hit shape
    has no field for."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    fact_ids, evidence_id = _ingest_with_evidence(
        tmp_path, bodies=("evidence-backed claim",)
    )
    attic = _ScriptedAttic((evidence_id,))

    outcome = _retrieve(tmp_path, _command(), index=_ScriptedIndex(), attic=attic)

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == list(fact_ids)
    assert outcome.hits[0].body == "evidence-backed claim"
    assert isinstance(outcome.hits[0].provenance, IngestedProvenance)
    assert attic.calls == [("how did the build go", 4096)]


def test_evidence_01_reaches_evidence_at_an_ancestor_scope(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """The amended P-43 direction: evidence recorded at an ancestor of the
    request scope is in reach, exactly as an ancestor-scope fact is under
    SCOPE-01. The pre-amendment (audit-read) direction would discard it."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, segments=())
    fact_ids, evidence_id = _ingest_with_evidence(
        tmp_path, bodies=("root-scope claim",), scope=Scope(_REALM, ())
    )

    outcome = _retrieve(
        tmp_path,
        _command(scope=Scope(_REALM, (_JOB, _TASK))),
        index=_ScriptedIndex(),
        attic=_ScriptedAttic((evidence_id,)),
    )

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == list(fact_ids)


def test_evidence_02_sibling_descendant_and_cross_realm_hits_are_discarded(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """`EVIDENCE-02`, all three directions at once, with the adapter naming
    every one of them."""
    _seed_catalogue(tmp_path, realms=(_REALM, _OTHER_REALM))
    _seed_agent(tmp_path, segments=())
    _insert_grant(
        tmp_path, grant_id=_SECOND_GRANT_ID, realm_id=_OTHER_REALM, segments=()
    )
    _, sibling_evidence = _ingest_with_evidence(
        tmp_path, bodies=("sibling claim",), scope=Scope(_REALM, (_SIBLING_JOB,))
    )
    _, descendant_evidence = _ingest_with_evidence(
        tmp_path, bodies=("descendant claim",), scope=Scope(_REALM, (_JOB, _TASK))
    )
    _, cross_realm_evidence = _ingest_with_evidence(
        tmp_path, bodies=("other realm claim",), scope=Scope(_OTHER_REALM, ())
    )

    outcome = _retrieve(
        tmp_path,
        _command(),
        index=_ScriptedIndex(),
        attic=_ScriptedAttic(
            (sibling_evidence, descendant_evidence, cross_realm_evidence)
        ),
    )

    assert isinstance(outcome, RetrievalResult)
    assert outcome.hits == ()


def test_evidence_03_unknown_and_above_clearance_hits_are_discarded(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """`EVIDENCE-03`: an identity the catalogue never held and a record
    above the derived ceiling are both discarded, with no public failure
    distinguishing either from an ordinary empty result."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, read_clearance=Classification.INTERNAL)
    _, restricted_evidence = _ingest_with_evidence(
        tmp_path,
        bodies=("restricted claim",),
        classification=Classification.RESTRICTED,
    )

    outcome = _retrieve(
        tmp_path,
        _command(),
        index=_ScriptedIndex(),
        attic=_ScriptedAttic((_UNKNOWN_EVIDENCE_ID, restricted_evidence)),
    )

    assert isinstance(outcome, RetrievalResult)
    assert outcome.hits == ()


def test_an_attic_candidate_whose_payload_digest_mismatches_is_discarded(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """I-69's digest check still stands in front of the mapping: bytes that
    are not what the catalogue recorded disclose nothing, and raise the
    evidence digest-mismatch signal rather than a retrieval failure."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    _, evidence_id = _ingest_with_evidence(tmp_path, bodies=("claim",))
    metrics = Metrics()

    outcome = _retrieve(
        tmp_path,
        _command(),
        index=_ScriptedIndex(),
        attic=_ScriptedAttic((evidence_id,), payload=b"not the recorded bytes"),
        metrics=metrics,
    )

    assert isinstance(outcome, RetrievalResult)
    assert outcome.hits == ()
    assert b"cairn_evidence_digest_mismatch_total 1.0" in metrics.render()[0]


def test_attic_facts_face_the_identical_fact_filters(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """P-43's "each of which passes the identical I-79/I-80/I-81 fact
    filters": reaching a fact through evidence is not a way around trust or
    point-in-time visibility. The same assertion's facts are visible before
    invalidation and invisible after it, through the Attic path alone."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    fact_ids, evidence_id = _ingest_with_evidence(tmp_path, bodies=("ended claim",))
    invalidated_at = _NOW + timedelta(hours=1)
    _invalidate_fact(tmp_path, fact_ids[0], now=invalidated_at)
    attic = _ScriptedAttic((evidence_id,))
    query_now = invalidated_at + timedelta(hours=1)

    after = _retrieve(
        tmp_path, _command(), index=_ScriptedIndex(), attic=attic, now=query_now
    )
    before = _retrieve(
        tmp_path,
        _command(as_of=_NOW),
        index=_ScriptedIndex(),
        attic=attic,
        now=query_now,
    )

    assert isinstance(after, RetrievalResult)
    assert after.hits == ()
    assert isinstance(before, RetrievalResult)
    assert [hit.fact_id for hit in before.hits] == list(fact_ids)


def test_a_fact_reached_by_both_modalities_is_disclosed_once(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    fact_ids, evidence_id = _ingest_with_evidence(tmp_path, bodies=("one claim",))

    outcome = _retrieve(
        tmp_path,
        _command(query="claim"),
        index=_ScriptedIndex(fact_ids),
        attic=_ScriptedAttic((evidence_id,)),
    )

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == list(fact_ids)
    assert outcome.budget_consumed == len("one claim")


def test_the_two_modalities_are_merged_before_ordering_and_budget(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """I-82 governs the merged set, not each modality's share of it: an
    Attic-reached fact recorded first sorts first, and the budget is spent
    in that single order."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    early_facts, early_evidence = _ingest_with_evidence(
        tmp_path, bodies=("aaaa",), now=_NOW
    )
    (late_fact,) = _ingest_facts(
        tmp_path, bodies=("bbbb",), now=_NOW + timedelta(minutes=1)
    )

    outcome = _retrieve(
        tmp_path,
        _command(budget=6),
        index=_ScriptedIndex((late_fact,)),
        attic=_ScriptedAttic((early_evidence,)),
        now=_NOW + timedelta(hours=1),
    )

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == list(early_facts)
    assert outcome.budget_exhausted is True


def test_a_failing_attic_search_narrows_recall_without_failing_the_request(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """An Attic outage must not fail a retrieval the index can already
    answer: the index modality's hits are served unchanged."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (fact_id,) = _ingest_facts(tmp_path, bodies=("index-reachable fact",))

    outcome = _retrieve(
        tmp_path,
        _command(),
        index=_ScriptedIndex((fact_id,)),
        attic=_ScriptedAttic(search_raises=True),
    )

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == [fact_id]


def test_a_disabled_attic_is_simply_not_consulted(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """P-14's absence-not-null-object rule: with exact evidence disabled
    there is no adapter, retrieval runs the index modality alone, and the
    evidence-backed facts remain reachable through the index."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    fact_ids, _evidence_id = _ingest_with_evidence(tmp_path, bodies=("a claim",))

    outcome = _retrieve(
        tmp_path, _command(), index=_ScriptedIndex(fact_ids), attic=None
    )

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == list(fact_ids)


def test_external_custody_evidence_maps_to_no_facts(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """A reconciled record with no assertion — external-custody evidence a
    hostile adapter may name — maps to nothing and is dropped, rather than
    reaching for facts that do not exist."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (source_id,) = _ingest_facts(
        tmp_path, bodies=("observed once",), requested_trust=TrustClass.CANDIDATE
    )
    promote = _authority(tmp_path).promote(
        _agent_actor(),
        PromoteFacts(
            fact_ids=(source_id,),
            evidence=ExternalEvidenceReference(
                external_uri="https://ci.example.test/run/2",
                payload_digest=hashlib.sha256(_EVIDENCE_PAYLOAD).digest(),
            ),
            target_scope=None,
            target_classification=None,
            reason="verified against the run log",
        ),
        idempotency_key=_next_key(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(promote, Committed)
    _mark_projection_delivered(tmp_path)

    outcome = _retrieve(
        tmp_path,
        _command(),
        index=_ScriptedIndex(),
        attic=_ScriptedAttic((promote.value.evidence_id,)),
    )

    assert isinstance(outcome, RetrievalResult)
    assert outcome.hits == ()


def test_an_attic_returning_nothing_adds_nothing(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (fact_id,) = _ingest_facts(tmp_path, bodies=("index-only fact",))

    outcome = _retrieve(
        tmp_path,
        _command(),
        index=_ScriptedIndex((fact_id,)),
        attic=_ScriptedAttic(()),
    )

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == [fact_id]


# === The read boundary (slice 5, design note 4, decision 5) ==================


class _ProbedIndex(_ScriptedIndex):
    """As ``_ScriptedIndex``, recording the reads open at each search, and
    running ``meanwhile`` there when given: the point another request
    overlaps this one."""

    def __init__(
        self,
        scopes: Scopes,
        results: tuple[UUID, ...] = (),
        meanwhile: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(results)
        self.scopes = scopes
        self.meanwhile = meanwhile

    def search(
        self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
    ) -> tuple[UUID, ...]:
        self.scopes.at_index.append(self.scopes.reads)
        if self.meanwhile is not None:
            self.meanwhile()
        return super().search(query, limit, partition_keys)


class _ProbedAttic(_ScriptedAttic):
    """As ``_ScriptedAttic``, recording the reads open at each search and
    each fetch."""

    def __init__(self, scopes: Scopes, results: tuple[UUID, ...] = ()) -> None:
        super().__init__(results)
        self.scopes = scopes

    def search(self, query: str, limit: int) -> tuple[UUID, ...]:
        self.scopes.at_search.append(self.scopes.reads)
        return super().search(query, limit)

    def fetch(
        self, evidence_id: UUID
    ) -> FetchedPayload | PayloadAbsent | PayloadCorrupt:
        self.scopes.at_fetch.append(self.scopes.reads)
        return super().fetch(evidence_id)


# Pages past this raise, which retrieval swallows as a failed search, so
# that a paging loop that never ends fails its test instead of hanging it.
_PAGE_GUARD = 50


class _ProbedPagingAttic(_ProbedAttic):
    """As ``_ProbedAttic``, and ``SearchPaging``: each result's payload id
    is its place in ``results``, from 1, and the bound is the last. A page
    past ``_PAGE_GUARD`` raises, so that paging that never ends fails the
    test rather than hanging it."""

    def search_bound(self) -> int:
        self.scopes.at_search.append(self.scopes.reads)
        return len(self.results)

    def search_after(
        self, query: str, limit: int, after: int, through: int
    ) -> tuple[tuple[int, UUID], ...]:
        self.scopes.at_search.append(self.scopes.reads)
        if len(self.scopes.at_search) > _PAGE_GUARD:
            raise AssertionError("the paging did not end")
        numbered = tuple(enumerate(self.results, 1))
        return tuple(p for p in numbered if after < p[0] <= through)[:limit]


def _tracked_retrieve(
    data_path: Path,
    scopes: Scopes,
    command: Retrieve,
    *,
    index: _ScriptedIndex,
    attic: AtticAdapter | None,
    actor: Actor | None = None,
) -> RetrievalResult | Rejected:
    """As ``_retrieve``, with the authority's reads and its transactions'
    writes on one store counted in ``scopes``."""
    store = cast(CatalogueStore, TrackedStore(catalogue_store(data_path), scopes))
    seed = next(_UUID_SEEDS)
    authority = CairnAuthority(
        store,
        CatalogueTransactions(
            store,
            writer_gate=threading.Lock(),
            clock=lambda: _NOW,
            uuid_factory=_uuid_seq(seed + 0x00080000),
        ),
        clock=lambda: _NOW,
        uuid_factory=_uuid_seq(seed),
        exact_evidence_enabled=True,
        screen=SecretScreen(),
        index=index,
        attic=attic,
    )
    return authority.retrieve(
        actor or _agent_actor(), command, correlation_id=_CORRELATION_ID
    )


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("allow", "retrieval_completed"),
        ("paged", "retrieval_completed"),
        ("shape", "invalid_scope"),
        ("realm", "realm_not_found"),
        ("grant", "retrieve_grant_not_held"),
        ("value", "invalid_budget"),
        ("screen", None),
        ("pending", "retrieval_completed"),
    ],
)
def test_a_retrieve_holds_one_store_scope_at_a_time(
    catalogue: Catalogue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    reason: str | None,
) -> None:
    """Design note 4, build condition 3, as note 3a orders the reads:
    admission is one read, closed before the index, the Attic or the audit
    is reached; reconciliation's read and the final read D are each their
    own, D loading the index candidates and mapping the Attic's evidence.
    No read is open at the index's search, the Attic's search or any
    fetch, or when the audit write is entered. The pure scope-shape check
    runs before any connection is taken or has been; its refusal reads the
    instance identity in a read of its own. An Attic that pages (PR 5.4b)
    has its bound read, then is searched and reconciled in reads of their
    own per page: here, with pages of seven, a full page of seven unknown
    identities, then the claim's own short page. Pending projection
    does not prevent admission."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    _seed_outsider(tmp_path)
    fact_ids, evidence_id = _ingest_with_evidence(tmp_path, bodies=("a claim",))
    if case == "pending":
        _ingest_facts(tmp_path, bodies=("not yet projected",), deliver=False)
    malformed = Scope(_REALM, (_JOB,))
    object.__setattr__(malformed, "segments", (_JOB,) * 17)
    command = {
        "shape": _command(scope=malformed),
        "realm": _command(scope=Scope("ghost", (_JOB,))),
        "value": _command(budget=0),
        "screen": _command(query=_PEM_QUERY),
    }.get(case, _command())
    monkeypatch.setattr(retrieval, "_ATTIC_PAGE", 7)
    scopes = Scopes()
    index = _ProbedIndex(scopes, fact_ids)
    unknown = tuple(UUID(f"dddddddd-{n:04x}-4ddd-8ddd-dddddddddddd") for n in range(7))
    attic = (
        _ProbedPagingAttic(scopes, (*unknown, evidence_id))
        if case == "paged"
        else _ProbedAttic(scopes, (evidence_id,))
    )
    shape_checked: list[tuple[int, int]] = []
    shape_check = _scope_shape_failure

    def probed_shape_check(scope: Scope) -> str | None:
        shape_checked.append((scopes.held, scopes.opened))
        return shape_check(scope)

    monkeypatch.setattr(retrieval, "_scope_shape_failure", probed_shape_check)

    outcome = _tracked_retrieve(
        tmp_path,
        scopes,
        command,
        index=index,
        attic=attic,
        actor=_outsider_actor() if case == "grant" else None,
    )

    paged = case == "paged"
    allowed = case in ("allow", "paged", "pending")
    assert isinstance(outcome, RetrievalResult if allowed else Rejected)
    if allowed:
        assert [hit.fact_id for hit in cast(RetrievalResult, outcome).hits] == list(
            fact_ids
        )
    assert scopes.at_index == ([0] if allowed else [])
    assert scopes.at_search == ([0, 0, 0] if paged else [0] if allowed else [])
    assert scopes.at_fetch == ([0] if allowed else [])
    assert scopes.at_write == [0]
    assert shape_checked == [(0, 0)]
    assert scopes.most == 1
    # A, a reconciliation read per page, D.
    assert scopes.opened == (4 if paged else 3 if allowed else 1)
    if reason is not None:
        assert [row[4] for row in _audit_rows(tmp_path) if row[2] == "retrieve"] == [
            reason
        ]


def test_two_overlapping_retrieves_each_hold_one_store_scope(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Build condition 3's overlap: the first retrieve is held in its index
    search while a second runs to completion on the same store; each
    request still holds at most one store scope, and neither has a read
    open at the other's work."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    fact_ids, evidence_id = _ingest_with_evidence(tmp_path, bodies=("a claim",))
    first, second = Scopes(), Scopes()
    outcomes: list[RetrievalResult | Rejected] = []

    def overlap() -> None:
        outcomes.append(
            _tracked_retrieve(
                tmp_path,
                second,
                _command(),
                index=_ProbedIndex(second, fact_ids),
                attic=_ProbedAttic(second, (evidence_id,)),
            )
        )

    outcomes.append(
        _tracked_retrieve(
            tmp_path,
            first,
            _command(),
            index=_ProbedIndex(first, fact_ids, meanwhile=overlap),
            attic=_ProbedAttic(first, (evidence_id,)),
        )
    )

    assert len(outcomes) == 2
    for outcome in outcomes:
        assert isinstance(outcome, RetrievalResult)
        assert [hit.fact_id for hit in outcome.hits] == list(fact_ids)
    for scopes in (first, second):
        assert scopes.at_index == scopes.at_search == scopes.at_fetch == [0]
        assert scopes.at_write == [0]
        assert scopes.most == 1
        assert scopes.opened == 3


def test_the_assertion_mapping_is_chunked_and_crosses_a_chunk_boundary(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Build condition 1: the mapping binds at most ``_SELECT_CHUNK``
    evidence identities per statement, in one read, and returns the exact
    union of what every chunk reaches, each fact once. With the chunk made
    two, the first chunk alone reaches one fact, the second alone another,
    and a third is reached from both, through a copy of its evidence
    record in the second."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (first,), first_evidence = _ingest_with_evidence(tmp_path, bodies=("first",))
    (shared,), shared_evidence = _ingest_with_evidence(tmp_path, bodies=("shared",))
    (second,), second_evidence = _ingest_with_evidence(tmp_path, bodies=("second",))
    copy = UUID("dddddddd-0001-4ddd-8ddd-dddddddddddd")
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute(
            "INSERT INTO evidence_records (evidence_id, realm_id, "
            "scope_segments, classification, payload_digest, assertion_id, "
            "payload_length, external_uri, recorded_at) "
            "SELECT ?, realm_id, scope_segments, classification, "
            "payload_digest, assertion_id, payload_length, external_uri, "
            "recorded_at FROM evidence_records WHERE evidence_id = ?",
            (str(copy), str(shared_evidence)),
        )
    monkeypatch.setattr(retrieval, "_SELECT_CHUNK", 2)
    # Chunks: (first, shared) and (second, the shared copy).
    identities = (first_evidence, shared_evidence, second_evidence, copy)
    union = tuple(sorted((first, shared, second), key=str))
    sent: list[int] = []
    with catalogue_store(tmp_path).read() as connection:
        fetch = fetch_from(connection)

        def recording(
            sql: str, parameters: Sequence[object]
        ) -> tuple[tuple[object, ...], ...]:
            sent.append(len(parameters))
            return fetch(sql, parameters)

        assert retrieval._assertion_fact_ids(recording, identities) == union
    assert sent == [2, 2]

    outcome = _retrieve(
        tmp_path,
        _command(),
        index=_ScriptedIndex(),
        attic=_ScriptedAttic(identities),
    )
    assert isinstance(outcome, RetrievalResult)
    assert sorted((hit.fact_id for hit in outcome.hits), key=str) == list(union)


# === The cap after eligibility (PR 5.4b) ======================================
#
_TEST_PAGE = 2


class _CountedPostgresAttic(PostgresAttic):
    """PostgreSQL's real Attic, recording the bound read, the position,
    size and bound of each page asked for, how many matches each page
    returned, and each identity fetched."""

    def __init__(self, transactions: CatalogueTransactions) -> None:
        super().__init__(transactions)
        self.bounds: list[int] = []
        self.pages: list[tuple[int, int, int]] = []
        self.returned: list[int] = []
        self.fetched: list[UUID] = []

    def search_bound(self) -> int:
        self.bounds.append(super().search_bound())
        return self.bounds[-1]

    def search_after(
        self, query: str, limit: int, after: int, through: int
    ) -> tuple[tuple[int, UUID], ...]:
        self.pages.append((after, limit, through))
        if len(self.pages) > _PAGE_GUARD:
            raise AssertionError("the paging did not end")
        page = super().search_after(query, limit, after, through)
        self.returned.append(len(page))
        return page

    def fetch(
        self, evidence_id: UUID
    ) -> FetchedPayload | PayloadAbsent | PayloadCorrupt:
        self.fetched.append(evidence_id)
        return super().fetch(evidence_id)


def _attic_transactions(store: CatalogueStore) -> CatalogueTransactions:
    return CatalogueTransactions(
        store,
        writer_gate=threading.Lock(),
        clock=lambda: _NOW,
        uuid_factory=_uuid_seq(0x0E000000),
    )


def _attic_world(
    catalogue: Catalogue,
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    hidden: int,
    visible: tuple[str, ...] = ("y",),
) -> tuple[_CountedPostgresAttic, tuple[UUID, ...], tuple[UUID, ...]]:
    """A caller cleared for internal; ``hidden`` restricted assertions,
    stored first so that their payloads have the lower ids; then an
    internal assertion of each one-byte fact in ``visible``. Every payload
    is the same matching bytes, delivered to the backend's real Attic and,
    on PostgreSQL, made searchable by repair passes. The facts are
    reachable only through the Attic. The identities minted from the
    visible assertions on are the same in every world, so that two worlds'
    results compare whole. Returns the Attic, the hidden evidence and the
    visible evidence."""
    _seed_catalogue(path, catalogue=catalogue)
    _seed_agent(path, read_clearance=Classification.INTERNAL)
    hidden_evidence = tuple(
        _ingest_with_evidence(
            path, bodies=(f"h{n}",), classification=Classification.RESTRICTED
        )[1]
        for n in range(hidden)
    )
    monkeypatch.setattr(
        sys.modules[__name__], "_UUID_SEEDS", itertools.count(0x0F000000, 0x00100000)
    )
    visible_evidence = tuple(
        _ingest_with_evidence(path, bodies=(body,))[1] for body in visible
    )
    transactions = _attic_transactions(catalogue_store(path))
    attic = _CountedPostgresAttic(transactions)
    assert (
        deliver_evidence_outbox(transactions, attic, clock=lambda: _NOW).remaining == 0
    )
    assert any(attic.repair_search(logger=None)[1] == 0 for _ in range(20))
    return attic, hidden_evidence, visible_evidence


def _realm_sequence(path: Path) -> int:
    rows = _rows(
        path,
        "SELECT max(sequence) FROM audit_events WHERE chain_kind = 'realm'",
    )
    return cast(int, rows[0][0])


def _attic_retrieve(
    path: Path, attic: AtticAdapter, scopes: Scopes | None = None
) -> tuple[RetrievalResult, tuple[UUID, ...]]:
    """A retrieve at a budget of one byte whose query every payload
    matches, its store scopes counted in ``scopes`` when given, and the
    fact identities of the one realm event it appends, which is its allow
    event."""
    before = _realm_sequence(path)
    command = _command(query="deterministic", budget=1)
    outcome = (
        _retrieve(path, command, index=_ScriptedIndex(), attic=attic)
        if scopes is None
        else _tracked_retrieve(
            path, scopes, command, index=_ScriptedIndex(), attic=attic
        )
    )
    assert isinstance(outcome, RetrievalResult)
    assert _realm_sequence(path) == before + 1
    event = _last_realm_event(path).draft
    assert (
        event.action_code,
        event.outcome,
        event.reason_code,
        event.affected_fact_ids,
    ) == (
        "retrieve",
        Outcome.ALLOW,
        "retrieval_completed",
        tuple(sorted((hit.fact_id for hit in outcome.hits), key=str)),
    )
    return outcome, event.affected_fact_ids


def _payload_ids(path: Path) -> list[int]:
    """PostgreSQL's payload ids, ascending."""
    rows = _rows(path, "SELECT id FROM attic_payloads ORDER BY id")
    return [cast(int, row[0]) for row in rows]


def _page_starts(ids: list[int], through: int) -> list[int]:
    """Where pages of ``_TEST_PAGE`` over these matches start, up to the
    bound: 0, then after each full page's last id below it."""
    return [0, *(i for i in ids[_TEST_PAGE - 1 :: _TEST_PAGE] if i < through)]


@pytest.mark.parametrize("hidden", [1, 5])
def test_an_unseen_earlier_attic_match_does_not_displace_a_visible_hit(
    catalogue: Catalogue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hidden: int,
) -> None:
    """The security review's P1 on PR 5.4, with pages of two matches: one
    restricted match shares the visible fact's page; five fill two whole
    pages of rejected candidates before it. On PostgreSQL the response is
    the one it is with no restricted match: the same hits in the same
    order, the same budget fields and the same fact identities in the allow
    event; the bound is read once, each page is of the fixed size, starts
    after the last payload of the one before and stops at the bound, and
    no restricted payload is fetched."""
    monkeypatch.setattr(retrieval, "_ATTIC_PAGE", _TEST_PAGE)
    alone_attic, _, _ = _attic_world(
        catalogue, tmp_path / "alone", monkeypatch, hidden=0
    )
    attic, hidden_evidence, _ = _attic_world(
        catalogue, tmp_path / "hidden", monkeypatch, hidden=hidden
    )

    alone, alone_audited = _attic_retrieve(tmp_path / "alone", alone_attic)
    seen, seen_audited = _attic_retrieve(tmp_path / "hidden", attic)

    assert [hit.body for hit in alone.hits] == ["y"]
    assert (alone.budget_consumed, alone.budget_exhausted) == (1, False)
    assert not set(attic.fetched) & set(hidden_evidence)
    if isinstance(attic, _CountedPostgresAttic):
        assert (seen, seen_audited) == (alone, alone_audited)
        ids = _payload_ids(tmp_path / "hidden")
        assert attic.bounds == [ids[-1]]
        whole = hidden // _TEST_PAGE
        starts = [0, *(ids[n * _TEST_PAGE - 1] for n in range(1, whole + 1))]
        assert attic.pages == [(at, _TEST_PAGE, ids[-1]) for at in starts]
    else:
        assert (seen.hits, seen.budget_consumed, seen_audited) == ((), 0, ())
        assert attic.searches == [("deterministic", 1)]


@pytest.mark.parametrize("hidden", [4, 5])
def test_an_attic_search_whose_every_match_is_unseen_ends_with_no_hit(
    catalogue: Catalogue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hidden: int,
) -> None:
    """Restricted matches and nothing else, with pages of two, and every
    store scope of the retrieve counted. On PostgreSQL the bound is read
    once and the paging ends at the bound (after two full pages of four) or
    at a page that is not full (one match after five); the store reads are
    the admission and the final read D, the bound's, and one search and
    one reconciliation admission per page, not per match, one at a time.
    The scan fetches no restricted payload."""
    monkeypatch.setattr(retrieval, "_ATTIC_PAGE", _TEST_PAGE)
    world, _, _ = _attic_world(
        catalogue, tmp_path, monkeypatch, hidden=hidden, visible=()
    )
    scopes = Scopes()
    attic = world
    if isinstance(world, _CountedPostgresAttic):
        tracked = TrackedStore(catalogue_store(tmp_path), scopes)
        attic = _CountedPostgresAttic(
            _attic_transactions(cast(CatalogueStore, tracked))
        )

    outcome, audited = _attic_retrieve(tmp_path, attic, scopes)

    assert (outcome.hits, outcome.budget_consumed, audited) == ((), 0, ())
    assert attic.fetched == []
    assert scopes.most == 1
    if isinstance(attic, _CountedPostgresAttic):
        ids = _payload_ids(tmp_path)
        assert attic.bounds == [ids[-1]]
        starts = _page_starts(ids, ids[-1])
        assert attic.pages == [(at, _TEST_PAGE, ids[-1]) for at in starts]
        pages = len(starts)
        assert pages == -(-hidden // _TEST_PAGE) < hidden
        # Admission and the final read D, the bound, then a search and a
        # reconciliation admission per page; no fetch.
        assert scopes.opened == 2 + 1 + 2 * pages
    else:
        assert attic.searches == [("deterministic", 1)]
        assert scopes.opened == 3


def test_a_one_byte_budget_fetches_one_of_a_pages_eligible_candidates(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three eligible one-byte facts, all returned by one page of the real
    size: at a budget of one byte only the first payload is fetched, and
    its fact is the hit."""
    attic, _, visible = _attic_world(
        catalogue, tmp_path, monkeypatch, hidden=0, visible=("y", "z", "w")
    )

    outcome, _ = _attic_retrieve(tmp_path, attic)

    assert [hit.body for hit in outcome.hits] == ["y"]
    assert attic.fetched == [visible[0]]
    if isinstance(attic, _CountedPostgresAttic):
        bound = _payload_ids(tmp_path)[-1]
        assert attic.pages == [(0, retrieval._ATTIC_PAGE, bound)]
        assert attic.returned == [3]


# === Read D and the failure rule (PostgreSQL slice 6, design note 3a) =========
#
# Retrieve admits in read A, asks the index with no read open, reconciles the
# Attic's evidence under A's ceiling, then decides everything disclosed and
# audited in one final read D that re-evaluates the caller's grants and
# ceiling. Changes after admission are made inside an adapter
# double by W, on stores of its own: a grant revocation is fixture injection,
# a direct row insert that no principal is authorised to make, while W's
# ingest and invalidation go through the authority under W's own grant. W
# records each receipt or exception, re-raises nothing, and the test asserts
# the exact list after the request returns. The request has a
# correlation id of its own, so that its events are told from W's and the
# fixture's.

_REQUEST_CID = UUID("88888888-0000-4888-8888-000000000001")
_WRITER_CID = UUID("88888888-0000-4888-8888-000000000002")
_WRITER_ID = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
_WRITER_CREDENTIAL_ID = UUID("cccccccc-dddd-4ccc-8ccc-cccccccccccc")
_WRITER_GRANT_ID = UUID("eeeeeeee-3333-4eee-8eee-eeeeeeeeeeee")


def _seed_writer(data_path: Path) -> None:
    _insert_principal(data_path, _WRITER_ID, label="writer")
    _insert_credential(data_path, _WRITER_CREDENTIAL_ID, _WRITER_ID)
    _insert_grant(
        data_path,
        grant_id=_WRITER_GRANT_ID,
        principal_id=_WRITER_ID,
        segments=(),
        operations=frozenset(
            {GrantOperation.INGEST, GrantOperation.PROMOTE, GrantOperation.INVALIDATE}
        ),
    )


def _revoke_row(data_path: Path, grant_id: UUID, *, by: UUID | None = None) -> None:
    with catalogue_rows.write(data_path) as connection:
        connection.execute(
            "INSERT INTO grant_revocations "
            "(grant_id, revoked_at, revoked_by, reason_code) VALUES (?, ?, ?, ?)",
            (str(grant_id), _TS, None if by is None else str(by), "test_revocation"),
        )


class _Writer:
    """W: on its own stores, at the request's clock, with its own
    correlation id; each receipt or exception recorded in order. Its ingest
    and invalidation are authorised by W's grant; ``revoke`` is fixture
    injection, not an act of W's authority."""

    def __init__(self, data_path: Path) -> None:
        self.data_path = data_path
        self.receipts: list[object] = []
        base = next(_UUID_SEEDS)  # a window of its own, as every authority's
        self._authority = CairnAuthority(
            catalogue_store(data_path),
            CatalogueTransactions(
                catalogue_store(data_path),
                writer_gate=threading.Lock(),
                clock=lambda: _NOW,
                uuid_factory=_uuid_seq(base + 0x00080000),
            ),
            clock=lambda: _NOW,
            uuid_factory=_uuid_seq(base),
            exact_evidence_enabled=True,
            screen=SecretScreen(),
        )
        self._actor = Actor(
            principal_id=_WRITER_ID, credential_id=_WRITER_CREDENTIAL_ID
        )

    def revoke(self, grant_id: UUID) -> None:
        """Fixture injection: the revocation row inserted directly, with no
        revoker, as no authorised operation of W's."""
        try:
            _revoke_row(self.data_path, grant_id)
            self.receipts.append(("revoked", grant_id))
        except Exception as error:  # recorded, asserted after the request
            self.receipts.append(error)

    def ingest(self, body: str) -> tuple[tuple[UUID, ...], UUID | None]:
        """A validated internal fact with its exact evidence; its fact ids
        and evidence id, or nothing if the ingest did not commit."""
        try:
            outcome = self._authority.ingest(
                self._actor,
                IngestAssertion(
                    scope=_SCOPE,
                    classification=Classification.INTERNAL,
                    source_type=SourceType.AGENT_CLAIM,
                    facts=(FactDraft(body=body, valid_from=None, valid_to=None),),
                    requested_trust=TrustClass.VALIDATED,
                    evidence_payload=_EVIDENCE_PAYLOAD,
                ),
                idempotency_key=_next_key(),
                correlation_id=_WRITER_CID,
            )
        except Exception as error:
            self.receipts.append(error)
            return (), None
        self.receipts.append(outcome)
        if not isinstance(outcome, Committed):
            return (), None
        return outcome.value.fact_ids, outcome.value.evidence_id

    def invalidate(self, fact_id: UUID) -> None:
        """Invalidated at the request's clock, which is its ``as_of``."""
        try:
            self.receipts.append(
                self._authority.invalidate(
                    self._actor,
                    InvalidateFacts((fact_id,), "superseded meanwhile", None),
                    idempotency_key=_next_key(),
                    correlation_id=_WRITER_CID,
                )
            )
        except Exception as error:
            self.receipts.append(error)


class _HookedIndex(_ScriptedIndex):
    """As ``_ScriptedIndex``, running ``meanwhile`` inside the search before
    it answers, or raising when ``fails``; ``scopes``, when given, records
    the reads open at the search."""

    def __init__(
        self,
        results: tuple[UUID, ...] = (),
        *,
        scopes: Scopes | None = None,
        fails: bool = False,
    ) -> None:
        super().__init__(results)
        self.meanwhile: Callable[[], None] | None = None
        self.scopes = scopes
        self.fails = fails

    def search(
        self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
    ) -> tuple[UUID, ...]:
        if self.scopes is not None:
            self.scopes.at_index.append(self.scopes.reads)
        if self.meanwhile is not None:
            self.meanwhile()
        found = super().search(query, limit, partition_keys)
        if self.fails:
            raise TimeoutError("index wait elapsed")
        return found


class _HookedAttic(_ScriptedAttic):
    """As ``_ScriptedAttic``, running ``meanwhile`` inside the search before
    it answers, or inside the fetch numbered ``at_fetch`` (from 1)."""

    def __init__(
        self, results: tuple[UUID, ...] = (), *, at_fetch: int | None = None
    ) -> None:
        super().__init__(results)
        self.meanwhile: Callable[[], None] | None = None
        self.at_fetch = at_fetch

    def search(self, query: str, limit: int) -> tuple[UUID, ...]:
        if self.at_fetch is None and self.meanwhile is not None:
            self.meanwhile()
        return super().search(query, limit)

    def fetch(
        self, evidence_id: UUID
    ) -> FetchedPayload | PayloadAbsent | PayloadCorrupt:
        fetched = super().fetch(evidence_id)
        if len(self.fetches) == self.at_fetch and self.meanwhile is not None:
            self.meanwhile()
        return fetched


def _request(
    data_path: Path, index: _ScriptedIndex, attic: AtticAdapter | None
) -> RetrievalResult | Rejected:
    return _authority(data_path, index=index, attic=attic).retrieve(
        _agent_actor(), _command(), correlation_id=_REQUEST_CID
    )


def _events(data_path: Path, correlation_id: UUID) -> list[AuditEvent]:
    rows = _rows(
        data_path,
        "SELECT canonical_event FROM audit_events ORDER BY chain_kind, sequence",
    )
    events = [parse_canonical_audit_bytes(bytes(cast(bytes, r[0]))) for r in rows]
    return [e for e in events if e.draft.correlation_id == correlation_id]


def _allowed_ids(data_path: Path, outcome: RetrievalResult | Rejected) -> list[UUID]:
    """The hits, sorted, after asserting the request's one event is an
    allow recording exactly them."""
    assert isinstance(outcome, RetrievalResult), outcome
    hits = sorted((hit.fact_id for hit in outcome.hits), key=str)
    (event,) = _events(data_path, _REQUEST_CID)
    assert (event.draft.outcome, event.draft.affected_fact_ids) == (
        Outcome.ALLOW,
        tuple(hits),
    )
    return hits


def _r2_run(
    data_path: Path, where: str, *, revoke: bool, ingest: bool, before: bool = False
) -> tuple[RetrievalResult | Rejected, UUID, list[object], list[UUID]]:
    """R2's fixture and request: one covering grant G, and F1 the index
    names. The changes run in the index's search or the Attic's
    (``where``): G revoked by fixture injection, then F2 ingested by W with
    its evidence, which that double then
    names; or G is revoked before the request, the ungranted control.
    Gives the outcome, F1, W's receipts and F2's fact ids."""
    data_path.mkdir()
    _seed_catalogue(data_path)
    _seed_agent(data_path)
    _seed_writer(data_path)
    (f1,) = _ingest_facts(data_path, bodies=("quartz alpha",))
    if before:
        _revoke_row(data_path, _DATA_GRANT_ID)
    writer = _Writer(data_path)
    index, attic = _HookedIndex((f1,)), _HookedAttic()
    ingested: list[UUID] = []

    def act() -> None:
        if revoke:
            writer.revoke(_DATA_GRANT_ID)
        if ingest:
            fact_ids, evidence_id = writer.ingest("quartz beta")
            ingested.extend(fact_ids)
            if where == "index":
                index.results = (f1, *fact_ids)
            elif evidence_id is not None:
                attic.results = (evidence_id,)

    (index if where == "index" else attic).meanwhile = act
    return _request(data_path, index, attic), f1, writer.receipts, ingested


@pytest.mark.parametrize("where", ["index", "attic"])
def test_r2_a_revocation_and_an_ingest_after_admission_are_refused_in_d(
    catalogue: Catalogue, tmp_path: Path, where: str
) -> None:
    """Note 3a's R2: after admission the fixture revokes the
    only covering grant (a direct row insert), then W ingests F2, which the
    index (or the Attic, by its evidence) names. D refuses as an ungranted caller is refused in A: the
    same failure bytes, and the request's one event equal to the ungranted
    control's field for field, an instance-chain DENY with no grant. The
    ingest alone is disclosed, so the refusal is D's decision."""
    both, _, receipts, _ = _r2_run(tmp_path / "both", where, revoke=True, ingest=True)
    reference, _, unused, _ = _r2_run(
        tmp_path / "reference", where, revoke=False, ingest=False, before=True
    )

    assert unused == []
    assert isinstance(both, Rejected) and isinstance(reference, Rejected)
    assert failure_envelope(both.failure).model_dump_json() == (
        failure_envelope(reference.failure).model_dump_json()
    )
    assert both.failure.code is FailureCode.AUTHORISATION_DENIED
    (denial,) = _events(tmp_path / "both", _REQUEST_CID)
    (expected,) = _events(tmp_path / "reference", _REQUEST_CID)
    assert (denial.draft, denial.recorded_at) == (expected.draft, expected.recorded_at)
    assert (
        denial.draft.chain_kind,
        denial.draft.grant_id,
        denial.draft.reason_code,
    ) == (ChainKind.INSTANCE, None, "retrieve_grant_not_held")
    assert receipts[0] == ("revoked", _DATA_GRANT_ID)
    assert len(receipts) == 2 and isinstance(receipts[1], Committed)
    assert [
        (event.draft.outcome, event.draft.reason_code)
        for event in _events(tmp_path / "both", _WRITER_CID)
    ] == [(Outcome.ALLOW, "assertion_ingested")]

    # The ingest alone: D is fresh, so it discloses F2 beside F1.
    allowed, f1, receipts, f2 = _r2_run(
        tmp_path / "ingest", where, revoke=False, ingest=True
    )
    assert len(receipts) == 1 and isinstance(receipts[0], Committed)
    assert len(f2) == 1
    assert _allowed_ids(tmp_path / "ingest", allowed) == sorted([f1, *f2], key=str)


def test_r2_facts_invalidated_during_the_last_attic_fetch_are_not_disclosed(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Note 3a's R2, ALLOW case: during the Attic's last fetch, W
    invalidates X, which the index names, and Y, which the Attic's evidence
    maps to, at the request's ``as_of``. D's snapshot alone decides, so the
    allow names neither; a fact load taken before D would still hold them.
    The control without W discloses all four."""

    def run(data_path: Path, *, invalidate: bool) -> tuple[list[UUID], list[UUID]]:
        data_path.mkdir()
        _seed_catalogue(data_path)
        _seed_agent(data_path)
        _seed_writer(data_path)
        x, k1 = _ingest_facts(data_path, bodies=("x fact", "k1 fact"))
        (y,), e_y = _ingest_with_evidence(data_path, bodies=("y fact",))
        (k2,), e_k2 = _ingest_with_evidence(data_path, bodies=("k2 fact",))
        writer = _Writer(data_path)
        attic = _HookedAttic((e_y, e_k2), at_fetch=2)

        def act() -> None:
            writer.invalidate(x)
            writer.invalidate(y)

        attic.meanwhile = act if invalidate else None
        outcome = _request(data_path, _HookedIndex((x, k1)), attic)
        assert attic.fetches == [e_y, e_k2]
        assert [type(receipt) for receipt in writer.receipts] == (
            [Committed, Committed] if invalidate else []
        )
        return _allowed_ids(data_path, outcome), [x, y, k1, k2]

    hits, (_, _, k1, k2) = run(tmp_path / "meanwhile", invalidate=True)
    assert hits == sorted([k1, k2], key=str)
    control, every = run(tmp_path / "control", invalidate=False)
    assert control == sorted(every, key=str)


def test_r3_a_lowered_ceiling_in_d_governs_both_modalities(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Note 3a's R3: grants G1 (restricted) and G2 (internal) both cover
    the scope; the fixture revokes G1 (a direct row insert) inside the
    Attic's search. The index names R1 (restricted) and I1 (internal); the
    Attic names E_R and E_I. Both are fetched under A's ceiling; D's is
    lower, so the Attic's whole contribution is dropped before it is mapped
    (no evidence reaches the mapping, I_E included), and R1 is hidden: the
    allow names G2 and discloses I1 alone, and the budget fields count I1's
    two bytes and nothing dropped. The control maps both evidence ids once
    and discloses all four under G1."""
    mapped: list[tuple[UUID, ...]] = []
    mapping = retrieval._assertion_fact_ids

    def spied(fetch: Fetch, evidence_ids: tuple[UUID, ...]) -> tuple[UUID, ...]:
        mapped.append(tuple(evidence_ids))
        return mapping(fetch, evidence_ids)

    monkeypatch.setattr(retrieval, "_assertion_fact_ids", spied)

    def run(
        data_path: Path, *, revoke: bool
    ) -> tuple[RetrievalResult | Rejected, list[UUID], list[UUID], _Writer]:
        data_path.mkdir()
        _seed_catalogue(data_path)
        _seed_agent(data_path)  # G1: restricted
        _insert_grant(
            data_path,
            grant_id=_SECOND_GRANT_ID,
            operations=frozenset({GrantOperation.RETRIEVE}),
            read_clearance=Classification.INTERNAL,
        )
        _seed_writer(data_path)
        (r1,) = _ingest_facts(
            data_path, bodies=("r1",), classification=Classification.RESTRICTED
        )
        (i1,) = _ingest_facts(data_path, bodies=("i1",))
        (r_e,), e_r = _ingest_with_evidence(
            data_path, bodies=("re",), classification=Classification.RESTRICTED
        )
        (i_e,), e_i = _ingest_with_evidence(data_path, bodies=("ie",))
        writer = _Writer(data_path)
        attic = _HookedAttic((e_r, e_i))
        if revoke:
            attic.meanwhile = lambda: writer.revoke(_DATA_GRANT_ID)
        mapped.clear()
        outcome = _request(data_path, _HookedIndex((r1, i1)), attic)
        assert attic.fetches == [e_r, e_i]
        return outcome, [r1, i1, r_e, i_e], [e_r, e_i], writer

    outcome, (_, i1, _, _), _, writer = run(tmp_path / "lowered", revoke=True)
    assert writer.receipts == [("revoked", _DATA_GRANT_ID)]
    assert mapped == []
    assert _allowed_ids(tmp_path / "lowered", outcome) == [i1]
    assert isinstance(outcome, RetrievalResult)
    assert (outcome.budget_consumed, outcome.budget_exhausted) == (2, False)
    (event,) = _events(tmp_path / "lowered", _REQUEST_CID)
    assert event.draft.grant_id == _SECOND_GRANT_ID

    control, every, evidence, _ = run(tmp_path / "control", revoke=False)
    assert mapped == [tuple(evidence)]
    assert _allowed_ids(tmp_path / "control", control) == sorted(every, key=str)
    assert isinstance(control, RetrievalResult)
    assert (control.budget_consumed, control.budget_exhausted) == (8, False)
    (event,) = _events(tmp_path / "control", _REQUEST_CID)
    assert event.draft.grant_id == _DATA_GRANT_ID


def test_r4_an_index_that_raises_is_an_audited_dependency_unavailable(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Note 3a's R4: an index that raises, its own bounded wait included,
    answers ``dependency_unavailable`` in the after-delay class, audited as
    one realm-chain DENY ``index_unavailable`` naming the admitting grant.
    The Attic is never asked, no read follows admission, and no read is
    open at the index or the write. The wire is the conformance corpus's
    (``test_index_scenarios.py``)."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    _, evidence_id = _ingest_with_evidence(tmp_path, bodies=("a claim",))
    scopes = Scopes()
    attic = _ProbedAttic(scopes, (evidence_id,))
    before = len(_audit_rows(tmp_path))

    outcome = _tracked_retrieve(
        tmp_path,
        scopes,
        _command(),
        index=_HookedIndex(scopes=scopes, fails=True),
        attic=attic,
    )

    assert isinstance(outcome, Rejected)
    assert outcome.failure == StableFailure(
        FailureCode.DEPENDENCY_UNAVAILABLE,
        "Dependency unavailable.",
        _CORRELATION_ID,
        RetryClass.AFTER_DELAY,
    )
    assert len(_audit_rows(tmp_path)) == before + 1
    event = _last_realm_event(tmp_path).draft
    assert (
        event.outcome,
        event.reason_code,
        event.grant_id,
        event.requested_scope,
        event.action_code,
    ) == (Outcome.DENY, "index_unavailable", _DATA_GRANT_ID, _SCOPE, "retrieve")
    assert attic.calls == [] and attic.fetches == []
    assert scopes.at_index == [0] and scopes.at_search == []
    assert scopes.opened == 1
    assert scopes.at_write == [0]
    assert scopes.most == 1


# === Catalogue words (PostgreSQL slice 7, PR 7.3) =============================


def test_word_matches_reach_assembly_in_recording_order(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    _ingest_facts(tmp_path, bodies=("x",))
    later = _NOW + timedelta(seconds=1)
    _ingest_facts(tmp_path, bodies=("X",), now=later)

    outcome = _retrieve(
        tmp_path, _command(query="x", budget=1), index=_ScriptedIndex(), now=later
    )

    assert isinstance(outcome, RetrievalResult)
    assert [hit.body for hit in outcome.hits] == ["x"]
    assert (outcome.budget_consumed, outcome.budget_exhausted) == (1, True)


def test_restricted_word_matches_cannot_displace_an_eligible_fact(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path, read_clearance=Classification.INTERNAL)
    _ingest_facts(
        tmp_path,
        bodies=tuple(f"quartz mica {i}" for i in range(6)),
        classification=Classification.RESTRICTED,
    )
    (visible,) = _ingest_facts(tmp_path, bodies=("quartz",))
    matched_bodies: list[str] = []
    overlap = lexical.overlap

    def record_overlap(body: str, query: str) -> int:
        matched_bodies.append(body)
        return overlap(body, query)

    monkeypatch.setattr(lexical, "overlap", record_overlap)

    outcome = _retrieve(
        tmp_path, _command(query="quartz mica", budget=6), index=_ScriptedIndex()
    )

    assert isinstance(outcome, RetrievalResult)
    assert [hit.fact_id for hit in outcome.hits] == [visible]
    assert outcome.budget_consumed == 6
    assert outcome.budget_exhausted is False
    assert matched_bodies == ["quartz"]


def test_word_matches_respect_historical_as_of(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (old,) = _ingest_facts(tmp_path, bodies=("quartz old",))
    later = _NOW + timedelta(seconds=1)
    _invalidate_fact(tmp_path, old, now=later)
    (new,) = _ingest_facts(tmp_path, bodies=("quartz new",), now=later)
    _ingest_facts(tmp_path, bodies=("quartz expired",), valid_to=_NOW)
    _ingest_facts(
        tmp_path, bodies=("quartz candidate",), requested_trust=TrustClass.CANDIDATE
    )

    historic = _retrieve(
        tmp_path,
        _command(query="quartz", as_of=_NOW),
        index=_ScriptedIndex(),
        now=later,
    )
    current = _retrieve(
        tmp_path, _command(query="quartz"), index=_ScriptedIndex(), now=later
    )

    assert isinstance(historic, RetrievalResult)
    assert isinstance(current, RetrievalResult)
    assert [hit.fact_id for hit in historic.hits] == [old]
    assert historic.hits[0].invalidated_at is None
    assert [hit.fact_id for hit in current.hits] == [new]


@pytest.mark.parametrize("keep_lower_grant", [False, True])
def test_word_matches_use_the_grants_in_disclosure(
    catalogue: Catalogue, tmp_path: Path, keep_lower_grant: bool
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    if keep_lower_grant:
        _insert_grant(
            tmp_path,
            grant_id=_SECOND_GRANT_ID,
            operations=frozenset({GrantOperation.RETRIEVE}),
            read_clearance=Classification.INTERNAL,
        )
    _ingest_facts(
        tmp_path, bodies=("quartz hidden",), classification=Classification.RESTRICTED
    )
    (visible,) = _ingest_facts(tmp_path, bodies=("quartz",))
    index = _HookedIndex()
    index.meanwhile = lambda: _revoke_row(tmp_path, _DATA_GRANT_ID)

    outcome = _authority(tmp_path, index=index).retrieve(
        _agent_actor(), _command(query="quartz", budget=6), correlation_id=_REQUEST_CID
    )

    if keep_lower_grant:
        expected = [visible]
        assert _allowed_ids(tmp_path, outcome) == expected
        (event,) = _events(tmp_path, _REQUEST_CID)
        assert event.draft.grant_id == _SECOND_GRANT_ID
        assert isinstance(outcome, RetrievalResult) and not outcome.budget_exhausted
    else:
        assert isinstance(outcome, Rejected)
        assert outcome.failure.code is FailureCode.AUTHORISATION_DENIED
        (event,) = _events(tmp_path, _REQUEST_CID)
        assert (event.draft.outcome, event.draft.grant_id) == (Outcome.DENY, None)


def _postgres_index(
    store: CatalogueStore, embedding: DeterministicEmbedding
) -> PostgresIndex:
    return PostgresIndex(
        CatalogueTransactions(
            store,
            writer_gate=threading.Lock(),
            clock=lambda: _NOW,
            uuid_factory=_uuid_seq(next(_UUID_SEEDS)),
        ),
        embedding,
        space=TEST_EMBEDDING_SPACE,
    )


def test_stalled_query_embedding_leaves_words_and_attic_on_postgres(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    (word,), _ = _ingest_with_evidence(tmp_path, bodies=("quartz",))
    (mapped,), evidence_id = _ingest_with_evidence(tmp_path, bodies=("mica",))
    attic = _ScriptedAttic((evidence_id,))
    entered, release = threading.Event(), threading.Event()

    class StalledEmbedder(DeterministicEmbedder):
        async def create_batch(
            self, input_data_list: list[str], /
        ) -> list[list[float]]:
            entered.set()
            if not release.wait(10):
                raise TimeoutError("test did not release embedding")
            return await super().create_batch(input_data_list)

    embedding = DeterministicEmbedding()
    embedding.query = StalledEmbedder()
    index = _postgres_index(catalogue_store(tmp_path), embedding)
    try:
        started = time.monotonic()
        outcome = _authority(tmp_path, index=index, attic=attic).retrieve(
            _agent_actor(), _command(query="quartz"), correlation_id=_REQUEST_CID
        )
        elapsed = time.monotonic() - started
        assert entered.is_set() and QUERY_SECONDS <= elapsed < QUERY_SECONDS + 2
    finally:
        release.set()
        index.close()

    assert _allowed_ids(tmp_path, outcome) == sorted([word, mapped], key=str)
    assert attic.fetches == [evidence_id]


def test_query_worker_start_refusal_leaves_words_and_attic_on_postgres(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path)
    (word,), _ = _ingest_with_evidence(tmp_path, bodies=("quartz",))
    (mapped,), evidence_id = _ingest_with_evidence(tmp_path, bodies=("mica",))
    attic = _ScriptedAttic((evidence_id,))
    store = catalogue_store(tmp_path)

    index = _postgres_index(store, DeterministicEmbedding())
    metrics, stream = Metrics(), StringIO()
    start = threading.Thread.start
    attempts = 0

    def refuse_query_worker(thread: threading.Thread) -> None:
        nonlocal attempts
        if thread.name == "cairn-query-embedding":
            attempts += 1
            raise RuntimeError("cannot start query worker")
        start(thread)

    try:
        with monkeypatch.context() as patched:
            patched.setattr(threading.Thread, "start", refuse_query_worker)
            outcome = _authority(
                tmp_path,
                index=index,
                attic=attic,
                metrics=metrics,
                logger=configure_logging(stream),
            ).retrieve(
                _agent_actor(), _command(query="quartz"), correlation_id=_REQUEST_CID
            )
    finally:
        index.close()

    assert attempts == 1
    assert _allowed_ids(tmp_path, outcome) == sorted([word, mapped], key=str)
    assert attic.fetches == [evidence_id]
    # The degraded-search trace, from the adapter's own code.
    assert _logged(stream) == [_degraded("query_embedding_unavailable")]
    assert _degraded_count(1) in metrics.render()[0]


def _logged(stream: StringIO) -> list[dict[str, object]]:
    """Every line's fields, after asserting each has its timestamp."""
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    for line in lines:
        assert type(line.pop("time")) is str
    return lines


def _degraded(code: str) -> dict[str, object]:
    """The whole event: a field added later fails the comparison."""
    return {
        "adapter_code": code,
        "correlation_id": str(_REQUEST_CID),
        "event": "retrieve_semantic_degraded",
    }


def _degraded_count(count: int) -> bytes:
    """The unlabelled sample: a label would leave no such line."""
    return f"cairn_retrieve_semantic_degraded_total {count}.0".encode()


class _CodedEmbeddingError(QueryEmbeddingError):
    def __init__(self, code: object) -> None:
        super().__init__("private query text")
        self.code = code


def _raising(code: object, before: Callable[[], None] = lambda: None) -> _HookedIndex:
    index = _HookedIndex()

    def meanwhile() -> None:
        before()
        raise _CodedEmbeddingError(code)

    index.meanwhile = meanwhile
    return index


class _KnownLooking(str):
    """Equal to a closed code, but not exactly a ``str``."""


class _Hostile:
    def _called(self, *_: object) -> NoReturn:
        raise AssertionError("a code was converted, compared or hashed")

    __str__ = __eq__ = __hash__ = _called


def test_an_embedding_error_without_a_code_is_unrecognised() -> None:
    """``code`` is optional on the protocol's error."""
    assert (
        retrieval._embedding_code(QueryEmbeddingError()).value
        == "query_embedding_unrecognised"
    )


@pytest.mark.parametrize(
    "code",
    [None, "private_query_text", _KnownLooking("embedding_key_refused"), _Hostile()],
    ids=["healthy", "unknown", "str_subclass", "hostile"],
)
def test_only_a_closed_code_is_logged_and_a_healthy_retrieve_logs_nothing(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: object
) -> None:
    """Any code but an exact closed one is logged as
    ``query_embedding_unrecognised``, without calling it; a retrieve whose
    search by meaning finds nothing is not degraded."""
    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path)
    (word,) = _ingest_facts(tmp_path, bodies=("quartz",))
    index = _ScriptedIndex() if code is None else _raising(code)

    metrics, stream = Metrics(), StringIO()

    outcome = _authority(
        tmp_path, index=index, metrics=metrics, logger=configure_logging(stream)
    ).retrieve(_agent_actor(), _command(query="quartz"), correlation_id=_REQUEST_CID)

    assert _allowed_ids(tmp_path, outcome) == [word]
    expected = [] if code is None else [_degraded("query_embedding_unrecognised")]
    assert _logged(stream) == expected
    assert _degraded_count(len(expected)) in metrics.render()[0]


def test_a_fallback_refused_after_admission_logs_and_counts_nothing(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Revoking the grant during embedding failure produces one denial and no degradation signal."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    _ingest_facts(tmp_path, bodies=("quartz",))
    index = _raising(
        "embedding_unavailable", lambda: _revoke_row(tmp_path, _DATA_GRANT_ID)
    )
    metrics, stream = Metrics(), StringIO()

    outcome = _authority(
        tmp_path, index=index, metrics=metrics, logger=configure_logging(stream)
    ).retrieve(_agent_actor(), _command(query="quartz"), correlation_id=_REQUEST_CID)

    assert isinstance(outcome, Rejected)
    (event,) = _events(tmp_path, _REQUEST_CID)
    expected = (FailureCode.AUTHORISATION_DENIED, "retrieve_grant_not_held")
    assert event.draft.outcome is Outcome.DENY
    assert (outcome.failure.code, event.draft.reason_code) == expected
    assert stream.getvalue() == ""
    assert _degraded_count(0) in metrics.render()[0]


class _FailsOnce(StringIO):
    failed = False

    def write(self, text: str) -> int:
        if not self.failed:
            self.failed = True
            raise OSError("log stream unavailable")
        return super().write(text)


def test_a_failed_log_write_shows_nothing_of_the_embedding_error(
    catalogue: Catalogue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing is signalled until the allow is recorded, and the
    event is then written with no exception active, so the logging error
    handler's report cannot carry the embedding error."""
    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path)
    (word,) = _ingest_facts(tmp_path, bodies=("quartz",))

    metrics, stream = Metrics(), _FailsOnce()
    authority = _authority(
        tmp_path,
        index=_raising("embedding_unavailable"),
        metrics=metrics,
        logger=configure_logging(stream),
    )
    args = (_agent_actor(), _command(query="quartz"))

    with patch.object(
        CatalogueTransactions,
        "append_audit",
        side_effect=StoreError("audit unavailable"),
    ):
        with pytest.raises(StoreError, match="audit unavailable"):
            authority.retrieve(*args, correlation_id=_REQUEST_CID)
    assert not stream.failed
    assert _degraded_count(0) in metrics.render()[0]
    outcome = authority.retrieve(*args, correlation_id=_REQUEST_CID)

    assert _allowed_ids(tmp_path, outcome) == [word]
    stderr = capsys.readouterr().err
    assert "log stream unavailable" in stderr
    assert "EmbeddingError" not in stderr and "private" not in stderr


def test_zero_query_vector_leaves_words_and_attic_on_postgres(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path)
    (word,), _ = _ingest_with_evidence(tmp_path, bodies=("quartz",))
    (mapped,), evidence_id = _ingest_with_evidence(tmp_path, bodies=("mica",))
    attic = _ScriptedAttic((evidence_id,))
    store = catalogue_store(tmp_path)

    texts: list[str] = []

    async def zero_vectors(batch: list[str], /) -> list[list[float]]:
        texts.extend(batch)
        return [[0.0] * EMBEDDING_DIMENSION for _ in batch]

    embedding = DeterministicEmbedding()
    monkeypatch.setattr(embedding.query, "create_batch", zero_vectors)
    index = _postgres_index(store, embedding)
    try:
        outcome = _authority(tmp_path, index=index, attic=attic).retrieve(
            _agent_actor(), _command(query="quartz"), correlation_id=_REQUEST_CID
        )
    finally:
        index.close()

    assert texts == ["quartz"]
    assert _allowed_ids(tmp_path, outcome) == sorted([word, mapped], key=str)
    assert attic.fetches == [evidence_id]


def test_index_store_failure_still_denies_retrieve_once(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)

    _, evidence_id = _ingest_with_evidence(tmp_path, bodies=("quartz",))
    attic = _ScriptedAttic((evidence_id,))

    class UnavailableIndexStore(TrackedStore):
        def read(self) -> NoReturn:
            raise StoreError("index read failed")

    index = _postgres_index(
        UnavailableIndexStore(catalogue_store(tmp_path), Scopes()),
        DeterministicEmbedding(),
    )
    metrics, stream = Metrics(), StringIO()
    try:
        outcome = _authority(
            tmp_path,
            index=index,
            attic=attic,
            metrics=metrics,
            logger=configure_logging(stream),
        ).retrieve(
            _agent_actor(), _command(query="quartz"), correlation_id=_REQUEST_CID
        )
    finally:
        index.close()

    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.DEPENDENCY_UNAVAILABLE
    (event,) = _events(tmp_path, _REQUEST_CID)
    assert (event.draft.outcome, event.draft.reason_code) == (
        Outcome.DENY,
        "index_unavailable",
    )
    assert attic.calls == []
    # A failing store is not a degraded search.
    assert stream.getvalue() == ""
    assert _degraded_count(0) in metrics.render()[0]


@pytest.mark.parametrize("fault", ["ancestry_statement", "bad_id"])
def test_word_read_failure_denies_once_against_the_disclosure_grant(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path)
    _insert_grant(
        tmp_path,
        grant_id=_SECOND_GRANT_ID,
        operations=frozenset({GrantOperation.RETRIEVE}),
        read_clearance=Classification.INTERNAL,
    )
    (visible,) = _ingest_facts(tmp_path, bodies=("quartz",))
    ancestry_fact_ids = retrieval._ancestry_fact_ids

    def faulted_fetch(
        sql: str, parameters: Sequence[object]
    ) -> tuple[tuple[object, ...], ...]:
        assert sql.startswith("SELECT fact_id FROM facts WHERE realm_id = ?")
        if fault == "ancestry_statement":
            raise StoreError("store_statement_timeout")
        return (("unparseable fact identity",),)

    def faulted_ancestry(fetch: Fetch, scope: Scope) -> tuple[UUID, ...]:
        return ancestry_fact_ids(faulted_fetch, scope)

    monkeypatch.setattr(retrieval, "_ancestry_fact_ids", faulted_ancestry)

    scopes = Scopes()
    index = _HookedIndex((visible,), scopes=scopes)
    index.meanwhile = lambda: _revoke_row(tmp_path, _DATA_GRANT_ID)
    before = len(_audit_rows(tmp_path))

    outcome = _tracked_retrieve(
        tmp_path, scopes, _command(query="quartz"), index=index, attic=None
    )

    assert isinstance(outcome, Rejected)
    assert outcome.failure == StableFailure(
        FailureCode.DEPENDENCY_UNAVAILABLE,
        "Dependency unavailable.",
        _CORRELATION_ID,
        RetryClass.AFTER_DELAY,
    )
    assert len(_audit_rows(tmp_path)) == before + 1
    event = _last_realm_event(tmp_path).draft
    assert (event.outcome, event.reason_code, event.grant_id) == (
        Outcome.DENY,
        "catalogue_unavailable",
        _SECOND_GRANT_ID,
    )
    assert event.affected_fact_ids == ()
    assert scopes.opened == 2 and scopes.at_write == [0]


class _DisclosureRefused(Scopes):
    """Refuses the second read as it is entered: the disclosure read."""

    def entered(self, block: Any, *, read: bool) -> Any:
        if read and self.opened == 1:
            raise StoreError("injected entry")
        return super().entered(block, read=read)


@pytest.mark.parametrize(
    ("fault", "grant_id"),
    [
        ("entry", _DATA_GRANT_ID),
        ("grants", _DATA_GRANT_ID),
        ("index_candidates", _SECOND_GRANT_ID),
        ("evidence_mapping", _SECOND_GRANT_ID),
    ],
)
def test_every_disclosure_store_failure_is_recorded_once_and_reaches_the_caller(
    catalogue: Catalogue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    grant_id: UUID,
) -> None:
    """The word read's audit record, for the read's other failures too: one
    denial, against the disclosure read's grant once that is known and the
    admitting grant before. The failure itself still leaves unchanged."""
    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path)
    _insert_grant(
        tmp_path,
        grant_id=_SECOND_GRANT_ID,
        operations=frozenset({GrantOperation.RETRIEVE}),
        read_clearance=Classification.RESTRICTED,
    )
    (fact_id,), evidence_id = _ingest_with_evidence(tmp_path, bodies=("quartz",))
    expected = f"injected {fault}"
    if fault == "index_candidates":

        def faulted_load(fetch: Fetch, ids: tuple[UUID, ...]) -> NoReturn:
            raise StoreError(expected)

        monkeypatch.setattr(retrieval, "_load_facts", faulted_load)
    elif fault == "grants":
        calls = itertools.count(1)

        def faulted_grants(
            fetch: Fetch, principal_id: UUID, realm_id: str
        ) -> tuple[GrantRecord, ...]:
            if next(calls) == 2:
                raise StoreError(expected)
            return _sorted_grants(fetch, principal_id, realm_id)

        monkeypatch.setattr(retrieval, "_sorted_grants", faulted_grants)
    elif fault == "evidence_mapping":

        def faulted_mapping(fetch: Fetch, ids: tuple[UUID, ...]) -> NoReturn:
            raise StoreError(expected)

        monkeypatch.setattr(retrieval, "_assertion_fact_ids", faulted_mapping)

    scopes = _DisclosureRefused() if fault == "entry" else Scopes()
    mapping = fault == "evidence_mapping"
    index = _HookedIndex(() if mapping else (fact_id,), scopes=scopes)
    index.meanwhile = lambda: _revoke_row(tmp_path, _DATA_GRANT_ID)
    before = len(_audit_rows(tmp_path))

    with pytest.raises(StoreError, match=f"^{expected}$"):
        _tracked_retrieve(
            tmp_path,
            scopes,
            _command(query="quartz"),
            index=index,
            attic=_ScriptedAttic((evidence_id,)) if mapping else None,
        )

    assert len(_audit_rows(tmp_path)) == before + 1
    event = _last_realm_event(tmp_path).draft
    assert (event.outcome, event.reason_code, event.grant_id) == (
        Outcome.DENY,
        "catalogue_unavailable",
        grant_id,
    )
    assert event.affected_fact_ids == ()
    assert scopes.at_write == [0]


_RECONCILE = "SELECT realm_id, scope_segments, classification, payload_digest"
_INVALIDATIONS = "SELECT fact_id, invalidated_at FROM fact_invalidations"
_CANDIDATES = "SELECT fact_id, realm_id, scope_segments, cairn.octets(body)"
_ANCESTRY = "SELECT fact_id FROM facts WHERE realm_id"
_GRANTS = GRANT_SELECT.split(" FROM ")[0]
_MAPPING = "SELECT facts.fact_id FROM facts JOIN evidence_records"


class _FaultedConnection:
    def __init__(self, inner: Any, store: "_FaultedStore") -> None:
        self._inner, self._store = inner, store

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def execute(self, sql: str, parameters: Sequence[object] = (), /) -> Any:
        self._store.statement(sql)
        return self._inner.execute(sql, parameters)


class _FaultedStore:
    """Raises ``error`` at one place of the reads after admission: on
    entering read ``at`` (a number), or at its ``nth`` statement starting
    with ``at`` (text). Any write fails with ``write_error`` when given."""

    def __init__(
        self,
        inner: CatalogueStore,
        at: int | str,
        error: Exception,
        *,
        nth: int = 1,
        write_error: BaseException | None = None,
    ) -> None:
        self.inner, self.at, self.error, self.nth = inner, at, error, nth
        self.write_error = write_error
        self.reads = self.writes = self.matched = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def statement(self, sql: str) -> None:
        if self.reads > 1 and type(self.at) is str and sql.startswith(self.at):
            self.matched += 1
            if self.matched == self.nth:
                raise self.error

    @contextmanager
    def read(self) -> Iterator[Any]:
        self.reads += 1
        if self.reads == self.at:
            raise self.error
        with self.inner.read() as connection:
            yield _FaultedConnection(connection, self)

    def write(self) -> Any:
        self.writes += 1
        if self.write_error is not None:
            raise self.write_error
        return self.inner.write()


def _faulted_retrieve(
    data_path: Path,
    store: _FaultedStore,
    index: IndexAdapter,
    attic: AtticAdapter,
    logger: SafeLogger | None = None,
    command: Retrieve | None = None,
) -> RetrievalResult | Rejected:
    faulted = cast(CatalogueStore, store)
    seed = next(_UUID_SEEDS)
    authority = CairnAuthority(
        faulted,
        CatalogueTransactions(
            faulted,
            writer_gate=threading.Lock(),
            clock=lambda: _NOW,
            uuid_factory=_uuid_seq(seed + 0x00080000),
        ),
        clock=lambda: _NOW,
        uuid_factory=_uuid_seq(seed),
        exact_evidence_enabled=True,
        screen=SecretScreen(),
        index=index,
        attic=attic,
        logger=logger,
    )
    return authority.retrieve(
        _agent_actor(),
        command or _command(query="quartz"),
        correlation_id=_CORRELATION_ID,
    )


# Read 1 admits, read 2 reconciles the Attic's evidence and read 3 is the
# disclosure read, whose statements are named in the order it sends them.
_AFTER_ADMISSION: list[tuple[int | str, int]] = [
    (2, 1),
    (_RECONCILE, 1),
    (3, 1),
    (_GRANTS, 1),
    (_INVALIDATIONS, 1),
    (_CANDIDATES, 1),
    (_MAPPING, 1),
    (_INVALIDATIONS, 2),
    (_CANDIDATES, 2),
    (_ANCESTRY, 1),
    (_INVALIDATIONS, 3),
    (_CANDIDATES, 3),
]


def _seed_every_source(data_path: Path) -> tuple[UUID, _ScriptedAttic]:
    """One fact by each way in: the index, the Attic and the word scan."""
    _seed_catalogue(data_path)
    _seed_agent(data_path)
    (indexed,) = _ingest_facts(data_path, bodies=("quartz",))
    _, evidence_id = _ingest_with_evidence(data_path, bodies=("mica",))
    _ingest_facts(data_path, bodies=("quartz vein",))
    return indexed, _ScriptedAttic((evidence_id,))


@pytest.mark.parametrize(("at", "nth"), _AFTER_ADMISSION)
@pytest.mark.parametrize("kind", [StoreUnavailable, StoreFenced])
def test_an_outage_after_admission_leaves_as_itself_and_writes_nothing(
    catalogue: Catalogue,
    tmp_path: Path,
    kind: type[Exception],
    at: int | str,
    nth: int,
) -> None:
    indexed, attic = _seed_every_source(tmp_path)
    before = _audit_rows(tmp_path)
    error = kind("injected outage")
    store = _FaultedStore(catalogue_store(tmp_path), at, error, nth=nth)
    with pytest.raises(kind) as raised:
        _faulted_retrieve(tmp_path, store, _ScriptedIndex((indexed,)), attic)
    assert raised.value is error
    assert store.writes == 0
    assert _audit_rows(tmp_path) == before


@pytest.mark.parametrize("kind", [StoreUnavailable, StoreFenced])
def test_an_outage_while_refusing_a_revoked_caller_writes_nothing(
    catalogue: Catalogue, tmp_path: Path, kind: type[Exception]
) -> None:
    """The disclosure read's one other statement: the instance identity,
    read only when the caller has lost its grant since admission."""
    indexed, attic = _seed_every_source(tmp_path)
    index = _HookedIndex((indexed,))
    index.meanwhile = lambda: _revoke_row(tmp_path, _DATA_GRANT_ID)
    before = _audit_rows(tmp_path)
    error = kind("injected outage")
    store = _FaultedStore(catalogue_store(tmp_path), "SELECT instance_id", error)
    with pytest.raises(kind) as raised:
        _faulted_retrieve(tmp_path, store, index, attic)
    assert raised.value is error
    assert store.writes == 0
    assert _audit_rows(tmp_path) == before


@pytest.mark.parametrize("kind", [StoreUnavailable, StoreFenced])
def test_an_outage_at_the_index_leaves_as_itself_and_writes_nothing(
    catalogue: Catalogue, tmp_path: Path, kind: type[Exception]
) -> None:
    """The PostgreSQL index reads the same store: its search is read 2."""
    _, attic = _seed_every_source(tmp_path)
    before = _audit_rows(tmp_path)
    error = kind("injected outage")
    store = _FaultedStore(catalogue_store(tmp_path), 2, error)
    index = _postgres_index(cast(CatalogueStore, store), DeterministicEmbedding())
    try:
        with pytest.raises(kind) as raised:
            _faulted_retrieve(tmp_path, store, index, attic)
    finally:
        index.close()
    assert raised.value is error
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert store.reads == 2 and store.writes == 0
    assert attic.calls == []
    assert _audit_rows(tmp_path) == before


@pytest.mark.parametrize("at", [_RECONCILE, _GRANTS])
@pytest.mark.parametrize(
    ("read_error", "write_error", "attempts"),
    [
        (StoreError, StoreContention, 1),
        (StoreError, StoreUnavailable, 1),
        (StoreError, StoreCommitUnknown, 1),
        (StoreUnavailable, StoreCommitUnknown, 0),
        (StoreUnavailable, StoreError, 0),
    ],
)
def test_the_original_failure_leaves_when_its_denial_cannot_be_written(
    catalogue: Catalogue,
    tmp_path: Path,
    at: str,
    read_error: type[Exception],
    write_error: type[Exception],
    attempts: int,
) -> None:
    """The audit write's failure is logged by its class name alone."""
    indexed, attic = _seed_every_source(tmp_path)
    before = _audit_rows(tmp_path)
    error, stream = read_error("original text"), StringIO()
    store = _FaultedStore(
        catalogue_store(tmp_path), at, error, write_error=write_error("audit text")
    )
    with pytest.raises(read_error) as raised:
        _faulted_retrieve(
            tmp_path,
            store,
            _ScriptedIndex((indexed,)),
            attic,
            configure_logging(stream),
        )
    assert raised.value is error
    assert raised.value.__context__ is None
    assert store.writes == attempts
    assert _audit_rows(tmp_path) == before
    logged = _logged(stream)
    assert "text" not in stream.getvalue()
    assert [
        (line["event"], line["exception_type"], line["correlation_id"])
        for line in logged
    ] == [
        ("retrieve_denial_unrecorded", write_error.__name__, str(_CORRELATION_ID))
    ] * attempts


def test_a_failed_log_write_does_not_replace_the_original_failure(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    indexed, attic = _seed_every_source(tmp_path)
    error = StoreError("original")
    store = _FaultedStore(
        catalogue_store(tmp_path),
        _GRANTS,
        error,
        write_error=StoreContention("audit"),
    )
    stream = _FailsOnce()
    with pytest.raises(StoreError) as raised:
        _faulted_retrieve(
            tmp_path,
            store,
            _ScriptedIndex((indexed,)),
            attic,
            configure_logging(stream),
        )
    assert raised.value is error and stream.failed


class _FailingIndex(_ScriptedIndex):
    def search(
        self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
    ) -> NoReturn:
        raise StoreError("index text")


def _dependency_failure(
    data_path: Path, failure: str, write_error: BaseException
) -> tuple[_FaultedStore, _ScriptedIndex, _ScriptedAttic]:
    """The index or the word scan fails, and so does every write."""
    indexed, attic = _seed_every_source(data_path)
    store = _FaultedStore(
        catalogue_store(data_path),
        _ANCESTRY if failure == "word_scan" else 0,
        StoreError("scan text"),
        write_error=write_error,
    )
    index = _FailingIndex() if failure == "index" else _ScriptedIndex((indexed,))
    return store, index, attic


@pytest.mark.parametrize("failure", ["index", "word_scan"])
@pytest.mark.parametrize(
    "write_error", [StoreError, StoreCommitUnknown, StoreContention, StoreUnavailable]
)
def test_a_dependency_failure_keeps_its_answer_when_its_denial_cannot_be_written(
    catalogue: Catalogue, tmp_path: Path, failure: str, write_error: type[Exception]
) -> None:
    """The stable answer, without a receipt, and one log line naming
    the audit write's failure by its class alone."""
    store, index, attic = _dependency_failure(
        tmp_path, failure, write_error("audit text")
    )
    before, stream = _audit_rows(tmp_path), StringIO()

    outcome = _faulted_retrieve(
        tmp_path, store, index, attic, configure_logging(stream)
    )

    assert isinstance(outcome, UnrecordedRejected)
    assert outcome.audit_receipt is None
    assert outcome.failure == StableFailure(
        FailureCode.DEPENDENCY_UNAVAILABLE,
        "Dependency unavailable.",
        _CORRELATION_ID,
        RetryClass.AFTER_DELAY,
    )
    assert store.writes == 1
    assert _audit_rows(tmp_path) == before
    assert "text" not in stream.getvalue()
    assert [
        (line["event"], line["exception_type"], line["correlation_id"])
        for line in _logged(stream)
    ] == [("retrieve_denial_unrecorded", write_error.__name__, str(_CORRELATION_ID))]


@pytest.mark.parametrize("failure", ["index", "word_scan"])
def test_a_failed_log_write_does_not_replace_a_dependency_failures_answer(
    catalogue: Catalogue, tmp_path: Path, failure: str
) -> None:
    store, index, attic = _dependency_failure(tmp_path, failure, StoreError("audit"))
    stream = _FailsOnce()
    outcome = _faulted_retrieve(
        tmp_path, store, index, attic, configure_logging(stream)
    )
    assert isinstance(outcome, UnrecordedRejected) and stream.failed


class _Stopped(BaseException):
    """What still leaves the audit write: not an ``Exception``."""


@pytest.mark.parametrize("failure", ["index", "word_scan"])
def test_what_leaves_the_audit_write_does_not_hold_the_dependencys_error(
    catalogue: Catalogue, tmp_path: Path, failure: str
) -> None:
    """The index's error may carry the query or a server message."""
    error = _Stopped()
    store, index, attic = _dependency_failure(tmp_path, failure, error)
    with pytest.raises(_Stopped) as raised:
        _faulted_retrieve(tmp_path, store, index, attic)
    assert raised.value is error
    assert error.__context__ is None and error.__cause__ is None


@pytest.mark.parametrize("case", ["realm", "scope", "screen", "revoked", "disclosure"])
def test_a_refusal_over_authority_fails_closed_when_it_cannot_be_recorded(
    catalogue: Catalogue, tmp_path: Path, case: str
) -> None:
    """The audit write's failure leaves, and never an answer: only a
    dependency failure is answered without its record."""
    indexed, attic = _seed_every_source(tmp_path)
    index = _HookedIndex((indexed,))
    command = _command(query="quartz")
    if case == "realm":
        command = _command(scope=Scope("unknown-realm", ()))
    elif case == "scope":
        command = _command(scope=Scope(_REALM, ()))
    elif case == "screen":
        command = _command(query=_PEM_QUERY)
    elif case == "revoked":
        _revoke_row(tmp_path, _DATA_GRANT_ID)
    else:
        index.meanwhile = lambda: _revoke_row(tmp_path, _DATA_GRANT_ID)
    before, stream = _audit_rows(tmp_path), StringIO()
    error = StoreError("audit")
    store = _FaultedStore(
        catalogue_store(tmp_path), 0, StoreError("unused"), write_error=error
    )

    with pytest.raises(StoreError) as raised:
        _faulted_retrieve(
            tmp_path, store, index, attic, configure_logging(stream), command
        )

    assert raised.value is error
    assert store.writes == 1 and stream.getvalue() == ""
    assert _audit_rows(tmp_path) == before


def test_a_reconciliation_store_failure_is_recorded_once_and_leaves_as_itself(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    indexed, attic = _seed_every_source(tmp_path)
    before = len(_audit_rows(tmp_path))
    error = StoreError("injected reconciliation")
    store = _FaultedStore(catalogue_store(tmp_path), _RECONCILE, error)
    with pytest.raises(StoreError) as raised:
        _faulted_retrieve(tmp_path, store, _ScriptedIndex((indexed,)), attic)
    assert raised.value is error
    assert len(_audit_rows(tmp_path)) == before + 1
    event = _last_realm_event(tmp_path).draft
    assert (event.outcome, event.reason_code, event.grant_id) == (
        Outcome.DENY,
        "catalogue_unavailable",
        _DATA_GRANT_ID,
    )


@pytest.mark.parametrize("fault", ["runner_cleanup", "representation_assertion"])
def test_unexpected_query_worker_fault_denies_retrieve_once(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    _, evidence_id = _ingest_with_evidence(tmp_path, bodies=("quartz",))
    attic = _ScriptedAttic((evidence_id,))

    index = _postgres_index(catalogue_store(tmp_path), DeterministicEmbedding())
    if fault == "runner_cleanup":
        close_runner = asyncio.Runner.close

        def broken_cleanup(runner: asyncio.Runner) -> None:
            close_runner(runner)
            raise RuntimeError("private cleanup detail")

        monkeypatch.setattr(asyncio.Runner, "close", broken_cleanup)
    else:

        async def broken_representation(text: str) -> list[float]:
            raise AssertionError("private representation detail")

        monkeypatch.setattr(index._query, "embed_text", broken_representation)

    try:
        with pytest.raises(PostgresIndexError) as raised:
            index.search(
                "quartz",
                6,
                (canonical_partition(_REALM, "[]"),),
                classifications=frozenset(Classification),
                trust=frozenset(TrustClass),
                at=_NOW,
            )
        assert type(raised.value) is PostgresIndexError
        assert raised.value.args == ("query_embedding_failed",)
        assert raised.value.__cause__ is raised.value.__context__ is None

        outcome = _authority(tmp_path, index=index, attic=attic).retrieve(
            _agent_actor(), _command(query="quartz"), correlation_id=_REQUEST_CID
        )
    finally:
        index.close()

    assert isinstance(outcome, Rejected)
    assert outcome.failure == StableFailure(
        FailureCode.DEPENDENCY_UNAVAILABLE,
        "Dependency unavailable.",
        _REQUEST_CID,
        RetryClass.AFTER_DELAY,
    )
    (event,) = _events(tmp_path, _REQUEST_CID)
    assert (event.draft.outcome, event.draft.reason_code, event.draft.grant_id) == (
        Outcome.DENY,
        "index_unavailable",
        _DATA_GRANT_ID,
    )
    assert event.draft.affected_fact_ids == () and attic.calls == []


def test_a_damaged_body_is_left_out_of_retrieve(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Found by the index or by its words, it is discarded like
    any row the value layer refuses, and the other facts answer."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    good, damaged = (
        _ingest_facts(tmp_path, bodies=(body,))[0]
        for body in ("build went well", "build went badly")
    )
    name = catalogue.name_of(tmp_path)
    assert name is not None
    with catalogue.tamper(name, "data") as connection:
        connection.execute(
            "UPDATE facts SET body = ? WHERE fact_id = ?", (b"\xff", str(damaged))
        )
    for index in (_ScriptedIndex((damaged, good)), _ScriptedIndex(())):
        logger = Mock()
        result = _retrieve(tmp_path, _command(), index=index, logger=logger)
        assert isinstance(result, RetrievalResult)
        assert [hit.fact_id for hit in result.hits] == [good]
        # The operator is told, once and without the fact's identity.
        logger.emit.assert_called_once_with(
            LogEvent.FACT_BODY_UNREADABLE,
            level=logging.WARNING,
            transport=None,
            correlation_id=_CORRELATION_ID,
        )
