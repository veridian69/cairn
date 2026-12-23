"""P-40: the projection deliverer, and P-39's other half — that an
instance without a retrieval index queues no projection work at all.

Scaffolding mirrors ``tests/evidence/test_delivery.py``: a real migrated
catalogue, a real realm and ingester seeded directly, and real ingest /
promote / invalidate commands producing the outbox rows under test. What
differs is what the rows carry — nothing (I-68) — so most of these tests
are about state read at delivery time rather than bytes carried from
enqueue.
"""

import itertools
import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest
from support import catalogue_rows
from support.memory_catalogue import catalogue_at, restarted
from support.store import catalogue_store

from cairn.authority.credentials import GrantOperation, PrincipalKind
from cairn.authority.custody import FactDraft, SourceType
from cairn.authority.gate import Actor
from cairn.authority.mutations import (
    CairnAuthority,
    IngestAssertion,
    InvalidateFacts,
)
from cairn.catalogue.audit import Classification, Scope, ScopeSegment, TrustClass
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import CatalogueTransactions, Committed
from cairn.operations.metrics import Metrics, OutboxQueue
from cairn.projection.adapter import (
    FactProjected,
    IndexAdapter,
    ProjectedFactState,
    ProjectionFailed,
)
from cairn.projection.delivery import (
    DeliveryPosition,
    DeliveryReport,
    _oldest_age_seconds,
    _parse_batch,
    deliver_projection_outbox,
)
from cairn.projection.partition import canonical_partition, canonical_segments_json
from cairn.runtime.logging import LogEvent, configure_logging
from cairn.screening import SecretScreen

_INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
_NOW = datetime(2026, 8, 9, 10, 0, 0, tzinfo=UTC)
_REALM = "acme"
_JOB = ScopeSegment(kind="job", identifier="job-1")
_SCOPE = Scope(_REALM, (_JOB,))
_AGENT_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
_AGENT_CREDENTIAL_ID = UUID("aaaaaaaa-bbbb-4aaa-8aaa-aaaaaaaaaaaa")
_GRANT_ID = UUID("eeeeeeee-1111-4eee-8eee-eeeeeeeeeeee")
_CORRELATION_ID = UUID("88888888-8888-4888-8888-888888888888")
# Passes migration 0004's shape CHECK but fails UUID(): the CHECK's `?`
# wildcards accept a dash where UUID() requires a hex digit.
_HOSTILE_WORK_ID = "0000000--0000-4000-8000-000000000000"
_ALL_CLASSIFICATIONS = frozenset(Classification)


class RecordingIndex:
    """Accepts everything and remembers what it was asked to project."""

    def __init__(self) -> None:
        self.projected: list[ProjectedFactState] = []

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        self.projected.append(state)
        return FactProjected()

    def search(
        self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
    ) -> tuple[UUID, ...]:
        raise NotImplementedError

    def clear(self, partition_keys: tuple[str, ...] | None) -> None:
        raise NotImplementedError


class RaisingIndex:
    """P-14: adapter infrastructure failures raise."""

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        raise RuntimeError("index unreachable")

    def search(
        self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
    ) -> tuple[UUID, ...]:
        raise NotImplementedError

    def clear(self, partition_keys: tuple[str, ...] | None) -> None:
        raise NotImplementedError


class RefusingIndex:
    """Returns the typed domain refusal, with a code of the caller's
    choosing so the storage guard can be exercised."""

    def __init__(self, code: str = "index_rebuilding") -> None:
        self._code = code

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        return ProjectionFailed(code=self._code)

    def search(
        self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
    ) -> tuple[UUID, ...]:
        raise NotImplementedError

    def clear(self, partition_keys: tuple[str, ...] | None) -> None:
        raise NotImplementedError


class StrangeResultIndex:
    """Returns a value the Protocol does not enforce at runtime."""

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        return cast(FactProjected, "delivered, honest")

    def search(
        self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
    ) -> tuple[UUID, ...]:
        raise NotImplementedError

    def clear(self, partition_keys: tuple[str, ...] | None) -> None:
        raise NotImplementedError


# --- scaffolding -------------------------------------------------------


def _uuid_seq(start: int) -> Callable[[], UUID]:
    counter = itertools.count(start)

    def factory() -> UUID:
        return UUID(f"{next(counter):08x}-0000-4000-8000-000000000000")

    return factory


def _idem(n: int) -> UUID:
    return UUID(f"{n:08x}-0000-4000-8000-000000000000")


def _json_column(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _seed_catalogue(data_path: Path) -> None:
    catalogue_at(data_path, _INSTANCE_ID, _NOW)
    with catalogue_rows.write(data_path) as connection:
        connection.execute(
            "INSERT INTO realms (realm_id, created_at) VALUES (?, ?)",
            (_REALM, canonical_timestamp(_NOW)),
        )
        connection.execute(
            "INSERT INTO audit_heads "
            "(chain_kind, chain_identity, last_sequence, last_hash) "
            "VALUES ('realm', ?, 0, ?)",
            (_REALM, bytes(32)),
        )
        connection.execute(
            "INSERT INTO principals (principal_id, kind, label, created_at) "
            "VALUES (?, ?, ?, ?)",
            (
                str(_AGENT_ID),
                PrincipalKind.WORKLOAD.value,
                "agent",
                canonical_timestamp(_NOW),
            ),
        )
        connection.execute(
            "INSERT INTO credentials "
            "(credential_id, principal_id, verifier, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, NULL)",
            (
                str(_AGENT_CREDENTIAL_ID),
                str(_AGENT_ID),
                bytes(32),
                canonical_timestamp(_NOW),
            ),
        )
        connection.execute(
            "INSERT INTO grants (grant_id, principal_id, realm_id, scope_segments, "
            "operations, read_clearance, write_classifications, "
            "delegable_operations, issued_by, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)",
            (
                str(_GRANT_ID),
                str(_AGENT_ID),
                _REALM,
                _json_column([{"id": _JOB.identifier, "kind": _JOB.kind}]),
                _json_column(
                    [
                        GrantOperation.INGEST.value,
                        GrantOperation.INVALIDATE.value,
                        GrantOperation.PROMOTE.value,
                        GrantOperation.RETRIEVE.value,
                    ]
                ),
                Classification.RESTRICTED.value,
                _json_column(sorted(c.value for c in _ALL_CLASSIFICATIONS)),
                "2027-01-01T00:00:00.000000Z",
                canonical_timestamp(_NOW),
            ),
        )


def _transactions(
    data_path: Path, *, now: datetime = _NOW, uuid_seed: int = 0x10000000
) -> CatalogueTransactions:
    return CatalogueTransactions(
        catalogue_store(data_path),
        writer_gate=threading.Lock(),
        clock=lambda: now,
        uuid_factory=_uuid_seq(uuid_seed),
    )


def _authority(
    data_path: Path,
    *,
    now: datetime = _NOW,
    seed: int = 0x30000000,
    retrieval_index_enabled: bool = True,
) -> CairnAuthority:
    return CairnAuthority(
        catalogue_store(data_path),
        _transactions(data_path, now=now, uuid_seed=seed),
        clock=lambda: now,
        uuid_factory=_uuid_seq(seed),
        exact_evidence_enabled=False,
        screen=SecretScreen(),
        retrieval_index_enabled=retrieval_index_enabled,
    )


def _actor() -> Actor:
    return Actor(principal_id=_AGENT_ID, credential_id=_AGENT_CREDENTIAL_ID)


def _ingest(
    data_path: Path,
    bodies: tuple[str, ...],
    n: int,
    *,
    now: datetime = _NOW,
    retrieval_index_enabled: bool = True,
) -> tuple[UUID, ...]:
    authority = _authority(
        data_path,
        now=now,
        seed=0x30000000 + n * 0x1000,
        retrieval_index_enabled=retrieval_index_enabled,
    )
    outcome = authority.ingest(
        _actor(),
        IngestAssertion(
            scope=_SCOPE,
            classification=Classification.INTERNAL,
            source_type=SourceType.AGENT_CLAIM,
            facts=tuple(
                FactDraft(body=body, valid_from=None, valid_to=None) for body in bodies
            ),
            requested_trust=TrustClass.CANDIDATE,
        ),
        idempotency_key=_idem(n),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(outcome, Committed), outcome
    return outcome.value.fact_ids


def _invalidate(
    data_path: Path, fact_ids: tuple[UUID, ...], n: int, *, now: datetime
) -> None:
    authority = _authority(data_path, now=now, seed=0x50000000 + n * 0x1000)
    outcome = authority.invalidate(
        _actor(),
        InvalidateFacts(fact_ids=fact_ids, reason="superseded", superseded_by=None),
        idempotency_key=_idem(0x900 + n),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(outcome, Committed), outcome


def _outbox_rows(data_path: Path) -> list[tuple[object, ...]]:
    return catalogue_rows.rows(
        data_path,
        "SELECT sequence, work_id, kind, fact_id, attempts, last_attempt_at, "
        "last_failure_code FROM projection_outbox ORDER BY sequence",
    )


def _audit_event_count(data_path: Path) -> int:
    with catalogue_rows.write(data_path) as connection:
        row = connection.execute("SELECT COUNT(*) FROM audit_events").fetchone()
        return cast(int, row[0])


# --- P-39: no index, no queued work ------------------------------------


@pytest.mark.postgres
def test_a_disabled_index_queues_no_projection_work(tmp_path: Path) -> None:
    """P-39: with no index there is no deliverer, so rows would only
    accumulate. The catalogue is authoritative and rebuild-index
    re-projects from it, so nothing is lost."""
    _seed_catalogue(tmp_path)

    fact_ids = _ingest(
        tmp_path, ("the build is green",), 1, retrieval_index_enabled=False
    )

    assert len(fact_ids) == 1
    assert _outbox_rows(tmp_path) == []


@pytest.mark.postgres
def test_an_enabled_index_queues_one_row_per_fact(tmp_path: Path) -> None:
    _seed_catalogue(tmp_path)

    fact_ids = _ingest(tmp_path, ("the build is green", "the tests pass"), 1)

    rows = _outbox_rows(tmp_path)
    assert [row[2] for row in rows] == ["fact-ingested", "fact-ingested"]
    assert {row[3] for row in rows} == {str(fact_id) for fact_id in fact_ids}


# --- P-40: delivery ----------------------------------------------------


@pytest.mark.postgres
def test_delivery_of_an_empty_outbox_reports_zero(tmp_path: Path) -> None:
    _seed_catalogue(tmp_path)
    index = RecordingIndex()

    report = deliver_projection_outbox(
        _transactions(tmp_path), index, clock=lambda: _NOW
    )

    assert report == DeliveryReport(delivered=0, failed=0, remaining=0)
    assert index.projected == []


@pytest.mark.postgres
def test_a_pending_row_projects_current_state_and_is_confirmed(
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    fact_ids = _ingest(tmp_path, ("the build is green",), 1)
    index = RecordingIndex()

    report = deliver_projection_outbox(
        _transactions(tmp_path), index, clock=lambda: _NOW
    )

    assert report == DeliveryReport(delivered=1, failed=0, remaining=0)
    assert _outbox_rows(tmp_path) == []
    (state,) = index.projected
    assert state.fact_id == fact_ids[0]
    assert state.body == "the build is green"
    assert state.realm_id == _REALM
    assert state.segments == (_JOB,)
    assert state.classification is Classification.INTERNAL
    assert state.trust is TrustClass.CANDIDATE
    assert state.invalidated_at is None
    assert state.partition_key == canonical_partition(
        _REALM, canonical_segments_json((_JOB,))
    )


@pytest.mark.postgres
def test_a_fact_invalidated_after_enqueue_projects_as_invalidated(
    tmp_path: Path,
) -> None:
    """I-68's rows are content-free, so what is delivered is the state the
    catalogue holds *now*. This is the property that lets one project()
    serve all three work kinds."""
    _seed_catalogue(tmp_path)
    fact_ids = _ingest(tmp_path, ("the build is green",), 1)
    later = _NOW + timedelta(minutes=5)
    _invalidate(tmp_path, fact_ids, 1, now=later)
    index = RecordingIndex()

    deliver_projection_outbox(_transactions(tmp_path), index, clock=lambda: later)

    # Two rows: the ingest's and the invalidation's, both for one fact.
    assert len(index.projected) == 2
    for state in index.projected:
        assert state.fact_id == fact_ids[0]
        assert state.invalidated_at == later
    assert _outbox_rows(tmp_path) == []


@pytest.mark.postgres
def test_rows_deliver_in_sequence_order_and_the_limit_bounds_one_run(
    tmp_path: Path,
) -> None:
    """I-78: two rows written in one transaction share a created_at, so
    ordering is the sequence column's job and nothing else's."""
    _seed_catalogue(tmp_path)
    first = _ingest(tmp_path, ("fact one", "fact two"), 1)
    second = _ingest(tmp_path, ("fact three",), 2)
    index = RecordingIndex()

    report = deliver_projection_outbox(
        _transactions(tmp_path), index, clock=lambda: _NOW, limit=2
    )

    assert report == DeliveryReport(delivered=2, failed=0, remaining=1)
    assert [state.fact_id for state in index.projected] == list(first)
    remaining = _outbox_rows(tmp_path)
    assert [row[3] for row in remaining] == [str(second[0])]


@pytest.mark.postgres
def test_a_raising_index_records_a_retryable_attempt_and_retains_the_row(
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    _ingest(tmp_path, ("the build is green",), 1)
    later = _NOW + timedelta(seconds=30)

    report = deliver_projection_outbox(
        _transactions(tmp_path), RaisingIndex(), clock=lambda: later
    )

    assert report == DeliveryReport(delivered=0, failed=1, remaining=1)
    (row,) = _outbox_rows(tmp_path)
    assert row[4] == 1
    assert row[5] == canonical_timestamp(later)
    assert row[6] == "index_unavailable"


@pytest.mark.postgres
def test_a_typed_refusal_keeps_its_own_code(tmp_path: Path) -> None:
    _seed_catalogue(tmp_path)
    _ingest(tmp_path, ("the build is green",), 1)

    report = deliver_projection_outbox(
        _transactions(tmp_path), RefusingIndex(), clock=lambda: _NOW
    )

    assert report == DeliveryReport(delivered=0, failed=1, remaining=1)
    (row,) = _outbox_rows(tmp_path)
    assert row[6] == "index_rebuilding"


@pytest.mark.postgres
def test_an_unstorable_refusal_code_is_replaced_not_dropped(
    tmp_path: Path,
) -> None:
    """The refusal is real and must be recorded; only its spelling is the
    adapter's to get wrong. A code the column's CHECK would reject would
    otherwise abort the confirming transaction and lose the attempt."""
    _seed_catalogue(tmp_path)
    _ingest(tmp_path, ("the build is green",), 1)

    report = deliver_projection_outbox(
        _transactions(tmp_path),
        RefusingIndex(code="Index Unavailable; DROP TABLE facts--"),
        clock=lambda: _NOW,
    )

    assert report == DeliveryReport(delivered=0, failed=1, remaining=1)
    (row,) = _outbox_rows(tmp_path)
    assert row[6] == "index_refused"


@pytest.mark.postgres
def test_an_unrecognised_result_is_treated_as_unavailable_not_delivered(
    tmp_path: Path,
) -> None:
    """Fail-closed, as the evidence deliverer is: only an explicit
    FactProjected deletes a row."""
    _seed_catalogue(tmp_path)
    _ingest(tmp_path, ("the build is green",), 1)

    report = deliver_projection_outbox(
        _transactions(tmp_path), StrangeResultIndex(), clock=lambda: _NOW
    )

    assert report == DeliveryReport(delivered=0, failed=1, remaining=1)
    (row,) = _outbox_rows(tmp_path)
    assert row[6] == "index_unavailable"


@pytest.mark.postgres
def test_pending_work_survives_restart_and_completes_on_a_second_run(
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    _ingest(tmp_path, ("the build is green",), 1)
    deliver_projection_outbox(
        _transactions(tmp_path), RaisingIndex(), clock=lambda: _NOW
    )

    # A real restart: a new store, the lease released and taken anew.
    restarted(tmp_path)
    index = RecordingIndex()
    report = deliver_projection_outbox(
        _transactions(tmp_path), index, clock=lambda: _NOW
    )

    assert report == DeliveryReport(delivered=1, failed=0, remaining=0)
    assert len(index.projected) == 1
    assert _outbox_rows(tmp_path) == []


@pytest.mark.postgres
def test_a_row_another_deliverer_won_is_skipped_not_double_counted(
    tmp_path: Path,
) -> None:
    """The ``(work_id, attempts)`` condition is defence in depth behind the
    single-consumer rule: zero affected rows means another deliverer won,
    and the run skips it rather than counting a delivery it did not make."""
    _seed_catalogue(tmp_path)
    _ingest(tmp_path, ("the build is green",), 1)

    class _StealingIndex:
        def project(
            self, state: ProjectedFactState
        ) -> FactProjected | ProjectionFailed:
            with catalogue_rows.write(tmp_path) as connection:
                connection.execute("DELETE FROM projection_outbox")
            return FactProjected()

        def search(
            self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
        ) -> tuple[UUID, ...]:
            raise NotImplementedError

        def clear(self, partition_keys: tuple[str, ...] | None) -> None:
            raise NotImplementedError

    report = deliver_projection_outbox(
        _transactions(tmp_path), _StealingIndex(), clock=lambda: _NOW
    )

    assert report == DeliveryReport(delivered=0, failed=0, remaining=0)


@pytest.mark.postgres
def test_an_unreadable_row_is_skipped_logged_and_left_in_place(
    tmp_path: Path,
) -> None:
    """A schema-legal work_id that UUID() cannot parse is never handed to
    the index: there is no identity left to trust it with."""
    _seed_catalogue(tmp_path)
    fact_ids = _ingest(tmp_path, ("the build is green",), 1)
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute("DELETE FROM projection_outbox")
        connection.execute(
            "INSERT INTO projection_outbox (work_id, kind, fact_id, mutation_id, "
            "created_at, attempts) VALUES (?, 'fact-ingested', ?, ?, ?, 0)",
            (
                _HOSTILE_WORK_ID,
                str(fact_ids[0]),
                "20000000-0000-4000-8000-000000000000",
                canonical_timestamp(_NOW),
            ),
        )
    stream = StringIO()
    logger = configure_logging(stream)
    index = RecordingIndex()

    report = deliver_projection_outbox(
        _transactions(tmp_path), index, clock=lambda: _NOW, logger=logger
    )

    assert report == DeliveryReport(delivered=0, failed=0, remaining=1)
    assert index.projected == []
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert any(
        event["event"] == LogEvent.PROJECTION_OUTBOX_ROW_UNREADABLE.value
        for event in events
    )


@pytest.mark.postgres
def test_a_row_whose_stored_scope_is_meaningless_is_unreadable_not_crashing(
    tmp_path: Path,
) -> None:
    """The scope_segments CHECK pins minified-array shape only, so
    ``[{"kind": 7, "id": 1}]`` is a legal row whose ScopeSegment
    construction must fail as a typed error rather than escaping."""
    _seed_catalogue(tmp_path)
    _ingest(tmp_path, ("the build is green",), 1)
    # facts carries a BEFORE UPDATE trigger, so the meaningless scope is
    # inserted as its own row rather than edited into an existing one —
    # which is also the more honest shape: this is what a catalogue
    # restored from a pre-STRICT schema could actually hold.
    hostile_fact_id = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute("DELETE FROM projection_outbox")
        connection.execute(
            "INSERT INTO facts (fact_id, realm_id, scope_segments, body, trust, "
            "classification, assertion_id, derived_from, promoted_by, evidence_id, "
            "valid_from, valid_to, recorded_at) "
            "SELECT ?, realm_id, ?, body, trust, classification, assertion_id, "
            "derived_from, promoted_by, evidence_id, valid_from, valid_to, "
            "recorded_at FROM facts LIMIT 1",
            (hostile_fact_id, '[{"id":1,"kind":7}]'),
        )
        connection.execute(
            "INSERT INTO projection_outbox (work_id, kind, fact_id, mutation_id, "
            "created_at, attempts) VALUES (?, 'fact-ingested', ?, ?, ?, 0)",
            (
                "0000000a-0000-4000-8000-000000000000",
                hostile_fact_id,
                "20000000-0000-4000-8000-000000000000",
                canonical_timestamp(_NOW),
            ),
        )
    index = RecordingIndex()

    report = deliver_projection_outbox(
        _transactions(tmp_path), index, clock=lambda: _NOW
    )

    assert report == DeliveryReport(delivered=0, failed=0, remaining=1)
    assert index.projected == []


@pytest.mark.postgres
def test_delivery_appends_no_audit_event(tmp_path: Path) -> None:
    """Delivery is operational work (P-40)."""
    _seed_catalogue(tmp_path)
    _ingest(tmp_path, ("the build is green",), 1)
    before = _audit_event_count(tmp_path)

    deliver_projection_outbox(
        _transactions(tmp_path), RecordingIndex(), clock=lambda: _NOW
    )

    assert _audit_event_count(tmp_path) == before


@pytest.mark.postgres
def test_metrics_report_depth_and_age_for_the_projection_queue(
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    _ingest(tmp_path, ("fact one", "fact two"), 1)
    metrics = Metrics()
    later = _NOW + timedelta(seconds=90)

    deliver_projection_outbox(
        _transactions(tmp_path),
        RaisingIndex(),
        clock=lambda: later,
        metrics=metrics,
    )

    rendered, _ = metrics.render()
    body = rendered.decode("utf-8")
    assert f'queue="{OutboxQueue.PROJECTION.value}"' in body
    assert f'queue="{OutboxQueue.EVIDENCE.value}"' not in body


@pytest.mark.postgres
def test_the_completion_log_carries_only_safe_counts(tmp_path: Path) -> None:
    _seed_catalogue(tmp_path)
    _ingest(tmp_path, ("the build is green",), 1)
    stream = StringIO()
    logger = configure_logging(stream)

    deliver_projection_outbox(
        _transactions(tmp_path), RecordingIndex(), clock=lambda: _NOW, logger=logger
    )

    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    completed = [
        event
        for event in events
        if event["event"] == LogEvent.PROJECTION_DELIVERY_COMPLETED.value
    ]
    assert len(completed) == 1
    assert completed[0]["delivered"] == 1
    # I-32: no scope path, body or partition encoding anywhere in the line.
    line = json.dumps(completed[0])
    assert _JOB.identifier not in line
    assert "the build is green" not in line


# --- the defensive arms, unit level ------------------------------------


def test_an_empty_queue_reports_zero_age_not_an_unreadable_one() -> None:
    assert _oldest_age_seconds(None, _NOW) == 0.0


def test_a_future_dated_row_clamps_to_zero_rather_than_going_negative() -> None:
    """A clock stepping backwards between the write and this read is
    ordinary operational reality, and a negative age would cost the run
    its report over a gauge."""
    ahead = canonical_timestamp(_NOW + timedelta(minutes=5))

    assert _oldest_age_seconds(ahead, _NOW) == 0.0


@pytest.mark.postgres
def test_a_corrupt_created_at_costs_the_age_gauge_not_the_report(
    tmp_path: Path,
) -> None:
    """ck_projection_outbox_created_at is shape-only: '9999-99-99T99:99:...'
    passes it while being no calendar timestamp. Depth is still exact,
    because COUNT(*) parses nothing."""
    _seed_catalogue(tmp_path)
    fact_ids = _ingest(tmp_path, ("the build is green",), 1)
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute("DELETE FROM projection_outbox")
        connection.execute(
            "INSERT INTO projection_outbox (work_id, kind, fact_id, mutation_id, "
            "created_at, attempts) VALUES (?, 'fact-ingested', ?, ?, ?, 0)",
            (
                "0000000b-0000-4000-8000-000000000000",
                str(fact_ids[0]),
                "20000000-0000-4000-8000-000000000000",
                "9999-99-99T99:99:99.999999Z",
            ),
        )
    metrics = Metrics()
    stream = StringIO()
    logger = configure_logging(stream)

    report = deliver_projection_outbox(
        _transactions(tmp_path),
        RaisingIndex(),
        clock=lambda: _NOW,
        metrics=metrics,
        logger=logger,
    )

    assert report == DeliveryReport(delivered=0, failed=1, remaining=1)
    rendered, _ = metrics.render()
    assert f'queue="{OutboxQueue.PROJECTION.value}"' not in rendered.decode("utf-8")
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert any(
        event["event"] == LogEvent.PROJECTION_OUTBOX_AGE_UNREADABLE.value
        for event in events
    )


def _row(**overrides: object) -> tuple[object, ...]:
    row: list[object] = [
        "0000000c-0000-4000-8000-000000000000",  # work_id
        0,  # attempts
        "0000000d-0000-4000-8000-000000000000",  # fact_id
        _REALM,
        canonical_segments_json((_JOB,)),
        b"the build is green",
        Classification.INTERNAL.value,
        TrustClass.CANDIDATE.value,
        canonical_timestamp(_NOW),
        None,
        None,
        None,
    ]
    positions = {
        "attempts": 1,
        "realm_id": 3,
        "scope_segments": 4,
        "body": 5,
        "classification": 6,
        "trust": 7,
        "recorded_at": 8,
        "valid_from": 9,
    }
    for name, value in overrides.items():
        row[positions[name]] = value
    return tuple(row)


def test_a_well_formed_row_parses() -> None:
    """The positive that makes the guard tests below meaningful: without
    it they could all pass against a parser that rejected everything."""
    parsed, unreadable = _parse_batch((_row(),))

    assert unreadable == ()
    assert len(parsed) == 1


def test_rows_carrying_values_of_the_wrong_type_are_unreadable() -> None:
    """STRICT bounds a column's storage class, not its meaning, and a
    catalogue restored from a pre-STRICT schema can hold anything. Every
    such row is skipped rather than crashing the run."""
    hostile = (
        _row(attempts="two"),
        _row(body=7),
        _row(body=b"\xff"),
        _row(realm_id=1),
        _row(scope_segments=None),
        _row(classification=3),
        _row(trust=object()),
        _row(valid_from=17),
        _row(recorded_at="not a timestamp"),
        _row(scope_segments='{"kind":"repo"}'),
        _row(scope_segments='[{"kind":7,"id":1}]'),
        _row(scope_segments='[{"kind":"repo"}]'),
    )

    parsed, unreadable = _parse_batch(hostile)

    assert parsed == ()
    assert len(unreadable) == len(hostile)
    assert set(unreadable) == {"0000000c-0000-4000-8000-000000000000"}


def test_an_unsafe_work_id_is_logged_as_none_rather_than_echoed() -> None:
    """``_parse_batch`` must never hand the logger a value that could make
    ``emit`` raise — the crash the guard exists to prevent."""
    parsed, unreadable = _parse_batch(
        (_row(body=7)[:0] + ("../etc/passwd",) + _row(body=7)[1:],)
    )

    assert parsed == ()
    assert unreadable == (None,)


class _StealThenFail:
    """Deletes the row mid-attempt, then fails — so the conditional
    confirming write finds nothing and the run must not count a failure it
    did not record. Mirrors the evidence deliverer's two equivalents."""

    def __init__(self, data_path: Path, *, raise_it: bool) -> None:
        self._data_path = data_path
        self._raise_it = raise_it

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        with catalogue_rows.write(self._data_path) as connection:
            connection.execute("DELETE FROM projection_outbox")
        if self._raise_it:
            raise RuntimeError("index unreachable")
        return ProjectionFailed(code="index_rebuilding")

    def search(
        self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
    ) -> tuple[UUID, ...]:
        raise NotImplementedError

    def clear(self, partition_keys: tuple[str, ...] | None) -> None:
        raise NotImplementedError


@pytest.mark.postgres
def test_the_conditional_write_defence_skips_a_stolen_row_on_the_raise_path(
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    _ingest(tmp_path, ("the build is green",), 1)

    report = deliver_projection_outbox(
        _transactions(tmp_path),
        _StealThenFail(tmp_path, raise_it=True),
        clock=lambda: _NOW,
    )

    assert report == DeliveryReport(delivered=0, failed=0, remaining=0)


@pytest.mark.postgres
def test_the_conditional_write_defence_skips_a_stolen_row_on_the_refusal_path(
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    _ingest(tmp_path, ("the build is green",), 1)

    report = deliver_projection_outbox(
        _transactions(tmp_path),
        _StealThenFail(tmp_path, raise_it=False),
        clock=lambda: _NOW,
    )

    assert report == DeliveryReport(delivered=0, failed=0, remaining=0)


@pytest.mark.postgres
def test_an_unreadable_age_without_a_logger_still_completes(tmp_path: Path) -> None:
    """The logger is optional throughout; losing the age gauge must not
    depend on there being somewhere to say so."""
    _seed_catalogue(tmp_path)
    fact_ids = _ingest(tmp_path, ("the build is green",), 1)
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute("DELETE FROM projection_outbox")
        connection.execute(
            "INSERT INTO projection_outbox (work_id, kind, fact_id, mutation_id, "
            "created_at, attempts) VALUES (?, 'fact-ingested', ?, ?, ?, 0)",
            (
                "0000000e-0000-4000-8000-000000000000",
                str(fact_ids[0]),
                "20000000-0000-4000-8000-000000000000",
                "9999-99-99T99:99:99.999999Z",
            ),
        )

    report = deliver_projection_outbox(
        _transactions(tmp_path),
        RaisingIndex(),
        clock=lambda: _NOW,
        metrics=Metrics(),
    )

    # The row is retained, so its corrupt created_at is still the MIN the
    # gauge would have parsed — the arm this test exists for.
    assert report == DeliveryReport(delivered=0, failed=1, remaining=1)


# --- rotation past failing rows ----------------------------------------------


class _FailingFor(RecordingIndex):
    """Records every attempt; refuses the facts in ``failing``."""

    def __init__(self, failing: tuple[UUID, ...] = ()) -> None:
        super().__init__()
        self.failing = set(failing)

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        self.projected.append(state)
        if state.fact_id in self.failing:
            return ProjectionFailed(code="index_refused")
        return FactProjected()

    def take(self) -> list[UUID]:
        """The facts attempted since the last call."""
        attempted = [state.fact_id for state in self.projected]
        self.projected.clear()
        return attempted


def _rotating_run(
    data_path: Path,
    index: IndexAdapter,
    position: DeliveryPosition,
    *,
    limit: int = 2,
) -> DeliveryReport:
    return deliver_projection_outbox(
        _transactions(data_path),
        index,
        clock=lambda: _NOW,
        limit=limit,
        position=position,
    )


@pytest.mark.postgres
def test_more_failing_rows_than_a_run_takes_do_not_starve_a_newer_row(
    tmp_path: Path,
) -> None:
    """With N rows ahead of it, a new row is attempted within
    ``N // limit + 1`` runs: here 5 // 2 + 1 = 3, however many of them fail.
    The failing rows are each retried once a lap, for ever."""
    _seed_catalogue(tmp_path)
    failing = _ingest(tmp_path, tuple(f"poison {n}" for n in range(5)), 1)
    (newer,) = _ingest(tmp_path, ("newer",), 2)
    index = _FailingFor(failing)
    position = DeliveryPosition()

    reports = [_rotating_run(tmp_path, index, position) for _ in range(3)]

    assert index.take() == [*failing, newer]
    assert reports[-1] == DeliveryReport(delivered=1, failed=1, remaining=5)
    # Two whole laps of five rows, two at a time.
    for _ in range(5):
        _rotating_run(tmp_path, index, position)
    assert index.take() == [*failing, *failing]
    assert [row[4] for row in _outbox_rows(tmp_path)] == [3] * 5


@pytest.mark.postgres
def test_failing_rows_spread_through_the_queue_are_passed_and_the_run_wraps(
    tmp_path: Path,
) -> None:
    """A run that reaches the end fills up from the head, and never attempts
    a row twice; a row added between runs is reached before the wrap."""
    _seed_catalogue(tmp_path)
    a, b, c, d, e = _ingest(tmp_path, tuple("abcde"), 1)
    index = _FailingFor((a, c, e))
    position = DeliveryPosition()

    _rotating_run(tmp_path, index, position, limit=3)
    assert index.take() == [a, b, c]
    (f,) = _ingest(tmp_path, ("f",), 2)
    _rotating_run(tmp_path, index, position, limit=3)
    assert index.take() == [d, e, f]
    _rotating_run(tmp_path, index, position, limit=3)
    assert index.take() == [a, c, e]
    _rotating_run(tmp_path, index, position, limit=2)
    assert index.take() == [a, c]
    # The queue holds three rows, so a run of ten attempts exactly three.
    _rotating_run(tmp_path, index, position, limit=10)
    assert index.take() == [e, a, c]


@pytest.mark.postgres
def test_rows_added_during_a_run_are_attempted_by_the_next_one(
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    failing = _ingest(tmp_path, ("poison 0", "poison 1", "poison 2"), 1)
    added: list[UUID] = []

    class _IngestsOnce(_FailingFor):
        def project(
            self, state: ProjectedFactState
        ) -> FactProjected | ProjectionFailed:
            if not added:
                added.extend(_ingest(tmp_path, ("during",), 2))
            return super().project(state)

    index = _IngestsOnce(failing)
    position = DeliveryPosition()

    _rotating_run(tmp_path, index, position)
    assert index.take() == list(failing[:2])
    _rotating_run(tmp_path, index, position)
    assert index.take() == [failing[2], added[0]]


@pytest.mark.postgres
def test_with_nothing_failing_a_rotating_queue_drains_in_sequence_order(
    tmp_path: Path,
) -> None:
    _seed_catalogue(tmp_path)
    facts = _ingest(tmp_path, tuple("abcde"), 1)
    index = _FailingFor()
    position = DeliveryPosition()

    reports = [_rotating_run(tmp_path, index, position) for _ in range(3)]

    assert index.take() == list(facts)
    assert [report.remaining for report in reports] == [3, 1, 0]
    # Back at the head, where an idle queue is read with one query a run.
    assert position.sequence == 0


@pytest.mark.postgres
def test_an_outage_costs_one_attempt_per_row_of_each_run_and_rotates(
    tmp_path: Path,
) -> None:
    """Every row fails: ``limit`` index calls a run, as before rotation, and
    nothing delivered, which is what keeps the loop on its interval."""
    _seed_catalogue(tmp_path)
    facts = _ingest(tmp_path, tuple("abcde"), 1)
    index = _FailingFor(facts)
    position = DeliveryPosition()

    for _ in range(10):
        report = _rotating_run(tmp_path, index, position)
        assert report == DeliveryReport(delivered=0, failed=2, remaining=5)
        assert len(index.take()) == 2

    # Spread evenly, where a run from the head spent all twenty on a and b.
    assert [row[4] for row in _outbox_rows(tmp_path)] == [4] * 5
    index.failing.clear()
    for _ in range(3):
        _rotating_run(tmp_path, index, position)
    assert _outbox_rows(tmp_path) == []


@pytest.mark.postgres
def test_an_older_row_delivered_after_a_newer_one_projects_the_newer_state(
    tmp_path: Path,
) -> None:
    """Two rows of one fact out of order are harmless: a row carries no
    state (I-68), so the older one, retried last, projects what the fact is
    now and cannot undo the invalidation."""
    _seed_catalogue(tmp_path)
    (fact,) = _ingest(tmp_path, ("the build is green",), 1)
    index = _FailingFor((fact,))
    position = DeliveryPosition()
    _rotating_run(tmp_path, index, position, limit=1)
    _invalidate(tmp_path, (fact,), 1, now=_NOW + timedelta(hours=1))
    index.failing.clear()
    index.take()

    _rotating_run(tmp_path, index, position, limit=1)
    (row,) = _outbox_rows(tmp_path)
    assert row[2] == "fact-ingested"
    _rotating_run(tmp_path, index, position, limit=1)

    assert _outbox_rows(tmp_path) == []
    assert [state.invalidated_at for state in index.projected] == [
        _NOW + timedelta(hours=1)
    ] * 2


@pytest.mark.postgres
def test_unreadable_rows_are_passed_like_failing_ones(tmp_path: Path) -> None:
    _seed_catalogue(tmp_path)
    (fact,) = _ingest(tmp_path, ("the build is green",), 1)
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute("DELETE FROM projection_outbox")
        for digit in "123":
            connection.execute(
                "INSERT INTO projection_outbox (work_id, kind, fact_id, "
                "mutation_id, created_at, attempts) "
                "VALUES (?, 'fact-rebuild', ?, NULL, ?, 0)",
                (
                    f"000000{digit}--0000-4000-8000-000000000000",
                    str(fact),
                    canonical_timestamp(_NOW),
                ),
            )
    (newer,) = _ingest(tmp_path, ("newer",), 2)
    index = _FailingFor()
    position = DeliveryPosition()

    _rotating_run(tmp_path, index, position)
    assert index.take() == []
    report = _rotating_run(tmp_path, index, position)

    assert index.take() == [newer]
    assert report == DeliveryReport(delivered=1, failed=0, remaining=3)


@pytest.mark.postgres
def test_an_interrupted_run_leaves_the_position_where_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_catalogue(tmp_path)
    facts = _ingest(tmp_path, tuple("abc"), 1)
    index = _FailingFor(facts)
    position = DeliveryPosition()

    def unwell(*arguments: object) -> tuple[int, int]:
        raise RuntimeError("catalogue is unwell")

    with monkeypatch.context() as patched:
        patched.setattr("cairn.projection.delivery._record_outcome", unwell)
        with pytest.raises(RuntimeError, match="unwell"):
            _rotating_run(tmp_path, index, position)
    index.take()

    assert position.sequence == 0
    _rotating_run(tmp_path, index, position)
    assert index.take() == list(facts[:2])


# --- a provider that stops serving ends the run -------------------------------


class _Answers(RecordingIndex):
    """Answers each attempt with the next code or failure, ``None`` for
    success, and then succeeds."""

    def __init__(self, *codes: str | ProjectionFailed | None) -> None:
        super().__init__()
        self._codes = iter(codes)

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        self.projected.append(state)
        code = next(self._codes, None)
        if code is None:
            return FactProjected()
        return ProjectionFailed(code) if isinstance(code, str) else code

    def attempted(self) -> list[UUID]:
        return [state.fact_id for state in self.projected]


_DOWN = "embedding_unavailable"
_LIMITED = ProjectionFailed(_DOWN, "unreachable")
_REJECTED = ProjectionFailed(_DOWN, "content")


@pytest.mark.postgres
def test_a_run_ends_at_the_third_provider_failure_and_the_next_goes_on_after_it(
    tmp_path: Path,
) -> None:
    """Rows not attempted keep their attempt count."""
    _seed_catalogue(tmp_path)
    facts = _ingest(tmp_path, tuple("abcdefgh"), 1)
    index = _Answers(None, _DOWN, _DOWN, _DOWN)
    position = DeliveryPosition()

    first = _rotating_run(tmp_path, index, position, limit=8)

    assert index.attempted() == list(facts[:4])
    assert first == DeliveryReport(delivered=1, failed=3, remaining=7, stopped=True)
    assert [row[4] for row in _outbox_rows(tmp_path)] == [1] * 3 + [0] * 4
    index.projected.clear()

    second = _rotating_run(tmp_path, index, position, limit=8)

    assert index.attempted() == [*facts[4:], *facts[1:4]]
    assert second == DeliveryReport(delivered=7, failed=0, remaining=0)


@pytest.mark.postgres
@pytest.mark.parametrize(
    "codes",
    [
        pytest.param((_DOWN, _DOWN, None) * 3, id="a-delivery-between"),
        pytest.param(("vector_invalid",) * 9, id="the-facts-own-fault"),
        pytest.param(("embedding_input_refused",) * 9, id="refused-input"),
        pytest.param((_REJECTED,) * 9, id="rejected-by-the-provider"),
    ],
)
def test_failures_that_do_not_show_an_outage_do_not_end_the_run(
    tmp_path: Path, codes: tuple[str | ProjectionFailed | None, ...]
) -> None:
    _seed_catalogue(tmp_path)
    facts = _ingest(tmp_path, tuple("abcdefghij"), 1)
    index = _Answers(*codes)

    report = _rotating_run(tmp_path, index, DeliveryPosition(), limit=10)

    assert index.attempted() == list(facts)
    assert not report.stopped


@pytest.mark.postgres
@pytest.mark.parametrize("own", ["vector_invalid", _REJECTED])
def test_facts_with_faults_of_their_own_do_not_hide_an_outage(
    tmp_path: Path, own: str | ProjectionFailed
) -> None:
    _seed_catalogue(tmp_path)
    facts = _ingest(tmp_path, tuple("abcdefgh"), 1)
    index = _Answers(*(_DOWN, own) * 4)

    report = _rotating_run(tmp_path, index, DeliveryPosition(), limit=8)

    assert index.attempted() == list(facts[:5])
    assert report == DeliveryReport(delivered=0, failed=5, remaining=8, stopped=True)


@pytest.mark.postgres
def test_a_rate_limit_or_no_connection_ends_the_run_at_once(
    tmp_path: Path,
) -> None:
    """What is stored is the code alone, as before."""
    _seed_catalogue(tmp_path)
    facts = _ingest(tmp_path, tuple("abcdef"), 1)
    index = _Answers(None, _LIMITED)
    position = DeliveryPosition()

    report = _rotating_run(tmp_path, index, position, limit=6)

    assert index.attempted() == list(facts[:2])
    assert report == DeliveryReport(delivered=1, failed=1, remaining=5, stopped=True)
    assert _outbox_rows(tmp_path)[0][6] == _DOWN
    index.projected.clear()
    _rotating_run(tmp_path, index, position, limit=6)
    assert index.attempted() == [*facts[2:], facts[1]]


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("refusal", "attempts"),
    [
        (ProjectionFailed("embedding_key_refused"), 3),
        (ProjectionFailed("embedding_tls_refused", "unreachable"), 1),
        (ProjectionFailed("embedding_invalid"), 3),
    ],
    ids=["key", "tls", "unusable-answer"],
)
def test_a_refused_key_or_certificate_or_an_unusable_answer_ends_the_run(
    tmp_path: Path, refusal: ProjectionFailed, attempts: int
) -> None:
    """The codes of the compatible route, which end the run where the pinned
    route's 401 and failed handshake do; and, of both routes, an answer with
    another model or malformed vectors, which may have been charged."""
    _seed_catalogue(tmp_path)
    facts = _ingest(tmp_path, tuple("abcdef"), 1)
    index = _Answers(*(refusal,) * 6)

    report = _rotating_run(tmp_path, index, DeliveryPosition(), limit=6)

    assert index.attempted() == list(facts[:attempts])
    assert report == DeliveryReport(
        delivered=0, failed=attempts, remaining=6, stopped=True
    )


@pytest.mark.postgres
def test_a_damaged_body_stops_no_other_row(tmp_path: Path) -> None:
    """The row stays queued, unattempted and logged, the others
    deliver, and it delivers once the body is whole."""
    _seed_catalogue(tmp_path)
    facts = [_ingest(tmp_path, (f"fact {n}",), n)[0] for n in range(3)]
    _write_body(tmp_path, facts[1], b"\xff")
    index = RecordingIndex()
    stream = StringIO()
    position = DeliveryPosition()
    for expected in (2, 0):
        report = deliver_projection_outbox(
            _transactions(tmp_path),
            index,
            clock=lambda: _NOW,
            logger=configure_logging(stream=stream),
            position=position,
        )
        assert report == DeliveryReport(delivered=expected, failed=0, remaining=1)
    assert [state.fact_id for state in index.projected] == [facts[0], facts[2]]
    ((_, work_id, _, fact, attempts, _, code),) = _outbox_rows(tmp_path)
    assert (fact, attempts, code) == (str(facts[1]), 0, None)
    logged = [json.loads(line) for line in stream.getvalue().splitlines()]
    unreadable = LogEvent.PROJECTION_OUTBOX_ROW_UNREADABLE.value
    assert [e["work_id"] for e in logged if e["event"] == unreadable] == [work_id] * 2
    _write_body(tmp_path, facts[1], b"fact 1")
    report = deliver_projection_outbox(
        _transactions(tmp_path), index, clock=lambda: _NOW, position=position
    )
    assert report == DeliveryReport(delivered=1, failed=0, remaining=0)


def _write_body(path: Path, fact: UUID, body: bytes) -> None:
    catalogue, name = catalogue_rows.named(path)
    with catalogue.tamper(name, "data") as connection:
        connection.execute(
            "UPDATE facts SET body = ? WHERE fact_id = ?", (body, str(fact))
        )
