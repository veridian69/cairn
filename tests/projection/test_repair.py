"""Targeted repair and staged rebuild of retrieval-index coverage.

Facts go through the real authority into a migrated catalogue, so the outbox
rows and ``recorded_at`` stamps are the ones production writes. Repair uses
an in-memory index with a controlled coverage audit. The rebuild test compares
the projected state and authority retrieval before and after re-delivery.
``test_pg_index.py`` exercises the real PostgreSQL index.
"""

import logging
import threading
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from support import catalogue_rows
from support.memory_catalogue import catalogue_at
from support.store import catalogue_store

from cairn.authority.custody import FactDraft, SourceType
from cairn.authority.gate import Actor
from cairn.authority.mutations import CairnAuthority, IngestAssertion, InvalidateFacts
from cairn.authority.retrieval import RetrievalResult, Retrieve
from cairn.catalogue.audit import Classification, Scope, ScopeSegment, TrustClass
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import CatalogueTransactions, Committed
from cairn.projection.adapter import (
    CoverageAudit,
    FactProjected,
    ProjectedFactState,
    ProjectionFailed,
)
from cairn.projection.delivery import deliver_projection_outbox
from cairn.projection.memory import MemoryIndex
from cairn.projection.partition import canonical_partition, canonical_segments_json
from cairn.projection.rebuild import stage_rebuild
from cairn.projection.repair import RepairReport, coverage_auditor, repair_index
from cairn.runtime.logging import LogEvent, configure_logging
from cairn.screening import SecretScreen

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 8, 12, 0, 0, tzinfo=UTC)
TS = canonical_timestamp(NOW)
FUTURE_TS = canonical_timestamp(datetime(2027, 1, 1, tzinfo=UTC))
REALM = "acme"
JOB = ScopeSegment(kind="job", identifier="job-1")
PARTITION = canonical_partition(REALM, canonical_segments_json((JOB,)))
UNSCOPED = canonical_partition(REALM, canonical_segments_json(()))
PRINCIPAL_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
CREDENTIAL_ID = UUID("aaaaaaaa-bbbb-4aaa-8aaa-aaaaaaaaaaaa")
GRANT_ID = UUID("eeeeeeee-1111-4eee-8eee-eeeeeeeeeeee")
CORRELATION_ID = UUID("88888888-8888-4888-8888-888888888888")
STRAY = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
EMPTY_AUDIT = CoverageAudit(frozenset(), frozenset(), 0)


class _Auditing(MemoryIndex):
    """A MemoryIndex that also audits coverage from a table the test sets.

    A partition missing from the table is audited as holding nothing, so every
    catalogue fact in it is owed. ``projected`` records each fact ``project``
    is asked for; ``refuse`` makes every projection a typed refusal.
    ``verified`` records every ``set_coverage_verified`` call, in order.
    """

    def __init__(
        self, audits: dict[str, CoverageAudit] | None = None, *, refuse: bool = False
    ) -> None:
        super().__init__()
        self.audits = audits or {}
        self.refuse = refuse
        self.audited: list[str] = []
        self.projected: list[UUID] = []
        self.verified: list[bool] = []

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        self.projected.append(state.fact_id)
        if self.refuse:
            return ProjectionFailed(code="index_refused")
        return super().project(state)

    def set_coverage_verified(self, verified: bool) -> None:
        self.verified.append(verified)

    def coverage_audit(self, partition_key: str) -> CoverageAudit:
        self.audited.append(partition_key)
        return self.audits.get(partition_key, EMPTY_AUDIT)


def _audit(
    *,
    present: tuple[UUID, ...] = (),
    defective: tuple[UUID, ...] = (),
    unidentified: int = 0,
) -> CoverageAudit:
    return CoverageAudit(
        frozenset(str(identity) for identity in present),
        frozenset(str(identity) for identity in defective),
        unidentified,
    )


def _seed(data_path: Path) -> None:
    catalogue_at(data_path, INSTANCE_ID, NOW)
    with catalogue_rows.write(data_path) as connection:
        connection.execute(
            "INSERT INTO realms (realm_id, created_at) VALUES (?, ?)", (REALM, TS)
        )
        connection.execute(
            "INSERT INTO audit_heads "
            "(chain_kind, chain_identity, last_sequence, last_hash) "
            "VALUES ('realm', ?, 0, ?)",
            (REALM, bytes(32)),
        )
        connection.execute(
            "INSERT INTO principals (principal_id, kind, label, created_at) "
            "VALUES (?, 'workload', 'repairer', ?)",
            (str(PRINCIPAL_ID), TS),
        )
        connection.execute(
            "INSERT INTO credentials "
            "(credential_id, principal_id, verifier, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, NULL)",
            (str(CREDENTIAL_ID), str(PRINCIPAL_ID), bytes(32), TS),
        )
        connection.execute(
            "INSERT INTO grants (grant_id, principal_id, realm_id, scope_segments, "
            "operations, read_clearance, write_classifications, "
            "delegable_operations, issued_by, expires_at, created_at) "
            "VALUES (?, ?, ?, '[]', ?, 'restricted', ?, NULL, NULL, ?, ?)",
            (
                str(GRANT_ID),
                str(PRINCIPAL_ID),
                REALM,
                '["ingest","invalidate","promote","retrieve"]',
                '["internal","public","restricted"]',
                FUTURE_TS,
                TS,
            ),
        )


def _transactions(data_path: Path, *, now: datetime = NOW) -> CatalogueTransactions:
    return CatalogueTransactions(
        catalogue_store(data_path),
        writer_gate=threading.Lock(),
        clock=lambda: now,
        uuid_factory=uuid4,
    )


def _authority(
    data_path: Path, *, now: datetime = NOW, index: MemoryIndex | None = None
) -> CairnAuthority:
    return CairnAuthority(
        catalogue_store(data_path),
        _transactions(data_path, now=now),
        lambda: now,
        uuid4,
        exact_evidence_enabled=False,
        screen=SecretScreen(),
        index=index,
    )


def _ingest(
    data_path: Path,
    body: str,
    *,
    now: datetime = NOW,
    segments: tuple[ScopeSegment, ...] = (JOB,),
) -> UUID:
    outcome = _authority(data_path, now=now).ingest(
        Actor(principal_id=PRINCIPAL_ID, credential_id=CREDENTIAL_ID),
        IngestAssertion(
            scope=Scope(REALM, segments),
            classification=Classification.INTERNAL,
            source_type=SourceType.AGENT_CLAIM,
            facts=(FactDraft(body=body, valid_from=None, valid_to=None),),
            requested_trust=TrustClass.CANDIDATE,
        ),
        idempotency_key=uuid4(),
        correlation_id=CORRELATION_ID,
    )
    assert isinstance(outcome, Committed)
    return outcome.value.fact_ids[0]


def _drain(data_path: Path, index: MemoryIndex | None = None) -> MemoryIndex:
    """Delivers every pending row, so the facts left behind have no row."""
    target = index if index is not None else MemoryIndex()
    deliver_projection_outbox(
        _transactions(data_path), target, clock=lambda: NOW, limit=1000
    )
    return target


def _repair(
    data_path: Path,
    index: _Auditing,
    *,
    cap: int | None = 50,
    dry_run: bool = False,
    now: datetime = NOW,
    logger: Any = None,
) -> RepairReport:
    return repair_index(
        _transactions(data_path, now=now),
        index,
        uuid_factory=uuid4,
        cap=cap,
        dry_run=dry_run,
        logger=logger,
    )


def _outbox_rows(data_path: Path) -> list[tuple[str, str, str | None, str]]:
    """Kind, fact, mutation and stamp for every row, oldest first."""
    return cast(
        list[tuple[str, str, str | None, str]],
        catalogue_rows.rows(
            data_path,
            "SELECT kind, fact_id, mutation_id, created_at "
            "FROM projection_outbox ORDER BY created_at, fact_id",
        ),
    )


def _recorded_at(data_path: Path, fact_id: UUID) -> str:
    (row,) = catalogue_rows.rows(
        data_path, "SELECT recorded_at FROM facts WHERE fact_id = ?", (str(fact_id),)
    )
    return cast(str, row[0])


def _depth(data_path: Path) -> int:
    return cast(
        int,
        catalogue_rows.rows(data_path, "SELECT COUNT(*) FROM projection_outbox")[0][0],
    )


class _RecordingLogger:
    """Stands in for SafeLogger, keeping what each event was emitted with."""

    def __init__(self) -> None:
        self.events: list[tuple[LogEvent, int, dict[str, Any]]] = []

    def emit(
        self, event: LogEvent, /, *, level: int = logging.INFO, **fields: Any
    ) -> None:
        self.events.append((event, level, fields))


# --- what the repair owes -----------------------------------------------------


@pytest.mark.parametrize("shape", ["torn", "absent"])
@pytest.mark.postgres
def test_an_owed_fact_gets_one_rebuild_row_stamped_with_its_recorded_at(
    tmp_path: Path, shape: str
) -> None:
    """Torn: present but refused. Absent: not in the index at all. Either way
    the row is ``fact-rebuild`` with no mutation, and its stamp is the fact's
    own ``recorded_at``, not the repair's clock (I-83)."""
    _seed(tmp_path)
    fact = _ingest(tmp_path, "owed fact")
    _drain(tmp_path)
    audit = (
        _audit(present=(fact,), defective=(fact,)) if shape == "torn" else EMPTY_AUDIT
    )
    index = _Auditing({PARTITION: audit})

    report = _repair(tmp_path, index, now=NOW + timedelta(hours=1))

    assert report == RepairReport(targets=1, enqueued=1, unrepairable=0, over_cap=False)
    assert _recorded_at(tmp_path, fact) == TS
    assert _outbox_rows(tmp_path) == [("fact-rebuild", str(fact), None, TS)]


@pytest.mark.postgres
def test_a_healthy_present_fact_gets_no_row(tmp_path: Path) -> None:
    _seed(tmp_path)
    fact = _ingest(tmp_path, "healthy fact")
    _drain(tmp_path)
    stream = StringIO()
    index = _Auditing({PARTITION: _audit(present=(fact,))})

    report = _repair(tmp_path, index, logger=configure_logging(stream))

    assert report == RepairReport(targets=0, enqueued=0, unrepairable=0, over_cap=False)
    assert _depth(tmp_path) == 0
    assert stream.getvalue() == ""


@pytest.mark.postgres
def test_a_fact_with_a_pending_row_is_left_to_that_row_even_when_defective(
    tmp_path: Path,
) -> None:
    """The undrained ingest row re-projects the fact anyway. A second row
    would replay it twice for nothing."""
    _seed(tmp_path)
    fact = _ingest(tmp_path, "pending fact")
    index = _Auditing({PARTITION: _audit(present=(fact,), defective=(fact,))})

    report = _repair(tmp_path, index)

    assert report == RepairReport(targets=0, enqueued=0, unrepairable=0, over_cap=False)
    assert [row[0] for row in _outbox_rows(tmp_path)] == ["fact-ingested"]


@pytest.mark.postgres
def test_affected_names_every_torn_or_absent_fact_including_ones_with_rows(
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    healthy = _ingest(tmp_path, "healthy")
    absent = _ingest(tmp_path, "absent", now=NOW + timedelta(minutes=1))
    _drain(tmp_path)
    covered = _ingest(tmp_path, "covered", now=NOW + timedelta(minutes=2))
    index = _Auditing({PARTITION: _audit(present=(healthy,))})

    report = _repair(tmp_path, index)

    assert report.targets == 1
    assert report.affected == frozenset({str(absent), str(covered)})


@pytest.mark.postgres
def test_a_dry_run_counts_what_it_would_enqueue_and_writes_nothing(
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    for number in range(3):
        _ingest(tmp_path, f"fact {number}", now=NOW + timedelta(minutes=number))
    _drain(tmp_path)
    index = _Auditing()

    report = _repair(tmp_path, index, dry_run=True)

    assert report == RepairReport(targets=3, enqueued=0, unrepairable=0, over_cap=False)
    assert _depth(tmp_path) == 0


# --- the cap --------------------------------------------------------------------


def _three_absent_facts(data_path: Path) -> None:
    _seed(data_path)
    for number in range(3):
        _ingest(data_path, f"fact {number}", now=NOW + timedelta(minutes=number))
    _drain(data_path)


@pytest.mark.postgres
def test_over_the_cap_nothing_is_enqueued_and_the_pass_says_so(
    tmp_path: Path,
) -> None:
    _three_absent_facts(tmp_path)
    logger = _RecordingLogger()

    report = _repair(tmp_path, _Auditing(), cap=2, logger=logger)

    assert report == RepairReport(targets=3, enqueued=0, unrepairable=0, over_cap=True)
    assert _depth(tmp_path) == 0
    assert logger.events == [
        (
            LogEvent.PROJECTION_REPAIR_OVER_CAP,
            logging.WARNING,
            {"transport": None, "remaining": 3},
        )
    ]


@pytest.mark.postgres
def test_the_cap_counts_what_is_owed_when_the_rows_are_written(
    tmp_path: Path,
) -> None:
    """A fact that gains a row while the index is audited is
    no longer owed, so the pass falls back under the cap and repairs the
    rest instead of refusing on its stale snapshot count."""
    _three_absent_facts(tmp_path)
    ((covered,),) = catalogue_rows.rows(
        tmp_path, "SELECT fact_id FROM facts ORDER BY recorded_at LIMIT 1"
    )

    class _MutatedDuringAudit(_Auditing):
        def coverage_audit(self, partition_key: str) -> CoverageAudit:
            _transactions(tmp_path).execute_compound(
                lambda tx: tx.execute(
                    "INSERT INTO projection_outbox "
                    "(work_id, kind, fact_id, mutation_id, created_at, attempts) "
                    "VALUES (?, 'fact-rebuild', ?, NULL, ?, 0)",
                    (str(uuid4()), covered, TS),
                )
            )
            return super().coverage_audit(partition_key)

    report = _repair(tmp_path, _MutatedDuringAudit(), cap=2)

    assert report == RepairReport(targets=2, enqueued=2, unrepairable=0, over_cap=False)
    assert _depth(tmp_path) == 3
    assert [row[1] for row in _outbox_rows(tmp_path)].count(covered) == 1


@pytest.mark.postgres
def test_a_cap_equal_to_the_targets_enqueues_them_all(tmp_path: Path) -> None:
    _three_absent_facts(tmp_path)

    report = _repair(tmp_path, _Auditing(), cap=3)

    assert report == RepairReport(targets=3, enqueued=3, unrepairable=0, over_cap=False)
    assert _depth(tmp_path) == 3


@pytest.mark.postgres
def test_no_cap_is_uncapped(tmp_path: Path) -> None:
    _three_absent_facts(tmp_path)
    logger = _RecordingLogger()

    report = _repair(tmp_path, _Auditing(), cap=None, logger=logger)

    assert report == RepairReport(targets=3, enqueued=3, unrepairable=0, over_cap=False)
    assert _depth(tmp_path) == 3
    assert logger.events == [
        (
            LogEvent.PROJECTION_REPAIR_ENQUEUED,
            logging.INFO,
            {"transport": None, "remaining": 3},
        )
    ]


# --- what no row can repair -----------------------------------------------------


@pytest.mark.postgres
def test_refusals_no_fact_explains_are_counted_logged_and_never_enqueued(
    tmp_path: Path,
) -> None:
    """A defective entry whose identity is not in the catalogue, and an
    entry whose identity is not a string, are both beyond a row's reach."""
    _seed(tmp_path)
    fact = _ingest(tmp_path, "healthy fact")
    _drain(tmp_path)
    logger = _RecordingLogger()
    index = _Auditing(
        {PARTITION: _audit(present=(fact, STRAY), defective=(STRAY,), unidentified=2)}
    )

    report = _repair(tmp_path, index, logger=logger)

    assert report == RepairReport(targets=0, enqueued=0, unrepairable=3, over_cap=False)
    assert _depth(tmp_path) == 0
    assert logger.events == [
        (
            LogEvent.PROJECTION_REPAIR_UNREPAIRABLE,
            logging.WARNING,
            {"transport": None, "failed": 3},
        )
    ]


@pytest.mark.postgres
def test_a_defect_is_unrepairable_in_a_partition_that_does_not_hold_its_fact(
    tmp_path: Path,
) -> None:
    """Each partition's audit is checked only against that partition's own
    catalogue facts, so a job fact named by the unscoped partition's audit is
    not repairable from there."""
    _seed(tmp_path)
    job_fact = _ingest(tmp_path, "job fact")
    unscoped_fact = _ingest(tmp_path, "unscoped fact", segments=())
    _drain(tmp_path)
    index = _Auditing(
        {
            PARTITION: _audit(present=(job_fact,)),
            UNSCOPED: _audit(present=(unscoped_fact,), defective=(job_fact,)),
        }
    )

    report = _repair(tmp_path, index)

    assert report == RepairReport(targets=0, enqueued=0, unrepairable=1, over_cap=False)
    assert _depth(tmp_path) == 0


# --- end to end -------------------------------------------------------------------


@pytest.mark.postgres
def test_the_repair_reprojects_exactly_its_targets_and_the_outbox_drains(
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    absent = _ingest(tmp_path, "absent fact")
    torn = _ingest(tmp_path, "torn fact")
    healthy = _ingest(tmp_path, "healthy fact")
    _drain(tmp_path)
    index = _Auditing({PARTITION: _audit(present=(torn, healthy), defective=(torn,))})
    _repair(tmp_path, index)

    delivered = deliver_projection_outbox(
        _transactions(tmp_path), index, clock=lambda: NOW, limit=1000
    )

    assert sorted(index.projected, key=str) == sorted((absent, torn), key=str)
    assert healthy not in index.projected
    assert delivered.delivered == 2
    assert delivered.remaining == 0
    assert _depth(tmp_path) == 0


@pytest.mark.postgres
def test_staged_rebuild_preserves_projection_and_historical_retrieval(
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    first = _ingest(tmp_path, "the first fact")
    second = _ingest(tmp_path, "the second fact", now=NOW + timedelta(minutes=1))
    invalidated_at = NOW + timedelta(minutes=2)
    actor = Actor(principal_id=PRINCIPAL_ID, credential_id=CREDENTIAL_ID)
    outcome = _authority(tmp_path, now=invalidated_at).invalidate(
        actor,
        InvalidateFacts(fact_ids=(first,), reason="superseded", superseded_by=None),
        idempotency_key=uuid4(),
        correlation_id=CORRELATION_ID,
    )
    assert isinstance(outcome, Committed)
    index = _drain(tmp_path)
    assert set(index._facts) == {first, second}
    assert index._facts[first].invalidated_at == invalidated_at
    projected = dict(index._facts)

    def retrieve(as_of: datetime | None) -> RetrievalResult:
        result = _authority(
            tmp_path, now=NOW + timedelta(hours=1), index=index
        ).retrieve(
            actor,
            Retrieve(
                scope=Scope(REALM, (JOB,)),
                query="fact",
                budget=1_000_000,
                trust_filters=frozenset({TrustClass.CANDIDATE}),
                as_of=as_of,
            ),
            correlation_id=CORRELATION_ID,
        )
        assert isinstance(result, RetrievalResult)
        return result

    present, historical = retrieve(None), retrieve(NOW)
    assert [hit.fact_id for hit in present.hits] == [second]
    assert [hit.fact_id for hit in historical.hits] == [first]
    transactions = _transactions(tmp_path)
    assert stage_rebuild(
        transactions.store, transactions, index, uuid_factory=uuid4
    ) == (0, 2)
    assert index._facts == {}
    _drain(tmp_path, index)
    assert _depth(tmp_path) == 0
    assert index._facts == projected
    assert (retrieve(None), retrieve(NOW)) == (present, historical)


def test_only_an_index_that_can_audit_is_repairable() -> None:
    assert coverage_auditor(MemoryIndex()) is None
    index = _Auditing()
    assert coverage_auditor(index) is index


def test_a_non_callable_audit_attribute_is_not_the_capability() -> None:
    class Impostor(MemoryIndex):
        coverage_audit = None

    assert coverage_auditor(Impostor()) is None


def test_an_index_that_cannot_fail_closed_is_not_repairable() -> None:
    """Repair without the verification gate could leave semantic
    search open while the index is still unaudited, so an audit alone is not
    the capability. Both halves are required."""

    class AuditOnly(MemoryIndex):
        def coverage_audit(self, partition_key: str) -> CoverageAudit:
            return EMPTY_AUDIT

    class VerifyOnly(MemoryIndex):
        def set_coverage_verified(self, verified: bool) -> None:
            return None

    assert coverage_auditor(AuditOnly()) is None
    assert coverage_auditor(VerifyOnly()) is None


# --- the CLI command ----------------------------------------------------------------
