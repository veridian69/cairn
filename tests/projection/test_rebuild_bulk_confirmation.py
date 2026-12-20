"""Confirmation and interruption during delivery of staged rebuild work."""

import threading
from datetime import timedelta
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from support import catalogue_rows
from support.memory_catalogue import current, restarted
from support.store import catalogue_store
from test_rebuild import (
    NOW,
    PARTITION,
    _ingest,
    _retrieve,
    _seed,
    _stage_and_deliver,
)

from cairn.catalogue.store import StoreWriteConnection
from cairn.catalogue.transactions import (
    CatalogueTransactionError,
    CatalogueTransactions,
    CommitAmbiguity,
)
from cairn.projection.adapter import FactProjected, ProjectedFactState, ProjectionFailed
from cairn.projection.delivery import deliver_projection_outbox
from cairn.projection.memory import MemoryIndex
from cairn.projection.rebuild import stage_rebuild

# What ``CommitProbe`` reads on the product's own write connection. On
# PostgreSQL the store admits it beside the packaged registry
# (``Catalogue.extend``), as every store of the test is built after.
_OWED = "SELECT fact_id FROM projection_outbox WHERE kind = 'fact-rebuild'"
_SITE = "tests/projection/test_rebuild_bulk_confirmation.py"


def _seed_facts(path: Path, count: int) -> None:
    current().extend([_OWED], _SITE)
    _seed(path)
    base = _ingest(path, "fact")
    with catalogue_rows.write(path) as connection:
        for number in range(1, count):
            connection.execute(
                "INSERT INTO facts (fact_id, realm_id, scope_segments, body, trust, "
                "classification, assertion_id, recorded_at) SELECT ?, realm_id, "
                "scope_segments, body, trust, classification, assertion_id, recorded_at "
                "FROM facts WHERE fact_id = ?",
                (str(UUID(int=number, version=4)), str(base)),
            )


def _owed(path: Path) -> set[str]:
    return {row[0] for row in catalogue_rows.rows(path, _OWED)}


class CommitProbe:
    def __init__(
        self,
        failure: type[BaseException] | None = None,
        *,
        persist_first: bool = False,
        fail_group: int = 1,
    ) -> None:
        self.previous: set[str] | None = None
        self.groups: list[set[str]] = []
        self.failure = failure
        self.persist_first = persist_first
        self.fail_group = fail_group

    def __call__(self, connection: StoreWriteConnection) -> None:
        current = {row[0] for row in connection.execute(_OWED)}
        if self.previous is not None and (confirmed := self.previous - current):
            self.groups.append(confirmed)
            if self.failure is not None and len(self.groups) == self.fail_group:
                if self.persist_first:
                    connection.commit()
                raise self.failure()
        connection.commit()
        self.previous = current


class ResultsIndex(MemoryIndex):
    def __init__(self, path: Path, gate: threading.Lock, failures: set[int]) -> None:
        super().__init__()
        self.path = path
        self.gate = gate
        self.failures = failures
        self.seen: list[str] = []
        self.single: list[str] = []
        self.bulk_sizes: list[int] = []

    def _outside_gate(self) -> None:
        assert self.gate.acquire(blocking=False), "adapter called under writer gate"
        self.gate.release()

    def clear(self, partition_keys: tuple[str, ...] | None) -> None:
        self._outside_gate()
        assert _owed(self.path), "enqueue must commit before clear"
        super().clear(partition_keys)

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        self._outside_gate()
        self.single.append(str(state.fact_id))
        return super().project(state)

    def project_many(
        self, states: tuple[ProjectedFactState, ...]
    ) -> tuple[FactProjected | ProjectionFailed, ...]:
        self._outside_gate()
        self.bulk_sizes.append(len(states))
        results: list[FactProjected | ProjectionFailed] = []
        for state in states:
            position = len(self.seen)
            self.seen.append(str(state.fact_id))
            results.append(
                ProjectionFailed("fixture_failure")
                if position in self.failures
                else MemoryIndex.project(self, state)
            )
        return tuple(results)


@pytest.mark.parametrize(
    "failures",
    [
        set(),
        {0, 2},
        {0, 1, 2, 3},
        {0, 1, 2, 3, 4},
    ],
)
@pytest.mark.postgres
def test_valid_bulk_response_confirms_only_successes_in_individual_transactions(
    tmp_path: Path, failures: set[int]
) -> None:
    _seed_facts(tmp_path, 5)
    gate = threading.Lock()
    probe = CommitProbe()
    transactions = CatalogueTransactions(
        catalogue_store(tmp_path),
        writer_gate=gate,
        clock=lambda: NOW,
        uuid_factory=uuid4,
        commit=probe,
    )
    index = ResultsIndex(tmp_path, gate, failures)
    report = _stage_and_deliver(
        catalogue_store(tmp_path), transactions, index, chunk_size=3
    )
    assert [len(group) for group in probe.groups] == [1] * report.delivered
    assert report.delivered == 5 - len(failures)
    assert report.failed == len(failures)
    assert _owed(tmp_path) == {index.seen[position] for position in failures}
    assert index.single == []


@pytest.mark.parametrize(("count", "sizes"), [(501, [500, 1]), (1001, [500, 500, 1])])
@pytest.mark.postgres
def test_large_staged_rebuild_keeps_each_delivery_batch_bounded(
    tmp_path: Path, count: int, sizes: list[int]
) -> None:
    _seed_facts(tmp_path, count)
    gate = threading.Lock()
    probe = CommitProbe()
    index = ResultsIndex(tmp_path, gate, set())
    store = CatalogueTransactions(
        catalogue_store(tmp_path),
        writer_gate=gate,
        clock=lambda: NOW,
        uuid_factory=uuid4,
        commit=probe,
    )
    stage_rebuild(store.store, store, index, uuid_factory=uuid4)
    for size in sizes:
        report = deliver_projection_outbox(
            store, index, clock=lambda: NOW, limit=500, chunk_size=500
        )
        assert report.delivered == size
    assert [len(group) for group in probe.groups] == [1] * count
    assert set.union(*probe.groups) == set(index.seen)
    assert index.bulk_sizes == sizes
    assert not index.single
    assert not _owed(tmp_path)


@pytest.mark.parametrize("mode", ["default", "raised", "malformed"])
@pytest.mark.postgres
def test_default_and_demotion_keep_individual_transactions(
    tmp_path: Path, mode: str
) -> None:
    _seed_facts(tmp_path, 3)
    gate = threading.Lock()
    probe = CommitProbe()

    class DemotingIndex(ResultsIndex):
        def project_many(
            self, states: tuple[ProjectedFactState, ...]
        ) -> tuple[FactProjected | ProjectionFailed, ...]:
            self._outside_gate()
            assert mode != "default", "default must not call bulk"
            if mode == "raised":
                raise RuntimeError("fixture bulk failure")
            # A tempting success prefix does not authorise any confirmation.
            return cast(
                tuple[FactProjected | ProjectionFailed, ...],
                (FactProjected(), None, FactProjected()),
            )

    index = DemotingIndex(tmp_path, gate, set())
    store = CatalogueTransactions(
        catalogue_store(tmp_path),
        writer_gate=gate,
        clock=lambda: NOW,
        uuid_factory=uuid4,
        commit=probe,
    )
    report = _stage_and_deliver(
        catalogue_store(tmp_path),
        store,
        index,
        chunk_size=1 if mode == "default" else 3,
    )
    assert report.delivered == 3
    assert len(index.single) == 3
    assert [len(group) for group in probe.groups] == [1, 1, 1]


@pytest.mark.postgres
def test_unreadable_fact_retains_obligation_alongside_bulk_successes(
    tmp_path: Path,
) -> None:
    _seed_facts(tmp_path, 3)
    bad_id = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute(
            "INSERT INTO facts (fact_id, realm_id, scope_segments, body, trust, "
            "classification, assertion_id, recorded_at) SELECT ?, realm_id, "
            '\'[{"id":1,"kind":7}]\', body, trust, classification, assertion_id, recorded_at '
            "FROM facts LIMIT 1",
            (bad_id,),
        )
    gate = threading.Lock()
    probe = CommitProbe()
    index = ResultsIndex(tmp_path, gate, set())
    store = CatalogueTransactions(
        catalogue_store(tmp_path),
        writer_gate=gate,
        clock=lambda: NOW,
        uuid_factory=uuid4,
        commit=probe,
    )
    report = _stage_and_deliver(catalogue_store(tmp_path), store, index, chunk_size=3)
    assert (report.delivered, report.failed, report.remaining) == (3, 0, 1)
    assert [len(group) for group in probe.groups] == [1, 1, 1]
    assert _owed(tmp_path) == {bad_id}


@pytest.mark.postgres
def test_large_library_interruption_can_retain_more_than_500_successes(
    tmp_path: Path,
) -> None:
    _seed_facts(tmp_path, 1001)
    gate = threading.Lock()
    probe = CommitProbe(KeyboardInterrupt, fail_group=502)
    index = ResultsIndex(tmp_path, gate, set())
    store = CatalogueTransactions(
        catalogue_store(tmp_path),
        writer_gate=gate,
        clock=lambda: NOW,
        uuid_factory=uuid4,
        commit=probe,
    )
    with pytest.raises(KeyboardInterrupt):
        _stage_and_deliver(
            catalogue_store(tmp_path), store, index, limit=1001, chunk_size=1001
        )
    assert index.bulk_sizes == [1001]
    assert [len(group) for group in probe.groups] == [1] * 502
    assert _owed(tmp_path) == set(index.seen[501:])
    assert len(_owed(tmp_path)) == 500


@pytest.mark.postgres
def test_confirmation_preserves_exact_other_kind_row(tmp_path: Path) -> None:
    _seed_facts(tmp_path, 3)
    gate = threading.Lock()
    custody: list[tuple[object, ...]] = []

    class OtherKindIndex(ResultsIndex):
        def project_many(
            self, states: tuple[ProjectedFactState, ...]
        ) -> tuple[FactProjected | ProjectionFailed, ...]:
            result = super().project_many(states)
            # Insert after enqueue's intentionally unchanged supersession.
            with catalogue_rows.write(tmp_path) as connection:
                connection.execute(
                    "INSERT INTO projection_outbox "
                    "(work_id, kind, fact_id, mutation_id, created_at, attempts) "
                    "VALUES (?, 'fact-ingested', ?, ?, '2026-08-08T12:00:00.000000Z', 7)",
                    (str(uuid4()), str(states[0].fact_id), str(uuid4())),
                )
                custody.extend(
                    connection.execute(
                        "SELECT * FROM projection_outbox WHERE kind = 'fact-ingested'"
                    ).fetchall()
                )
            return result

    index = OtherKindIndex(tmp_path, gate, set())
    store = CatalogueTransactions(
        catalogue_store(tmp_path),
        writer_gate=gate,
        clock=lambda: NOW,
        uuid_factory=uuid4,
    )
    assert (
        _stage_and_deliver(
            catalogue_store(tmp_path), store, index, chunk_size=3
        ).delivered
        == 3
    )
    assert catalogue_rows.rows(tmp_path, "SELECT * FROM projection_outbox") == custody
    assert len(custody) == 1


@pytest.mark.parametrize("failure", [KeyboardInterrupt, CommitAmbiguity])
@pytest.mark.postgres
def test_commit_interruption_observes_actual_persistence_and_restart_heals(
    tmp_path: Path,
    failure: type[BaseException],
) -> None:
    _seed_facts(tmp_path, 4)
    gate = threading.Lock()
    probe = CommitProbe(failure, persist_first=True, fail_group=4)
    index = ResultsIndex(tmp_path, gate, set())
    store = CatalogueTransactions(
        catalogue_store(tmp_path),
        writer_gate=gate,
        clock=lambda: NOW,
        uuid_factory=uuid4,
        commit=probe,
    )
    expected_error = (
        CatalogueTransactionError if failure is CommitAmbiguity else failure
    )
    with pytest.raises(expected_error) as caught:
        _stage_and_deliver(catalogue_store(tmp_path), store, index, chunk_size=2)
    if isinstance(caught.value, CatalogueTransactionError):
        assert caught.value.code == "commit_outcome_unknown"
    # The failed acknowledgement did not roll back the committed delete.
    assert not _owed(tmp_path)
    assert [len(group) for group in probe.groups] == [1] * 4
    restarted(tmp_path)

    fresh_store = CatalogueTransactions(
        catalogue_store(tmp_path),
        writer_gate=threading.Lock(),
        clock=lambda: NOW,
        uuid_factory=uuid4,
    )
    deliver_projection_outbox(fresh_store, index, clock=lambda: NOW)
    assert not _owed(tmp_path)
    # The index itself holds all four: on PostgreSQL retrieval also matches
    # catalogue words when the index has nothing. Its own search finds the
    # catalogue's facts by the test's query in the partition spelled by
    # ``test_rebuild.PARTITION``.
    stored = {
        UUID(row[0])
        for row in catalogue_rows.rows(tmp_path, "SELECT fact_id FROM facts")
    }
    assert len(stored) == 4
    assert set(index._facts) == stored
    assert set(index.search("fact", 1000, (PARTITION,))) == stored
    assert len(_retrieve(tmp_path, index, now=NOW + timedelta(hours=1)).hits) == 4
