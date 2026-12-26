"""``PostgresIndex`` on PostgreSQL (slice 6, PR 6.3): plan revision 5,
rulings 1 to 3 and 5 to 9, its 6.3 tests; design note 2b, decisions 1 to 5
and 7; design note 1, decisions 10 to 12.

Integration cases run on a migrated clone through ``PostgresStore`` as
``cairn_app`` with the packaged registry. Catalogue rows, and index rows the
index would never write, are the bootstrap superuser's (triggers off for
the catalogue's foreign keys). Providers are local stubs over the test
embedder's vectors: no socket, no network. Waits synchronise on events the
stubs set; the query wait is shortened for the tests and its default
pinned. The error classification probe uses a store double.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import random
import re
import socket
import statistics
import struct
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, Mock
from uuid import UUID, uuid4

import anyio
import anyio.to_thread
import httpx2
import pytest
from support.tamper import connect as pg_connect

import cairn.authority.memory as memory_module
import cairn.authority.retrieval as retrieval
import cairn.projection.embedding as embedding_module
import cairn.projection.pg_index as pg_index
from cairn.authority import descriptor_cache, recall_pipeline, semantic_ranking
from cairn.authority.gate import Actor
from cairn.authority.housekeeping import suggest
from cairn.authority.housekeeping_types import Suggest, SuggestionResult
from cairn.authority.lexical import overlap
from cairn.authority.memory import CairnMemory
from cairn.authority.memory_page_types import (
    PagedMemoryFact,
    RecallContinue,
    RecallPage,
    RecallPageResult,
)
from cairn.authority.memory_pages import CairnMemoryPages
from cairn.authority.memory_types import Recall, RecallOmitted, RecallResult
from cairn.authority.mutations import CairnAuthority
from cairn.authority.recall_snapshots import SnapshotStore
from cairn.authority.retrieval import RetrievalResult, Retrieve
from cairn.catalogue import descriptors as descriptor_rules
from cairn.catalogue.audit import (
    Classification,
    Outcome,
    Scope,
    ScopeSegment,
    TrustClass,
)
from cairn.catalogue.descriptors import (
    canonical_bytes,
    document,
    parse_stored,
    statements_bytes,
)
from cairn.catalogue.pg_migration import initialise_instance
from cairn.catalogue.pg_statements import load_document
from cairn.catalogue.postgres_store import SEARCH_PATH, PostgresStore
from cairn.catalogue.sql_scan import normalise
from cairn.catalogue.store import (
    CatalogueStore,
    StoreConstraintViolation,
    StoreError,
    StoreWriteConnection,
)
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import (
    CatalogueTransactionError,
    CatalogueTransactions,
    CommitAmbiguity,
)
from cairn.projection.adapter import (
    EmbeddingDriftState,
    FactProjected,
    ProjectedFactState,
    ProjectionFailed,
    ProviderFault,
    QueryEmbeddingError,
)
from cairn.projection.delivery import (
    DeliveryPosition,
    DeliveryReport,
    deliver_projection_outbox,
)
from cairn.projection.embedding import (
    EMBEDDING_CANARIES,
    QUERY_SECONDS,
    CanaryVectors,
    CompatibleEmbedding,
    EmbeddingCode,
    EmbeddingError,
    Forbidden,
    OpenAIEmbedding,
)
from cairn.projection.fact_vectors import FactVectorError, quantize_unit
from cairn.projection.models import (
    EMBEDDING_SPACE,
    TEST_EMBEDDING_SPACE,
    EmbeddingRecipe,
)
from cairn.projection.partition import canonical_partition
from cairn.projection.pg_index import (
    _QUERY_EMBEDDING_CODES,
    DeterministicEmbedder,
    DeterministicEmbedderRefused,
    DeterministicEmbedding,
    PostgresIndex,
    PostgresIndexError,
    _eligible,
    build_deterministic_embedding,
    deterministic_vector,
    vector_text,
)
from cairn.projection.rebuild import stage_rebuild
from cairn.projection.repair import repair_index
from cairn.projection.semantic_evidence import (
    GRADE_LIMIT,
    PG_RECALL_SEARCH_POLICY,
    SEARCH_POLICY,
    STATEMENT_DEPTH,
    FactGrade,
    PartitionGrades,
    SemanticEvidence,
    SemanticEvidenceError,
    local_body_fingerprint,
    local_representation_sha256,
    query_sha256,
    question_fingerprint,
    question_representation_sha256,
)
from cairn.runtime.config import SemanticConfig
from cairn.runtime.delivery import _drain_once
from cairn.runtime.logging import QUERY_EMBEDDING_WAITS, LogEvent, QueryEmbeddingCode
from cairn.screening import SecretScreen

INSTANCE = UUID("6c1d7e2a-0b3f-4a5e-9c8d-1e2f3a4b5c6d")
NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
AT = "2026-11-30T12:00:00.000000Z"
REALM, OTHER_REALM = "probe", "other"
ROOT = "[]"
CHILD = '[{"id":"c1","kind":"project"}]'
SIBLING = '[{"id":"c2","kind":"project"}]'
DIM = 1024
E0 = [1.0] + [0.0] * (DIM - 1)
ZERO = [0.0] * DIM
NEAR = [3.0, 4.0] + [0.0] * (DIM - 2)  # score 0.8 against E0
FLOAT32_MAX = 3.4028234663852886e38
CANARY = "canary-5e81c0"


def key(scope: str = ROOT, realm: str = REALM) -> str:
    return canonical_partition(realm, scope)


def literal(values: list[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in values) + "]"


def f32(x: float) -> float:
    return float(struct.unpack("<f", struct.pack("<f", x))[0])


class Stub:
    """A ``BatchEmbedder`` over ``vectors`` (the test embedder's by
    default): it counts calls and their texts, refuses texts holding
    ``fail``, and from call ``hold_from`` on waits for ``release`` after
    setting ``entered`` (the test or the ``world`` fixture sets it; the
    minute's limit only ends a broken run); ``finished`` is set as each held call returns, and
    each held call also gets a fresh pair of its own in ``held``. With
    ``late`` set a held call fails once released, quoting its texts."""

    config = DeterministicEmbedder.config

    def __init__(
        self, vectors: Callable[[str], list[float]] = deterministic_vector
    ) -> None:
        self.vectors = vectors
        self.fail: str | None = None
        self.fault: ProviderFault | None = None
        self.hold_from: int | None = None
        self.calls, self.running, self.most = 0, 0, 0
        self.texts: list[str] = []
        self.lock = threading.Condition()
        self.entered, self.release = threading.Event(), threading.Event()
        self.finished = threading.Event()
        self.held: list[tuple[threading.Event, threading.Event]] = []
        self.late = False
        self.events: list[str] = []

    async def create_batch(self, texts: list[str], /) -> list[list[float]]:
        with self.lock:
            self.calls += 1
            self.texts.extend(texts)
            held = self.hold_from is not None and self.calls >= self.hold_from
            own = (threading.Event(), threading.Event())
            if held:
                self.held.append(own)
            self.running += 1
            self.most = max(self.most, self.running)
            self.lock.notify_all()
        try:
            if held:
                own[0].set()
                self.entered.set()
                assert self.release.wait(60)
                if self.late:
                    raise RuntimeError(f"provider echoed {texts}")
            if self.fail is not None and any(self.fail in text for text in texts):
                raise EmbeddingError("embedding_unavailable", fault=self.fault)
            return [self.vectors(text) for text in texts]
        finally:
            with self.lock:
                self.running -= 1
                self.events.append("call ended")
            if held:
                own[1].set()
                self.finished.set()

    def wait_running(self, count: int) -> None:
        with self.lock:
            assert self.lock.wait_for(lambda: self.running == count, 5)


@dataclass
class Pair:
    """``Embedding`` over two stubs, recording its close."""

    query: Stub = field(default_factory=Stub)
    projection: Stub = field(default_factory=Stub)
    closed: bool = False

    def close(self) -> None:
        self.closed = True
        self.query.events.append("closed")


class Recording:
    """The store, recording every write statement with its write block and
    whether the writer gate was held, counting reads, and raising
    ``StoreError`` at the first statement starting with ``fail``."""

    def __init__(
        self, store: PostgresStore, gate: Any, fail: str | None = None
    ) -> None:
        self.store, self.gate, self.fail = store, gate, fail
        self.reads, self.writes = 0, 0
        self.before: Callable[[str], None] | None = None  # each read statement
        self.refused: set[int] = set()  # reads, by number, refused at entry
        self.sent: list[tuple[int, str, bool]] = []
        self.queried: list[
            tuple[str, object]
        ] = []  # each read, bound query vector if present
        self.bound: list[tuple[str, tuple[object, ...]]] = []  # each read, whole

    @contextmanager
    def read(self) -> Iterator[Any]:
        self.reads += 1
        if self.reads in self.refused:
            raise StoreError(f"injected entry {CANARY}")
        with self.store.read() as connection:
            yield _Recorded(connection, self, 0)

    @contextmanager
    def write(self) -> Iterator[Any]:
        self.writes += 1
        with self.store.write() as connection:
            yield _Recorded(connection, self, self.writes)


class _Recorded:
    def __init__(self, inner: Any, owner: Recording, block: int) -> None:
        self.inner, self.owner, self.block = inner, owner, block

    def execute(self, sql: str, parameters: Any = (), /) -> Any:
        if self.block:  # a write block; reads are block 0
            self.owner.sent.append((self.block, sql, self.owner.gate.locked()))
        else:
            self.owner.queried.append(
                (sql, parameters[2] if "cosine_distance(" in sql else None)
            )
            self.owner.bound.append((sql, tuple(parameters)))
            if self.owner.before is not None:
                self.owner.before(sql)
        if self.owner.fail is not None and sql.startswith(self.owner.fail):
            raise StoreError(f"injected {CANARY}")
        return self.inner.execute(sql, parameters)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


@dataclass
class World:
    database: Any
    store: PostgresStore
    gate: Any
    indexes: list[PostgresIndex] = field(default_factory=list)
    numbered: int = 0
    connection: Any = None

    def transactions(self, store: Any = None) -> CatalogueTransactions:
        return CatalogueTransactions(
            self.store if store is None else store,
            writer_gate=self.gate,
            clock=lambda: NOW,
            uuid_factory=uuid4,
        )

    def index(
        self,
        embedding: Any = None,
        space: str = TEST_EMBEDDING_SPACE,
        store: Any = None,
        **options: Any,
    ) -> PostgresIndex:
        built = PostgresIndex(
            self.transactions(store),
            Pair() if embedding is None else embedding,
            space=space,
            **options,
        )
        self.indexes.append(built)
        return built

    def admin(self, sql: str, *parameters: Any) -> list[tuple[Any, ...]]:
        """The bootstrap superuser, triggers off, each statement committed."""
        if self.connection is None:
            self.connection = pg_connect(self.database.conninfo(), autocommit=True)
            self.connection.execute("SET session_replication_role = replica")
            path = SEARCH_PATH.format("public")
            self.connection.execute(f"SET search_path = {path}")
        cursor = self.connection.execute(sql.replace("?", "%s"), parameters)
        return cursor.fetchall() if cursor.description else []

    def fact(
        self,
        body: str,
        scope: str = ROOT,
        realm: str = REALM,
        number: int = 0,
        *,
        classification: str = "internal",
    ) -> UUID:
        """A fact, numbered so that ties order predictably when asked."""
        self.numbered += 1
        fact = UUID(int=(number or self.numbered) << 64, version=4)
        self.admin(
            "INSERT INTO facts (fact_id, realm_id, scope_segments, body, trust, "
            "classification, assertion_id, recorded_at) VALUES "
            "(?, ?, ?, ?, 'validated', ?, ?, ?)",
            str(fact), realm, scope, body.encode(), classification, str(uuid4()), AT,
        )  # fmt: skip
        return fact

    def enqueue(self, fact: UUID) -> None:
        self.admin(
            "INSERT INTO projection_outbox (work_id, kind, fact_id, mutation_id, "
            "created_at, attempts) VALUES (?, 'fact-rebuild', ?, NULL, ?, 0)",
            str(uuid4()), str(fact), AT,
        )  # fmt: skip

    def outbox(self) -> list[tuple[Any, ...]]:
        return self.admin(
            "SELECT fact_id, attempts, last_failure_code FROM projection_outbox "
            "ORDER BY sequence"
        )

    def rows(
        self, index: PostgresIndex, fact: UUID, body: str, *chunks: list[float],
        pooled: list[float] | None = None, fingerprint: str | None = None,
        identity: str | None = None,
    ) -> None:  # fmt: skip
        """Index rows written past the index, for constructed vectors."""
        self.admin(
            "INSERT INTO fact_state (fact_id, identity, space, fingerprint, slot_count, "
            "pooled) VALUES (?, ?, ?, ?, ?, ?::vector)",
            str(fact), identity or index.identity, index.space,
            fingerprint or local_body_fingerprint(body), len(chunks),
            literal(pooled or chunks[0]),
        )  # fmt: skip
        for ordinal, chunk in enumerate(chunks):
            self.admin(
                "INSERT INTO fact_chunk (fact_id, ordinal, embedding) "
                "VALUES (?, ?, ?::vector)",
                str(fact), ordinal, literal(chunk),
            )  # fmt: skip

    def held(self, fact: UUID) -> tuple[Any, ...]:
        """The fact's index rows as stored, vectors as text."""
        state = self.admin(
            "SELECT identity, fingerprint, slot_count, pooled::text "
            "FROM fact_state WHERE fact_id = ?",
            str(fact),
        )
        chunks = self.admin(
            "SELECT ordinal, embedding::text FROM fact_chunk WHERE fact_id = ? "
            "ORDER BY ordinal",
            str(fact),
        )
        return tuple(state), tuple(chunks)


_WORLDS: list[World] = []


def everyone() -> frozenset[UUID]:
    """Every fact of the current world: an admitted set that excludes
    nothing, for tests of the index rather than of admission."""
    (world,) = _WORLDS
    return frozenset(UUID(row[0]) for row in world.admin("SELECT fact_id FROM facts"))


@pytest.fixture
def world(postgres_database: Any, postgres_leases: Any) -> Iterator[World]:
    initialise_instance(postgres_database.owner.login(), INSTANCE, NOW)
    login = postgres_database.app.login()
    store = PostgresStore(login, lease=postgres_leases.lease(login))
    built = World(postgres_database, store, threading.Lock())
    _WORLDS.append(built)
    try:
        yield built
    finally:
        _WORLDS.remove(built)
        for index in built.indexes:
            if isinstance(index._embedding, Pair):  # else a failed test's calls
                index._embedding.query.release.set()  # would hold close()
                index._embedding.projection.release.set()
            index.close()
        store.close()
        if built.connection is not None:
            built.connection.close()


def state(fact: UUID, body: str, scope: str = ROOT) -> ProjectedFactState:
    return ProjectedFactState(
        fact_id=fact,
        partition_key=key(scope),
        body=body,
        realm_id=REALM,
        segments=(),
        classification=Classification("internal"),
        trust=TrustClass("validated"),
        recorded_at=NOW,
        valid_from=None,
        valid_to=None,
        invalidated_at=None,
    )


def graded(index: PostgresIndex, query: str, *keys: str) -> dict[str, Any]:
    """Each envelope as ``(coverage_valid, eligible_count, [fact ids])``,
    after the authority's own validation."""
    partitions = keys or (key(),)
    evidence = semantic_ranking.validate(
        index.search_with_evidence(query, 256, partitions, everyone()),
        query,
        partitions,
        postgres_recall=True,
    )
    graded_ids = {g.fact_id for p in evidence.partitions for g in p.grades}
    candidates = set(evidence.candidate_ids)
    assert graded_ids <= candidates
    assert len(candidates) == len(evidence.candidate_ids)
    return {
        p.partition_key: (
            p.coverage_valid,
            p.eligible_count,
            [g.fact_id for g in p.grades],
        )
        for p in evidence.partitions
    }


def deliver(world: World, index: Any) -> Any:
    return deliver_projection_outbox(world.transactions(), index, clock=lambda: NOW)


# --- Rulings 1 to 3: eventual consistency, nothing switches search off ---------


def test_a_fact_without_rows_is_missed_while_its_partition_stays_graded(
    world: World,
) -> None:
    index = world.index()
    bodies = ["colour of the sky", "colour of the sea", "colour of the sun"]
    sky, sea, sun = (world.fact(body) for body in bodies)
    for fact, body in ((sky, bodies[0]), (sea, bodies[1])):
        assert index.project(state(fact, body)) == FactProjected()
    ((valid, count, grades),) = graded(index, "colour").values()
    assert (valid, count, set(grades)) == (True, 2, {sky, sea})
    assert set(index.search("colour", 10, (key(),), **_CURRENT)) == {sky, sea}
    # The missing fact would be found: indexed, it joins the same envelope.
    assert index.project(state(sun, bodies[2])) == FactProjected()
    assert graded(index, "colour")[key()][:2] == (True, 3)


def test_a_fact_that_always_fails_leaves_its_partition_graded(world: World) -> None:
    pair = Pair()
    pair.projection.fail = "poison"
    index = world.index(pair)
    good, bad, other = (world.fact(b) for b in ("tide pools", "poison tide", "tide"))
    for fact in (good, bad, other):
        world.enqueue(fact)
    assert deliver(world, index).failed == 1
    assert deliver(world, index).failed == 1
    assert world.outbox() == [(str(bad), 2, "embedding_unavailable")]
    ((valid, count, grades),) = graded(index, "tide").values()
    assert (valid, count, set(grades)) == (True, 2, {good, other})


def test_during_a_backfill_search_grades_the_facts_already_indexed(
    world: World,
) -> None:
    pair = Pair()
    pair.projection.hold_from = 5  # two calls a fact: the third fact holds
    index = world.index(pair)
    facts = [world.fact(f"river delta {n}") for n in range(4)]
    for fact in facts:
        world.enqueue(fact)
    worker = threading.Thread(target=deliver, args=(world, index))
    worker.start()
    try:
        assert pair.projection.entered.wait(5)
        assert set(graded(index, "river delta")[key()][2]) == set(facts[:2])
        assert graded(index, "river delta")[key()][:2] == (True, 2)
    finally:
        pair.projection.release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert graded(index, "river delta")[key()][1] == 4


# --- Ruling 5: the query wait (design note 2b, decision 4) ---------------------


def test_a_stalled_query_raises_within_the_wait_and_its_call_ends_by_itself(
    world: World,
) -> None:
    pair = Pair()
    pair.query.hold_from = 1
    index = world.index(pair, query_wait=0.3)
    assert world.index()._query_wait == QUERY_SECONDS

    def graded_search(query: str, limit: int, keys: tuple[str, ...]) -> object:
        return index.search_with_evidence(query, limit, keys, frozenset())

    def plain_search(query: str, limit: int, keys: tuple[str, ...]) -> object:
        return index.search(query, limit, keys, **_CURRENT)

    for n, search in enumerate((graded_search, plain_search)):
        started = time.monotonic()
        with pytest.raises((SemanticEvidenceError, PostgresIndexError)) as raised:
            search("stalled", 10, (key(),))
        assert 0.3 <= time.monotonic() - started < 0.9
        # This search's own call: entered, and still running when it gave up.
        assert len(pair.query.held) == n + 1
        entered, finished = pair.query.held[n]
        assert entered.is_set() and not finished.is_set()  # abandoned, not cancelled
    assert raised.value.args == ("query_embedding_unavailable",)
    pair.query.release.set()
    assert all(finished.wait(5) for _, finished in pair.query.held)


def _watch_waits(
    monkeypatch: pytest.MonkeyPatch, order: list[str], on_wait: Callable[[], object]
) -> None:
    """Each query call's ``done`` notes the caller entering and leaving its
    wait in ``order`` and runs ``on_wait`` once the caller is inside it."""

    class Watched(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            order.append("wait")
            on_wait()
            woke = super().wait(timeout)
            order.append("woke")
            return woke

    @dataclass
    class Call(pg_index._QueryCall):
        done: threading.Event = field(default_factory=Watched)

    monkeypatch.setattr(pg_index, "_QueryCall", Call)


def test_each_query_wait_is_recorded_for_the_request_and_nothing_else(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slice 7, S5 restated, on a controlled clock: a sample runs from the
    first reading, before a place is asked for, to the one just after
    ``Event.wait()`` for the query vector, whether that timed out or was
    answered; the stub answers only once the caller is inside its wait. The
    readings between them, before and after the thread's start, give the time
    left. A query that gets no place
    records the time it waited for one; outside a request nothing is
    recorded."""
    order: list[str] = []
    readings = iter(
        [1.0, 1.0, 1.0, 1.25, 2.0, 2.0, 2.0, 2.125]
        + [3.0, 33.0, 33.5, 4.0, 4.0, 4.0, 4.5]
    )

    def monotonic() -> float:
        order.append("clock")
        return next(readings)

    pair = Pair()
    pair.query.hold_from = 1
    hooks: list[Callable[[], object]] = [int, pair.query.release.set, int]
    _watch_waits(monkeypatch, order, lambda: hooks.pop(0)())
    monkeypatch.setattr(pg_index, "time", SimpleNamespace(monotonic=monotonic))
    index = world.index(pair, query_wait=0.05)
    waits: list[float] = []
    token = QUERY_EMBEDDING_WAITS.set(waits)
    try:
        with pytest.raises(PostgresIndexError, match="query_embedding_unavailable"):
            index.search("stalled", 10, (key(),), **_CURRENT)
        index._query_wait = 30.0  # answered at once: released in the wait
        assert index.search("answered", 10, (key(),), **_CURRENT) == ()
        for thread in index._query_threads:
            thread.join(5)
        index._query_slots = threading.BoundedSemaphore(1)
        index._query_slots.acquire()  # no place free, and the time used up
        with pytest.raises(PostgresIndexError, match="query_embedding_busy"):
            index.search("busy", 10, (key(),), **_CURRENT)
    finally:
        QUERY_EMBEDDING_WAITS.reset(token)
    assert waits == [250.0, 125.0, 30500.0]
    assert order == ["clock"] * 3 + [
        *("wait", "woke", "clock", "clock", "clock", "clock"),
        *("wait", "woke", "clock", "clock", "clock", "clock"),
    ]
    index._query_slots.release()
    assert index.search("outside a request", 10, (key(),), **_CURRENT) == ()
    assert waits == [250.0, 125.0, 30500.0]


def test_the_start_of_the_thread_counts_against_the_time(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]
    monkeypatch.setattr(pg_index, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    created = pg_index._QueryCall
    left: list[float | None] = []

    def call() -> pg_index._QueryCall:
        new = created()
        wait = new.done.wait

        def watched(timeout: float | None = None) -> bool:
            left.append(timeout)
            return wait(5)

        monkeypatch.setattr(new.done, "wait", watched)
        return new

    monkeypatch.setattr(pg_index, "_QueryCall", call)
    start = threading.Thread.start

    def slow(thread: threading.Thread) -> None:
        start(thread)
        if thread.name == "cairn-query-embedding":
            clock[0] += 2.0

    monkeypatch.setattr(threading.Thread, "start", slow)
    index = world.index(Pair(), query_wait=3.0)
    assert index.search("late", 10, (key(),), **_CURRENT) == ()
    assert left == [1.0]


def test_a_vector_ready_before_the_wait_is_still_recorded_as_a_wait(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling A of round 1: a request that reaches ``Event.wait()`` records
    a sample even when the vector was there before it waited, so presence
    never depends on thread scheduling. Equal controlled readings give
    exactly 0.0, which is recorded and not dropped."""
    readings = [5.0, 5.0, 5.0, 5.0]
    monkeypatch.setattr(
        pg_index, "time", SimpleNamespace(monotonic=lambda: readings.pop(0))
    )
    ready: list[bool] = []
    calls: list[pg_index._QueryCall] = []
    _watch_waits(monkeypatch, [], lambda: ready.append(calls[-1].done.is_set()))
    created = pg_index._QueryCall

    def call() -> pg_index._QueryCall:
        calls.append(created())
        return calls[-1]

    monkeypatch.setattr(pg_index, "_QueryCall", call)
    start = threading.Thread.start

    def finished_first(thread: threading.Thread) -> None:
        start(thread)
        if thread.name == "cairn-query-embedding":
            thread.join(5)

    monkeypatch.setattr(threading.Thread, "start", finished_first)
    index = world.index(Pair())
    waits: list[float] = []
    token = QUERY_EMBEDDING_WAITS.set(waits)
    try:
        assert index.search("ready", 10, (key(),), **_CURRENT) == ()
    finally:
        QUERY_EMBEDDING_WAITS.reset(token)
    assert ready == [True]
    assert waits == [0.0]
    assert readings == []


class _Asking:
    """Queries on threads of their own, each with its outcome by text: the
    hits, or the error's code."""

    def __init__(self, index: PostgresIndex) -> None:
        self.index = index
        self.outcomes: dict[str, object] = {}
        self.threads: list[threading.Thread] = []

    def ask(self, *queries: str) -> None:
        for query in queries:
            thread = threading.Thread(target=self._search, args=(query,), daemon=True)
            self.threads.append(thread)
            thread.start()

    def _search(self, query: str) -> None:
        try:
            self.outcomes[query] = self.index.search(query, 10, (key(),), **_CURRENT)
        except PostgresIndexError as error:
            self.outcomes[query] = error.code

    def queued(self, count: int) -> None:
        """Returns once exactly ``count`` queries wait for a place."""
        until = time.monotonic() + 10
        while len(self.index._query_queue) != count:
            assert time.monotonic() < until
            time.sleep(0.005)

    def finish(self) -> dict[str, object]:
        for thread in self.threads:
            thread.join(10)
            assert not thread.is_alive()
        return self.outcomes


_HELD = ("held 1", "held 2", "held 3", "held 4")


def test_a_fifth_query_waits_for_a_place_and_is_answered(world: World) -> None:
    pair = Pair()
    pair.query.hold_from = 1
    index = world.index(pair, query_wait=30)
    asking = _Asking(index)
    asking.ask(*_HELD)
    pair.query.wait_running(4)
    asking.ask("fifth")
    asking.queued(1)
    assert pair.query.calls == 4  # it waits, and no fifth call runs beside them
    pair.query.release.set()
    assert asking.finish() == dict.fromkeys((*_HELD, "fifth"), ())
    assert (pair.query.calls, pair.query.most) == (5, 4)


def _clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The index's clock, moved only by the test: its one entry is now."""
    now = [100.0]
    monkeypatch.setattr(pg_index, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


def test_a_query_without_a_place_gives_up_when_its_time_is_used_up(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = _clock(monkeypatch)
    pair = Pair()
    index = world.index(pair, query_wait=30)
    index._query_slots = threading.BoundedSemaphore(1)
    assert index._query_slots.acquire(blocking=False)
    asking = _Asking(index)
    asking.ask("no place")
    asking.queued(1)
    now[0] += 30
    with index._query_turn:
        index._query_turn.notify_all()
    assert asking.finish() == {"no place": "query_embedding_busy"}
    assert pair.query.calls == 0
    index._release_query_place()
    assert index.search("released", 10, (key(),), **_CURRENT) == ()


def test_a_place_that_comes_too_late_is_given_on_and_starts_no_call(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first in line is woken for a free place, but its time has run
    out: the place goes to the next, whose time has not."""
    now = _clock(monkeypatch)
    pair = Pair()
    index = world.index(pair, query_wait=30)
    index._query_slots = threading.BoundedSemaphore(1)
    assert index._query_slots.acquire(blocking=False)
    asking = _Asking(index)
    asking.ask("too late")
    asking.queued(1)
    now[0] += 10
    asking.ask("in time")
    asking.queued(2)
    now[0] += 20
    index._release_query_place()
    assert asking.finish() == {"too late": "query_embedding_busy", "in time": ()}
    assert pair.query.texts == ["in time"]
    for thread in index._query_threads:
        thread.join(10)
    assert index._query_slots.acquire(blocking=False)


def test_waiting_for_a_place_leaves_less_time_for_the_vector(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a controlled clock: of 30 s, 20 pass before a place is free, so
    the wait for the vector is given the 10 left, not 30 again."""
    now = _clock(monkeypatch)
    timeouts: list[float | None] = []

    class Timed(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            timeouts.append(timeout)
            return super().wait(timeout)

    @dataclass
    class Call(pg_index._QueryCall):
        done: threading.Event = field(default_factory=Timed)

    monkeypatch.setattr(pg_index, "_QueryCall", Call)
    index = world.index(Pair(), query_wait=30)
    index._query_slots = threading.BoundedSemaphore(1)
    assert index._query_slots.acquire(blocking=False)
    asking = _Asking(index)
    asking.ask("waited")
    asking.queued(1)
    now[0] += 20
    index._release_query_place()
    assert asking.finish() == {"waited": ()}
    assert timeouts == [10.0]


def test_places_are_given_in_order_of_arrival(world: World) -> None:
    """The place is freed without a word to those who wait, so that a query
    arriving then meets it free: it still goes behind them."""
    pair = Pair()
    index = world.index(pair, query_wait=30)
    index._query_slots = threading.BoundedSemaphore(1)
    assert index._query_slots.acquire(blocking=False)
    asking = _Asking(index)
    order = ["first", "second", "third"]
    for count, query in enumerate(order, 1):
        asking.ask(query)
        asking.queued(count)
    index._query_slots.release()
    asking.ask("newcomer")
    asking.queued(4)
    with index._query_turn:
        index._query_turn.notify_all()
    assert asking.finish() == dict.fromkeys((*order, "newcomer"), ())
    assert pair.query.texts == [*order, "newcomer"]


def test_only_so_many_queries_wait_for_a_place(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One more is refused at once, long before its time is used up. The
    limit leaves half the server's shared worker threads to other requests."""

    async def shared() -> float:
        return anyio.to_thread.current_default_thread_limiter().total_tokens

    assert 2 * (pg_index.QUERY_WORKERS + pg_index.QUERY_WAITERS) <= anyio.run(shared)
    monkeypatch.setattr(pg_index, "QUERY_WAITERS", 2)
    pair = Pair()
    pair.query.hold_from = 1
    index = world.index(pair, query_wait=30)
    asking = _Asking(index)
    asking.ask(*_HELD)
    pair.query.wait_running(4)
    asking.ask("waits 1", "waits 2")
    asking.queued(2)
    one_more = _Asking(index)
    one_more.ask("one more")
    assert one_more.finish() == {"one more": "query_embedding_busy"}
    pair.query.release.set()
    assert set(asking.finish().values()) == {()}
    assert pair.query.calls == 6


def test_nobody_waits_behind_a_provider_that_hangs(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that fails at the query client's connect limit, the shortest
    of its limits that a silent provider can use up, sends away those who
    wait, before any of them takes its place; until a call ends otherwise,
    a query without a free place falls back at once. A free place is still
    tried."""
    now = _clock(monkeypatch)
    pair = Pair()
    index = world.index(pair, query_wait=30)
    index._query_slots = threading.BoundedSemaphore(1)
    pair.query.hold_from, pair.query.fail = 1, "held"
    asking = _Asking(index)
    asking.ask("held 1")
    pair.query.wait_running(1)
    asking.ask("waits 1", "waits 2")
    asking.queued(2)
    connect = embedding_module._timeout(QUERY_SECONDS).connect
    assert connect is not None
    now[0] += connect
    pair.query.release.set()
    assert asking.finish() == {
        "held 1": "embedding_unavailable",
        "waits 1": "query_embedding_busy",
        "waits 2": "query_embedding_busy",
    }
    assert pair.query.calls == 1
    pair.query.release.clear()
    asking = _Asking(index)
    asking.ask("a try")  # the free place
    pair.query.wait_running(1)
    refused = _Asking(index)
    refused.ask("at once")
    assert refused.finish() == {"at once": "query_embedding_busy"}
    pair.query.release.set()
    assert asking.finish() == {"a try": ()}
    pair.query.release.clear()
    asking.ask("served again")
    pair.query.wait_running(1)
    asking.ask("waits again")
    asking.queued(1)
    pair.query.release.set()
    assert set(asking.finish().values()) == {()}


@pytest.mark.parametrize("fault", [None, "content"], ids=["quick", "slow-content"])
def test_an_error_that_is_no_hang_costs_only_its_own_query(
    world: World, monkeypatch: pytest.MonkeyPatch, fault: ProviderFault | None
) -> None:
    """A quick one, or one about its text however slow. Those who wait take
    their turn after it, as does a later arrival."""
    now = _clock(monkeypatch)
    pair = Pair()
    index = world.index(pair, query_wait=30)
    index._query_slots = threading.BoundedSemaphore(1)
    pair.query.hold_from, pair.query.fail = 1, "refused"
    pair.query.fault = fault
    asking = _Asking(index)
    asking.ask("refused")
    pair.query.wait_running(1)
    asking.ask("waits 1", "waits 2")
    asking.queued(2)
    if fault is not None:
        now[0] += 2 * pg_index.PROVIDER_HANG_SECONDS
    pair.query.release.set()
    assert asking.finish() == {
        "refused": "embedding_unavailable",
        "waits 1": (),
        "waits 2": (),
    }


def test_suggest_never_waits_for_a_place(world: World, recall_actor: Actor) -> None:
    """With every place taken recall waits for one, and suggest answers at
    once without semantic search; with a place free it embeds its query."""
    index = world.index(query_wait=30)
    index._query_slots = threading.BoundedSemaphore(1)
    assert index._query_slots.acquire(blocking=False)
    memory = CairnMemory(
        world.store,
        world.transactions(),
        lambda: NOW,
        uuid4,
        SecretScreen(),
        semantic_evidence=index,
    )
    scope, answers = Scope(REALM, ()), dict[str, Any]()

    def suggesting(name: str) -> None:
        answers[name] = suggest(
            memory, recall_actor, Suggest(scope, "quartz"), correlation_id=uuid4()
        )

    def recalling() -> None:
        answers["recall"] = memory.recall(
            recall_actor, Recall(scope, "quartz"), correlation_id=uuid4()
        )

    waiting = threading.Thread(target=recalling, daemon=True)
    waiting.start()
    _Asking(index).queued(1)
    busy = threading.Thread(target=suggesting, args=("busy",), daemon=True)
    busy.start()
    busy.join(10)
    assert not busy.is_alive() and answers["busy"].semantic_degraded is True
    assert waiting.is_alive()
    index._release_query_place()
    waiting.join(10)
    assert answers["recall"].semantic_degraded is False
    for thread in index._query_threads:
        thread.join(10)
    suggesting("quiet")
    assert answers["quiet"].semantic_degraded is False


def test_close_sends_away_the_queries_that_wait_for_a_place(world: World) -> None:
    """At once, while close() itself still waits for the calls that run, and
    none of them starts a call then or later."""
    pair = Pair()
    pair.query.hold_from = 1
    index = world.index(pair, query_wait=30)
    held, waiting = _Asking(index), _Asking(index)
    held.ask(*_HELD)
    pair.query.wait_running(4)
    waiting.ask("waits 1", "waits 2")
    waiting.queued(2)
    closing = threading.Thread(target=index.close)
    closing.start()
    assert waiting.finish() == dict.fromkeys(("waits 1", "waits 2"), "index_closed")
    assert closing.is_alive() and not pair.closed
    pair.query.release.set()
    closing.join(5)
    assert not closing.is_alive() and pair.closed
    assert set(held.finish().values()) == {()}
    assert pair.query.calls == 4


def test_a_place_given_as_the_index_closes_starts_no_call(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    pair = Pair()
    index = world.index(pair)
    take = index._take_query_place

    def closed_since(deadline: float, queue: bool) -> bool:
        taken = take(deadline, queue)
        index.close()
        return taken

    monkeypatch.setattr(index, "_take_query_place", closed_since)
    with pytest.raises(PostgresIndexError, match="index_closed"):
        index.search("late", 10, (key(),), **_CURRENT)
    assert pair.query.calls == 0
    for _ in range(pg_index.QUERY_WORKERS):  # and its place is back
        assert index._query_slots.acquire(blocking=False)


def test_close_closes_the_embedder_only_after_a_held_query_ends(world: World) -> None:
    pair = Pair()
    pair.query.hold_from = 1
    index = world.index(pair, query_wait=0.2)
    with pytest.raises(SemanticEvidenceError):
        index.search_with_evidence("held", 10, (key(),), frozenset())
    closing = threading.Thread(target=index.close)
    closing.start()
    closing.join(0.2)
    assert closing.is_alive() and not pair.closed
    pair.query.release.set()
    closing.join(5)
    assert not closing.is_alive()
    assert pair.query.events == ["call ended", "closed"]


def test_a_thread_that_cannot_start_gives_its_place_back_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review r1: a start that fails gives its place back exactly once, so
    afterwards exactly four calls can be held and a fifth falls back."""
    pair = Pair()
    index = world.index(pair, query_wait=0.3)
    with monkeypatch.context() as patched:
        patched.setattr(threading.Thread, "start", _refuse_start)
        with pytest.raises(PostgresIndexError) as refused:
            index.search("refused", 10, (key(),), **_CURRENT)
    assert (refused.value.args, pair.query.calls) == (
        ("query_embedding_unavailable",),
        0,
    )
    pair.query.hold_from = 1
    threads = [
        threading.Thread(target=_ignore, args=(index, f"held {n}")) for n in range(4)
    ]
    for thread in threads:
        thread.start()
    pair.query.wait_running(4)  # four places were free
    with pytest.raises(PostgresIndexError) as busy:
        index.search("fifth", 10, (key(),), **_CURRENT)
    assert busy.value.args == ("query_embedding_busy",)  # and no fifth
    pair.query.release.set()
    for thread in [*threads, *index._query_threads]:
        thread.join(5)
        assert not thread.is_alive()
    assert pair.query.calls == pair.query.most == 4


def test_a_query_arriving_while_close_joins_is_refused_as_closed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review r2: one call held, three places free; once close() is inside
    its join, a query is refused with exactly index_closed and starts no
    call, so refusal cannot be mistaken for saturation."""
    pair = Pair()
    pair.query.hold_from = 1
    index = world.index(pair, query_wait=0.2)
    with pytest.raises(SemanticEvidenceError):
        index.search_with_evidence("held", 256, (key(),), frozenset())
    joining = threading.Event()
    join = threading.Thread.join

    def observed(thread: threading.Thread, timeout: float | None = None) -> None:
        if thread.name == "cairn-query-embedding":
            joining.set()
        join(thread, timeout)

    closing = threading.Thread(target=index.close)
    with monkeypatch.context() as patched:
        patched.setattr(threading.Thread, "join", observed)
        closing.start()
        assert joining.wait(5)
        with pytest.raises(PostgresIndexError) as refused:
            index.search("arrives during close", 10, (key(),), **_CURRENT)
        assert (refused.value.args, pair.query.calls) == (("index_closed",), 1)
        pair.query.release.set()
        closing.join(5)
    assert not closing.is_alive() and pair.closed


def test_close_refuses_queries_before_its_last_reconciliation(world: World) -> None:
    """The store can keep that one waiting; no query may start meanwhile."""
    pair = Pair()
    index = world.index(pair)
    index._reconciled = pg_index.Reconciled.RETRY
    refused: list[str] = []

    def reconcile() -> None:
        with pytest.raises(PostgresIndexError) as error:
            index.search("during it", 10, (key(),), **_CURRENT)
        refused.append(error.value.code)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(index, "_reconcile", reconcile)
        index.close()
    assert (refused, pair.query.calls, pair.closed) == (["index_closed"], 0, True)


def test_close_returns_only_after_a_late_worker_has_exited(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review r2: the worker is held after its provider call has returned
    and its answer was handed over; close() stays blocked until that
    thread has exited. The worker is not a daemon, whatever its caller."""
    answered, leave = threading.Event(), threading.Event()
    workers: list[threading.Thread] = []

    class Late(threading.Event):
        def set(self) -> None:
            super().set()
            if threading.current_thread().name == "cairn-query-embedding":
                workers.append(threading.current_thread())
                answered.set()
                assert leave.wait(5)

    @dataclass
    class LateCall(pg_index._QueryCall):
        done: threading.Event = field(default_factory=Late)

    monkeypatch.setattr(pg_index, "_QueryCall", LateCall)
    pair = Pair()
    index = world.index(pair)
    answers: list[object] = []
    caller = threading.Thread(
        target=lambda: answers.append(index.search("late", 10, (key(),), **_CURRENT)),
        daemon=True,
    )
    caller.start()
    assert answered.wait(5)
    caller.join(5)
    (worker,) = workers
    assert (answers, worker.daemon, worker.is_alive()) == ([()], False, True)
    closing = threading.Thread(target=index.close)
    closing.start()
    closing.join(0.2)
    assert closing.is_alive() and not pair.closed  # blocked on the worker
    leave.set()
    closing.join(5)
    assert not closing.is_alive() and not worker.is_alive() and pair.closed


def test_close_waits_for_an_older_worker_after_a_newer_one_has_run(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review r3: the first worker is held after it has answered; a second
    query then completes and its worker exits. close() must still wait for
    the first: it stays blocked until that thread is released and has
    exited, whatever handles the second start pruned or kept."""
    answered, leave = threading.Event(), threading.Event()
    workers: list[threading.Thread] = []

    class FirstHeld(threading.Event):
        def set(self) -> None:
            super().set()
            current = threading.current_thread()
            if current.name == "cairn-query-embedding":
                workers.append(current)
                if len(workers) == 1:
                    answered.set()
                    assert leave.wait(5)

    @dataclass
    class FirstHeldCall(pg_index._QueryCall):
        done: threading.Event = field(default_factory=FirstHeld)

    monkeypatch.setattr(pg_index, "_QueryCall", FirstHeldCall)
    pair = Pair()
    index = world.index(pair)
    assert index.search("first", 10, (key(),), **_CURRENT) == ()
    assert answered.wait(5)
    assert index.search("second", 10, (key(),), **_CURRENT) == ()
    first, second = workers
    second.join(5)
    assert (first.is_alive(), second.is_alive()) == (True, False)
    closing = threading.Thread(target=index.close)
    closing.start()
    closing.join(0.2)
    assert closing.is_alive() and not pair.closed  # blocked on the first
    leave.set()
    closing.join(5)
    assert not closing.is_alive() and not first.is_alive() and pair.closed


def _refuse_start(thread: threading.Thread) -> None:
    raise RuntimeError("can't start new thread")


def _ignore(index: PostgresIndex, query: str) -> None:
    with contextlib.suppress(PostgresIndexError):
        index.search(query, 10, (key(),), **_CURRENT)


# --- Ruling 7: the shutdown check (design note 2b, decision 1) -----------------

# 40 distinct units of 40 bytes: one pooled call, then batches of 32 and 8.
LONG = "".join(f"Unit {n:03d} of a fact long enough to split.\n" for n in range(40))


def test_shutdown_during_a_held_batch_keeps_the_row_and_replays_from_the_start(
    world: World,
) -> None:
    pair = Pair()
    pair.projection.hold_from = 2
    recording = Recording(world.store, world.gate)
    index = world.index(pair, store=recording)
    fact = world.fact(LONG)
    world.enqueue(fact)
    worker = threading.Thread(target=deliver, args=(world, index))
    worker.start()
    assert pair.projection.entered.wait(5)
    index.request_close()
    pair.projection.release.set()
    worker.join(5)
    assert not worker.is_alive()
    assert pair.projection.calls == 2  # the third batch never started
    assert world.outbox() == [(str(fact), 1, "index_shutdown")]
    assert world.held(fact) == ((), ())
    reads = recording.reads
    assert index.project(state(fact, LONG)) == ProjectionFailed("index_shutdown")
    assert (pair.projection.calls, recording.reads) == (2, reads)  # not started
    restarted = Pair()
    deliver(world, world.index(restarted))
    assert (restarted.projection.calls, world.outbox()) == (3, [])
    assert restarted.projection.texts[0] == LONG  # the pooled call, again


# --- Rulings 8 and 9: the write and the reuse check (decision 2) ---------------


def test_the_write_holds_the_writer_gate_throughout_even_for_2048_units(
    world: World,
) -> None:
    body = "".join(f"u{n:04d} {'x' * 25}\n" for n in range(2048))
    assert len(body.encode()) == 65536
    fact = world.fact(body)
    recording = Recording(world.store, world.gate)
    index = world.index(store=recording)
    started = time.monotonic()
    assert index.project(state(fact, body)) == FactProjected()
    print(f"2,048 units projected in {time.monotonic() - started:.2f} s")
    assert {(block, held) for block, _, held in recording.sent} == {(1, True)}
    inserts = [
        t for _, t, _ in recording.sent if t.startswith("INSERT INTO fact_chunk")
    ]
    assert len(inserts) == 2048
    assert world.admin("SELECT count(*) FROM fact_chunk") == [(2048,)]  # fmt: skip


def test_mixed_spaces_refuse_startup_even_when_one_matches(world: World) -> None:
    index = world.index()
    assert index.start() is None
    for body in ("one space", "another space"):
        fact = world.fact(body)
        world.rows(index, fact, body, E0)
    assert index.start() is None
    world.admin(
        "UPDATE fact_state SET space = ? WHERE fact_id = ?", EMBEDDING_SPACE, str(fact)
    )
    assert index.start() == "embedding_space_rebuild_required"


def test_same_space_stale_or_wrong_width_rows_are_not_scored(world: World) -> None:
    index = world.index(Pair(query=Stub(lambda _: E0)))
    good = world.fact("current")
    world.rows(index, good, "current", NEAR, ZERO, [1.0, 0.0, 0.0])
    for body, vector, identity in (
        ("stale", E0, "previous-representation"),
        ("stale damaged", [1.0, 0.0, 0.0], "previous-representation"),
        ("current damaged", [1.0, 0.0, 0.0], index.identity),
    ):
        world.rows(index, world.fact(body), body, vector, identity=identity)

    assert index.start() is None
    assert index.search("query", 10, (key(),), **_CURRENT) == (good,)
    evidence = index.search_with_evidence("query", 10, (key(),), everyone())
    assert evidence.candidate_ids == (good,)
    assert [
        grade.fact_id for partition in evidence.partitions for grade in partition.grades
    ] == [good]


def test_a_replacement_failing_after_the_state_insert_leaves_the_old_rows(
    world: World,
) -> None:
    body = TWO_UNITS
    fact = world.fact(body)
    assert world.index().project(state(fact, body)) == FactProjected()
    world.admin("DELETE FROM fact_chunk WHERE fact_id = ? AND ordinal = 1", str(fact))
    before = world.held(fact)
    failing = Recording(world.store, world.gate, fail="INSERT INTO fact_chunk")
    with pytest.raises(PostgresIndexError, match="index_store_failed"):
        world.index(store=failing).project(state(fact, body))
    assert [text[:18] for _, text, _ in failing.sent][2:] == [
        "INSERT INTO fact_s",
        "INSERT INTO fact_c",
    ]
    assert world.held(fact) == before


TWO_UNITS = "The first clause is long enough here. The second is long enough too."
BROKEN = {
    "identity": "UPDATE fact_state SET identity = repeat('e', 64) WHERE fact_id = ?",
    "space": "UPDATE fact_state SET space = 'another-space' WHERE fact_id = ?",
    "fingerprint": "UPDATE fact_state SET fingerprint = repeat('f', 64) "
    "WHERE fact_id = ?",
    "slot_count": "UPDATE fact_state SET slot_count = 3 WHERE fact_id = ?",
    "last_chunk": "DELETE FROM fact_chunk WHERE fact_id = ? AND ordinal = 1",
    "first_chunk": "DELETE FROM fact_chunk WHERE fact_id = ? AND ordinal = 0",
    "extra_chunk": "INSERT INTO fact_chunk SELECT fact_id, 2, embedding "
    "FROM fact_chunk WHERE fact_id = ? AND ordinal = 0",
    # The count stays two; only the highest ordinal is wrong.
    "moved_ordinal": "UPDATE fact_chunk SET ordinal = 2 WHERE fact_id = ? "
    "AND ordinal = 1",
}


@pytest.mark.parametrize("broken", [None, *BROKEN])
def test_only_a_whole_fact_is_reused(world: World, broken: str | None) -> None:
    body = TWO_UNITS
    fact = world.fact(body)
    pair = Pair()
    recording = Recording(world.store, world.gate)
    index = world.index(pair, store=recording)
    assert index.project(state(fact, body)) == FactProjected()
    calls = pair.projection.calls
    if broken is not None:
        world.admin(BROKEN[broken], str(fact))
        assert index.coverage_audit(key()).defective == {str(fact)}
    reads, writes = recording.reads, recording.writes
    assert index.project(state(fact, body)) == FactProjected()
    if broken is None:  # one read block, no provider call, no write
        assert (pair.projection.calls, recording.reads) == (calls, reads + 1)
        assert recording.writes == writes
    else:
        assert (pair.projection.calls, recording.writes) == (2 * calls, writes + 1)
        assert index.coverage_audit(key()).defective == frozenset()


@pytest.mark.parametrize("pooled", [ZERO, [math.nan] + E0[1:], E0[:-1]])
def test_an_invalid_vector_is_refused_before_any_write(
    world: World, pooled: list[float]
) -> None:
    pair = Pair(projection=Stub(lambda text: pooled))
    recording = Recording(world.store, world.gate)
    fact = world.fact("A fact.")
    index = world.index(pair, store=recording)
    assert index.project(state(fact, "A fact.")) == ProjectionFailed("vector_invalid")
    assert (recording.reads, recording.writes) == (1, 0)


@pytest.mark.postgres
def test_the_formatter_sends_float32_text_and_refuses_what_cannot_be_stored() -> None:
    edge = [0.0, -0.0, 1e-45, f32(3.4e38), 1.1754943508222875e-38, 0.1] + E0[6:]
    assert vector_text(edge) == literal([f32(x) for x in edge])
    assert vector_text(edge).startswith(
        "[0.0,-0.0,1.401298464324817e-45,3.3999999521443642e+38,"
        "1.1754943508222875e-38,0.10000000149011612,0.0,"
    )
    for top in (FLOAT32_MAX, -FLOAT32_MAX):  # both exact endpoints are stored
        assert vector_text([top] + E0[1:]).startswith(f"[{top!r},")
    above = math.nextafter(FLOAT32_MAX, math.inf)
    for bad in (
        [math.inf] + E0[1:],
        [math.nan] + E0[1:],
        [above] + E0[1:],
        [-above] + E0[1:],
        [10**400] + E0[1:],
        [True] + E0[1:],
        ZERO,
    ):
        with pytest.raises(PostgresIndexError, match="vector_invalid") as refused:
            vector_text(bad)
        assert refused.value.__context__ is None
    with pytest.raises(PostgresIndexError):
        vector_text(NEAR, unit=True)
    assert vector_text(quantize_unit(NEAR, DIM), unit=True)


# --- Ruling 8: repair (design note 2b, decision 3) -----------------------------


def test_staged_rebuild_replaces_work_before_clear_and_drains_in_order(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    pair = Pair()
    index = world.index(pair)
    facts = {
        number: world.fact(f"rebuild sample {number}", number=number)
        for number in (5, 1, 4, 2, 3)
    }
    later = canonical_timestamp(NOW + timedelta(minutes=1))
    world.admin(
        "UPDATE facts SET recorded_at = ? WHERE fact_id = ?", later, str(facts[1])
    )
    world.admin(
        "INSERT INTO projection_outbox "
        "(work_id, kind, fact_id, mutation_id, created_at, attempts) "
        "VALUES (?, 'fact-ingested', ?, ?, ?, 2)",
        str(uuid4()),
        str(facts[5]),
        str(uuid4()),
        AT,
    )
    stale = world.fact("stale projection")
    assert index.project(state(stale, "stale projection")) == FactProjected()
    world.admin("DELETE FROM facts WHERE fact_id = ?", str(stale))
    calls = pair.projection.calls
    order = (2, 3, 4, 5, 1)
    expected = [
        (str(facts[number]), "fact-rebuild", None, later if number == 1 else AT, 0)
        for number in order
    ]
    clear = index.clear
    project = index.project
    observed: list[tuple[Any, ...]] = []
    projected: list[UUID] = []

    def clear_after_staging(partitions: tuple[str, ...] | None) -> None:
        assert partitions is None
        assert not world.gate.locked()
        # The admin connection can see the entire replacement before clear.
        observed.extend(
            world.admin(
                "SELECT fact_id, kind, mutation_id, created_at, attempts "
                "FROM projection_outbox ORDER BY sequence"
            )
        )
        clear(partitions)

    def record_project(state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        projected.append(state.fact_id)
        return project(state)

    monkeypatch.setattr(index, "clear", clear_after_staging)
    monkeypatch.setattr(index, "project", record_project)
    recording = Recording(world.store, world.gate)
    tx = world.transactions(recording)
    assert stage_rebuild(tx.store, tx, index, uuid_factory=uuid4) == (1, 5)
    assert observed == expected
    assert pair.projection.calls == calls
    assert projected == []
    assert world.held(stale) == ((), ())
    assert all(world.held(fact) == ((), ()) for fact in facts.values())
    # Pin the plans against the actual producer SQL on a small fixture.
    # Suppress sequential scans so the index access paths can be checked
    # without a volume-dependent cost comparison.
    ((scan, bind),) = recording.bound
    work_id = world.admin(
        "SELECT work_id FROM projection_outbox ORDER BY sequence LIMIT 1"
    )[0][0]
    assert deliver_projection_outbox(tx, index, clock=lambda: NOW, limit=2) == (
        DeliveryReport(delivered=2, failed=0, remaining=3)
    )
    (fetch,) = [
        sql for _, sql, _ in recording.sent if sql.startswith("SELECT p.sequence")
    ]
    confirms = [
        sql
        for _, sql, _ in recording.sent
        if sql.startswith("DELETE FROM projection_outbox WHERE")
    ]
    assert len(confirms) == 2
    plans: tuple[tuple[str, tuple[object, ...], str], ...] = (
        (scan, bind, "ix_facts_recorded_fact"),
        (fetch, (0, 2), "projection_outbox_pkey"),
        (confirms[0], (work_id, 0), "projection_outbox_work_id_key"),
    )
    world.admin("SET enable_seqscan = off")
    try:
        for sql, parameters, expected_index in plans:
            plan = "\n".join(
                row[0] for row in world.admin("EXPLAIN " + sql, *parameters)
            )
            assert expected_index in plan, plan
            assert "Sort Key" not in plan, plan
    finally:
        world.admin("RESET enable_seqscan")
    assert deliver_projection_outbox(tx, index, clock=lambda: NOW, limit=2) == (
        DeliveryReport(delivered=2, failed=0, remaining=1)
    )
    assert deliver_projection_outbox(tx, index, clock=lambda: NOW, limit=2) == (
        DeliveryReport(delivered=1, failed=0, remaining=0)
    )
    assert projected == [facts[number] for number in order]
    assert set(index.coverage_audit(key()).present) == {
        str(fact) for fact in facts.values()
    }


def test_a_failed_rebuild_enqueue_rolls_back_before_clear(world: World) -> None:
    pair = Pair()
    index = world.index(pair)
    first = world.fact("previously indexed")
    second = world.fact("pending indexing")
    assert index.project(state(first, "previously indexed")) == FactProjected()
    world.enqueue(second)
    rows = world.admin("SELECT * FROM projection_outbox")
    held = world.held(first)
    # The second INSERT violates the work-id uniqueness constraint, after
    # deleting the old work and inserting the first row in the same write.
    duplicate = uuid4()
    with pytest.raises(StoreConstraintViolation) as error:
        stage_rebuild(
            world.store, world.transactions(), index, uuid_factory=lambda: duplicate
        )
    assert error.value.name == "projection_outbox_work_id_key"
    assert world.admin("SELECT * FROM projection_outbox") == rows
    assert world.held(first) == held
    assert stage_rebuild(
        world.store, world.transactions(), index, uuid_factory=uuid4
    ) == (1, 2)
    assert deliver(world, index) == DeliveryReport(delivered=2, failed=0, remaining=0)
    assert world.held(first) == held


@pytest.mark.parametrize("persisted", [False, True], ids=["rolled_back", "persisted"])
def test_staged_rebuild_delivery_retries_after_a_lost_confirmation(
    world: World,
    persisted: bool,
) -> None:
    pair = Pair()
    index = world.index(pair)
    bodies = ("rebuild first", "rebuild second", "rebuild third")
    first, second, third = (world.fact(body) for body in bodies)
    assert stage_rebuild(
        world.store, world.transactions(), index, uuid_factory=uuid4
    ) == (0, 3)
    other_work = str(uuid4())
    world.admin(
        "INSERT INTO projection_outbox "
        "(work_id, kind, fact_id, mutation_id, created_at, attempts) "
        "VALUES (?, 'fact-ingested', ?, ?, ?, 2)",
        other_work,
        str(second),
        str(uuid4()),
        AT,
    )
    other = world.admin("SELECT * FROM projection_outbox WHERE work_id = ?", other_work)

    commits = 0

    def lose_second_confirmation(connection: StoreWriteConnection) -> None:
        nonlocal commits
        commits += 1
        # Fetch has one commit, then each fact's confirmation has its own.
        if commits == 3:
            if persisted:
                connection.commit()
            raise CommitAmbiguity
        connection.commit()

    transactions = CatalogueTransactions(
        world.store,
        writer_gate=world.gate,
        clock=lambda: NOW,
        uuid_factory=uuid4,
        commit=lose_second_confirmation,
    )
    with pytest.raises(CatalogueTransactionError) as error:
        deliver_projection_outbox(transactions, index, clock=lambda: NOW, limit=3)
    assert error.value.code == "commit_outcome_unknown"
    remaining = [third] if persisted else [second, third]
    assert world.outbox() == [(str(fact), 0, None) for fact in remaining] + [
        (str(second), 2, None)
    ]
    assert (
        world.admin("SELECT * FROM projection_outbox WHERE work_id = ?", other_work)
        == other
    )
    # The successful first confirmation committed independently. The
    # worker can resume normal delivery without another rebuild or clear.
    before = {fact: world.held(fact) for fact in (first, second)}
    assert all(row != ((), ()) for row in before.values())
    resumed = world.index()
    assert deliver(world, resumed) == DeliveryReport(
        delivered=len(remaining) + 1, failed=0, remaining=0
    )
    assert {fact: world.held(fact) for fact in before} == before
    assert index.coverage_audit(key()).present == {str(first), str(second), str(third)}


def test_staged_rebuild_retains_failed_and_unreadable_work(world: World) -> None:
    pair = Pair()
    pair.projection.fail = "refused body"
    index = world.index(pair)
    good = world.fact("readable body")
    refused = world.fact("refused body")
    corrupt = world.fact("unreadable scope", scope='[{"id":1,"kind":7}]')
    assert stage_rebuild(
        world.store, world.transactions(), index, uuid_factory=uuid4
    ) == (0, 3)
    assert deliver(world, index) == DeliveryReport(delivered=1, failed=1, remaining=2)
    assert world.outbox() == [
        (str(refused), 1, "embedding_unavailable"),
        (str(corrupt), 0, None),
    ]
    assert world.held(good) != ((), ())
    assert "unreadable scope" not in pair.projection.texts

    pair.projection.fail = None
    assert deliver(world, index) == DeliveryReport(delivered=1, failed=0, remaining=1)
    assert world.outbox() == [(str(corrupt), 0, None)]
    assert index.coverage_audit(key()).present == {str(good), str(refused)}


def test_a_missing_chunk_is_queued_re_embedded_restored_and_drained(
    world: World,
) -> None:
    pair = Pair()
    index = world.index(pair)
    body = TWO_UNITS
    fact, control = world.fact(body), world.fact("A whole control fact.")
    for each, text in ((fact, body), (control, "A whole control fact.")):
        assert index.project(state(each, text)) == FactProjected()
    whole = world.held(fact)
    world.admin("DELETE FROM fact_chunk WHERE fact_id = ? AND ordinal = 1", str(fact))
    assert index.coverage_audit(key()).defective == {str(fact)}
    # Over the cap nothing is queued, and search is not switched off.
    report = repair_index(world.transactions(), index, uuid_factory=uuid4, cap=0)
    assert (report.over_cap, report.enqueued, world.outbox()) == (True, 0, [])
    valid, _, grades = graded(index, "first clause")[key()]
    assert valid and fact in grades
    report = repair_index(world.transactions(), index, uuid_factory=uuid4, cap=None)
    assert (report.enqueued, world.outbox()) == (1, [(str(fact), 0, None)])
    calls = pair.projection.calls
    assert deliver(world, index).delivered == 1
    assert pair.projection.calls == calls + 2  # the provider was called
    assert (world.held(fact), world.outbox()) == (whole, [])
    audit = index.coverage_audit(key())
    assert audit.present == {str(fact), str(control)} and not audit.defective
    report = repair_index(world.transactions(), index, uuid_factory=uuid4, cap=None)
    assert report.targets == 0


@pytest.mark.parametrize(
    "defect", ["absent", "identity", "fingerprint", "slot_count", "moved_ordinal"]
)
def test_each_defect_is_queued_by_repair_and_nothing_else(
    world: World, defect: str
) -> None:
    index = world.index()
    fact, control = world.fact(TWO_UNITS), world.fact("Whole fact.")
    for each, text in ((fact, TWO_UNITS), (control, "Whole fact.")):
        assert index.project(state(each, text)) == FactProjected()
    if defect == "absent":
        world.admin("DELETE FROM fact_chunk WHERE fact_id = ?", str(fact))
        world.admin("DELETE FROM fact_state WHERE fact_id = ?", str(fact))
    else:
        world.admin(BROKEN[defect], str(fact))
    audit = index.coverage_audit(key())
    assert str(control) in audit.present and str(control) not in audit.defective
    repair_index(world.transactions(), index, uuid_factory=uuid4, cap=None)
    assert world.outbox() == [(str(fact), 0, None)]


def test_another_identity_is_not_scored_and_is_repaired(world: World) -> None:
    test_index = world.index()
    production = world.index(Pair(), space=EMBEDDING_SPACE)
    assert test_index.identity != production.identity
    ours, theirs = world.fact("harbour lights"), world.fact("harbour walls")
    assert test_index.project(state(theirs, "harbour walls")) == FactProjected()
    assert production.project(state(ours, "harbour lights")) == FactProjected()
    assert graded(production, "harbour") == {key(): (True, 1, [ours])}
    assert production.search("harbour", 10, (key(),), **_CURRENT) == (ours,)
    assert graded(test_index, "harbour") == {key(): (True, 1, [theirs])}
    audit = production.coverage_audit(key())
    assert audit.present == {str(ours), str(theirs)}
    assert audit.defective == {str(theirs)}
    repair_index(world.transactions(), production, uuid_factory=uuid4, cap=None)
    assert world.outbox() == [(str(theirs), 0, None)]


# --- Search (plan decisions 5 and 12; design note 2b, decision 5) -------------


def _fixed(world: World) -> PostgresIndex:
    return world.index(Pair(query=Stub(lambda text: E0)))


@pytest.fixture
def recall_actor(world: World) -> Actor:
    actor = Actor(uuid4(), uuid4())
    principal, credential = str(actor.principal_id), str(actor.credential_id)
    world.admin("INSERT INTO realms (realm_id, created_at) VALUES (?, ?)", REALM, AT)
    world.admin(
        "INSERT INTO audit_heads (chain_kind, chain_identity, last_sequence, last_hash) "
        "VALUES ('realm', ?, 0, ?)",
        REALM,
        bytes(32),
    )
    world.admin(
        "INSERT INTO principals (principal_id, kind, label, created_at) "
        "VALUES (?, 'workload', 'recall-reader', ?)",
        principal,
        AT,
    )
    world.admin(
        "INSERT INTO credentials (credential_id, principal_id, verifier, created_at) "
        "VALUES (?, ?, ?, ?)",
        credential,
        principal,
        bytes(32),
        AT,
    )
    world.admin(
        "INSERT INTO grants (grant_id, principal_id, realm_id, scope_segments, "
        "operations, read_clearance, write_classifications, created_at) "
        "VALUES (?, ?, ?, '[]', '[\"retrieve\"]', 'internal', '[]', ?)",
        str(uuid4()),
        principal,
        REALM,
        AT,
    )
    return actor


@pytest.mark.parametrize("failure", [None, "chunk", "pooled"])
def test_recall_unions_bound_pooled_hits_with_unchanged_grades(
    world: World, recall_actor: Actor, failure: str | None
) -> None:
    recording = Recording(world.store, world.gate)
    embedding = Pair(query=Stub(lambda text: E0))
    index = world.index(embedding, store=recording)
    query = "orbital"
    graded_body, pooled_body, stale_body = "satellite", "téléscope", "antenna"
    good, pooled, stale = (
        world.fact(body) for body in (graded_body, pooled_body, stale_body)
    )
    lexical = world.fact(query)
    # ``good`` is both graded and a pooled hit, as a delivered fact usually is.
    world.rows(index, good, graded_body, NEAR, pooled=NEAR)
    world.rows(index, pooled, pooled_body, ZERO, pooled=NEAR)
    world.rows(
        index,
        stale,
        stale_body,
        ZERO,
        pooled=E0,
        fingerprint=local_body_fingerprint(pooled_body),
    )

    if failure is None:
        # The stale hit scores highest in the pool but is excluded.
        evidence = index.search_with_evidence(query, 1, (key(),), everyone())
        assert (recording.reads, len(recording.bound), embedding.query.calls) == (
            1,
            2,
            1,
        )
        # Both are pooled hits with one score: the tie goes to the identifier.
        assert evidence.candidate_ids == tuple(sorted((pooled, good), key=str))
        assert evidence.partitions == (
            PartitionGrades(
                key(),
                True,
                1,
                (FactGrade(good, key(), local_body_fingerprint(graded_body), 0.8),),
            ),
        )
        # The bound pooled hits carry their pooled grades, in candidate
        # order; the stale one carries none.
        fingerprints = {
            good: local_body_fingerprint(graded_body),
            pooled: local_body_fingerprint(pooled_body),
        }
        assert evidence.pooled == tuple(
            FactGrade(fact, key(), fingerprints[fact], 0.8)
            for fact in evidence.candidate_ids
        )
    else:
        recording.fail = "SELECT s.fact_id, md5(f.scope_segments), s.fingerprint, " + (
            "CASE WHEN s.identity = ? THEN " if failure == "chunk" else "(2 - CASE WHEN"
        )

    # The scoring runs on the disclosure read's connection, so
    # the recall's own store is the recording one.
    memory = CairnMemory(
        cast(Any, recording),
        world.transactions(recording),
        lambda: NOW,
        uuid4,
        SecretScreen(),
        semantic_evidence=index,
    )
    recording.reads, recording.bound = 0, []
    recalled = memory.recall(
        recall_actor,
        Recall(Scope(REALM, ()), query, relevant_only=True),
        correlation_id=uuid4(),
    )
    assert isinstance(recalled, RecallResult)
    scores = {hit.fact.fact_id: hit.relevance_score for hit in recalled.hits}
    if failure is None:
        assert recalled.policy == recall_pipeline.policy(
            (recall_pipeline.BODY_WORDS, recall_pipeline.BODY_VECTORS),
            words_count=False,
            lookup_tier=False,
            relevant_only=True,
            degraded=False,
            convex=True,
        )
        assert not recalled.semantic_degraded
        # fused/v2, words 3 to vectors 2: lexical is best in body words
        # only (3/5); good and pooled share the best pooled grade, the only
        # one, so each scores in full on vectors only (2/5).
        assert scores == {lexical: 0.6, good: 0.4, pooled: 0.4}
    else:
        assert recalled.semantic_degraded
        assert set(scores) == {lexical}
        # Read A, the disclosure read the failed statement ended, and the
        # fresh disclosure read that answered lexically.
        assert recording.reads == 3
        scoring = [
            sql
            for sql, _ in recording.bound
            if sql.startswith("SELECT s.fact_id, md5(f.scope_segments)")
        ]
        assert len(scoring) == (1 if failure == "chunk" else 2)
        if failure == "pooled":
            with pytest.raises(SemanticEvidenceError) as raised:
                index.search_with_evidence(query, 1, (key(),), everyone())
            assert str(raised.value) == "semantic_evidence_invalid"
            assert raised.value.__cause__ is raised.value.__context__ is None


@pytest.mark.parametrize("stale_first", [False, True])
def test_recall_restricted_pooled_hits_cannot_use_visible_slots(
    world: World, recall_actor: Actor, stale_first: bool
) -> None:
    index = _fixed(world)
    for position in range(256):
        body = "antenna"
        fact = world.fact(body, classification="restricted")
        fingerprint = (
            local_body_fingerprint("another body")
            if stale_first and position == 0
            else None
        )
        world.rows(index, fact, body, ZERO, pooled=E0, fingerprint=fingerprint)
    visible = world.fact("téléscope")
    world.rows(index, visible, "téléscope", ZERO, pooled=NEAR)

    memory = CairnMemory(
        world.store,
        world.transactions(),
        lambda: NOW,
        uuid4,
        SecretScreen(),
        semantic_evidence=index,
    )
    result = memory.recall(
        recall_actor,
        Recall(Scope(REALM, ()), "orbital", relevant_only=True),
        correlation_id=uuid4(),
    )
    assert isinstance(result, RecallResult) and not result.semantic_degraded
    # fused/v2: the visible fact holds the only admitted pooled grade, so it
    # is best on vectors, the one list that scores here.
    assert [
        (hit.fact.fact_id, hit.relevance_score * 1_000_000) for hit in result.hits
    ] == [(visible, 1_000_000)]


@contextmanager
def _scoring_all(world: World, index: PostgresIndex) -> Iterator[list[int]]:
    """The index scoring every fact in scope: each scoring statement is sent
    without its clearance, trust and time conditions, by the superuser. What
    a caller then sees is decided by the authority's admission alone. Yields
    each statement's row count."""
    graded, counted = index._graded, []

    class Whole:
        def execute(self, sql: str, parameters: tuple[Any, ...]) -> Any:
            whole, cut, _ = sql.partition(" AND f.classification IN ")
            assert cut
            rows = world.admin(whole, *parameters[: whole.count("?")])
            counted.append(len(rows))
            return SimpleNamespace(fetchall=lambda: rows)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            index, "_graded", lambda _, *rest: graded(cast(Any, Whole()), *rest)
        )
        yield counted


_EXCLUSIONS = ["clearance", "trust", "future", "expired", "invalidated", "recorded"]


def _excluded(world: World, body: str, exclusion: str) -> UUID:
    """A fact of the root partition that ``recall_actor`` may not use at
    ``NOW`` under the trust filter ``{validated}``: above its clearance, of
    another trust class, valid only from a month later, valid only until
    ``NOW``, invalidated at ``NOW``, or recorded a month later."""
    world.numbered += 1
    fact = UUID(int=world.numbered << 64, version=4)
    later = "2026-12-30T12:00:00.000000Z"
    world.admin(
        "INSERT INTO facts (fact_id, realm_id, scope_segments, body, trust, "
        "classification, assertion_id, valid_from, valid_to, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        str(fact), REALM, ROOT, body.encode(),
        "candidate" if exclusion == "trust" else "validated",
        "restricted" if exclusion == "clearance" else "internal",
        str(uuid4()),
        later if exclusion == "future" else None,
        AT if exclusion == "expired" else None,
        later if exclusion == "recorded" else AT,
    )  # fmt: skip
    if exclusion == "invalidated":
        world.admin(
            "INSERT INTO fact_invalidations (fact_id, invalidated_at, "
            "principal_id, superseded_by, reason) VALUES (?, ?, ?, NULL, ?)",
            str(fact), AT, str(uuid4()), b"withdrawn",
        )  # fmt: skip
    return fact


def _disclosed(world: World, since: int, facts: list[UUID]) -> list[Any]:
    """Each audit event after ``since``, as its action, outcome and the
    identities of ``facts`` it names."""
    return [
        (action, outcome, sorted(str(f) for f in facts if str(f).encode() in event))
        for action, outcome, event in world.admin(
            "SELECT action_code, outcome, canonical_event FROM audit_events "
            "WHERE sequence > ? ORDER BY chain_kind, chain_identity, sequence",
            since,
        )
    ]


@pytest.mark.parametrize("crowd", [GRADE_LIMIT, 600])
@pytest.mark.parametrize("exclusion", _EXCLUSIONS)
def test_excluded_grades_cannot_displace_a_readable_grade_from_a_saturated_pool(
    world: World, recall_actor: Actor, exclusion: str, crowd: int
) -> None:
    """Admission before the cut: ``crowd`` excluded facts outscore a readable fact whose
    only signal is its chunk grade. Recall, recall-page and suggest answer,
    and audit, exactly as they do without the excluded facts: there is no
    count of them at which a readable grade is dropped."""
    index = _fixed(world)
    readable = world.fact("téléscope")
    world.rows(index, readable, "téléscope", NEAR, pooled=ZERO)
    memory = CairnMemory(
        world.store,
        world.transactions(),
        lambda: NOW,
        uuid4,
        SecretScreen(),
        semantic_evidence=index,
    )
    scope, query, trust = Scope(REALM, ()), "orbital", frozenset({TrustClass.VALIDATED})
    cid = UUID(int=537, version=4)
    excluded: list[UUID] = []

    def answers() -> tuple[list[Any], list[Any]]:
        (since,) = world.admin("SELECT coalesce(max(sequence), 0) FROM audit_events")[0]
        found: list[Any] = []
        for relevant_only in (True, False):
            found.append(
                memory.recall(
                    recall_actor,
                    Recall(
                        scope, query, trust_filters=trust, relevant_only=relevant_only
                    ),
                    correlation_id=cid,
                )
            )
            found.append(
                CairnMemoryPages(memory, SnapshotStore()).recall_page(
                    recall_actor,
                    RecallPage(
                        scope, query, relevant_only=relevant_only, trust_filters=trust
                    ),
                    correlation_id=cid,
                )
            )
        if exclusion != "trust":  # suggest takes no trust filter
            found.append(
                suggest(memory, recall_actor, Suggest(scope, query), correlation_id=cid)
            )
        # The recall counters, where a displaced grade would show as a
        # number: a budget too small for any hit, and a hit cap.
        for relevant_only in (True, False):
            for budget, cap in ((1, None), (16384, 256)):
                found.append(
                    memory.recall(
                        recall_actor,
                        Recall(
                            scope,
                            query,
                            budget=budget,
                            trust_filters=trust,
                            relevant_only=relevant_only,
                            max_hit_bytes=cap,
                        ),
                        correlation_id=cid,
                    )
                )
        return found, _disclosed(world, since, [readable, *excluded])

    alone, audited = answers()
    assert [type(found).__name__ for found in alone] == [
        "RecallResult",
        "RecallPageResult",
        "RecallResult",
        "RecallPageResult",
    ] + ([] if exclusion == "trust" else ["SuggestionResult"]) + ["RecallResult"] * 4
    assert [len(found.hits) for found in alone[:4]] == [1, 1, 1, 1]
    # The skipped readable fact shows the score it has when returned.
    skipped = [found.hits[0].relevance_score for found in (alone[-3], alone[-1])]
    assert [(len(found.hits), found.omitted) for found in alone[-4:]] == [
        (0, RecallOmitted(1, 1, False, best_skipped_score=skipped[0])),
        (1, RecallOmitted()),
        (0, RecallOmitted(1, 1, False, best_skipped_score=skipped[1])),
        (1, RecallOmitted()),
    ]
    if exclusion != "trust":
        assert [s.match_basis for s in alone[4].items] == ["retrieval_candidate"]
    first = alone[0]
    assert isinstance(first, RecallResult) and not first.semantic_degraded
    # fused/v2: "orbital" is a content token no body shares, and the
    # readable fact has no pooled grade (a zero pooled vector), so its
    # chunk grade makes it a member, eligible, and scores nothing.
    assert [(h.fact.fact_id, h.relevance_score) for h in first.hits] == [
        (readable, 0.0)
    ]
    # The two recalls with a budget of one byte disclose nothing.
    assert [ids for *_, ids in audited].count([]) == 2
    assert all(ids in ([str(readable)], []) for *_, ids in audited)
    for _ in range(crowd):
        fact = _excluded(world, "antenna", exclusion)
        world.rows(index, fact, "antenna", E0, pooled=ZERO)
        excluded.append(fact)
    # The excluded facts are graded, and outscore the readable one, when
    # nothing is excluded; the request's admitted set leaves it alone, even
    # when the statements score them.
    with _scoring_all(world, index):
        unfiltered = index.search_with_evidence(query, 256, (key(),), everyone())
        assert unfiltered.partitions[0].eligible_count == crowd + 1
        assert readable not in {g.fact_id for g in unfiltered.partitions[0].grades}
        admitted_alone = answers()
    for crowded, crowded_audit in (admitted_alone, answers()):
        assert crowded == alone
        assert repr(crowded) == repr(alone)
        assert crowded_audit == audited


def _asserted(world: World, fact: UUID, author: UUID) -> None:
    """The assertion ``fact`` came from, by ``author``."""
    world.admin(
        "INSERT INTO assertions (assertion_id, realm_id, scope_segments, "
        "classification, source_type, principal_id, recorded_at) "
        "SELECT assertion_id, realm_id, scope_segments, classification, "
        "'agent-claim', ?, recorded_at FROM facts WHERE fact_id = ?",
        str(author), str(fact),
    )  # fmt: skip


def test_another_authors_grades_cannot_displace_a_listed_authors_fact(
    world: World, recall_actor: Actor
) -> None:
    """The author filter comes before the vector cut: more than
    ``GRADE_LIMIT`` better graded facts of another author hide the wanted
    fact without it, and change nothing at all with it."""
    index = _fixed(world)
    wanted, author, other = world.fact("téléscope"), uuid4(), uuid4()
    _asserted(world, wanted, author)
    world.rows(index, wanted, "téléscope", NEAR, pooled=ZERO)
    memory = CairnMemory(
        world.store,
        world.transactions(),
        lambda: NOW,
        uuid4,
        SecretScreen(),
        semantic_evidence=index,
    )
    scope, query, cid = Scope(REALM, ()), "orbital", uuid4()

    def answers(*authors: UUID) -> tuple[RecallResult, RecallPageResult]:
        listed = frozenset(authors)
        found = memory.recall(
            recall_actor,
            Recall(scope, query, source_principals=listed),
            correlation_id=cid,
        )
        page = CairnMemoryPages(memory, SnapshotStore()).recall_page(
            recall_actor,
            RecallPage(scope, query, source_principals=listed),
            correlation_id=cid,
        )
        assert isinstance(found, RecallResult) and not found.semantic_degraded
        assert isinstance(page, RecallPageResult) and not page.semantic_degraded
        return found, page

    alone = answers(author)
    assert [h.fact.fact_id for h in alone[0].hits] == [wanted]
    assert [h.memory.fact.fact_id for h in alone[1].hits] == [wanted]
    for _ in range(GRADE_LIMIT + 44):
        fact = world.fact("antenna")
        _asserted(world, fact, other)
        world.rows(index, fact, "antenna", E0, pooled=ZERO)
    whole = memory.recall(
        recall_actor, Recall(scope, query, budget=1 << 20), correlation_id=cid
    )
    assert isinstance(whole, RecallResult)
    assert len(whole.hits) + whole.omitted.not_returned == GRADE_LIMIT
    assert wanted not in {h.fact.fact_id for h in whole.hits}
    assert answers(author) == alone


@pytest.mark.parametrize("crowd", [GRADE_LIMIT, 600])
@pytest.mark.parametrize("exclusion", _EXCLUSIONS)
def test_excluded_pooled_grades_and_words_move_no_visible_score_or_order(
    world: World, recall_actor: Actor, exclusion: str, crowd: int
) -> None:
    """fused/v2's pooled list and BM25 statistics over admitted facts only:
    ``crowd`` excluded facts with a better pooled grade and a stronger word
    match than every readable fact leave recall, recall-page, suggest, their
    counters and the audit exactly as they are without them."""
    index = _fixed(world)
    readable = []
    # Different word scores (two words, then each alone, whose weights
    # differ once the population's document frequencies differ), so that
    # contaminated BM25 statistics would show after normalisation.
    for body, cosine in (
        ("orbital satellite", 0.6),
        ("orbital note", 0.4),
        ("satellite note", 0.2),
    ):
        fact = world.fact(body)
        world.rows(index, fact, body, NEAR, pooled=_unit(cosine))
        readable.append(fact)
    memory = CairnMemory(
        world.store, world.transactions(), lambda: NOW, uuid4, SecretScreen(),
        semantic_evidence=index,
    )  # fmt: skip
    scope, query = Scope(REALM, ()), "orbital satellite"
    trust = frozenset({TrustClass.VALIDATED})
    cid = UUID(int=538, version=4)
    excluded: list[UUID] = []

    def answers() -> tuple[str, list[Any]]:
        (since,) = world.admin("SELECT coalesce(max(sequence), 0) FROM audit_events")[0]
        found: list[Any] = []
        for relevant_only in (True, False):
            for budget in (16384, 1):
                found.append(
                    memory.recall(
                        recall_actor,
                        Recall(
                            scope, query, budget=budget, trust_filters=trust,
                            relevant_only=relevant_only,
                        ),
                        correlation_id=cid,
                    )
                )  # fmt: skip
            found.append(
                CairnMemoryPages(memory, SnapshotStore()).recall_page(
                    recall_actor,
                    RecallPage(
                        scope, query, relevant_only=relevant_only, trust_filters=trust
                    ),
                    correlation_id=cid,
                )
            )
        if exclusion != "trust":  # suggest takes no trust filter
            found.append(
                suggest(memory, recall_actor, Suggest(scope, query), correlation_id=cid)
            )
        return repr(found), _disclosed(world, since, [*readable, *excluded])

    alone, audited = answers()
    first = memory.recall(
        recall_actor, Recall(scope, query, trust_filters=trust), correlation_id=cid
    )
    assert isinstance(first, RecallResult) and not first.semantic_degraded
    assert first.policy.startswith("fused/v2: ")
    # Three pooled grades, so the scores show the pooled list's floor; the
    # fact holding both words and the best pooled grade leads.
    assert {h.fact.fact_id for h in first.hits} == set(readable)
    assert first.hits[0].fact.fact_id == readable[0]
    for _ in range(crowd):
        fact = _excluded(world, "orbital orbital orbital", exclusion)
        world.rows(index, fact, "orbital orbital orbital", E0, pooled=E0)
        excluded.append(fact)
    # Unfiltered, the excluded facts take every pooled place, and admission
    # still leaves them out when the statements score them.
    with _scoring_all(world, index):
        unfiltered = index.search_with_evidence(query, 256, (key(),), everyone())
        assert {g.fact_id for g in unfiltered.pooled} <= set(excluded)
        admitted_alone = answers()
    for crowded, crowded_audit in (admitted_alone, answers()):
        assert crowded == alone
        assert crowded_audit == audited


def _described_with_rows(
    world: World,
    index: PostgresIndex,
    fact: UUID,
    subject: str,
    questions: tuple[str, ...],
    vector: list[float],
    identifiers: tuple[str, ...] = (),
) -> None:
    """An author descriptor written past the authority, and one question
    row per question, each ``vector``, under the index's question recipe."""
    world.admin(
        "INSERT INTO fact_descriptors (fact_id, descriptor, recorded_at) "
        "VALUES (?, ?, ?)",
        str(fact), canonical_bytes(document(subject, questions, identifiers)), AT,
    )  # fmt: skip
    stamp = question_fingerprint(
        index.question_representation_sha256, "author", questions
    )
    for ordinal in range(len(questions)):
        world.admin(
            "INSERT INTO fact_question (fact_id, source, ordinal, space, identity, "
            "fingerprint, embedding) VALUES (?, 'author', ?, ?, ?, ?, ?::vector)",
            str(fact), ordinal, index.space, index.question_identity, stamp,
            literal(vector),
        )  # fmt: skip


def _derived_row(
    world: World,
    fact: UUID,
    recipe: str,
    subject: str,
    questions: tuple[str, ...],
    identifiers: tuple[str, ...] = (),
) -> None:
    """A derived descriptor written past the authority, as the operator
    pass will write it."""
    world.admin(
        "INSERT INTO fact_derived_descriptors (fact_id, recipe, principal_id, "
        "descriptor, recorded_at) VALUES (?, ?, ?, ?, ?)",
        str(fact), recipe, str(uuid4()),
        canonical_bytes(document(subject, questions, identifiers or None)), AT,
    )  # fmt: skip


class _WatchedRead:
    """The disclosure connection as ``_search_keys`` uses it, recording each
    descriptor statement's bound values and the fact ids of the rows the
    database returned, before any filter in the process."""

    def __init__(self, inner: Any, bound: list[str], fetched: list[str]) -> None:
        self.inner, self.bound, self.fetched = inner, bound, fetched
        self.tables: set[str] = set()

    def execute(self, sql: str, parameters: Any = ()) -> Any:
        cursor = self.inner.execute(sql, parameters)
        if "_descriptors" not in sql:
            return cursor
        self.tables.update(
            t
            for t in ("fact_descriptors", "fact_derived_descriptors")
            if f" {t} " in sql
        )
        self.bound.extend(str(value) for value in parameters)
        rows = cursor.fetchall()
        self.fetched.extend(str(row[0]) for row in rows)
        return SimpleNamespace(fetchall=lambda: rows)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


_DESCRIPTOR_EXCLUSIONS = [*_EXCLUSIONS, "scope", "realm"]


@pytest.mark.parametrize("crowd", [GRADE_LIMIT, 600])
@pytest.mark.parametrize("exclusion", _DESCRIPTOR_EXCLUSIONS)
def test_excluded_descriptors_and_question_grades_move_no_visible_score_or_order(
    world: World, recall_actor: Actor, exclusion: str, crowd: int
) -> None:
    """Descriptors on the read side, over admitted facts only: ``crowd``
    excluded facts whose descriptor words and identifiers beat every
    readable fact's, and whose question and statement rows are nearer the
    query, leave
    recall, recall-page, suggest, their counters and the audit exactly as
    they are without them. Descriptors are read for the allowed set alone,
    so the joined words statistics cannot see an excluded fact; question
    rows are not read by ranking at all. Besides the six admission
    exclusions, a fact of another scope (outside the caller's chain) and
    one of another realm."""
    index = world.index(Pair(query=Stub(lambda text: E0)), question_vectors=True)
    readable = []
    # Bodies share no query word; descriptor words differ, so contaminated
    # BM25 statistics would show after normalisation.
    for body, subject, cosine in (
        ("first plain body", "orbital satellite", 0.6),
        ("second plain body", "orbital note", 0.4),
        ("third plain body", "satellite note", 0.2),
    ):
        fact = world.fact(body)
        world.rows(index, fact, body, NEAR, pooled=ZERO)
        _described_with_rows(
            world, index, fact, subject, (f"Which {subject} is meant here?",),
            _unit(cosine),
        )  # fmt: skip
        readable.append(fact)
    _derived_row(
        world, readable[2], "descriptors/v1", "satellite note", ("Which note?",)
    )
    memory = CairnMemory(
        world.store, world.transactions(), lambda: NOW, uuid4, SecretScreen(),
        semantic_evidence=index,
    )  # fmt: skip
    scope, trust = Scope(REALM, ()), frozenset({TrustClass.VALIDATED})
    cid = UUID(int=539, version=4)
    excluded: list[UUID] = []

    def answers() -> tuple[str, list[Any]]:
        (since,) = world.admin("SELECT coalesce(max(sequence), 0) FROM audit_events")[0]
        found: list[Any] = []
        for query in ("orbital satellite", "orbital-7"):
            for relevant_only in (True, False):
                for budget in (16384, 1):
                    found.append(
                        memory.recall(
                            recall_actor,
                            Recall(
                                scope, query, budget=budget, trust_filters=trust,
                                relevant_only=relevant_only,
                            ),
                            correlation_id=cid,
                        )
                    )  # fmt: skip
                found.append(
                    CairnMemoryPages(memory, SnapshotStore()).recall_page(
                        recall_actor,
                        RecallPage(
                            scope, query, relevant_only=relevant_only,
                            trust_filters=trust,
                        ),
                        correlation_id=cid,
                    )
                )  # fmt: skip
            if exclusion != "trust":  # suggest takes no trust filter
                found.append(
                    suggest(
                        memory, recall_actor, Suggest(scope, query), correlation_id=cid
                    )
                )
        return repr(found), _disclosed(world, since, [*readable, *excluded])

    alone, audited = answers()
    first = memory.recall(
        recall_actor,
        Recall(scope, "orbital satellite", trust_filters=trust),
        correlation_id=cid,
    )
    assert isinstance(first, RecallResult) and not first.semantic_degraded
    # Descriptors order the readable facts: no body shares a query word and
    # no pooled grade scores.
    assert "over body and descriptors" in first.policy
    assert {h.fact.fact_id for h in first.hits} == set(readable)
    assert first.hits[0].fact.fact_id == readable[0]
    assert first.hits[0].relevance_score > first.hits[1].relevance_score
    for _ in range(crowd):
        if exclusion == "scope":
            fact = world.fact("plain", SIBLING)
        elif exclusion == "realm":
            fact = world.fact("plain", realm=OTHER_REALM)
        else:
            fact = _excluded(world, "plain", exclusion)
        world.rows(index, fact, "plain", E0, pooled=E0)
        _described_with_rows(
            world, index, fact, "orbital orbital satellite",
            ("Which orbital satellite orbital is meant?",), E0, ("orbital-7",),
        )  # fmt: skip
        _derived_row(
            world, fact, "descriptors/v1", "orbital satellite orbital",
            ("Where is the orbital satellite?",), ("orbital-7",),
        )  # fmt: skip
        world.admin(
            "INSERT INTO fact_question (fact_id, source, ordinal, space, identity, "
            "fingerprint, embedding) VALUES (?, 'statements/v1', 0, ?, ?, ?, ?::vector)",
            str(fact), index.space, index.question_identity, "f" * 64, literal(E0),
        )  # fmt: skip
        excluded.append(fact)
    crowded, crowded_audit = answers()
    assert crowded == alone
    assert crowded_audit == audited
    # Ranking is a function of the allowed set, so the answers above would
    # hide an excluded descriptor that reached the process; so the read
    # itself is watched at the connection: what each descriptor statement
    # (author and derived) binds, and the fact of every row the database
    # returns, before any check in the process.
    allowed_sets: list[frozenset[UUID]] = []
    watched: list[_WatchedRead] = []
    values: list[str] = []
    fetched: list[str] = []
    real_keys = memory_module._search_keys

    def keys(connection: Any, allowed: frozenset[UUID], namespace: str) -> Any:
        allowed_sets.append(allowed)
        watched.append(_WatchedRead(connection, values, fetched))
        return real_keys(watched[-1], allowed, namespace)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(memory_module, "_search_keys", keys)
        memory.recall(
            recall_actor,
            Recall(scope, "orbital satellite", trust_filters=trust),
            correlation_id=cid,
        )
    readable_ids = {str(f) for f in readable}
    assert allowed_sets and all(ids == set(readable) for ids in allowed_sets)
    assert all(
        w.tables == {"fact_descriptors", "fact_derived_descriptors"} for w in watched
    )
    assert set(values) == readable_ids | descriptor_rules.SEARCH_KEY_RECIPES
    # Every readable fact's author row and readable[2]'s derived row; no
    # row of an excluded fact, of either table.
    assert sorted(fetched) == sorted([*readable_ids, str(readable[2])])


def test_parsed_descriptors_are_cached_without_changing_any_answer(
    world: World, recall_actor: Actor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parsed-descriptor cache: author and derived rows answer the same
    cold, warm and under a bound that evicts every entry; a corrupt row is
    skipped cold and warm alike and never cached."""
    index = _fixed(world)
    facts = []
    for n, (body, _subject) in enumerate(
        (("first plain body", "orbital satellite"), ("second plain body", "orbital note"),
         ("third plain body", "satellite note"))
    ):  # fmt: skip
        fact = world.fact(body)
        world.rows(index, fact, body, NEAR, pooled=_unit(0.3 + n / 10))
        facts.append(fact)
    _described_with_rows(
        world, index, facts[0], "orbital satellite", ("Which orbital satellite?",),
        _unit(0.5), ("orbital-7",),
    )  # fmt: skip
    world.admin(
        "INSERT INTO fact_derived_descriptors (fact_id, recipe, principal_id, "
        "descriptor, recorded_at) VALUES (?, 'descriptors/v1', ?, ?, ?)",
        str(facts[1]), str(recall_actor.principal_id),
        canonical_bytes(document("orbital note", ("Where is the orbital note?",), None)),
        AT,
    )  # fmt: skip
    # Not canonical (a space after the colon): parse_stored refuses it.
    world.admin(
        "INSERT INTO fact_descriptors (fact_id, descriptor, recorded_at) "
        "VALUES (?, ?, ?)",
        str(facts[2]), b'{"subject": "satellite note"}', AT,
    )  # fmt: skip
    memory = CairnMemory(
        world.store, world.transactions(), lambda: NOW, uuid4, SecretScreen(),
        semantic_evidence=index,
    )  # fmt: skip
    cid = UUID(int=540, version=4)

    def answers() -> str:
        found = [
            memory.recall(
                recall_actor, Recall(Scope(REALM, ()), query), correlation_id=cid
            )
            for query in ("orbital satellite", "satellite note", "orbital-7")
        ]
        return repr(found)

    descriptor_cache._reset()
    cold = answers()
    assert len(descriptor_cache._cache) == 2  # the corrupt row is not cached
    warm = answers()
    monkeypatch.setattr(descriptor_cache, "_MAX_BYTES", 1)
    descriptor_cache._reset()
    evicting = answers()
    assert len(descriptor_cache._cache) == 0
    assert cold == warm == evicting
    # Unchanged by the cache: the same answers with it bypassed.
    monkeypatch.setattr(
        descriptor_cache, "parsed", lambda raw, namespace: parse_stored(raw)
    )
    assert answers() == cold
    first = memory.recall(
        recall_actor, Recall(Scope(REALM, ()), "satellite note"), correlation_id=cid
    )
    assert isinstance(first, RecallResult)
    # The corrupt row leaves its fact undescribed: no descriptor word.
    assert "over body and descriptors" in first.policy


class _FailingEvidence:
    """A semantic source that fails every request: recall degrades."""

    def search_with_evidence(
        self, query: str, limit: int, partition_keys: tuple[str, ...]
    ) -> SemanticEvidence:
        raise SemanticEvidenceError()


@pytest.mark.parametrize(
    "path", ["fused/v2", "no source", "degraded", "unstaged graded", "members only"]
)
def test_descriptors_are_read_and_rank_on_the_fused_v2_path_alone(
    world: World, recall_actor: Actor, path: str
) -> None:
    """A described store, author and derived rows, on each path: only
    fused/v2 reads descriptors; on every other path no descriptor statement
    runs and every answer (order, scores, lists, policy) equals the answer
    after the descriptor rows are deleted, that is the store as main ranks
    it. Fact 1's body shares nothing with any query; its descriptors would
    make it relevant, and first for the identifier lookup."""
    index = _fixed(world)
    facts = []
    for n, body in enumerate(
        ("an unrelated body", "orbital satellite notes", "the service host")
    ):
        fact = world.fact(body)
        world.rows(index, fact, body, NEAR, pooled=_unit(0.3 + n / 10))
        facts.append(fact)
    _described_with_rows(
        world, index, facts[0], "orbital satellite", ("Which orbital satellite?",),
        _unit(0.5), ("svc-7", "ISSUE 7"),
    )  # fmt: skip
    _derived_row(
        world, facts[0], "descriptors/v1", "satellite orbit", (), ("orbital-7",)
    )
    sources: dict[str, dict[str, Any]] = {
        "fused/v2": {"semantic_evidence": index},
        "no source": {},
        "degraded": {"semantic_evidence": _FailingEvidence()},
        "unstaged graded": {"semantic_evidence": _LegacyEvidence(index)},
        "members only": {"index": index},
    }
    memory = CairnMemory(
        world.store, world.transactions(), lambda: NOW, uuid4, SecretScreen(),
        **sources[path],
    )  # fmt: skip
    cid = UUID(int=541, version=4)
    calls: list[frozenset[UUID]] = []
    real_keys = memory_module._search_keys

    def keys(connection: Any, allowed: frozenset[UUID], namespace: str) -> Any:
        calls.append(allowed)
        return real_keys(connection, allowed, namespace)

    def answers() -> list[Any]:
        found: list[Any] = []
        for query in ("svc-7", "orbital satellite", "orbital-7", "#7"):
            for relevant_only in (True, False):
                found.append(
                    memory.recall(
                        recall_actor,
                        Recall(Scope(REALM, ()), query, relevant_only=relevant_only),
                        correlation_id=cid,
                    )
                )
        return found

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(memory_module, "_search_keys", keys)
        described = answers()
    assert all(isinstance(r, RecallResult) for r in described)
    world.admin("DELETE FROM fact_descriptors")
    world.admin("DELETE FROM fact_derived_descriptors")
    bare = answers()
    policies = {r.policy for r in described}
    if path == "fused/v2":
        assert calls and all(ids == set(facts) for ids in calls)
        assert repr(described) != repr(bare)
        assert any("descriptors" in p for p in policies)
        lookup = described[0]
        assert lookup.hits[0].fact.fact_id == facts[0]
    else:
        assert calls == []
        assert repr(described) == repr(bare)
        assert not any("descriptors" in p for p in policies)
        assert {p.split(":")[0] for p in policies} == {"fused/v1"}
        assert all(r.semantic_degraded is (path == "degraded") for r in described)


def test_a_source_repeating_another_adds_no_descriptor_text(
    world: World, recall_actor: Actor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A derived descriptor whose subject and questions equal the author's
    counts once: every answer equals the answer without the copy. One that
    differs does count, so the comparison can tell."""
    monkeypatch.setattr(
        descriptor_rules,
        "SEARCH_KEY_RECIPES",
        frozenset({"descriptors/v1", "descriptors/v2"}),
    )
    index = _fixed(world)
    facts = []
    for n, body in enumerate(("first plain body", "second plain body")):
        fact = world.fact(body)
        world.rows(index, fact, body, NEAR, pooled=_unit(0.3 + n / 10))
        facts.append(fact)
    for fact, subject in zip(facts, ("orbital satellite", "orbital note"), strict=True):
        _described_with_rows(
            world, index, fact, subject, (f"Which {subject}?",), _unit(0.5)
        )
    memory = CairnMemory(
        world.store, world.transactions(), lambda: NOW, uuid4, SecretScreen(),
        semantic_evidence=index,
    )  # fmt: skip
    cid = UUID(int=542, version=4)

    def answers() -> str:
        return repr([
            memory.recall(recall_actor, Recall(Scope(REALM, ()), q), correlation_id=cid)
            for q in ("orbital", "orbital satellite", "note")
        ])  # fmt: skip

    alone = answers()
    _derived_row(
        world, facts[0], "descriptors/v1", "orbital satellite",
        ("Which orbital satellite?",), ("orbital-9",),
    )  # fmt: skip
    assert answers() == alone
    _derived_row(
        world, facts[0], "descriptors/v2", "orbital orbital", ("Which orbital?",)
    )
    assert answers() != alone


def test_ranking_reads_derived_rows_of_known_recipes_only(
    world: World, recall_actor: Actor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row of a recipe this release does not know moves no answer, as the
    verifier refuses it; with known recipes alone, every answer equals the
    one that reading every recipe gives."""
    index = _fixed(world)
    facts = []
    for n, body in enumerate(("first plain body", "second plain body")):
        fact = world.fact(body)
        world.rows(index, fact, body, NEAR, pooled=_unit(0.3 + n / 10))
        facts.append(fact)
    memory = CairnMemory(
        world.store, world.transactions(), lambda: NOW, uuid4, SecretScreen(),
        semantic_evidence=index,
    )  # fmt: skip
    cid = UUID(int=543, version=4)

    def answers() -> str:
        return repr([
            memory.recall(recall_actor, Recall(Scope(REALM, ()), q), correlation_id=cid)
            for q in ("orbital", "orbital satellite", "orbital-7")
        ])  # fmt: skip

    every = frozenset({"descriptors/v1", "made-up/v9"})

    def reading_every_recipe() -> str:
        with monkeypatch.context() as patch:
            patch.setattr(descriptor_rules, "SEARCH_KEY_RECIPES", every)
            return answers()

    bare = answers()
    _derived_row(
        world, facts[0], "descriptors/v1", "orbital satellite",
        ("Which orbital satellite?",), ("orbital-7",),
    )  # fmt: skip
    known = answers()
    assert known != bare
    assert known == reading_every_recipe()
    _derived_row(
        world, facts[1], "made-up/v9", "orbital satellite orbital",
        ("Where is the orbital satellite?",), ("orbital-7",),
    )  # fmt: skip
    assert answers() == known
    assert reading_every_recipe() != known


def test_ranking_reads_nothing_of_a_statements_row(
    world: World, recall_actor: Actor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Statements that hold every query word and identifier move no answer:
    order, scores, lists and policy are those of a store without them, for a
    fact with no descriptor and for one with an author and a derived one. The
    read, watched at the connection, binds the search-key recipes and no
    other, so the database returns no statements row. The same words in a
    ``descriptors/v1`` row do move the answers, so the comparison can tell."""
    index = _fixed(world)
    facts = []
    for n, body in enumerate(
        ("first plain body", "second plain body", "orbital satellite notes")
    ):
        fact = world.fact(body)
        world.rows(index, fact, body, NEAR, pooled=_unit(0.3 + n / 10))
        facts.append(fact)
    _described_with_rows(
        world, index, facts[1], "orbital note", ("Which orbital note?",), _unit(0.5)
    )
    _derived_row(world, facts[1], "descriptors/v1", "a kiln", (), ("kiln-7",))
    memory = CairnMemory(
        world.store, world.transactions(), lambda: NOW, uuid4, SecretScreen(),
        semantic_evidence=index,
    )  # fmt: skip
    cid = UUID(int=544, version=4)
    reads: list[tuple[list[str], list[str]]] = []
    real_keys = memory_module._search_keys

    def keys(connection: Any, allowed: frozenset[UUID], namespace: str) -> Any:
        bound: list[str] = []
        fetched: list[str] = []
        reads.append((bound, fetched))
        return real_keys(_WatchedRead(connection, bound, fetched), allowed, namespace)

    monkeypatch.setattr(memory_module, "_search_keys", keys)

    def answers() -> str:
        found = [
            memory.recall(
                recall_actor,
                Recall(Scope(REALM, ()), query, relevant_only=relevant_only),
                correlation_id=cid,
            )
            for query in ("orbital satellite", "orbital-7", "kiln-7", "zeppelin")
            for relevant_only in (True, False)
        ]
        assert all(isinstance(result, RecallResult) for result in found)
        return repr(found)

    without = answers()
    for fact in facts[:2]:
        world.admin(
            "INSERT INTO fact_derived_descriptors (fact_id, recipe, principal_id, "
            "descriptor, recorded_at) VALUES (?, 'statements/v1', ?, ?, ?)",
            str(fact), str(uuid4()),
            statements_bytes([
                "The orbital satellite orbital-7 is a zeppelin.",
                "The kiln-7 orbital satellite is a zeppelin.",
            ]),
            AT,
        )  # fmt: skip
    reads.clear()
    assert answers() == without
    assert reads
    for bound, fetched in reads:
        assert set(bound) == {str(fact) for fact in facts} | {"descriptors/v1"}
        # Its author's row and its descriptors/v1 row; no statements row, of
        # it or of the fact that has nothing else.
        assert fetched == [str(facts[1])] * 2
    _derived_row(
        world, facts[0], "descriptors/v1", "orbital satellite zeppelin", (),
        ("orbital-7",),
    )  # fmt: skip
    assert answers() != without


def test_without_an_admitted_set_the_index_fails_closed(world: World) -> None:
    index = _fixed(world)
    fact = world.fact("téléscope")
    world.rows(index, fact, "téléscope", NEAR, pooled=E0)
    for admitted in (None, {fact}, frozenset({str(fact)})):
        with pytest.raises(SemanticEvidenceError):
            index.search_with_evidence("q", 256, (key(),), admitted)  # type: ignore[arg-type]
    (envelope,) = index.search_with_evidence("q", 256, (key(),), frozenset()).partitions
    assert envelope == PartitionGrades(key(), True, 0, ())
    assert graded(index, "q") == {key(): (True, 1, [fact])}


# Every classification and trust class, current at the tests' own time.
_CURRENT: dict[str, Any] = {
    "classifications": frozenset(Classification),
    "trust": frozenset(TrustClass),
    "at": NOW,
}
_LATER = "2026-11-30T12:00:00.000001Z"


def _mixed(world: World, index: PostgresIndex) -> tuple[list[UUID], list[UUID]]:
    """Facts a reader cleared for internal, asking for validated ones, may
    read at ``NOW``, and facts each excluded for one reason alone, times on
    their boundaries. Every excluded fact outscores every readable one."""
    now = canonical_timestamp(NOW)
    readable: list[UUID] = []
    hidden: list[UUID] = []

    def add(admitted: bool, *change: str, level: str = "internal") -> UUID:
        body = f"orbital note {world.numbered}"
        fact = world.fact(body, classification=level)
        for column, value in zip(change[::2], change[1::2], strict=True):
            world.admin(
                f"UPDATE facts SET {column} = ? WHERE fact_id = ?", value, str(fact)
            )
        vector = _unit(0.8 - world.numbered / 100) if admitted else E0
        world.rows(index, fact, body, vector, pooled=vector)
        (readable if admitted else hidden).append(fact)
        return fact

    def invalidate(fact: UUID, at: str) -> None:
        world.admin(
            "INSERT INTO fact_invalidations (fact_id, invalidated_at, "
            "principal_id, superseded_by, reason) VALUES (?, ?, ?, NULL, ?)",
            str(fact), at, str(uuid4()), b"withdrawn",
        )  # fmt: skip

    add(True)
    add(True, level="public")
    add(True, "recorded_at", now)
    add(True, "valid_from", now)
    add(True, "valid_to", _LATER)
    invalidate(add(True), _LATER)
    add(False, level="restricted")
    add(False, "trust", "candidate")
    add(False, "trust", "failed-approach")
    add(False, "recorded_at", _LATER)
    add(False, "valid_from", _LATER)
    add(False, "valid_to", now)
    invalidate(add(False), now)
    return readable, hidden


_VALIDATED = frozenset({TrustClass.VALIDATED})


def test_only_facts_the_caller_may_read_are_scored(
    world: World, recall_actor: Actor
) -> None:
    """Both scoring statements return exactly the facts the authority's own
    rule admits, so none that it refuses costs a distance, and the chunk
    subquery, which computes them, runs once for each admitted fact."""
    index = _fixed(world)
    readable, hidden = _mixed(world, index)
    recording, memory = _recording_memory(world, index)
    result = memory.recall(
        recall_actor,
        Recall(Scope(REALM, ()), "q", trust_filters=_VALIDATED, relevant_only=False),
        correlation_id=uuid4(),
    )
    assert isinstance(result, RecallResult) and not result.semantic_degraded
    assert {hit.fact.fact_id for hit in result.hits} == set(readable)
    scoring = [(q, p) for q, p in recording.bound if q.startswith(_SCORING)]
    assert len(scoring) == 2
    for sql, parameters in scoring:
        rows = world.admin(sql, *parameters)
        assert {row[0] for row in rows} == {str(fact) for fact in readable}
    ((plan,),) = world.admin(
        f"EXPLAIN (ANALYZE, FORMAT JSON) {scoring[0][0]}", *scoring[0][1]
    )
    nodes, loops = [plan[0]["Plan"]], []
    while nodes:
        node = nodes.pop()
        nodes += node.get("Plans", [])
        if node.get("Parent Relationship") == "SubPlan" and "Aggregate" in str(
            node["Node Type"]
        ):
            loops.append(node["Actual Loops"])
    assert loops == [len(readable)] and hidden


@pytest.mark.parametrize("trust", [_VALIDATED, frozenset[TrustClass]()])
def test_scoring_readable_facts_alone_changes_no_answer(
    world: World, recall_actor: Actor, trust: frozenset[TrustClass]
) -> None:
    """Recall's and recall-page's whole answers, order and scores included,
    equal those over statements that score every fact in scope, and hold no
    fact the caller may not read either way: admission alone decides."""
    index = _fixed(world)
    readable, hidden = _mixed(world, index)
    allowed = set(readable) | ({hidden[1], hidden[2]} if not trust else set())
    _, memory = _recording_memory(world, index)

    def answers() -> str:
        found: list[Any] = []
        cid = UUID(int=77, version=4)
        for query in ("q", "orbital note"):
            for relevant_only in (True, False):
                common: dict[str, Any] = {
                    "trust_filters": trust, "relevant_only": relevant_only,
                }  # fmt: skip
                recalled = memory.recall(
                    recall_actor,
                    Recall(Scope(REALM, ()), query, **common),
                    correlation_id=cid,
                )
                assert isinstance(recalled, RecallResult)
                assert not recalled.semantic_degraded
                assert {hit.fact.fact_id for hit in recalled.hits} == allowed
                paged = CairnMemoryPages(memory, SnapshotStore()).recall_page(
                    recall_actor,
                    RecallPage(Scope(REALM, ()), query, **common),
                    correlation_id=cid,
                )
                assert isinstance(paged, RecallPageResult)
                found += [recalled, paged]
        return repr(found)

    filtered = answers()
    with _scoring_all(world, index) as scored:
        assert answers() == filtered
    assert set(scored) == {len(readable) + len(hidden)}


def _retrieving(
    world: World, index: PostgresIndex, now: datetime = NOW
) -> CairnAuthority:
    return CairnAuthority(
        world.store,
        world.transactions(),
        lambda: now,
        uuid4,
        exact_evidence_enabled=False,
        screen=SecretScreen(),
        index=index,
    )


@pytest.mark.parametrize("historic", [False, True], ids=["now", "as-of"])
@pytest.mark.parametrize("exclusion", _EXCLUSIONS)
def test_excluded_facts_cannot_take_a_place_in_retrieve(
    world: World, recall_actor: Actor, exclusion: str, historic: bool
) -> None:
    """More excluded facts than the limit, all scoring above a readable fact
    that only its vector finds: ``retrieve`` answers and audits as it does
    without them. The time is the request's ``as_of``, not the clock."""
    index = _fixed(world)
    authority = _retrieving(world, index, NOW + timedelta(days=60 * historic))
    readable = world.fact("téléscope")
    world.rows(index, readable, "téléscope", NEAR)
    budget, excluded = 16, list[UUID]()

    def answer() -> tuple[object, list[Any]]:
        (since,) = world.admin("SELECT coalesce(max(sequence), 0) FROM audit_events")[0]
        found = authority.retrieve(
            recall_actor,
            Retrieve(
                Scope(REALM, ()), "orbital", budget, as_of=NOW if historic else None
            ),
            correlation_id=uuid4(),
        )
        return found, _disclosed(world, since, [readable, *excluded])

    alone = answer()
    assert isinstance(alone[0], RetrievalResult)
    assert [hit.fact_id for hit in alone[0].hits] == [readable]
    for _ in range(budget + 1):
        fact = _excluded(world, "antenna", exclusion)
        world.rows(index, fact, "antenna", E0)
        excluded.append(fact)
    assert answer() == alone


def test_retrieve_search_compares_an_early_year_at_the_stored_width(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Times are compared as text: the year 999 is before 2026, and a fact
    recorded in 998 is its only candidate, also where Python writes the year
    without its zero, as it does before 3.14."""
    monkeypatch.setattr(
        "cairn.projection.pg_index.canonical_timestamp",
        lambda value: canonical_timestamp(value).lstrip("0"),
    )
    index = _fixed(world)
    recent, early = world.fact("antenna"), world.fact("téléscope")
    world.rows(index, recent, "antenna", E0)
    world.rows(index, early, "téléscope", NEAR)
    world.admin(
        "UPDATE facts SET recorded_at = ? WHERE fact_id = ?",
        "0998-01-01T00:00:00.000000Z",
        str(early),
    )
    asked = _CURRENT | {"at": datetime(999, 1, 1, tzinfo=UTC)}
    assert index.search("q", 10, (key(),), **asked) == (early,)


def test_retrieve_search_cuts_over_readable_facts_in_an_unchanged_order(
    world: World,
) -> None:
    """At every limit the search returns the readable facts best first, as
    it does once the excluded ones, which all outscore them, are gone."""
    index = _fixed(world)
    readable, hidden = _mixed(world, index)

    def found() -> list[tuple[UUID, ...]]:
        return [
            index.search(
                "q",
                limit,
                (key(),),
                classifications=frozenset(
                    {Classification.PUBLIC, Classification.INTERNAL}
                ),
                trust=_VALIDATED,
                at=NOW,
            )
            for limit in range(1, len(readable) + 2)
        ]

    crowded = found()
    assert crowded == [tuple(readable[:n]) for n in range(1, len(readable) + 2)]
    for fact in hidden:
        world.admin("DELETE FROM fact_state WHERE fact_id = ?", str(fact))
    assert found() == crowded


@pytest.mark.parametrize("change", ["raised", "lowered"])
def test_a_clearance_that_changes_before_retrieve_searches(
    world: World,
    recall_actor: Actor,
    change: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The search is told the admitting read's clearance and the disclosure
    read decides. One raised in between brings no fact by its vector until
    the next request; one lowered discloses nothing above it, and the next
    search no longer proposes such a fact."""
    grant = str(uuid4())

    def raise_clearance() -> None:
        world.admin(
            "INSERT INTO grants (grant_id, principal_id, realm_id, scope_segments, "
            "operations, read_clearance, write_classifications, created_at) "
            "VALUES (?, ?, ?, '[]', '[\"retrieve\"]', 'restricted', '[]', ?)",
            grant, str(recall_actor.principal_id), REALM, AT,
        )  # fmt: skip

    def lower_clearance() -> None:
        world.admin(
            "INSERT INTO grant_revocations (grant_id, revoked_at, reason_code) "
            "VALUES (?, ?, 'test_revocation')",
            grant, AT,
        )  # fmt: skip

    pending = [raise_clearance if change == "raised" else lower_clearance]
    if change == "lowered":
        raise_clearance()

    def embedded(_: str) -> list[float]:
        while pending:
            pending.pop()()
        return E0

    index = world.index(Pair(query=Stub(embedded)))
    internal = world.fact("téléscope")
    restricted = world.fact("antenna", classification="restricted")
    world.rows(index, internal, "téléscope", NEAR)
    world.rows(index, restricted, "antenna", E0)

    proposed: list[tuple[UUID, ...]] = []
    search = index.search

    def recorded(*args: Any, **kwargs: Any) -> tuple[UUID, ...]:
        proposed.append(search(*args, **kwargs))
        return proposed[-1]

    monkeypatch.setattr(index, "search", recorded)

    def hits() -> list[UUID]:
        found = _retrieving(world, index).retrieve(
            recall_actor,
            Retrieve(Scope(REALM, ()), "orbital", 1000),
            correlation_id=uuid4(),
        )
        assert isinstance(found, RetrievalResult)
        return [hit.fact_id for hit in found.hits]

    assert hits() == [internal] and not pending
    assert hits() == ([internal, restricted] if change == "raised" else [internal])
    before, after = (internal,), (restricted, internal)
    assert proposed == ([before, after] if change == "raised" else [after, before])


class _NoOffset(tzinfo):
    """A tzinfo that is set but gives no offset: not a known instant."""

    def utcoffset(self, dt: datetime | None) -> None:
        return None

    def dst(self, dt: datetime | None) -> None:
        return None

    def tzname(self, dt: datetime | None) -> None:
        return None


def test_recorded_times_must_be_known_instants(world: World) -> None:
    """Every admitted fact's recorded time is checked, not only those of
    facts with a pooled hit: ``other`` has none (a zero pooled vector), so
    nothing else would read its time."""
    index = _fixed(world)
    fact, other = world.fact("téléscope"), world.fact("antenna")
    world.rows(index, fact, "téléscope", NEAR, pooled=E0)
    world.rows(index, other, "antenna", NEAR, pooled=ZERO)
    prepared = index.prepare_evidence("q", 256, (key(),))
    with index._transactions.store.read() as connection:
        scored = index.scored_evidence(connection, prepared, **_CURRENT)
    admitted = frozenset({fact, other})
    good = index.admitted_evidence(scored, admitted, {fact: NOW, other: NOW})
    assert [g.fact_id for g in good.pooled] == [fact]
    for bad in (NOW.replace(tzinfo=None), NOW.replace(tzinfo=_NoOffset()), AT):
        with pytest.raises(SemanticEvidenceError):
            index.admitted_evidence(scored, admitted, {fact: NOW, other: bad})  # type: ignore[dict-item]
    with pytest.raises(SemanticEvidenceError):
        index.admitted_evidence(scored, admitted, {fact: NOW})


def test_a_stale_grade_in_the_top_256_gives_rank_257_nothing(
    world: World, recall_actor: Actor
) -> None:
    """Of 257 readable facts graded by their chunks alone, one of the best
    256 carries a stale fingerprint: it loses its grade and membership, and
    the 257th gains neither, as before grades were cut over admitted facts."""
    index = _fixed(world)
    ranked = []
    for n in range(GRADE_LIMIT + 1):
        cosine = 0.95 - n * 0.001
        fact = world.fact(f"fact {n}")
        world.rows(
            index, fact, f"fact {n}", [cosine, math.sqrt(1 - cosine**2)] + ZERO[2:],
            pooled=ZERO,
            fingerprint=local_body_fingerprint("another") if n == 7 else None,
        )  # fmt: skip
        ranked.append(fact)
    memory = CairnMemory(
        world.store,
        world.transactions(),
        lambda: NOW,
        uuid4,
        SecretScreen(),
        semantic_evidence=index,
    )
    result = memory.recall(
        recall_actor,
        Recall(Scope(REALM, ()), "orbital", budget=1_048_576),
        correlation_id=uuid4(),
    )
    assert isinstance(result, RecallResult) and not result.semantic_degraded
    assert not result.budget_exhausted
    expected = [fact for n, fact in enumerate(ranked[:GRADE_LIMIT]) if n != 7]
    assert [hit.fact.fact_id for hit in result.hits] == expected


@pytest.mark.parametrize("write", ["invalidate", "ingest"])
def test_a_write_between_the_reads_is_graded_as_it_is_disclosed(
    world: World, recall_actor: Actor, write: str
) -> None:
    """A write committed after read A and before the
    disclosure read, here while the query is embedded, is graded as that
    read admits it. 256 readable facts outscore ``target`` by chunk alone;
    invalidating the strongest makes room for it, and ingesting a stronger
    one takes its place. The racing answer, and its audit, equal those of
    a request made wholly after the write."""
    armed: list[Callable[[], None]] = []

    def vector(text: str) -> list[float]:
        while armed:
            armed.pop()()
        return E0

    index = world.index(Pair(query=Stub(vector)))
    ranked = []
    for n in range(GRADE_LIMIT):
        cosine = 0.95 - n * 0.001
        fact = world.fact(f"fact {n}")
        unit = [cosine, math.sqrt(1 - cosine**2)] + ZERO[2:]
        # fused/v2 orders by the pooled grade: give it the chunk's.
        world.rows(index, fact, f"fact {n}", unit, pooled=unit)
        ranked.append(fact)
    target = world.fact("target")
    world.rows(index, target, "target", NEAR, pooled=NEAR)  # 0.8: rank 257
    added: list[UUID] = []

    def commit() -> None:
        if write == "invalidate":
            world.admin(
                "INSERT INTO fact_invalidations (fact_id, invalidated_at, "
                "principal_id, superseded_by, reason) VALUES (?, ?, ?, NULL, ?)",
                str(ranked[0]), AT, str(uuid4()), b"withdrawn",
            )  # fmt: skip
        else:
            fact = world.fact("newcomer")
            world.rows(index, fact, "newcomer", E0, pooled=E0)
            added.append(fact)

    memory = CairnMemory(
        world.store,
        world.transactions(),
        lambda: NOW,
        uuid4,
        SecretScreen(),
        semantic_evidence=index,
    )
    cid = UUID(int=5372, version=4)

    def answer() -> tuple[Any, list[Any]]:
        (since,) = world.admin("SELECT coalesce(max(sequence), 0) FROM audit_events")[0]
        result = memory.recall(
            recall_actor,
            Recall(Scope(REALM, ()), "orbital", budget=1_048_576),
            correlation_id=cid,
        )
        return result, _disclosed(world, since, [*ranked, target, *added])

    armed.append(commit)
    racing, racing_audit = answer()
    assert not armed
    after, after_audit = answer()
    assert isinstance(after, RecallResult) and not after.semantic_degraded
    shown = [hit.fact.fact_id for hit in after.hits]
    if write == "invalidate":
        assert shown == ranked[1:] + [target]
    else:
        assert shown == added + ranked[:-1]
    assert racing == after
    assert repr(racing) == repr(after)
    assert racing_audit == after_audit


@pytest.mark.parametrize("staged", [True, False], ids=["postgres", "unstaged"])
def test_a_recall_loads_its_facts_once(
    world: World, recall_actor: Actor, staged: bool
) -> None:
    """Two reads, one load of the facts, and on
    PostgreSQL both scoring statements on the disclosure read's own
    connection. A source that is not staged (the legacy contract)
    issues no scoring statement there and loads nothing more."""
    index = _fixed(world)
    for n in range(3):
        fact = world.fact(f"fact {n}")
        world.rows(index, fact, f"fact {n}", NEAR, pooled=NEAR)

    recording = Recording(world.store, world.gate)
    memory = CairnMemory(
        cast(Any, recording),
        world.transactions(recording),
        lambda: NOW,
        uuid4,
        SecretScreen(),
        semantic_evidence=index if staged else _LegacyEvidence(index),
    )
    result = memory.recall(
        recall_actor, Recall(Scope(REALM, ()), "orbital"), correlation_id=uuid4()
    )
    assert isinstance(result, RecallResult) and not result.semantic_degraded
    assert len(result.hits) == 3
    sent = [sql for sql, _ in recording.bound]
    # Read A and the disclosure read; on PostgreSQL also the authority
    # re-check after scoring, which loads no fact (round 4).
    assert recording.reads == (3 if staged else 2)
    assert (
        sum(sql.startswith("SELECT fact_id FROM facts WHERE realm_id") for sql in sent)
        == 1
    )
    assert (
        sum(
            sql.startswith("SELECT fact_id, realm_id, scope_segments, cairn.octets")
            for sql in sent
        )
        == 1
    )
    scoring = sum(
        sql.startswith("SELECT s.fact_id, md5(f.scope_segments)") for sql in sent
    )
    assert scoring == (2 if staged else 0)


_SCORING = "SELECT s.fact_id, md5(f.scope_segments)"


@dataclass(frozen=True)
class _LegacyEvidence:
    index: PostgresIndex

    def search_with_evidence(
        self, query: str, limit: int, partition_keys: tuple[str, ...]
    ) -> SemanticEvidence:
        # These fixtures only use scores above the legacy floor. Use the
        # PostgreSQL query to supply rows for the unstaged legacy contract.
        advice = self.index.search_with_evidence(
            query, limit, partition_keys, everyone()
        )
        # A legacy source supplies no pooled grades.
        return replace(advice, search_policy=SEARCH_POLICY, pooled=())


def _recording_memory(world: World, index: PostgresIndex) -> tuple[Recording, Any]:
    recording = Recording(world.store, world.gate)
    memory = CairnMemory(
        cast(Any, recording),
        world.transactions(recording),
        lambda: NOW,
        uuid4,
        SecretScreen(),
        semantic_evidence=index,
    )
    return recording, memory


def _during_scoring(recording: Recording, write: Callable[[], None]) -> list[str]:
    """Run ``write`` once, committed, just before the first scoring
    statement is sent: after the disclosure read's snapshot is pinned."""
    done: list[str] = []

    def before(sql: str) -> None:
        if sql.startswith(_SCORING) and not done:
            done.append(sql)
            write()

    recording.before = before
    return done


@pytest.mark.parametrize("change", ["revoked", "lowered"])
@pytest.mark.parametrize("operation", ["recall", "recall-page"])
def test_authority_lost_while_scoring_is_not_disclosed_under(
    world: World, recall_actor: Actor, change: str, operation: str
) -> None:
    """The disclosure read's snapshot is pinned before
    the scoring statements, so authority is asked again after them. A
    revocation then denies as main's disclosure read would: no facts, no
    allow audit, no cursor. A lowered clearance discloses as main's read
    would under the lower ceiling: nothing above it is returned or
    audited."""
    index = _fixed(world)
    public = []
    for n in range(2):
        fact = world.fact(f"open {n}", classification="public")
        world.rows(index, fact, f"open {n}", NEAR, pooled=NEAR)
        public.append(fact)
    internal = world.fact("closed", classification="internal")
    world.rows(index, internal, "closed", E0, pooled=E0)
    ((grant,),) = world.admin(
        "SELECT grant_id FROM grants WHERE principal_id = ?",
        str(recall_actor.principal_id),
    )
    recording, memory = _recording_memory(world, index)

    def write() -> None:
        if change == "revoked":
            world.admin(
                "INSERT INTO grant_revocations (grant_id, revoked_at, revoked_by, "
                "reason_code) VALUES (?, ?, NULL, 'revoked')",
                grant, AT,
            )  # fmt: skip
        else:
            world.admin(
                "UPDATE grants SET read_clearance = 'public' WHERE grant_id = ?", grant
            )

    hooked = _during_scoring(recording, write)
    (since,) = world.admin("SELECT coalesce(max(sequence), 0) FROM audit_events")[0]
    snapshots = SnapshotStore()
    scope, query = Scope(REALM, ()), "orbital"
    if operation == "recall":
        result: Any = memory.recall(
            recall_actor,
            Recall(scope, query, relevant_only=False),
            correlation_id=uuid4(),
        )
    else:
        result = CairnMemoryPages(memory, snapshots).recall_page(
            recall_actor,
            RecallPage(scope, query, relevant_only=False, limit=1),
            correlation_id=uuid4(),
        )
    assert hooked
    audited = _disclosed(world, since, [*public, internal])
    if change == "revoked":
        assert not isinstance(result, (RecallResult, RecallPageResult))
        assert [outcome for _, outcome, _ in audited] == [Outcome.DENY.value]
        assert all(ids == [] for *_, ids in audited)
        assert snapshots._snapshots == {}
    else:
        assert isinstance(result, (RecallResult, RecallPageResult))
        shown = {
            (hit.memory if isinstance(hit, PagedMemoryFact) else hit).fact.fact_id
            for hit in result.hits
        }
        assert internal not in shown and shown <= set(public)
        assert [outcome for _, outcome, _ in audited] == [Outcome.ALLOW.value]
        assert str(internal) not in audited[0][2]


def test_a_disclosure_read_refused_once_at_entry_answers_lexically(
    world: World, recall_actor: Actor
) -> None:
    """Read A is the first read and the disclosure read
    the second. Refused once at entry, as a stale pooled connection might
    be, recall answers from a fresh read, lexically and marked degraded, as
    main answered when its index read failed."""
    index = _fixed(world)
    fact = world.fact("orbital relay")
    world.rows(index, fact, "orbital relay", E0, pooled=E0)
    recording, memory = _recording_memory(world, index)
    recording.refused = {2}
    result = memory.recall(
        recall_actor, Recall(Scope(REALM, ()), "orbital"), correlation_id=uuid4()
    )
    assert isinstance(result, RecallResult) and result.semantic_degraded
    assert [hit.fact.fact_id for hit in result.hits] == [fact]
    assert recording.reads == 3


@pytest.mark.parametrize("staged", [True, False], ids=["postgres", "unstaged"])
def test_a_disclosure_read_refused_at_every_entry_fails_as_main(
    world: World, recall_actor: Actor, staged: bool
) -> None:
    """Refused at every entry after read A, recall fails as main's does: the
    staged path's one fresh read is refused too, and its refusal leaves."""
    index = _fixed(world)
    fact = world.fact("orbital relay")
    world.rows(index, fact, "orbital relay", E0, pooled=E0)

    recording, memory = _recording_memory(world, index)
    if not staged:
        memory._semantic_evidence = _LegacyEvidence(index)
    recording.refused = set(range(2, 10))
    with pytest.raises(StoreError, match="injected entry"):
        memory.recall(
            recall_actor, Recall(Scope(REALM, ()), "orbital"), correlation_id=uuid4()
        )
    assert recording.reads == (3 if staged else 2)


def test_a_scoring_statement_cancelled_by_the_server_answers_lexically(
    world: World, recall_actor: Actor
) -> None:
    """A real cancellation: the scoring statement waits on a lock and the
    server cancels it (pg_cancel_backend). The disclosure read is then
    failed; a fresh read answers lexically, marked degraded."""
    index = _fixed(world)
    fact = world.fact("orbital relay")
    world.rows(index, fact, "orbital relay", E0, pooled=E0)
    recording, memory = _recording_memory(world, index)
    locker = pg_connect(world.database.conninfo())
    cancelled: list[bool] = []
    try:
        locker.execute("LOCK TABLE cairn_index.fact_chunk IN ACCESS EXCLUSIVE MODE")

        def cancel() -> None:
            watcher = pg_connect(world.database.conninfo(), autocommit=True)
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and not cancelled:
                    for (pid,) in watcher.execute(
                        "SELECT pid FROM pg_stat_activity WHERE wait_event_type = "
                        "'Lock' AND query LIKE 'SELECT s.fact_id, md5(%%'"
                    ).fetchall():
                        (sent,) = cast(
                            tuple[bool],
                            watcher.execute(
                                "SELECT pg_cancel_backend(%s)", (pid,)
                            ).fetchone(),
                        )
                        cancelled.append(sent)
                    time.sleep(0.01)
            finally:
                watcher.close()

        canceller = threading.Thread(target=cancel)
        canceller.start()
        result = memory.recall(
            recall_actor, Recall(Scope(REALM, ()), "orbital"), correlation_id=uuid4()
        )
        canceller.join(10)
    finally:
        locker.rollback()
        locker.close()
    assert cancelled == [True]
    assert isinstance(result, RecallResult) and result.semantic_degraded
    assert [hit.fact.fact_id for hit in result.hits] == [fact]
    assert recording.reads == 3


def test_validation_refuses_more_than_256_grades_in_a_partition() -> None:
    query = "q"
    grades = tuple(
        FactGrade(UUID(int=n + 1, version=4), key(), "a" * 64, 0.9)
        for n in range(GRADE_LIMIT + 1)
    )

    def evidence(sent: tuple[FactGrade, ...]) -> SemanticEvidence:
        return SemanticEvidence(
            query_sha256(query),
            local_representation_sha256(),
            PG_RECALL_SEARCH_POLICY,
            tuple(grade.fact_id for grade in sent),
            (PartitionGrades(key(), True, len(grades), sent),),
        )

    cut = evidence(grades[:-1])
    assert semantic_ranking.validate(cut, query, (key(),), postgres_recall=True) is cut
    with pytest.raises(SemanticEvidenceError):
        semantic_ranking.validate(
            evidence(grades), query, (key(),), postgres_recall=True
        )


def _unit(cosine: float) -> list[float]:
    """A unit vector at ``cosine`` to E0: pooled grade (1 + cosine) / 2."""
    return [cosine, math.sqrt(1 - cosine**2)] + ZERO[2:]


@pytest.mark.parametrize("grades", ["equal", "quantised-equal"])
def test_the_pooled_cut_keeps_what_ranking_would_keep(
    world: World, recall_actor: Actor, grades: str
) -> None:
    """258 admitted facts with one pooled grade after quantising: the cut
    at 256 follows ranking's order (quantised grade, newest, then id), so
    the two oldest facts are left out. ``newest`` has the lowest identity
    and the newest recorded time: a cut by identity, or by highest identity
    first, would decide differently. In the second case the oldest fact has
    the highest unquantised grade, which must not keep it. Every retained
    fact scores in full."""
    index = _fixed(world)
    newest = world.fact("pooled newest")  # the lowest identity
    world.admin(
        "UPDATE facts SET recorded_at = ? WHERE fact_id = ?",
        "2026-11-30T11:59:00.000000Z", str(newest),
    )  # fmt: skip
    world.rows(index, newest, "pooled newest", ZERO, pooled=_unit(0.6))
    facts = []
    for n in range(GRADE_LIMIT + 1):
        fact = world.fact(f"pooled {n}")
        # Older than ``newest``, newest last among these.
        world.admin(
            "UPDATE facts SET recorded_at = ? WHERE fact_id = ?",
            f"2026-11-30T{7 + n // 60:02d}:{n % 60:02d}:00.000000Z", str(fact),
        )  # fmt: skip
        # 0.8000002 against 0.8 in the second case, equal in millionths.
        cosine = 0.6000004 if grades == "quantised-equal" and n == 0 else 0.6
        world.rows(index, fact, f"pooled {n}", ZERO, pooled=_unit(cosine))
        facts.append(fact)
    memory = CairnMemory(
        world.store, world.transactions(), lambda: NOW, uuid4, SecretScreen(),
        semantic_evidence=index,
    )  # fmt: skip
    result = memory.recall(
        recall_actor,
        Recall(Scope(REALM, ()), "orbital", budget=1_048_576, relevant_only=False),
        correlation_id=uuid4(),
    )
    assert isinstance(result, RecallResult) and not result.semantic_degraded
    scores = {hit.fact.fact_id: hit.relevance_score for hit in result.hits}
    left_out = facts[:2]
    assert scores == (
        {newest: 1.0} | dict.fromkeys(left_out, 0.0) | dict.fromkeys(facts[2:], 1.0)
    )
    # Newest first among equals; the two left out last, newer first.
    assert [hit.fact.fact_id for hit in result.hits] == (
        [newest] + facts[:1:-1] + [facts[1], facts[0]]
    )


def test_only_semantic_members_pooled_grades_score(
    world: World, recall_actor: Actor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one semantic place per partition, only the best pooled hit is a
    member; the others' pooled grades must not score (0.8 would otherwise
    score half and come second)."""
    index = _fixed(world)
    # Created lowest grade first, so identity order is the reverse of grade.
    made = [
        (world.fact(f"pooled {n}"), f"pooled {n}", c)
        for n, c in ((7, 0.4), (8, 0.6), (9, 0.8))
    ]
    for fact, body, cosine in made:
        world.rows(index, fact, body, ZERO, pooled=_unit(cosine))
    third, second, first = (fact for fact, _, _ in made)
    monkeypatch.setattr(memory_module, "_SEMANTIC_LIMIT", 1)
    memory = CairnMemory(
        world.store, world.transactions(), lambda: NOW, uuid4, SecretScreen(),
        semantic_evidence=index,
    )  # fmt: skip
    result = memory.recall(
        recall_actor,
        Recall(Scope(REALM, ()), "orbital", relevant_only=False),
        correlation_id=uuid4(),
    )
    assert isinstance(result, RecallResult) and not result.semantic_degraded
    assert [(hit.fact.fact_id, hit.relevance_score) for hit in result.hits] == [
        (first, 1.0),
        (third, 0.0),
        (second, 0.0),
    ]


def test_one_envelope_per_requested_partition_within_realm_scope_and_identity(
    world: World, recall_actor: Actor, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _fixed(world)
    root, child = world.fact("root"), world.fact("child", CHILD)
    world.rows(index, root, "root", E0, pooled=ZERO)
    world.rows(index, child, "child", E0, pooled=ZERO)
    second = world.fact("second")  # scores 0.8: below root, above the cut
    world.rows(index, second, "second", NEAR, pooled=ZERO)
    pooled: list[UUID] = []
    for scope in (ROOT, CHILD):
        runner_up = world.fact("pooled", scope)
        winner = world.fact("pooled", scope)
        world.rows(index, runner_up, "pooled", ZERO, pooled=NEAR)
        world.rows(index, winner, "pooled", ZERO, pooled=E0)
        pooled.extend((winner, runner_up))
    root_winner, _, child_winner, _ = pooled
    # Each control differs from ``root`` in one of realm, scope or identity.
    world.rows(index, world.fact("root", realm=OTHER_REALM), "root", E0)
    world.rows(index, world.fact("root", SIBLING), "root", E0)
    world.rows(index, world.fact("root"), "root", E0, identity="d" * 64)
    partitions = (key(), key(CHILD))
    assert index.search_with_evidence(
        "q", 1, partitions, everyone()
    ) == SemanticEvidence(
        query_sha256("q"),
        local_representation_sha256(),
        PG_RECALL_SEARCH_POLICY,
        (*pooled, root, second, child),
        (
            PartitionGrades(
                key(),
                True,
                2,
                (
                    FactGrade(root, key(), local_body_fingerprint("root"), 1.0),
                    FactGrade(second, key(), local_body_fingerprint("second"), 0.8),
                ),
            ),
            PartitionGrades(
                key(CHILD),
                True,
                1,
                (FactGrade(child, key(CHILD), local_body_fingerprint("child"), 1.0),),
            ),
        ),
        tuple(
            FactGrade(fact, partition, local_body_fingerprint("pooled"), score)
            for fact, partition, score in zip(
                pooled,
                (key(), key(), key(CHILD), key(CHILD)),
                (1.0, 0.8) * 2,
                strict=True,
            )
        ),
    )
    monkeypatch.setattr(memory_module, "_SEMANTIC_LIMIT", 1)
    memory = CairnMemory(
        world.store,
        world.transactions(),
        lambda: NOW,
        uuid4,
        SecretScreen(),
        semantic_evidence=index,
    )
    result = memory.recall(
        recall_actor,
        Recall(Scope(REALM, (ScopeSegment("project", "c1"),)), "q", relevant_only=True),
        correlation_id=uuid4(),
    )
    assert isinstance(result, RecallResult) and not result.semantic_degraded
    # fused/v2 ("q" is a content token that no body shares): only pooled
    # grades score. One pooled member per partition (the limit is 1), the
    # two winners, share the best pooled grade and score in full; the
    # chunk-graded members have zero pooled vectors and score nothing.
    assert {hit.fact.fact_id: hit.relevance_score for hit in result.hits} == {
        root: 0.0,
        child: 0.0,
        second: 0.0,
        root_winner: 1.0,
        child_winner: 1.0,
    }
    empty = key('[{"id":"c3","kind":"project"}]')
    assert graded(index, "q", empty) == {empty: (True, 0, [])}
    assert index.search("q", 1, (*partitions, empty), **_CURRENT) == (
        root_winner,
        child_winner,
    )
    assert index.search("q", 2, (key(),), **_CURRENT) == tuple(pooled[:2])
    index.set_coverage_verified(False)
    assert graded(index, "q")[key()] == (True, 2, [root, second])


def test_256_grades_of_more_eligible_ordered_by_score_then_fact_id(
    world: World,
) -> None:
    index = _fixed(world)
    expected = []
    for n in range(300):
        cosine = 0.95 - (n // 2) * 0.004  # pairs tie; every score above 0.6
        fact = world.fact(f"fact {n}", number=1000 - n if n % 2 else 2000 + n)
        world.rows(
            index, fact, f"fact {n}", [cosine, math.sqrt(1 - cosine**2)] + ZERO[2:]
        )
        expected.append((-round(cosine, 6), str(fact), fact))
    ordered = [fact for *_, fact in sorted(expected)]
    assert graded(index, "q") == {key(): (True, 300, ordered[:256])}
    assert index.search("q", 7, (key(),), **_CURRENT) == tuple(ordered[:7])


def test_exactly_0_60_is_recalled_but_not_retrieved_and_zero_hides_no_good_chunk(
    world: World,
) -> None:
    index = _fixed(world)
    exact, above, mixed = (world.fact(b) for b in ("exact", "above", "mixed"))
    below_four = struct.unpack("<f", struct.pack("<I", 0x407FFFFF))[0]
    world.rows(index, exact, "exact", [1.0, 2.0, 2.0, 4.0] + ZERO[4:])
    world.rows(index, above, "above", [1.0, 2.0, 2.0, below_four] + ZERO[4:])
    world.rows(index, mixed, "mixed", ZERO, NEAR, pooled=NEAR)
    evidence = index.search_with_evidence("q", 256, (key(),), everyone())
    scores = {g.fact_id: g.score for g in evidence.partitions[0].grades}
    assert scores == pytest.approx({mixed: 0.8, above: 0.6, exact: 0.6}, abs=1e-7)
    assert scores[above] > scores[exact] == 0.6
    assert evidence.candidate_ids == (mixed, above, exact)
    assert set(index.search("q", 10, (key(),), **_CURRENT)) == {mixed, above}


def test_a_fact_without_usable_chunks_is_neither_graded_nor_counted(
    world: World,
) -> None:
    """S1 has one row per requested fact with state. A low grade counts;
    no usable chunk gives a NULL score and does not count as graded."""
    recording = Recording(world.store, world.gate)
    index = world.index(Pair(query=Stub(lambda text: E0)), store=recording)
    good, below, bare = world.fact("good"), world.fact("below"), world.fact("bare")
    world.rows(index, good, "good", E0)
    world.rows(index, below, "below", [0.0, 1.0] + ZERO[2:], [0.19, 0.98] + ZERO[2:])
    world.rows(index, bare, "bare", pooled=E0)  # a state row and no chunk
    zero = world.fact("zero")
    world.rows(index, zero, "zero", ZERO)
    assert graded(index, "q") == {key(): (True, 2, [good, below])}
    (sent, bound), _ = recording.bound
    with world.store.read() as connection:
        rows = connection.execute(sent, bound).fetchall()
    scores = {UUID(row[0]): row[3] for row in rows}
    assert scores == {
        good: 1.0,
        below: pytest.approx(0.59517, abs=1e-5),
        bare: None,
        zero: None,
    }


def test_a_malformed_fingerprint_is_dropped_before_counting(world: World) -> None:
    index = _fixed(world)
    good, bad = world.fact("good"), world.fact("bad")
    world.rows(index, good, "good", E0)
    world.rows(index, bad, "bad", E0, fingerprint="A" * 64)
    assert graded(index, "q") == {key(): (True, 1, [good])}
    tags = {"t": "k"}
    fine = (str(good), "t", "a" * 64, 0.9)
    rows = [
        fine,
        (str(bad), "t", "a" * 63, 0.9),
        (str(bad), "t", "a" * 64, 1.5),
        (str(bad), "t", "a" * 64, math.nan),
        (str(bad), "t", "a" * 64, 1),
        (str(bad).replace("-", ""), "t", "a" * 64, 0.9),
        (str(bad), "u", "a" * 64, 0.9),
    ]
    assert _eligible(rows, tags) == {"k": [(0.9, str(good), "a" * 64)]}


def norm(*vectors: list[float]) -> float:
    return math.prod(math.hypot(*vector) for vector in vectors)


def test_recall_grades_and_retrieve_floor_agree_with_a_float64_oracle(
    world: World,
) -> None:
    generator = random.Random(73)

    def unit() -> list[float]:
        raw = [generator.gauss(0, 1) for _ in range(DIM)]
        return [f32(x) for x in quantize_unit(raw, DIM)]

    query = unit()
    index = world.index(Pair(query=Stub(lambda text: query)))
    sent = quantize_unit(query, DIM)  # what the index sends, as stored
    oracle: dict[UUID, float] = {}
    pooled: dict[UUID, float] = {}
    for n in range(40):
        fact = world.fact(f"fact {n}")
        lift = 0.2 + n * 0.006
        chunks = [
            [f32(lift * q + x) for q, x in zip(query, unit(), strict=True)]
            for _ in range(3)
        ]
        world.rows(index, fact, f"fact {n}", *chunks)
        scores = [
            (
                1
                + sum(q * c for q, c in zip(sent, chunk, strict=True))
                / norm(sent, chunk)
            )
            / 2
            for chunk in chunks
        ]
        oracle[fact] = max(scores)
        pooled[fact] = scores[0]  # World.rows uses the first chunk as the pool.
    evidence = index.search_with_evidence("q", 256, (key(),), everyone())
    got = {g.fact_id: g.score for g in evidence.partitions[0].grades}
    assert set(got) == set(oracle)
    for fact, score in oracle.items():
        assert abs(got[fact] - score) <= 2e-7
    order = [g.fact_id for g in evidence.partitions[0].grades]
    for first, second in zip(order, order[1:], strict=False):
        assert oracle[first] > oracle[second] - 4e-7
    retrieved = set(index.search("q", len(pooled), (key(),), **_CURRENT))
    for fact, score in pooled.items():
        if abs(score - 0.6) > 2e-7:
            assert (fact in retrieved) == (score > 0.6), score
    assert 0 < len(retrieved) < len(pooled)


def test_a_blank_query_asks_nothing_and_reads_nothing(world: World) -> None:
    pair = Pair()
    recording = Recording(world.store, world.gate)
    index = world.index(pair, store=recording)
    for query in ("", " \n\t "):
        assert graded(index, query, key(), key(CHILD)) == {}
        assert index.search(query, 10, (key(),), **_CURRENT) == ()
    assert (pair.query.calls, recording.reads) == (0, 0)


def test_lf_is_sent_as_a_space_and_a_zero_query_vector_reads_nothing(
    world: World,
) -> None:
    pair = Pair(query=Stub(lambda text: ZERO))
    recording = Recording(world.store, world.gate)
    index = world.index(pair, store=recording)
    with pytest.raises(SemanticEvidenceError):
        index.search_with_evidence("two\nlines", 256, (key(),), everyone())
    with pytest.raises(QueryEmbeddingError) as raised:
        index.search("two\nlines", 10, (key(),), **_CURRENT)
    assert raised.value.args == ("vector_invalid",)
    assert (pair.query.texts, recording.reads) == (["two lines"] * 2, 0)


@pytest.mark.parametrize(
    ("condition", "code", "fallback"),
    [
        ("invalid_query", "invalid_query", False),
        ("oversized_query", "query_too_large", False),
        ("invalid_limit", "invalid_limit", False),
        ("invalid_partitions", "invalid_partitions", False),
        ("store", "index_store_failed", False),
        ("closed", "index_closed", False),
        ("busy", "query_embedding_busy", True),
        ("timeout", "query_embedding_unavailable", True),
        ("start_refusal", "query_embedding_unavailable", True),
        ("serialisation", "vector_invalid", True),
        ("zero_vector", "vector_invalid", True),
        ("missing_result", "query_embedding_failed", False),
        ("representation_error", "query_embedding_failed", False),
        ("representation_assertion", "query_embedding_failed", False),
        ("runner_cleanup", "query_embedding_failed", False),
        ("runner_cleanup_embedding_error", "query_embedding_failed", False),
        ("embedding_unavailable", "embedding_unavailable", True),
        ("embedding_invalid", "embedding_invalid", True),
        ("embedding_environment_refused", "embedding_environment_refused", True),
        ("embedding_sdk_incompatible", "embedding_sdk_incompatible", True),
        ("embedding_key_refused", "embedding_key_refused", True),
        ("embedding_unknown", "query_embedding_failed", False),
        ("space", "embedding_space_refused", False),
        ("model", "fact_vector_model_unsupported", False),
        ("partitioned_clear", "clear_partitions_unsupported", False),
        ("shutdown", "index_shutdown", False),
        ("graded_search", "semantic_evidence_invalid", False),
    ],
)
def test_closed_index_failure_classification(
    condition: str, code: str, fallback: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Mock(spec=CatalogueStore)
    store.read.side_effect = StoreError(CANARY)
    transactions = CatalogueTransactions(
        store, writer_gate=threading.Lock(), clock=lambda: NOW, uuid_factory=uuid4
    )
    pair = Pair(query=Stub(lambda _: ZERO)) if condition == "zero_vector" else Pair()
    space = "unknown" if condition == "space" else TEST_EMBEDDING_SPACE
    expected_type: type[Exception] = PostgresIndexError
    if condition == "model":
        monkeypatch.setattr(
            pair.query,
            "config",
            SimpleNamespace(embedding_model="unsupported", embedding_dim=DIM),
        )
        expected_type = FactVectorError
    elif condition == "graded_search":
        expected_type = SemanticEvidenceError

    releases: Mock | None = None
    with contextlib.ExitStack() as cleanup:
        if condition in {"space", "model"}:
            with pytest.raises(expected_type) as raised:
                PostgresIndex(transactions, pair, space=space)
        else:
            index = PostgresIndex(
                transactions,
                pair,
                space=space,
                query_wait=0.5 if condition == "timeout" else QUERY_SECONDS,
            )
            cleanup.callback(index.close)
            release = index._query_slots.release
            releases = Mock(wraps=release)
            monkeypatch.setattr(index._query_slots, "release", releases)
            if condition == "shutdown":
                index.request_close()
                result = index.project(state(UUID(int=0), "quartz"))
                assert result == ProjectionFailed(code)
                assert isinstance(result, QueryEmbeddingError) is fallback
                releases.assert_not_called()
                store.read.assert_not_called()
                return
            if condition == "closed":
                index.close()
            elif condition == "busy":
                for _ in range(pg_index.QUERY_WORKERS):
                    assert index._query_slots.acquire(blocking=False)
                    cleanup.callback(release)
            elif condition == "timeout":
                pair.query.hold_from = 1
                cleanup.callback(pair.query.release.set)
            elif condition == "start_refusal":
                monkeypatch.setattr(threading.Thread, "start", _refuse_start)
            elif condition in {
                "serialisation",
                "missing_result",
                "representation_error",
                "representation_assertion",
            }:

                async def invalid_result(text: str) -> list[float] | None:
                    if condition == "representation_error":
                        raise FactVectorError()
                    if condition == "representation_assertion":
                        raise AssertionError(CANARY)
                    return [0.0] if condition == "serialisation" else None

                monkeypatch.setattr(index._query, "embed_text", invalid_result)
            elif condition.startswith("runner_cleanup"):
                close_runner = asyncio.Runner.close

                def broken_cleanup(runner: asyncio.Runner) -> None:
                    close_runner(runner)
                    if condition == "runner_cleanup_embedding_error":
                        raise EmbeddingError("embedding_unavailable")
                    raise RuntimeError(CANARY)

                monkeypatch.setattr(asyncio.Runner, "close", broken_cleanup)
            elif condition.startswith("embedding_"):

                async def provider_error(texts: list[str], /) -> list[list[float]]:
                    provider_code = (
                        CANARY if condition == "embedding_unknown" else condition
                    )
                    raise EmbeddingError(
                        cast(EmbeddingCode, provider_code), "SYNTHETIC"
                    )

                monkeypatch.setattr(pair.query, "create_batch", provider_error)

            query = {"invalid_query": "\ud800", "oversized_query": "x" * 8193}.get(
                condition, "quartz"
            )
            partitions = (
                ("missing separator",)
                if condition == "invalid_partitions"
                else (key(),)
            )
            with pytest.raises(expected_type) as raised:
                if condition == "partitioned_clear":
                    index.clear(partitions)
                elif condition == "graded_search":
                    index.search_with_evidence(query, 256, partitions, frozenset())
                else:
                    index.search(
                        query,
                        0 if condition == "invalid_limit" else 10,
                        partitions,
                        **_CURRENT,
                    )
            if condition == "timeout":
                assert pair.query.entered.wait(5)
                releases.assert_not_called()
            if condition in {"busy", "start_refusal"}:
                assert pair.query.calls == 0

    assert raised.value.args == (code,)
    assert isinstance(raised.value, QueryEmbeddingError) is fallback
    if not fallback:
        assert type(raised.value) is expected_type
    assert raised.value.__cause__ is raised.value.__context__ is None
    assert store.read.call_count == int(condition in {"store", "graded_search"})
    if releases is not None:
        no_slot = {
            "invalid_query",
            "oversized_query",
            "invalid_limit",
            "invalid_partitions",
            "closed",
            "busy",
            "partitioned_clear",
        }
        assert releases.call_count == int(condition not in no_slot)


def test_retrieve_logs_exactly_the_query_embedding_codes() -> None:
    """A code added here is logged by retrieve only once
    ``QueryEmbeddingCode`` names it; until then it is unrecognised."""
    assert {code.value for code in QueryEmbeddingCode} - {
        "query_embedding_unrecognised"
    } == _QUERY_EMBEDDING_CODES


# --- Width, clear and what reaches a log ---------------------------------------


def test_a_fact_at_the_maximum_scope_width_projects_and_is_found(
    world: World,
) -> None:
    segments = [f'{{"id":"s{n:02d}","kind":"project"}}' for n in range(16)]
    scopes = ["[" + ",".join(segments[:n]) + "]" for n in range(17)]
    index = world.index()
    fact = world.fact("deep water", scopes[-1])
    assert index.project(state(fact, "deep water", scopes[-1])) == FactProjected()
    assert index.coverage_audit(key(scopes[-1])).present == {str(fact)}
    found = graded(index, "deep water", *(key(scope) for scope in scopes))
    assert found[key(scopes[-1])] == (True, 1, [fact])
    assert sum(count for _, count, _ in found.values()) == 1
    assert index.search("deep water", 5, tuple(key(s) for s in scopes), **_CURRENT) == (
        fact,
    )


def test_clear_empties_both_tables_and_leaves_the_attic_search(world: World) -> None:
    index = world.index()
    fact = world.fact("cleared")
    assert index.project(state(fact, "cleared")) == FactProjected()
    world.admin(
        "INSERT INTO attic_payloads (evidence_id, payload, digest) VALUES (?, ?, ?)",
        str(uuid4()), b"x", hashlib.sha256(b"x").digest(),
    )  # fmt: skip
    world.admin("INSERT INTO attic_search (payload_id) SELECT id FROM attic_payloads")
    with pytest.raises(PostgresIndexError, match="clear_partitions_unsupported"):
        index.clear((key(),))
    index.clear(None)
    assert world.admin(
        "SELECT (SELECT count(*) FROM fact_state), (SELECT count(*) FROM fact_chunk),"
        " (SELECT count(*) FROM attic_search)"
    ) == [(0, 0, 1)]


def test_no_body_or_vector_reaches_a_log_or_an_error(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """The canary body, and every spelling of its vector: as the stub
    returned it, as the index sent it, as PostgreSQL prints it. A store
    error carrying the canary is translated, not forwarded."""
    caplog.set_level(logging.DEBUG)
    body = f"{CANARY} in the body."  # one unit: the stub sees the body twice
    pair = Pair()
    index = world.index(pair)
    fact = world.fact(body)
    world.enqueue(fact)
    assert deliver(world, index).delivered == 1
    pair.projection.fail = CANARY
    world.admin("DELETE FROM fact_chunk")
    assert index.project(state(fact, body)) == ProjectionFailed("embedding_unavailable")
    broken = world.index(store=Recording(world.store, world.gate, fail="DELETE"))
    with pytest.raises(PostgresIndexError) as raised:
        broken.project(state(fact, body))
    assert raised.value.args == ("index_store_failed",)
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    shown = "".join(traceback.format_exception(raised.value))
    raw = deterministic_vector(body)
    ((stored,),) = world.admin("SELECT pooled::text FROM fact_state")
    spellings = {repr(x) for x in raw + quantize_unit(raw, DIM) if x}
    spellings |= {c for c in stored.strip("[]").split(",") if c.strip("-") != "0"}
    text = caplog.text + shown
    assert CANARY not in text
    assert len(spellings) > 3 and not [c for c in spellings if c in text]


# The query vector's own canary component, in every spelling it can take.
QUERY_CANARY = 0.11223344556677889


def _spellings(vector: list[float]) -> set[str]:
    """Each non-zero component as the stub returned it, as the index sends
    it (normalised, then float32) and as float32's shortest decimal."""
    found = {repr(x) for x in vector if x}
    for sent in quantize_unit(vector, DIM):
        if sent:
            found.add(repr(sent))
            found.add(
                next(
                    text
                    for text in (f"{sent:.{n}g}" for n in range(1, 10))
                    if f32(float(text)) == sent
                )
            )
    return found


def test_no_query_or_query_vector_reaches_a_log_or_an_error(
    world: World,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Graded and plain searches whose calls stall, then fail late quoting
    the query; a store failure under a search. The workers are joined
    before the logs, the captured output and every chain are read."""
    caplog.set_level(logging.DEBUG)
    escaped: list[str] = []  # anything a query thread failed to handle
    monkeypatch.setattr(
        threading,
        "excepthook",
        lambda args: escaped.append(
            "".join(traceback.format_exception(args.exc_value))
        ),
    )
    vector = [QUERY_CANARY, 0.5123456789012345] + [0.0] * (DIM - 2)
    pair = Pair(query=Stub(lambda text: vector))
    pair.query.hold_from, pair.query.late = 1, True
    index = world.index(pair, query_wait=0.2)
    failing = Recording(world.store, world.gate, fail="SELECT")
    broken = world.index(Pair(query=Stub(lambda text: vector)), store=failing)
    query = f"{CANARY} query"
    shown: list[str] = []
    for call in (
        lambda: index.search_with_evidence(query, 256, (key(),), frozenset()),
        lambda: index.search(query, 10, (key(),), **_CURRENT),
        lambda: broken.search_with_evidence(query, 256, (key(),), frozenset()),
        lambda: broken.search(query, 10, (key(),), **_CURRENT),
    ):
        with pytest.raises(Exception) as raised:
            call()
        assert raised.value.__cause__ is None and raised.value.__context__ is None
        shown.append("".join(traceback.format_exception(raised.value)))
    # Both searches reached their SQL with the canary vector bound: S1
    # (graded, its score a sub-select), then S2 (plain).
    bound = vector_text(quantize_unit(vector, DIM))
    assert [
        ("FROM fact_chunk c WHERE c.fact_id = s.fact_id" in sql, value)
        for sql, value in failing.queried
    ] == [(True, bound), (False, bound)]
    pair.query.release.set()
    workers = [*index._query_threads, *broken._query_threads]
    index.close()  # joins both abandoned calls, which failed late
    broken.close()
    # The two abandoned calls' handles were kept; no query thread is left.
    assert len(workers) >= 2 and not any(t.is_alive() for t in workers)
    assert "cairn-query-embedding" not in [t.name for t in threading.enumerate()]
    assert pair.query.calls == 2 and all(f.is_set() for _, f in pair.query.held)
    out, err = capfd.readouterr()
    text = caplog.text + "".join(shown + escaped) + out + err
    assert CANARY not in text
    spellings = _spellings(vector)
    assert len(spellings) >= 5 and not [s for s in spellings if s in text]


def test_a_query_that_cannot_be_encoded_is_refused_without_its_text(
    world: World,
) -> None:
    pair = Pair()
    index = world.index(pair)
    query = f"{CANARY} \udc80 lone surrogate"
    for call in (
        lambda: index.search(query, 10, (key(),), **_CURRENT),
        lambda: index.search_with_evidence(query, 256, (key(),), frozenset()),
        lambda: index.search(
            "q", 10, (key(f'[{{"id":"{CANARY}\udc80"}}]'),), **_CURRENT
        ),
    ):
        with pytest.raises((PostgresIndexError, SemanticEvidenceError)) as raised:
            call()
        assert raised.value.__cause__ is None and raised.value.__context__ is None
        assert CANARY not in "".join(traceback.format_exception(raised.value))
        assert "\\udc80" not in repr(raised.value.args)
    assert pair.query.calls == 0


# --- Design note 2b, decision 7: the test embedder -----------------------------


def test_the_test_embedder_is_fixed_and_lets_a_spelling_variant_match(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = "d2967f28a5fc1b68de4c3fffe12952ea3154f71c4bec1db474a773541318afd1"
    for text in ("colour", "Colour"):  # case-folded
        stored = vector_text(deterministic_vector(text)).encode()
        assert hashlib.sha256(stored).hexdigest() == pinned
    for short in ("a", "abfs"):  # no trigram; two trigrams that cancel
        expected = int.from_bytes(hashlib.sha256(short.encode()).digest(), "big")
        assert deterministic_vector(short) == [
            1.0 if n == expected % DIM else 0.0 for n in range(DIM)
        ]
    assert overlap("colour", "color") == overlap("color", "colour") == 0

    def refused(*args: object, **kwargs: object) -> None:
        raise AssertionError("a socket was opened")

    with monkeypatch.context() as patched:  # the embedder alone, no event loop
        patched.setattr(socket, "socket", refused)
        call = DeterministicEmbedder().create_batch(["colour", "a"])
        with pytest.raises(StopIteration) as done:
            call.send(None)
    assert done.value.value == [
        deterministic_vector("colour"),
        deterministic_vector("a"),
    ]
    colour, color = deterministic_vector("colour"), deterministic_vector("color")
    assert (1 + sum(a * b for a, b in zip(colour, color, strict=True))) / 2 > 0.6
    index = world.index(build_deterministic_embedding("test"))
    fact = world.fact("colour")
    assert index.project(state(fact, "colour")) == FactProjected()
    evidence = index.search_with_evidence("color", 256, (key(),), everyone())
    (grade,) = evidence.partitions[0].grades
    assert (grade.fact_id, grade.score > 0.6) == (fact, True)


@pytest.mark.postgres
def test_the_test_embedder_is_refused_in_production_and_neither_pairing_crosses(
    ) -> None:  # fmt: skip
    """Each embedder only with its own space: either crossing would give
    one embedder's rows the other's identity (security review r1)."""
    with pytest.raises(DeterministicEmbedderRefused):
        build_deterministic_embedding("production")
    production = OpenAIEmbedding(
        "sk-synthetic-6d1f", base_url="https://stub.invalid/v1"
    )
    # Held directly, by any other container, or mixed: every embedder of
    # the pair is judged, the query's and the projection's alike.
    deterministic = DeterministicEmbedder()
    none: Any = None  # no transactions: construction alone is under test
    both = (EMBEDDING_SPACE, TEST_EMBEDDING_SPACE)
    cases: list[tuple[Any, tuple[str, ...], str | None]] = [
        (DeterministicEmbedding(), (EMBEDDING_SPACE,), TEST_EMBEDDING_SPACE),
        (production, (TEST_EMBEDDING_SPACE,), EMBEDDING_SPACE),
        (Pair(deterministic, deterministic), (EMBEDDING_SPACE,), None),  # type: ignore[arg-type]
        (Pair(production.query, production.projection), (TEST_EMBEDDING_SPACE,), None),  # type: ignore[arg-type]
        (Pair(production.query, deterministic), both, None),  # type: ignore[arg-type]
        (Pair(deterministic, production.projection), both, None),  # type: ignore[arg-type]
    ]
    for embedding, wrong, right in cases:
        for space in wrong:
            with pytest.raises(PostgresIndexError, match="embedding_space_refused"):
                PostgresIndex(none, embedding, space=space)
        if right is not None:
            PostgresIndex(none, embedding, space=right).close()
    assert production.query._client.is_closed()


# --- The re-timing at a production-sized corpus --------------------------------


# The three production-sized corpora (4,000 facts, eight chunks each, 34 scopes):
# the plan's case, 17 scopes holding half; one heavy scope holding a
# quarter, requested alone; and the plan's case with four facts of 2,048
# chunks among the requested ones, whose sub-select scans every chunk.
PRODUCTION_SIZE_CASES: dict[str, tuple[Callable[[int], int], int, int]] = {
    "half": (lambda n: n % 34, 17, 0),
    "heavy": (lambda n: 0 if n < 1000 else 1 + n % 33, 1, 0),
    "long": (lambda n: n % 34, 17, 4),
}


@pytest.mark.skipif(
    os.environ.get("CAIRN_PG_INDEX_TIMING") != "1",
    reason="the re-timing runs with CAIRN_PG_INDEX_TIMING=1",
)
@pytest.mark.parametrize("case", PRODUCTION_SIZE_CASES)
def test_production_size_timing(
    world: World, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    """Both searches through PostgresIndex, chunk cosines to the query
    spread over [-0.3, 0.9] (dense hits), as the note 1 probe's informal
    series. The query embedding is an instant stub; the timer runs from the
    call to its answer. Three warm-up calls, then 30, after VACUUM ANALYZE.
    The plan printed is EXPLAIN (ANALYZE, BUFFERS) of the statement the
    store was handed for the last graded call, with its binds: the
    registered S1, as it ships."""
    place, requested_scopes, long_facts = PRODUCTION_SIZE_CASES[case]
    generator = random.Random(73)
    noise = []
    for _ in range(64):
        raw = [0.0] + [generator.gauss(0, 1) for _ in range(DIM - 1)]
        size = math.hypot(*raw)
        noise.append([x / size for x in raw])
    levels = [-0.3 + 1.2 * k / 99 for k in range(100)]
    texts = [
        [literal([c] + [math.sqrt(1 - c * c) * x for x in r[1:]]) for c in levels]
        for r in noise
    ]
    scopes = [f'[{{"id":"k{n:02d}","kind":"project"}}]' for n in range(34)]
    recording = Recording(world.store, world.gate)
    index = world.index(Pair(query=Stub(lambda text: E0)), store=recording)
    world.admin("SELECT 1")
    facts = [(str(uuid4()), scopes[place(n)], 8) for n in range(4000)]
    facts += [(str(uuid4()), scopes[n], 2048) for n in range(long_facts)]
    with world.connection.cursor() as cursor:
        with cursor.copy(
            "COPY facts (fact_id, realm_id, scope_segments, body, trust, "
            "classification, assertion_id, recorded_at) FROM STDIN"
        ) as copy:
            for n, (fact, scope, _) in enumerate(facts):
                body = f"fact {n}".encode()
                row = (fact, REALM, scope, body, "validated", "internal")
                copy.write_row((*row, str(uuid4()), AT))
        with cursor.copy(
            "COPY fact_state (fact_id, identity, space, fingerprint, slot_count, pooled) "
            "FROM STDIN"
        ) as copy:
            for fact, _, chunks in facts:
                pooled = generator.choice(generator.choice(texts))
                digest = hashlib.sha256(fact.encode()).hexdigest()
                copy.write_row(
                    (fact, index.identity, index.space, digest, chunks, pooled)
                )
        with cursor.copy(
            "COPY fact_chunk (fact_id, ordinal, embedding) FROM STDIN"
        ) as copy:
            for fact, _, chunks in facts:
                for ordinal in range(chunks):
                    chunk = generator.choice(generator.choice(texts))
                    copy.write_row((fact, ordinal, chunk))
    world.admin("VACUUM ANALYZE")
    requested = tuple(key(scope) for scope in scopes[:requested_scopes])
    series: dict[str, Any] = {
        "case": case,
        "facts": len(facts),
        "chunks": sum(chunks for _, _, chunks in facts),
        "requested_facts": sum(scope in scopes[:requested_scopes] for _, scope, _ in facts),
    }  # fmt: skip
    load = [os.getloadavg()[0]]

    def graded_count() -> int:
        evidence = index.search_with_evidence("q", 256, requested, everyone())
        return sum(p.eligible_count for p in evidence.partitions)

    def plain_count() -> int:
        return len(index.search("q", 100, requested, **_CURRENT))

    for name, call in (("graded", graded_count), ("plain", plain_count)):
        samples = []
        for run in range(33):
            recording.queried.clear()
            started = time.perf_counter()
            answer = call()
            if run >= 3:
                samples.append((time.perf_counter() - started) * 1000)
            if name == "graded":
                (sent, bound), _ = recording.bound
                recording.bound.clear()
            else:
                recording.bound.clear()
        samples.sort()
        series[name] = {
            "n": len(samples),
            "p50_ms": round(statistics.median(samples), 2),
            "p95_ms": round(samples[math.ceil(0.95 * len(samples)) - 1], 2),
            "max_ms": round(samples[-1], 2),
            "answer": answer,
        }
    load.append(os.getloadavg()[0])
    # The statement handed to the store is the registered S1 at its site.
    (registered,) = [
        entry
        for entry in load_document()["statements"]
        if entry["sites"]
        == ["src/cairn/projection/pg_index.py::PostgresIndex._graded#1"]
    ]
    assert list(normalise(sent)[0].segments) == registered["text"]
    plan = world.admin("EXPLAIN (ANALYZE, BUFFERS) " + sent, *bound)
    with capsys.disabled():
        print(json.dumps({**series, "load_1min_before_after": load}, indent=1))
        for (line,) in plan:
            print(re.sub(r"'\[[^']*\]'", "<q>", line)[:160])


# --- The embedding drift check (configured compatible provider) -------------


_DRIFT_WIDTH = 8


def _canary_round(*, tilt: float = 0.0, document_tilt: float = 0.0) -> CanaryVectors:
    """Four query and four document unit vectors. ``tilt`` turns every one
    towards another axis by that angle in radians (cosine ``cos(tilt)``
    against the untilted round); ``document_tilt`` the document side only."""

    def side(offset: int, angle: float) -> tuple[list[float], ...]:
        vectors = []
        for position in range(4):
            vector = [0.0] * _DRIFT_WIDTH
            vector[(position + offset) % _DRIFT_WIDTH] = math.cos(angle)
            vector[(position + offset + 1) % _DRIFT_WIDTH] = math.sin(angle)
            vectors.append(vector)
        return tuple(vectors)

    return CanaryVectors(side(0, tilt), side(4, tilt + document_tilt))


class _Rounds:
    """Scripted canary rounds: each call returns, or raises, the next."""

    def __init__(self, *rounds: object) -> None:
        self.rounds = list(rounds)
        self.calls = 0

    def __call__(self, *, pause: Any = None, finished: Any = None) -> object:
        self.calls += 1
        answer = self.rounds.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _drift_semantic(**changes: object) -> SemanticConfig:
    fields: dict[str, Any] = {
        "enabled": True,
        "base_url": "http://127.0.0.1:1/v1",
        "model": "site-model",
        "model_revision": "revision-one",
        "native_dimension": _DRIFT_WIDTH,
        "dimension": _DRIFT_WIDTH,
        "retrieve_similarity_floor": 0.60,
        "query_prefix": "q: ",
        "document_prefix": "d: ",
        "max_input_bytes": 520,
        **changes,
    }
    return SemanticConfig(**fields)


class _DriftStore:
    """The drift references and drift rows of one space, as the store keeps
    them, for an index on a store double; the tests on PostgreSQL below
    hold the real statements."""

    def __init__(self) -> None:
        self.references: CanaryVectors | None = None
        self.rows: dict[str, tuple[str, str, float, int]] = {}

    def attach(self, monkeypatch: pytest.MonkeyPatch, index: PostgresIndex) -> None:
        def drift() -> list[Any]:
            return list(self.rows.values())

        def read() -> tuple[list[Any], list[Any], bool]:
            rows = (
                []
                if self.references is None
                else list(pg_index._reference_rows(self.references))
            )
            return rows, drift(), False

        def store(references: CanaryVectors) -> None:
            self.references = references

        def write(row: tuple[str, str, float, int] | None) -> None:
            self.rows.pop("pending", None)
            if row is not None and row[0] not in self.rows:
                self.rows[row[0]] = row

        monkeypatch.setattr(index, "_read_drift_store", read)
        monkeypatch.setattr(index, "_read_drift_rows", drift)
        monkeypatch.setattr(index, "_store_references", store)
        monkeypatch.setattr(index, "_write_drift", write)


def _drift_embedding(
    monkeypatch: pytest.MonkeyPatch,
    rounds: _Rounds | None = None,
    *,
    reply: Callable[[Any], Any] | None = None,
    **changes: object,
) -> CompatibleEmbedding:
    """The configured provider, unpaced, its rounds scripted by ``rounds``
    or its requests answered by ``reply``; nothing leaves the process."""
    semantic = _drift_semantic(**changes)
    recipe = EmbeddingRecipe(
        route="compatible",
        endpoint="http://127.0.0.1:1/v1/embeddings",
        model="site-model",
        model_revision=cast(str, semantic.model_revision),
        response_model="site-model",
        native_dimension=_DRIFT_WIDTH,
        dimension=_DRIFT_WIDTH,
        dimension_mode="exact",
        query_prefix=semantic.query_prefix,
        document_prefix=semantic.document_prefix,
        max_input_bytes=520,
    )
    if reply is not None:
        monkeypatch.setattr(
            embedding_module,
            "_http_transport",
            lambda **_: httpx2.MockTransport(reply),
        )
    monkeypatch.setattr(pg_index, "CANARY_REQUEST_SECONDS", 0.0)
    embedding = CompatibleEmbedding(
        recipe,
        semantic,
        Path("/nonexistent"),
        forbidden=lambda: Forbidden(Path("/nonexistent")),
    )
    if rounds is not None:
        monkeypatch.setattr(embedding, "canary_vectors", rounds)
    return embedding


@contextlib.contextmanager
def _drift_index(
    monkeypatch: pytest.MonkeyPatch,
    rounds: _Rounds | None = None,
    *,
    reply: Callable[[Any], Any] | None = None,
    stored: _DriftStore | None = None,
    **changes: object,
) -> Iterator[PostgresIndex]:
    """A configured index on a store double, its drift references and
    record kept by ``stored`` (a fresh one by default). ``rounds`` scripts
    whole canary rounds; ``reply`` instead answers each request on the
    wire."""
    embedding = _drift_embedding(monkeypatch, rounds, reply=reply, **changes)
    recipe = embedding.recipe
    store = Mock(spec=CatalogueStore)
    store.read.side_effect = StoreError(CANARY)
    transactions = CatalogueTransactions(
        store, writer_gate=threading.Lock(), clock=lambda: NOW, uuid_factory=uuid4
    )
    index = PostgresIndex(transactions, embedding, space=recipe.space, recipe=recipe)
    monkeypatch.setattr(index, "check_space", lambda: None)
    (_DriftStore() if stored is None else stored).attach(monkeypatch, index)
    try:
        yield index
    finally:
        index.close()


def _wire_reply(vector: Callable[[str, int], list[float]]) -> Callable[[Any], Any]:
    """A provider answering request ``n`` for ``text`` with ``vector(text, n)``."""
    served = 0

    def reply(request: Any) -> Any:
        nonlocal served
        (text,) = json.loads(request.content)["input"]
        answer = vector(text, served)
        served += 1
        body = {"model": "site-model", "data": [{"index": 0, "embedding": answer}]}
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(body).encode()))

    return reply


def _axis(position: int) -> list[float]:
    vector = [0.0] * _DRIFT_WIDTH
    vector[position % _DRIFT_WIDTH] = 1.0
    return vector


def test_the_first_start_takes_references_only_when_two_rounds_agree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two rounds a fourth decimal apart agree; two a degree apart do not,
    and the start is retried as ``embedding_unstable`` with nothing kept."""
    rounds = _Rounds(
        _canary_round(),
        _canary_round(tilt=math.radians(1)),
        _canary_round(),
        _canary_round(tilt=1e-4),
    )
    with _drift_index(monkeypatch, rounds) as index:
        assert index.checks_drift
        assert index.start() == pg_index.EMBEDDING_UNSTABLE
        assert pg_index.EMBEDDING_UNSTABLE in pg_index.RETRYABLE_STARTUP_REFUSALS
        assert index._references is None and index.reference_agreement is None
        assert index.start() is None
        assert rounds.calls == 4
        assert index.reference_agreement == pytest.approx(math.cos(1e-4))
        assert index._references == _canary_round()


@pytest.mark.parametrize("prefixes", ["distinct", "equal"])
def test_a_provider_alternating_between_two_models_is_not_taken_as_stable(
    monkeypatch: pytest.MonkeyPatch, prefixes: str
) -> None:
    """Requests alternate between two replicas whose models differ: each
    round starts one request later, so every canary meets the other replica
    in the second round, and the start is refused as unstable."""
    texts = [*EMBEDDING_CANARIES]

    def vector(text: str, served: int) -> list[float]:
        canary = next(i for i, t in enumerate(texts) if text.endswith(t))
        return _axis(canary + 4 * (served % 2))

    document = "q: " if prefixes == "equal" else "d: "
    with _drift_index(
        monkeypatch, reply=_wire_reply(vector), document_prefix=document
    ) as index:
        assert index.start() == pg_index.EMBEDDING_UNSTABLE


def test_a_stable_provider_is_compared_by_canary_whatever_the_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each canary and side has its own vector; the rotated rounds return
    them by canary, so a steady provider agrees exactly and then matches."""

    def vector(text: str, served: int) -> list[float]:
        canary = next(i for i, t in enumerate(EMBEDDING_CANARIES) if text.endswith(t))
        return _axis(canary + (4 if text.startswith("d: ") else 0))

    with _drift_index(monkeypatch, reply=_wire_reply(vector)) as index:
        assert index.start() is None
        assert index.reference_agreement == 1.0
        assert index.check_drift().outcome == "match"


def test_a_serving_check_matches_confirms_and_holds_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Noise is a match; one round below the threshold that the next round
    does not repeat is unconfirmed; two are drift, which refuses search and
    projection with ``embedding_drift`` until a restart, asking nothing more
    of the provider."""
    far = _canary_round(document_tilt=math.radians(5))
    rounds = _Rounds(
        _canary_round(),
        _canary_round(),
        _canary_round(tilt=1e-3),
        far,
        _canary_round(),
        far,
        far,
    )
    with _drift_index(monkeypatch, rounds) as index:
        assert index.start() is None
        match = index.check_drift()
        assert match.outcome == "match"
        assert match.similarity == pytest.approx(math.cos(1e-3))
        unconfirmed = index.check_drift()
        assert unconfirmed.outcome == "unconfirmed"
        assert unconfirmed.similarity == pytest.approx(math.cos(math.radians(5)))
        assert unconfirmed.canary == 4  # the document side's first canary
        assert index.refusal is None
        drift = index.check_drift()
        assert (drift.outcome, drift.canary) == ("drift", 4)
        assert index.refusal == pg_index.EMBEDDING_DRIFT
        assert rounds.calls == 7 and not rounds.rounds
        assert index.check_drift().outcome == "held"
        assert rounds.calls == 7
        # The refusal is permanent: a later start asks the provider nothing.
        assert index.start() == pg_index.EMBEDDING_DRIFT
        assert rounds.calls == 7
        assert index.project(state(UUID(int=1), "quartz")) == ProjectionFailed(
            pg_index.EMBEDDING_DRIFT
        )
        with pytest.raises(QueryEmbeddingError) as raised:
            index.search("quartz", 5, (f"{REALM}\n{ROOT}",), **_CURRENT)
        assert cast(Any, raised.value).code == pg_index.EMBEDDING_DRIFT
        assert QueryEmbeddingCode(pg_index.EMBEDDING_DRIFT)


@pytest.mark.parametrize("settled", ["drift", "unconfirmed"])
def test_an_unanswered_confirmation_keeps_the_mismatch_until_a_round_answers(
    monkeypatch: pytest.MonkeyPatch, settled: str
) -> None:
    """A mismatch whose confirming round is refused (a rate limit, an
    outage) is ``suspected`` and kept: the next answered round settles it,
    as drift if it is below the threshold too, as unconfirmed if not. A
    round that goes unanswered meanwhile keeps it."""
    far = _canary_round(tilt=math.radians(10))
    after = far if settled == "drift" else _canary_round()
    rounds = _Rounds(
        _canary_round(),
        _canary_round(),
        far,
        EmbeddingError("embedding_unavailable"),
        EmbeddingError("embedding_unavailable"),
        after,
    )
    with _drift_index(monkeypatch, rounds) as index:
        assert index.start() is None
        for _ in range(2):
            suspected = index.check_drift()
            assert suspected.outcome == "suspected"
            assert suspected.code == "embedding_unavailable"
            assert suspected.similarity == pytest.approx(math.cos(math.radians(10)))
            assert index.refusal is None
        result = index.check_drift()
        assert result.outcome == settled
        assert not rounds.rounds
        assert index.refusal == (
            pg_index.EMBEDDING_DRIFT if settled == "drift" else None
        )


@pytest.mark.parametrize(
    ("code", "fault"),
    [
        ("embedding_unavailable", None),
        ("embedding_unavailable", "unreachable"),
        ("embedding_unavailable", "content"),
        ("embedding_invalid", None),
    ],
)
def test_a_provider_failure_is_unavailable_and_never_drift(
    monkeypatch: pytest.MonkeyPatch, code: EmbeddingCode, fault: ProviderFault | None
) -> None:
    """An outage or a short or malformed answer leaves search as it was,
    whatever the failure tells delivery about the next request."""
    rounds = _Rounds(
        _canary_round(), _canary_round(), EmbeddingError(code, fault=fault)
    )
    with _drift_index(monkeypatch, rounds) as index:
        assert index.start() is None
        result = index.check_drift()
        assert (result.outcome, result.code) == ("unavailable", code)
        assert index.refusal is None


def test_rounds_are_paced_and_end_at_their_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    times: list[float] = []

    def vector(text: str, served: int) -> list[float]:
        times.append(time.monotonic())
        return _axis(0)

    with _drift_index(monkeypatch, reply=_wire_reply(vector)) as index:
        monkeypatch.setattr(pg_index, "CANARY_REQUEST_SECONDS", 0.05)
        assert index.start() is None
        assert len(times) == 16
        gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
        # Paced within a round and across the boundary between rounds.
        assert min(gaps) >= 0.045
        # A round past its deadline asks nothing more and is unavailable:
        # at 0.05 s a request, a 0.12 s deadline ends it after two or three.
        monkeypatch.setattr(pg_index, "DRIFT_ROUND_SECONDS", 0.12)
        result = index.check_drift()
        assert (result.outcome, result.code) == ("unavailable", "embedding_unavailable")
        assert 17 <= len(times) < 24


@pytest.mark.parametrize("prefixes", ["distinct", "equal"])
def test_a_provider_limiting_a_rolling_window_accepts_every_round(
    monkeypatch: pytest.MonkeyPatch, prefixes: str
) -> None:
    """A provider refusing a fifth request arriving within four pacing
    intervals (a rolling window by its own clock, with a tenth of slack).
    Requests take varying time to arrive: the first and one mid-round
    request a little under a pacing interval more than the rest, and one
    request in the second round fails, which fails the start. The pace runs
    from each request's end, so the start's rounds, its retry and a check
    are all answered without a refusal."""
    pace = 0.1
    window = 0.36  # four intervals, less a tenth
    per_round = 8 if prefixes == "distinct" else 4
    slow = {0: 0.08, 2: 0.08}  # extra transit before arrival
    failing = per_round + 1  # the second round's second request
    arrived: list[float] = []
    refused = 0

    def reply(request: Any) -> Any:
        nonlocal refused
        number = len(arrived) + refused
        time.sleep(slow.get(number, 0.0))
        now = time.monotonic()
        if sum(1 for at in arrived if at > now - window) >= 4:
            refused += 1
            return httpx2.Response(429, stream=httpx2.ByteStream(b""))
        arrived.append(now)
        if number == failing:
            return httpx2.Response(503, stream=httpx2.ByteStream(b""))
        body = {"model": "site-model", "data": [{"index": 0, "embedding": _axis(0)}]}
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(body).encode()))

    document = "q: " if prefixes == "equal" else "d: "
    with _drift_index(monkeypatch, reply=reply, document_prefix=document) as index:
        monkeypatch.setattr(pg_index, "CANARY_REQUEST_SECONDS", pace)
        assert index.start() == "embedding_unavailable"  # the failed request
        assert index.start() is None  # the retry
        assert index.check_drift().outcome == "match"
        assert refused == 0
        assert len(arrived) == (failing + 1) + 2 * per_round + per_round


def test_a_query_in_flight_when_drift_is_confirmed_falls_back_to_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal is read again when the query's vector arrives: a vector
    embedded across the confirmation may be the changed model's."""
    far = _canary_round(tilt=math.radians(30))
    rounds = _Rounds(_canary_round(), _canary_round(), far, far)
    embedding_started, release = threading.Event(), threading.Event()

    async def embed_text(text: str, *, deadline: float | None = None) -> list[float]:
        embedding_started.set()
        release.wait(5)
        return _axis(0)

    with _drift_index(monkeypatch, rounds) as index:
        assert index.start() is None
        monkeypatch.setattr(index._query, "embed_text", embed_text)
        outcome: list[object] = []

        def search() -> None:
            try:
                outcome.append(
                    index.search("quartz", 5, (f"{REALM}\n{ROOT}",), **_CURRENT)
                )
            except Exception as error:
                outcome.append(error)

        searching = threading.Thread(target=search)
        searching.start()
        assert embedding_started.wait(5)
        assert index.check_drift().outcome == "drift"
        release.set()
        searching.join(5)
        (error,) = outcome
        assert isinstance(error, QueryEmbeddingError)
        assert cast(Any, error).code == pg_index.EMBEDDING_DRIFT


def test_prepared_evidence_is_not_scored_once_drift_is_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    far = _canary_round(tilt=math.radians(30))
    rounds = _Rounds(_canary_round(), _canary_round(), far, far)

    async def embed_text(text: str, *, deadline: float | None = None) -> list[float]:
        return _axis(0)

    with _drift_index(monkeypatch, rounds) as index:
        assert index.start() is None
        monkeypatch.setattr(index._query, "embed_text", embed_text)
        prepared = index.prepare_evidence("quartz", 5, (f"{REALM}\n{ROOT}",))
        assert index.check_drift().outcome == "drift"
        connection = Mock()
        with pytest.raises(SemanticEvidenceError):
            index.scored_evidence(connection, prepared, **_CURRENT)
        connection.execute.assert_not_called()


def _confirmed_drift(index: PostgresIndex) -> None:
    """Confirm drift from another thread, as the watcher would."""
    checking = threading.Thread(target=index.check_drift)
    checking.start()
    checking.join(5)
    assert index.refusal == pg_index.EMBEDDING_DRIFT


def test_recall_scoring_that_overlaps_a_confirmation_is_not_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Paused after the scoring guard, inside the graded read: drift is
    confirmed, the read returns, and its grades are not accepted."""
    far = _canary_round(tilt=math.radians(30))
    rounds = _Rounds(_canary_round(), _canary_round(), far, far)

    async def embed_text(text: str, *, deadline: float | None = None) -> list[float]:
        return _axis(0)

    with _drift_index(monkeypatch, rounds) as index:
        assert index.start() is None
        monkeypatch.setattr(index._query, "embed_text", embed_text)
        prepared = index.prepare_evidence("quartz", 5, (f"{REALM}\n{ROOT}",))

        def graded(*_: object) -> tuple[list[Any], list[Any]]:
            _confirmed_drift(index)
            return [], []

        monkeypatch.setattr(index, "_graded", graded)
        with pytest.raises(SemanticEvidenceError):
            index.scored_evidence(Mock(), prepared, **_CURRENT)


def test_retrieve_scoring_that_overlaps_a_confirmation_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Paused after the query vector returned: drift is confirmed, the
    scoring read returns a hit, and retrieve falls back instead."""
    far = _canary_round(tilt=math.radians(30))
    rounds = _Rounds(_canary_round(), _canary_round(), far, far)
    fact = str(UUID(int=7))
    with _drift_index(monkeypatch, rounds) as index:
        assert index.start() is None

        def query_vector(query: str) -> str:
            _confirmed_drift(index)
            return vector_text(_axis(0), dimension=_DRIFT_WIDTH)

        monkeypatch.setattr(index, "_query_vector", query_vector)
        store = cast(Mock, index._transactions.store)
        store.read.side_effect = None
        store.read.return_value = MagicMock()
        connection = store.read.return_value.__enter__.return_value
        connection.execute.return_value.fetchall.return_value = [
            (fact, hashlib.md5(ROOT.encode()).hexdigest(), "a" * 64, 0.9)
        ]
        with pytest.raises(QueryEmbeddingError) as raised:
            index.search("quartz", 5, (f"{REALM}\n{ROOT}",), **_CURRENT)
        assert cast(Any, raised.value).code == pg_index.EMBEDDING_DRIFT
        connection.execute.assert_called_once()


def test_a_projection_embedding_when_drift_is_confirmed_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Paused while the fact's vectors are embedded: drift is confirmed, the
    embedding returns, nothing is written and the failure keeps the row."""
    far = _canary_round(tilt=math.radians(30))
    rounds = _Rounds(_canary_round(), _canary_round(), far, far)
    written: list[str] = []
    with _drift_index(monkeypatch, rounds) as index:
        assert index.start() is None

        async def embed_local(body: str, representation: object) -> object:
            _confirmed_drift(index)
            return SimpleNamespace(vectors=[_axis(0)], pooled=_axis(0))

        monkeypatch.setattr(pg_index, "embed_local", embed_local)
        monkeypatch.setattr(index, "_whole", lambda *_: pg_index._Held(False))
        monkeypatch.setattr(
            index, "_replace", lambda fact_id, *_: written.append(fact_id)
        )
        result = index.project(state(UUID(int=1), "quartz"))
        assert result == ProjectionFailed(pg_index.EMBEDDING_DRIFT)
        assert written == []


def test_a_start_with_references_refuses_drift_without_refusing_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start that finds references judges as the serving check does:
    drift becomes the permanent refusal, which composition logs and serves
    by words; an outage stays retryable."""
    far = _canary_round(tilt=math.radians(30))
    rounds = _Rounds(
        _canary_round(),
        _canary_round(),
        EmbeddingError("embedding_unavailable"),
        far,
        far,
    )
    with _drift_index(monkeypatch, rounds) as index:
        assert index.start() is None
        index.refusal = "index_store_failed"  # as if a later start had failed
        assert index.start() == "embedding_unavailable"
        assert index.start() == pg_index.EMBEDDING_DRIFT
        assert index.refusal == pg_index.EMBEDDING_DRIFT


def test_drift_checks_apply_to_the_configured_provider_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = Mock(spec=CatalogueStore)
    transactions = CatalogueTransactions(
        store, writer_gate=threading.Lock(), clock=lambda: NOW, uuid_factory=uuid4
    )
    index = PostgresIndex(
        transactions, DeterministicEmbedding(), space=TEST_EMBEDDING_SPACE
    )
    try:
        assert not index.checks_drift
        assert index.check_drift().outcome == "skipped"
    finally:
        index.close()
    rounds = _Rounds(_canary_round())
    with _drift_index(monkeypatch, rounds) as configured:
        # Before a start has taken references, and while closing.
        assert configured.check_drift().outcome == "skipped"
        configured._references = _canary_round()
        configured.request_close()
        assert configured.check_drift().outcome == "skipped"
        assert rounds.calls == 0


# --- The drift check's references and record, stored (PostgreSQL) -----------


def _stored_index(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    rounds: _Rounds,
    *,
    store: Any = None,
    **changes: Any,
) -> PostgresIndex:
    """A configured index on the world's store, as one start of a server
    would build it: each call is another process's index."""
    embedding = _drift_embedding(monkeypatch, rounds, **changes)
    return world.index(
        embedding,
        space=embedding.recipe.space,
        store=store,
        recipe=embedding.recipe,
        clock=lambda: NOW,
    )


class _Hooked(_Rounds):
    """``_Rounds`` that runs ``before[n]`` as call ``n`` (from 1) begins."""

    def __init__(self, *rounds: object, before: dict[int, Callable[[], None]]) -> None:
        super().__init__(*rounds)
        self.before = before

    def __call__(self, *, pause: Any = None, finished: Any = None) -> object:
        hook = self.before.get(self.calls + 1)
        if hook is not None:
            hook()
        return super().__call__(pause=pause, finished=finished)


def _references_held(world: World) -> list[tuple[Any, ...]]:
    return world.admin(
        "SELECT space, side, canary, canary_sha256, vector, taken_at "
        "FROM embedding_reference ORDER BY space, side DESC, canary"
    )


def _drift_held(world: World) -> list[tuple[Any, ...]]:
    return world.admin(
        "SELECT space, state, detected_at, similarity, canary FROM embedding_drift "
        "ORDER BY space, state"
    )


def _indexed_vector(world: World, index: PostgresIndex) -> None:
    """One fact with a vector of the index's space, written past it."""
    world.rows(index, world.fact("quartz"), "quartz", _axis(0))


_NOT_HELD = EmbeddingDriftState("not_held")


def _shown(index: PostgresIndex, recording: Recording) -> EmbeddingDriftState:
    """What diagnose shows: it costs no read and agrees with the held gauge."""
    reads = recording.reads
    state = index.drift_state()
    assert recording.reads == reads
    assert (state.status == "held") is index.drift_hold
    return state


def test_the_drift_state_diagnose_shows_is_the_holding_row_from_memory(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Undetermined before a start, not held once it matched. After a drift
    confirmed at a start, held with the confirmed row as stored; a restart
    shows the same values and asks the provider nothing. ``rebuild-index``
    lifts it for the next start."""
    recording = Recording(world.store, world.gate)
    first = _stored_index(
        world,
        monkeypatch,
        _Rounds(_canary_round(), _canary_round()),
        store=recording,
    )
    assert _shown(first, recording) == EmbeddingDriftState("undetermined")
    assert first.start() is None
    _indexed_vector(world, first)
    assert _shown(first, recording) == _NOT_HELD
    far = _canary_round(document_tilt=math.radians(5))
    changed = _stored_index(world, monkeypatch, _Rounds(far, far), store=recording)
    assert changed.start() == pg_index.EMBEDDING_DRIFT
    ((_, state, detected, similarity, canary),) = _drift_held(world)
    assert (state, detected, canary) == ("confirmed", AT, 4)
    assert similarity == pytest.approx(math.cos(math.radians(5)))
    stored = EmbeddingDriftState("held", "confirmed", detected, similarity, canary)
    assert _shown(changed, recording) == stored
    reverted = _Rounds(_canary_round(), _canary_round())
    restarted = _stored_index(world, monkeypatch, reverted, store=recording)
    assert restarted.start() == pg_index.EMBEDDING_DRIFT
    assert reverted.calls == 0
    assert _shown(restarted, recording) == stored
    restarted.clear(None)
    lifted = _stored_index(world, monkeypatch, reverted, store=recording)
    assert lifted.start() is None
    assert _shown(lifted, recording) == _NOT_HELD


def test_the_drift_state_shows_a_pending_row_found_at_start_and_a_start_s_own(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pending row an earlier run left is held, as pending. So is a start
    whose own mismatch is unresolved, until a matching retry settles it. A
    mismatch awaiting confirmation while serving holds nothing."""
    recording = Recording(world.store, world.gate)
    first = _stored_index(
        world,
        monkeypatch,
        _Rounds(_canary_round(), _canary_round()),
        store=recording,
    )
    assert first.start() is None
    _indexed_vector(world, first)
    world.admin(
        "INSERT INTO embedding_drift VALUES (?, 'pending', ?, 0.5, 1)", first.space, AT
    )
    held = _stored_index(world, monkeypatch, _Rounds(), store=recording)
    assert held.start() == pg_index.EMBEDDING_DRIFT
    assert _shown(held, recording) == EmbeddingDriftState("held", "pending", AT, 0.5, 1)
    world.admin("DELETE FROM embedding_drift")
    far = _canary_round(tilt=math.radians(30))
    rounds = _Rounds(far, EmbeddingError("embedding_unavailable"), _canary_round())
    own = _stored_index(world, monkeypatch, rounds, store=recording)
    assert own.start() == "embedding_unavailable"
    ((_, state, detected, similarity, canary),) = _drift_held(world)
    assert state == "pending"
    assert _shown(own, recording) == EmbeddingDriftState(
        "held", "pending", detected, similarity, canary
    )
    assert own.start() is None
    assert _drift_held(world) == [] and _shown(own, recording) == _NOT_HELD
    serving = _stored_index(
        world,
        monkeypatch,
        _Rounds(_canary_round(), far, EmbeddingError("embedding_unavailable")),
        store=recording,
    )
    assert serving.start() is None
    assert serving.check_drift().outcome == "suspected"
    assert [r[1] for r in _drift_held(world)] == ["pending"]
    assert _shown(serving, recording) == _NOT_HELD


@pytest.mark.parametrize("refusal", ["index_store_failed", "embedding_unavailable"])
def test_the_drift_state_is_undetermined_while_a_start_is_refused_otherwise(
    world: World, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """Semantic search is refused, but not for drift: never ``not_held``,
    which would say that it answers."""
    index = _stored_index(
        world, monkeypatch, _Rounds(EmbeddingError("embedding_unavailable"))
    )
    if refusal == "index_store_failed":

        def fail() -> object:
            raise pg_index.PostgresIndexError("index_store_failed")

        monkeypatch.setattr(index, "_read_drift_store", fail)
    assert index.start() == refusal
    assert index.drift_state() == EmbeddingDriftState("undetermined")
    assert not index.drift_hold


def test_a_mismatch_open_at_a_refused_start_is_held_whatever_the_reason(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The confirming round is answered, but not validly, which no retry
    mends: the pending row is stored and the next start holds it, so this
    one shows it as held too. A refusal for rows that do not read back is
    about something else."""
    first = _stored_index(world, monkeypatch, _Rounds(_canary_round(), _canary_round()))
    assert first.start() is None
    far = _canary_round(tilt=math.radians(30))
    index = _stored_index(
        world, monkeypatch, _Rounds(far, EmbeddingError("embedding_invalid"))
    )
    assert index.start() == "embedding_invalid"
    ((_, kind, detected, similarity, canary),) = _drift_held(world)
    shown = EmbeddingDriftState("held", "pending", detected, similarity, canary)
    assert kind == "pending"
    assert index.drift_state() == shown and index.drift_hold
    index.refusal = pg_index.REBUILD_REQUIRED
    assert index.drift_state() == EmbeddingDriftState("undetermined")
    restarted = _stored_index(world, monkeypatch, _Rounds())
    assert restarted.start() == pg_index.EMBEDDING_DRIFT
    assert restarted.drift_state() == shown


def test_a_mismatch_becoming_drift_is_shown_as_held_throughout(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start is held by its open mismatch; its retry confirms it. At no
    attribute the retry writes does ``diagnose`` show anything but held."""
    first = _stored_index(world, monkeypatch, _Rounds(_canary_round(), _canary_round()))
    assert first.start() is None
    far = _canary_round(tilt=math.radians(30))
    index = _stored_index(
        world,
        monkeypatch,
        _Rounds(far, EmbeddingError("embedding_unavailable"), far, far),
    )
    assert index.start() == "embedding_unavailable"
    seen: list[str] = []

    class Watched(PostgresIndex):
        def __setattr__(self, name: str, value: object) -> None:
            super().__setattr__(name, value)
            if name in ("_hold", "_suspect", "refusal"):
                seen.append(self.drift_state().status)

    index.__class__ = Watched
    assert index.start() == pg_index.EMBEDDING_DRIFT
    assert len(seen) >= 3 and set(seen) == {"held"}


def test_references_are_stored_at_the_first_start_and_a_restart_matches_them(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first start's agreed round is stored, one row per side and
    canary with its text's digest and float64 components; the next start
    (another process) reads them, asks the provider one round, not two, and
    an unchanged provider matches them, at the start and while serving."""
    first = _stored_index(world, monkeypatch, _Rounds(_canary_round(), _canary_round()))
    assert first.start() is None
    assert first.reference_agreement == 1.0
    space = first.space
    rows = _references_held(world)
    assert len(rows) == 2 * len(EMBEDDING_CANARIES)
    expected = _canary_round()
    for row, (side, vectors) in zip(
        rows,
        [("query", v) for v in expected.query]
        + [("document", v) for v in expected.document],
        strict=True,
    ):
        position = row[2]
        assert row[:3] == (space, side, position)
        digest = hashlib.sha256(EMBEDDING_CANARIES[position].encode()).hexdigest()
        assert row[3] == digest
        assert list(struct.unpack(f"!{_DRIFT_WIDTH}d", row[4])) == vectors
        assert row[5] == AT
    assert _drift_held(world) == []
    _indexed_vector(world, first)
    rounds = _Rounds(_canary_round(tilt=1e-4), _canary_round())
    restarted = _stored_index(world, monkeypatch, rounds)
    assert restarted.start() is None
    assert rounds.calls == 1
    assert restarted.reference_agreement is None  # none taken
    assert restarted._references == _canary_round()
    assert restarted.check_drift().outcome == "match"
    assert _references_held(world) == rows
    assert not restarted.drift_hold


def test_drift_at_a_start_is_recorded_and_holds_after_the_provider_returns(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider changed while Cairn was stopped: the next start confirms
    drift against the stored references (its round, a pending row, then a
    confirming round), records it as confirmed and refuses search and
    projection with ``embedding_drift`` without refusing the start. The
    start after that reads the record and asks the provider nothing,
    although it answers as before again."""
    first = _stored_index(world, monkeypatch, _Rounds(_canary_round(), _canary_round()))
    assert first.start() is None
    _indexed_vector(world, first)
    far = _canary_round(document_tilt=math.radians(5))
    pending: list[list[tuple[Any, ...]]] = []
    rounds = _Hooked(far, far, before={2: lambda: pending.append(_drift_held(world))})
    changed = _stored_index(world, monkeypatch, rounds)
    assert changed.start() == pg_index.EMBEDDING_DRIFT
    ((row,),) = pending  # written before the confirming request
    assert row[1:3] == ("pending", AT) and row[4] == 4
    assert changed.refusal == pg_index.EMBEDDING_DRIFT
    assert pg_index.EMBEDDING_DRIFT not in pg_index.RETRYABLE_STARTUP_REFUSALS
    ((found, position),), failures = changed.take_drift_reports()
    assert found == pytest.approx(math.cos(math.radians(5)))
    assert (position, failures) == (4, 0)
    assert changed.drift_held is None and not changed.drift_retry_due
    assert changed.drift_hold
    ((space, kind, detected, similarity, canary),) = _drift_held(world)
    assert (space, kind, detected, canary) == (changed.space, "confirmed", AT, 4)
    assert similarity == pytest.approx(math.cos(math.radians(5)))
    assert changed.project(state(UUID(int=1), "quartz")) == ProjectionFailed(
        pg_index.EMBEDDING_DRIFT
    )
    reverted = _Rounds(_canary_round(), _canary_round())
    held = _stored_index(world, monkeypatch, reverted)
    assert held.start() == pg_index.EMBEDDING_DRIFT
    assert reverted.calls == 0
    assert held.drift_held == ("confirmed", similarity, 4)
    assert held.drift_hold
    assert held.check_drift().outcome == "held"
    with pytest.raises(QueryEmbeddingError) as raised:
        held.search("quartz", 5, (key(),), **_CURRENT)
    assert cast(Any, raised.value).code == pg_index.EMBEDDING_DRIFT
    assert len(_drift_held(world)) == 1


def test_a_mismatch_is_pending_before_its_confirming_request_and_a_match_clears_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While serving: a round below the threshold writes the pending row
    before the confirming request; a confirming round that matches deletes
    it, and nothing is refused."""
    far = _canary_round(tilt=math.radians(10))
    seen: list[list[tuple[Any, ...]]] = []
    rounds = _Hooked(
        _canary_round(),
        _canary_round(),
        far,
        _canary_round(),
        before={4: lambda: seen.append(_drift_held(world))},
    )
    index = _stored_index(world, monkeypatch, rounds)
    assert index.start() is None
    assert index.check_drift().outcome == "unconfirmed"
    ((row,),) = seen
    assert row[:3] == (index.space, "pending", AT)
    assert row[3] == pytest.approx(math.cos(math.radians(10)))
    assert _drift_held(world) == [] and index.refusal is None
    assert not index.drift_hold


def test_rebuild_index_clears_the_references_and_the_drift_record(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``rebuild-index``'s clear, offline, deletes both with the vectors, of
    every space; the first start after it takes references again from the
    provider then configured."""
    far = _canary_round(tilt=math.radians(30))
    first = _stored_index(world, monkeypatch, _Rounds(_canary_round(), _canary_round()))
    assert first.start() is None
    _indexed_vector(world, first)
    changed = _stored_index(world, monkeypatch, _Rounds(far, far))
    assert changed.start() == pg_index.EMBEDDING_DRIFT
    world.admin(
        "INSERT INTO embedding_drift VALUES ('another-space', 'confirmed', ?, 0.5, 1)",
        AT,
    )
    world.enqueue(world.fact("quartz"))
    offline = pg_index.offline_index(
        world.transactions(), "production", recipe=changed.embedding_recipe
    )
    world.indexes.append(offline)
    stage_rebuild(world.store, world.transactions(), offline, uuid_factory=uuid4)
    assert _references_held(world) == [] and _drift_held(world) == []
    rounds = _Rounds(far, far)
    rebuilt = _stored_index(world, monkeypatch, rounds)
    assert rebuilt.start() is None
    assert rounds.calls == 2 and rebuilt.reference_agreement == 1.0
    assert rebuilt._references == far


def test_another_space_keeps_its_references_and_record(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Space A starts and takes references; with the index empty, space B
    (another ``model_revision``) starts and takes its own, never reading or
    deleting A's references or record; back on A with a changed provider,
    the start judges against A's stored references and confirms drift."""
    a = _stored_index(world, monkeypatch, _Rounds(_canary_round(), _canary_round()))
    assert a.start() is None
    a_rows = _references_held(world)
    world.admin(
        "INSERT INTO embedding_drift VALUES ('another-space', 'confirmed', ?, 0.5, 1)",
        AT,
    )
    far = _canary_round(tilt=math.radians(30))
    rounds = _Rounds(far, far)
    b = _stored_index(world, monkeypatch, rounds, model_revision="revision-two")
    assert b.space != a.space
    assert b.start() is None
    assert rounds.calls == 2 and b._references == far
    held = _references_held(world)
    assert {row[0] for row in held} == {a.space, b.space}
    assert [row for row in held if row[0] == a.space] == a_rows
    assert len(_drift_held(world)) == 1
    back = _Rounds(far, far)
    again = _stored_index(world, monkeypatch, back)
    assert again.start() == pg_index.EMBEDDING_DRIFT
    assert back.calls == 2


_OVERFLOW = "decode('7fee42d130773b76', 'hex')"  # 1.7e308, finite
_DAMAGE = {
    "missing": "DELETE FROM embedding_reference WHERE space = ?",
    "partial": "DELETE FROM embedding_reference WHERE space = ? "
    "AND side = 'document' AND canary = 3",
    "every_digest": "UPDATE embedding_reference SET canary_sha256 = "
    "repeat('0', 64) WHERE space = ?",
    "one_digest": "UPDATE embedding_reference SET canary_sha256 = '' "
    "WHERE space = ? AND canary = 0",
    "short": "UPDATE embedding_reference SET vector = substring(vector from 9) "
    "WHERE space = ? AND canary = 1",
    "infinite": "UPDATE embedding_reference SET vector = "
    "decode('7ff0000000000000', 'hex') || substring(vector from 9) "
    "WHERE space = ? AND canary = 2",
    "overflow": f"UPDATE embedding_reference SET vector = {_OVERFLOW} || "
    f"{_OVERFLOW} || substring(vector from 17) WHERE space = ? AND canary = 3",
    "not_unit": "UPDATE embedding_reference SET vector = "
    "decode('3fe0000000000000', 'hex') || substring(vector from 9) "
    "WHERE space = ? AND canary = 0",
}


@pytest.mark.parametrize("damage", list(_DAMAGE))
@pytest.mark.parametrize("indexed", [True, False], ids=["indexed", "empty_index"])
def test_unusable_references_require_a_rebuild_once_the_space_has_vectors(
    world: World, monkeypatch: pytest.MonkeyPatch, damage: str, indexed: bool
) -> None:
    """References that are not one whole set of finite unit vectors of the
    configured width, for the current canary texts, are no references. With
    a vector of the space indexed, the start refuses for good with
    ``embedding_space_rebuild_required``, asking the provider nothing:
    only ``rebuild-index`` makes a fresh start safe. With none indexed,
    nothing is at risk: the start takes references again and replaces the
    space's rows."""
    first = _stored_index(world, monkeypatch, _Rounds(_canary_round(), _canary_round()))
    assert first.start() is None
    if indexed:
        _indexed_vector(world, first)
    world.admin(_DAMAGE[damage], first.space)
    far = _canary_round(tilt=math.radians(30))
    rounds = _Rounds(far, far)
    damaged = _stored_index(world, monkeypatch, rounds)
    if indexed:
        assert damaged.start() == pg_index.REBUILD_REQUIRED
        assert rounds.calls == 0
    else:
        assert damaged.start() is None
        assert rounds.calls == 2 and damaged._references == far
        assert len(_references_held(world)) == 2 * len(EMBEDDING_CANARIES)


# --- Drift-row writes under failure, lost acknowledgement and shutdown -------
#
# What the tests below and in tests/runtime/test_serving.py inject, by drift
# state write and where it happens; "-" is not tested. "failed": nothing
# written; "lost ack": committed, acknowledgement lost; "shutdown": the
# index closes (or the lifespan is cancelled) at that point.
#
# pending insert, failed:    first start, retry (fault persisting and
#                            recovered), watcher; serving at first start
# pending insert, lost ack:  first start, watcher; retry -
# pending open at shutdown:  first start, watcher (cut confirming round);
#                            retry -
# pending delete, failed:    first start, retry (persisting and recovered),
#                            watcher; a stop before the retry (watcher)
# pending delete, lost ack:  watcher; first start -, retry -
# confirmed write, failed:   first start, retry, watcher (recovering, still
#                            failing through close)
# confirmed write, lost ack: watcher; first start -, retry -
# confirmed at shutdown:     first start, watcher (answered confirming
#                            round, index closing); serving: lifespan
#                            cancelled during the first start's worker, and
#                            shutdown during a retry's worker
# drift-row read, failed:    start snapshot, watcher (with and without a
#                            delete owed); the read before a confirming
#                            round -
# reference insert, failed:  first start with a healthy retry; fault
#                            persisting through the retry -
# reference insert, lost ack / shutdown after commit: first start
# hold appearing:            during a start's judgement, while serving


def _failing_writes(
    monkeypatch: pytest.MonkeyPatch,
    index: PostgresIndex,
    method: str,
    when: Callable[[Any], bool],
    mode: str,
) -> list[bool]:
    """Make ``index.<method>`` fail for arguments ``when`` accepts: before
    anything is written (``failed``) or after its commit (``lost_ack``, the
    acknowledgement lost). Returns a switch: clear it to stop failing."""
    real = getattr(index, method)
    armed = [True]

    def wrapped(argument: Any) -> None:
        if not (armed[0] and when(argument)):
            real(argument)
            return
        if mode == "lost_ack":
            real(argument)
        raise PostgresIndexError("index_store_failed")

    monkeypatch.setattr(index, method, wrapped)
    return armed


def _pending(row: Any) -> bool:
    return row is not None and row[0] == "pending"


@pytest.mark.parametrize("provider", ["reverted", "changed"])
def test_a_pending_row_from_an_earlier_run_holds_until_a_rebuild(
    world: World, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    """A pending row this process did not write is a mismatch whose
    confirmation never ended cleanly: the start holds it as drift, asking
    the provider nothing, whatever the provider now answers. A transient
    mismatch interrupted so forces a rebuild."""
    first = _stored_index(world, monkeypatch, _Rounds(_canary_round(), _canary_round()))
    assert first.start() is None
    _indexed_vector(world, first)
    world.admin(
        "INSERT INTO embedding_drift VALUES (?, 'pending', ?, 0.5, 1)", first.space, AT
    )
    answer = _canary_round() if provider == "reverted" else _canary_round(tilt=0.5)
    rounds = _Rounds(answer, answer)
    held = _stored_index(world, monkeypatch, rounds)
    assert held.start() == pg_index.EMBEDDING_DRIFT
    assert rounds.calls == 0
    assert held.drift_held == ("pending", 0.5, 1) and held.drift_hold
    assert held.check_drift().outcome == "held" and rounds.calls == 0
    with pytest.raises(QueryEmbeddingError):
        held.search("quartz", 5, (key(),), **_CURRENT)
    assert [r[1] for r in _drift_held(world)] == ["pending"]
    assert held.take_drift_reports() == ([], 0)


@pytest.mark.parametrize("where", ["watcher", "start"])
@pytest.mark.parametrize("confirming", ["cut", "answered"])
def test_a_shutdown_during_the_confirming_request_leaves_a_hold(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str, confirming: str
) -> None:
    """A shutdown arrives while the confirming request is out. Cut short,
    the pending row stays and the next start holds it, asking nothing.
    Answered below the threshold, it is drift, recorded as confirmed and
    reported once, although the index is closing (a start then returns
    ``index_shutdown``)."""
    far = _canary_round(tilt=math.radians(30))
    first = _stored_index(world, monkeypatch, _Rounds(_canary_round(), _canary_round()))
    assert first.start() is None
    _indexed_vector(world, first)
    index: PostgresIndex | None = None

    def stop() -> None:
        assert index is not None
        index.request_close()

    second: object = None if confirming == "cut" else far
    if where == "watcher":
        rounds = _Hooked(_canary_round(), far, second, before={3: stop})
        index = _stored_index(world, monkeypatch, rounds)
        assert index.start() is None
        outcome = index.check_drift().outcome
        assert outcome == ("skipped" if confirming == "cut" else "drift")
    else:
        rounds = _Hooked(far, second, before={2: stop})
        index = _stored_index(world, monkeypatch, rounds)
        assert index.start() == "index_shutdown"
    confirmations, failures = index.take_drift_reports()
    assert failures == 0
    if confirming == "cut":
        assert confirmations == []
        assert [r[1] for r in _drift_held(world)] == ["pending"]
        after = _Rounds()
        restarted = _stored_index(world, monkeypatch, after)
        assert restarted.start() == pg_index.EMBEDDING_DRIFT
        assert after.calls == 0
        assert restarted.drift_held is not None
        assert restarted.drift_held[0] == "pending"
    else:
        ((similarity, canary),) = confirmations
        assert similarity == pytest.approx(math.cos(math.radians(30)))
        assert canary == 0
        assert [r[1] for r in _drift_held(world)] == ["confirmed"]


@pytest.mark.parametrize("mode", ["failed", "lost_ack"])
def test_a_mismatch_is_confirmed_only_once_its_pending_row_is_known_stored(
    world: World, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """While serving, the pending write fails or its acknowledgement is
    lost: no confirming request is sent, the check is ``suspected`` with
    ``index_store_failed`` (checked again soon) and the failure is
    reported once. The next check reads the store first: it writes the
    row still owed, or finds the one whose acknowledgement was lost, and
    only then asks the provider. A matching round then clears the pending
    row; it never lingers to turn a later mismatch into a confirmation."""
    far = _canary_round(tilt=math.radians(30))
    rounds = _Rounds(
        _canary_round(),
        _canary_round(),
        far,
        _canary_round(),
        far,
        EmbeddingError("embedding_unavailable"),
    )
    index = _stored_index(world, monkeypatch, rounds)
    assert index.start() is None
    armed = _failing_writes(monkeypatch, index, "_write_drift", _pending, mode)
    first = index.check_drift()
    assert (first.outcome, first.code) == ("suspected", "index_store_failed")
    assert rounds.calls == 3
    assert index.take_drift_reports() == ([], 1)
    assert [r[1] for r in _drift_held(world)] == (
        ["pending"] if mode == "lost_ack" else []
    )
    armed[0] = False
    assert index.check_drift().outcome == "unconfirmed"
    assert rounds.calls == 4 and _drift_held(world) == []
    assert index.take_drift_reports() == ([], 0)
    # A later single mismatch is a new question, not a confirmation.
    result = index.check_drift()
    assert (result.outcome, result.code) == ("suspected", "embedding_unavailable")
    assert index.refusal is None and rounds.calls == 6


def test_a_start_retry_writes_the_owed_pending_row_while_the_provider_is_down(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At a start the pending write fails: the start is a retried
    ``index_store_failed`` and asks for no confirmation, and search is held
    for the unresolved mismatch. The store recovers while the provider is
    down: the retry writes the row before asking anything. The row is this
    process's own, so a later retry settles it."""
    far = _canary_round(tilt=math.radians(30))
    first = _stored_index(world, monkeypatch, _Rounds(_canary_round(), _canary_round()))
    assert first.start() is None
    _indexed_vector(world, first)
    recording = Recording(world.store, world.gate, fail="INSERT INTO embedding_drift")
    seen: list[list[Any]] = []
    rounds = _Hooked(
        far,
        EmbeddingError("embedding_unavailable"),
        far,
        far,
        before={2: lambda: seen.append(_drift_held(world))},
    )
    index = _stored_index(world, monkeypatch, rounds, store=recording)
    assert index.start() == "index_store_failed"
    assert rounds.calls == 1 and _drift_held(world) == []
    assert index.drift_hold and index.take_drift_reports() == ([], 1)
    recording.fail = None
    assert index.start() == "embedding_unavailable"
    assert [[r[1] for r in rows] for rows in seen] == [["pending"]]
    assert index.drift_hold
    assert index.start() == pg_index.EMBEDDING_DRIFT
    assert rounds.calls == 3  # the kept mismatch and one more round
    confirmations, failures = index.take_drift_reports()
    assert len(confirmations) == 1 and failures == 0
    assert [r[1] for r in _drift_held(world)] == ["confirmed"]


@pytest.mark.parametrize("settles", ["match", "drift"])
def test_a_start_retry_settles_its_own_pending_row(
    world: World, monkeypatch: pytest.MonkeyPatch, settles: str
) -> None:
    """A start's mismatch is stored, its confirmation goes unanswered and
    the start is retried: the pending row is this process's own, so the
    retry's answered round settles it, clearing it on a match."""
    far = _canary_round(tilt=math.radians(30))
    first = _stored_index(world, monkeypatch, _Rounds(_canary_round(), _canary_round()))
    assert first.start() is None
    _indexed_vector(world, first)
    after = _canary_round() if settles == "match" else far
    rounds = _Rounds(far, EmbeddingError("embedding_unavailable"), after)
    index = _stored_index(world, monkeypatch, rounds)
    assert index.start() == "embedding_unavailable"
    assert index.drift_hold and [r[1] for r in _drift_held(world)] == ["pending"]
    if settles == "match":
        assert index.start() is None
        assert _drift_held(world) == [] and not index.drift_hold
    else:
        assert index.start() == pg_index.EMBEDDING_DRIFT
        assert [r[1] for r in _drift_held(world)] == ["confirmed"]


@pytest.mark.parametrize("mode", ["failed", "lost_ack"])
@pytest.mark.parametrize("recovers", [True, False], ids=["recovers", "still_failing"])
def test_a_confirmed_drift_the_store_did_not_take_still_holds_after_a_restart(
    world: World, monkeypatch: pytest.MonkeyPatch, mode: str, recovers: bool
) -> None:
    """The confirmed write fails (or its acknowledgement is lost): drift is
    refused at once, reported once, and retried at each check and at close.
    Cairn stops and the provider reverts. The next start holds the drift,
    asking nothing: from the confirmed row if a write got through, else
    from the pending row stored before the confirming request."""
    far = _canary_round(tilt=math.radians(30))
    rounds = _Rounds(_canary_round(), _canary_round(), far, far)
    index = _stored_index(world, monkeypatch, rounds)
    assert index.start() is None
    _indexed_vector(world, index)

    def confirmed(row: Any) -> bool:
        return row is not None and row[0] == "confirmed"

    armed = _failing_writes(monkeypatch, index, "_write_drift", confirmed, mode)
    assert index.check_drift().outcome == "drift"
    assert index.refusal == pg_index.EMBEDDING_DRIFT
    confirmations, failures = index.take_drift_reports()
    assert len(confirmations) == 1 and failures == 1
    assert index.check_drift().outcome == "held"
    if mode == "failed":
        assert index.drift_retry_due and index.take_drift_reports() == ([], 1)
    else:
        assert not index.drift_retry_due  # read back: it was stored
    if recovers:
        armed[0] = False
    index.close()
    expected = "confirmed" if recovers or mode == "lost_ack" else "pending"
    assert [r[1] for r in _drift_held(world)] == [expected]
    reverted = _Rounds(_canary_round(), _canary_round())
    restarted = _stored_index(world, monkeypatch, reverted)
    assert restarted.start() == pg_index.EMBEDDING_DRIFT
    assert reverted.calls == 0
    assert restarted.drift_held is not None
    assert restarted.drift_held[0] == expected


@pytest.mark.parametrize("mode", ["failed", "lost_ack", "failed_then_stop"])
def test_a_clean_confirmation_whose_delete_fails_is_deleted_at_the_next_check(
    world: World, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """A confirming round matches, and the delete of the pending row fails
    or its acknowledgement is lost. Nothing is refused; the failure is
    reported once. The next check reads the store and deletes a row still
    there before asking the provider. A stop before that leaves the row,
    which the next start holds: the documented forced rebuild."""
    far = _canary_round(tilt=math.radians(30))
    rounds = _Rounds(
        _canary_round(), _canary_round(), far, _canary_round(), _canary_round()
    )
    index = _stored_index(world, monkeypatch, rounds)
    assert index.start() is None
    _indexed_vector(world, index)
    armed = _failing_writes(
        monkeypatch,
        index,
        "_write_drift",
        lambda row: row is None,
        "lost_ack" if mode == "lost_ack" else "failed",
    )
    assert index.check_drift().outcome == "unconfirmed"
    assert index.refusal is None and index.take_drift_reports() == ([], 1)
    still = [] if mode == "lost_ack" else ["pending"]
    assert [r[1] for r in _drift_held(world)] == still
    armed[0] = False
    if mode == "failed_then_stop":
        # Another process starts before any check or close has retried.
        after = _Rounds()
        restarted = _stored_index(world, monkeypatch, after)
        assert restarted.start() == pg_index.EMBEDDING_DRIFT and after.calls == 0
        assert restarted.drift_held is not None
        assert restarted.drift_held[0] == "pending"
        return
    assert index.check_drift().outcome == "match"
    assert _drift_held(world) == [] and index.take_drift_reports() == ([], 0)


@pytest.mark.parametrize("mode", ["failed", "lost_ack"])
def test_a_reference_write_the_store_refuses_is_retried_by_the_start(
    world: World, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """The first start's references fail to store (or their acknowledgement
    is lost): the start is a retried ``index_store_failed``. The retry reads
    the store: references that were stored are judged with one round; none
    stored means two rounds again."""
    rounds = _Rounds(_canary_round(), _canary_round(), _canary_round(), _canary_round())
    index = _stored_index(world, monkeypatch, rounds)
    armed = _failing_writes(
        monkeypatch, index, "_store_references", lambda _: True, mode
    )
    assert index.start() == "index_store_failed"
    armed[0] = False
    assert index.start() is None
    assert rounds.calls == (3 if mode == "lost_ack" else 4)
    assert len(_references_held(world)) == 2 * len(EMBEDDING_CANARIES)


def test_a_shutdown_while_a_first_start_takes_references_stores_none(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    index: PostgresIndex | None = None

    def stop() -> None:
        assert index is not None
        index.request_close()

    index = _stored_index(
        world, monkeypatch, _Hooked(_canary_round(), None, before={2: stop})
    )
    assert index.start() == "index_shutdown"
    assert _references_held(world) == [] and _drift_held(world) == []


def test_vectors_the_check_cannot_hold_are_an_invalid_response(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider answering two subnormal components and zeros: normalised,
    the vector is longer than one. A first start refuses it as
    ``embedding_invalid`` (until a restart) and stores no references, so it
    never stores what its next start would refuse; a serving round so
    answered is ``unavailable`` with that code, never drift."""
    tiny = [5e-324, 5e-324] + [0.0] * (_DRIFT_WIDTH - 2)

    def subnormal(text: str, served: int) -> list[float]:
        return tiny

    embedding = _drift_embedding(monkeypatch, reply=_wire_reply(subnormal))
    index = world.index(
        embedding,
        space=embedding.recipe.space,
        recipe=embedding.recipe,
        clock=lambda: NOW,
    )
    assert index.start() == "embedding_invalid"
    assert "embedding_invalid" not in pg_index.RETRYABLE_STARTUP_REFUSALS
    assert _references_held(world) == []
    bad = CanaryVectors((tiny,) * 4, (tiny,) * 4)
    serving = _stored_index(
        world, monkeypatch, _Rounds(_canary_round(), _canary_round(), bad)
    )
    assert serving.start() is None
    result = serving.check_drift()
    assert (result.outcome, result.code) == ("unavailable", "embedding_invalid")
    assert serving.refusal is None


# --- Reconciliation outcomes (held, retry) found by review ------------------


def _baseline(world: World, monkeypatch: pytest.MonkeyPatch) -> PostgresIndex:
    """A space whose references are stored and which has a vector indexed,
    started and closed as an earlier process."""
    first = _stored_index(world, monkeypatch, _Rounds(_canary_round(), _canary_round()))
    assert first.start() is None
    _indexed_vector(world, first)
    first.close()
    return first


@pytest.mark.parametrize("state", ["pending", "confirmed"])
def test_a_hold_that_appears_during_judgement_ends_it_for_good(
    world: World, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """A drift row appears after the start's snapshot (inserted as the
    first round is asked for). The reconciliation before the confirming
    round finds it: judgement ends, the start is ``embedding_drift`` with no
    further provider call, and later matching rounds never clear it."""
    baseline = _baseline(world, monkeypatch)
    far = _canary_round(tilt=0.5)

    def insert_hold() -> None:
        world.admin(
            "INSERT INTO embedding_drift VALUES (?, ?, ?, 0.5, 1)",
            baseline.space,
            state,
            AT,
        )

    rounds = _Hooked(far, _canary_round(), _canary_round(), before={1: insert_hold})
    index = _stored_index(world, monkeypatch, rounds)
    assert index.start() == pg_index.EMBEDDING_DRIFT
    assert (index.refusal, rounds.calls, index.drift_hold) == (
        pg_index.EMBEDDING_DRIFT,
        1,
        True,
    )
    assert index.drift_held == (state, 0.5, 1)
    assert [row[1] for row in _drift_held(world)] == [state]
    assert index.check_drift().outcome == "held"
    assert index.start() == pg_index.EMBEDDING_DRIFT
    assert rounds.calls == 1 and index.take_drift_reports() == ([], 0)


@pytest.mark.parametrize("delete_owed", [False, True])
def test_a_failed_watcher_read_asks_the_provider_nothing_and_keeps_its_debt(
    world: World, monkeypatch: pytest.MonkeyPatch, delete_owed: bool
) -> None:
    """The check's read of the drift rows fails: no provider round, the
    pass is ``unavailable`` with ``index_store_failed``, the failure is
    counted once, and a retry is due soon. A delete still owed stays owed
    and is done first by the next check whose read succeeds."""
    stable = _canary_round()
    far = _canary_round(tilt=0.5)
    rounds = (
        _Rounds(stable, stable, far, stable, stable)
        if delete_owed
        else _Rounds(stable, stable, stable)
    )
    index = _stored_index(world, monkeypatch, rounds)
    assert index.start() is None
    if delete_owed:
        armed = _failing_writes(
            monkeypatch, index, "_write_drift", lambda row: row is None, "failed"
        )
        assert index.check_drift().outcome == "unconfirmed"
        assert index.take_drift_reports() == ([], 1)
        assert [row[1] for row in _drift_held(world)] == ["pending"]
        armed[0] = False
    calls = rounds.calls
    read = index._read_drift_rows

    def unavailable() -> list[Any]:
        raise PostgresIndexError("index_store_failed")

    monkeypatch.setattr(index, "_read_drift_rows", unavailable)
    outcome = index.check_drift()
    assert (outcome.outcome, outcome.code) == ("unavailable", "index_store_failed")
    assert rounds.calls == calls and index.take_drift_reports() == ([], 1)
    assert index.drift_retry_due
    monkeypatch.setattr(index, "_read_drift_rows", read)
    assert index.check_drift().outcome == "match"
    assert _drift_held(world) == [] and not index.drift_retry_due


def test_a_lost_pending_acknowledgement_at_first_start_is_read_back_first(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At a start the pending row commits but its acknowledgement is lost:
    the start retries without confirming; the retry reads the row back as
    its own and its round settles it."""
    _baseline(world, monkeypatch)
    rounds = _Rounds(_canary_round(tilt=0.5), _canary_round())
    index = _stored_index(world, monkeypatch, rounds)
    _failing_writes(monkeypatch, index, "_write_drift", _pending, "lost_ack")
    assert index.start() == "index_store_failed"
    assert rounds.calls == 1 and index.take_drift_reports() == ([], 1)
    assert [row[1] for row in _drift_held(world)] == ["pending"]
    assert index.start() is None
    assert rounds.calls == 2 and _drift_held(world) == []


def test_a_shutdown_after_the_references_commit_keeps_the_whole_set(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    stable = _canary_round()
    index = _stored_index(world, monkeypatch, _Rounds(stable, stable))
    store = index._store_references

    def write_then_stop(references: CanaryVectors) -> None:
        store(references)
        index.request_close()

    monkeypatch.setattr(index, "_store_references", write_then_stop)
    assert index.start() == "index_shutdown"
    index.close()
    restarted = _Rounds(stable)
    assert _stored_index(world, monkeypatch, restarted).start() is None
    assert restarted.calls == 1


@pytest.mark.parametrize("persists", [False, True], ids=["recovers", "persists"])
def test_a_pending_insert_fault_through_the_start_retry(
    world: World, monkeypatch: pytest.MonkeyPatch, persists: bool
) -> None:
    """The pending insert fails at the start and, persisting, at its retry:
    each attempt is a retried ``index_store_failed`` that asks nothing more
    of the provider and counts its failure once; search stays held."""
    _baseline(world, monkeypatch)
    far = _canary_round(tilt=0.5)
    rounds = _Rounds(far, far, far)
    index = _stored_index(world, monkeypatch, rounds)
    armed = _failing_writes(monkeypatch, index, "_write_drift", _pending, "failed")
    assert index.start() == "index_store_failed"
    assert rounds.calls == 1 and index.take_drift_reports() == ([], 1)
    if persists:
        assert index.start() == "index_store_failed"
        assert rounds.calls == 1 and index.take_drift_reports() == ([], 1)
        assert index.drift_hold and _drift_held(world) == []
    else:
        armed[0] = False
        assert index.start() == pg_index.EMBEDDING_DRIFT  # stored, then judged
        assert rounds.calls == 2


@pytest.mark.parametrize("where", ["first_start", "retry"])
@pytest.mark.parametrize("persists", [False, True], ids=["recovers", "persists"])
def test_a_pending_delete_fault_at_a_start(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str, persists: bool
) -> None:
    """A start's mismatch is cleared by a matching confirmation, at the
    first attempt or on a retry, and the delete of its pending row fails:
    the start is a retried ``index_store_failed``. The retry deletes first,
    asking nothing while that fails, and then judges one round."""
    _baseline(world, monkeypatch)
    far = _canary_round(tilt=0.5)
    stable = _canary_round()
    if where == "first_start":
        rounds = _Rounds(far, stable, stable)
    else:
        rounds = _Rounds(far, EmbeddingError("embedding_unavailable"), stable, stable)
    index = _stored_index(world, monkeypatch, rounds)
    if where == "retry":
        assert index.start() == "embedding_unavailable"
    armed = _failing_writes(
        monkeypatch, index, "_write_drift", lambda row: row is None, "failed"
    )
    assert index.start() == "index_store_failed"
    asked = rounds.calls
    assert index.take_drift_reports() == ([], 1)
    assert [row[1] for row in _drift_held(world)] == ["pending"]
    if persists:
        assert index.start() == "index_store_failed"
        assert rounds.calls == asked and index.take_drift_reports() == ([], 1)
    armed[0] = False
    assert index.start() is None
    assert rounds.calls == asked + 1 and _drift_held(world) == []


@pytest.mark.parametrize("where", ["first_start", "retry"])
def test_a_confirmed_write_fault_at_a_start_still_holds(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """A start confirms drift and the confirmed write fails, at the first
    attempt or on a retry: the start is ``embedding_drift`` all the same,
    the drift and the failure are each reported once, and a restart holds
    it from the pending row, asking nothing."""
    _baseline(world, monkeypatch)
    far = _canary_round(tilt=0.5)
    if where == "first_start":
        rounds = _Rounds(far, far)
    else:
        rounds = _Rounds(far, EmbeddingError("embedding_unavailable"), far)
    index = _stored_index(world, monkeypatch, rounds)
    if where == "retry":
        assert index.start() == "embedding_unavailable"
    _failing_writes(
        monkeypatch,
        index,
        "_write_drift",
        lambda row: row and row[0] == "confirmed",
        "failed",
    )
    assert index.start() == pg_index.EMBEDDING_DRIFT
    confirmations, failures = index.take_drift_reports()
    assert len(confirmations) == 1 and failures == 1
    assert [row[1] for row in _drift_held(world)] == ["pending"]
    index.close()
    assert index.take_drift_reports() == ([], 1)  # close tried once more
    after = _Rounds()
    restarted = _stored_index(world, monkeypatch, after)
    assert restarted.start() == pg_index.EMBEDDING_DRIFT and after.calls == 0
    assert restarted.drift_held is not None
    assert restarted.drift_held[0] == "pending"


def test_a_failed_start_snapshot_read_is_counted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _baseline(world, monkeypatch)
    rounds = _Rounds(_canary_round())
    index = _stored_index(world, monkeypatch, rounds)
    read = index._read_drift_store

    def unavailable() -> Any:
        raise PostgresIndexError("index_store_failed")

    monkeypatch.setattr(index, "_read_drift_store", unavailable)
    assert index.start() == "index_store_failed"
    assert rounds.calls == 0 and index.take_drift_reports() == ([], 1)
    monkeypatch.setattr(index, "_read_drift_store", read)
    assert index.start() is None and index.take_drift_reports() == ([], 0)


def test_a_hold_that_appears_while_serving_is_held_at_the_next_check(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    rounds = _Rounds(_canary_round(), _canary_round(), _canary_round())
    index = _stored_index(world, monkeypatch, rounds)
    assert index.start() is None
    world.admin(
        "INSERT INTO embedding_drift VALUES (?, 'pending', ?, 0.5, 1)", index.space, AT
    )
    assert index.check_drift().outcome == "held"
    assert rounds.calls == 2 and index.refusal == pg_index.EMBEDDING_DRIFT
    assert index.drift_held == ("pending", 0.5, 1)


def test_a_start_finding_both_rows_holds_the_confirmed_one_as_found(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A space holds a pending and a confirmed row from earlier runs. The
    start holds the confirmed one, asking nothing, and reports it as found
    (``drift_held``), not as its own confirmation, although it tidies the
    pending row away."""
    first = _baseline(world, monkeypatch)
    for kind in ("pending", "confirmed"):
        world.admin(
            "INSERT INTO embedding_drift VALUES (?, ?, ?, 0.5, 1)",
            first.space,
            kind,
            AT,
        )
    rounds = _Rounds()
    index = _stored_index(world, monkeypatch, rounds)
    assert index.start() == pg_index.EMBEDDING_DRIFT
    assert rounds.calls == 0
    assert index.drift_held == ("confirmed", 0.5, 1)
    assert index.take_drift_reports() == ([], 0)
    assert [row[1] for row in _drift_held(world)] == ["confirmed"]


# --- Question vectors (recall v2): written beside the body, read by nothing --

KILN = "The kiln is in hall B."
QUESTIONS = ("Where is the kiln?", "Which hall holds\nthe kiln?")


def _descriptor(*questions: str, subject: str | None = None) -> bytes:
    return canonical_bytes(document(subject, questions or None, None))


def _described(
    world: World,
    body: str = KILN,
    questions: tuple[str, ...] = QUESTIONS,
) -> UUID:
    """A fact with a stored descriptor, written past the authority."""
    fact = world.fact(body)
    world.admin(
        "INSERT INTO fact_descriptors (fact_id, descriptor, recorded_at) "
        "VALUES (?, ?, ?)",
        str(fact), _descriptor(*questions), AT,
    )  # fmt: skip
    return fact


def _asked(world: World, fact: UUID | None = None) -> list[tuple[Any, ...]]:
    """Question rows as stored (one fact's, or all), vectors as text."""
    where, parameters = (
        ("WHERE fact_id = ? ", (str(fact),)) if fact is not None else ("", ())
    )
    return world.admin(
        "SELECT fact_id, source, ordinal, space, identity, fingerprint, "
        f"embedding::text FROM fact_question {where}ORDER BY fact_id, source, ordinal",
        *parameters,
    )


def _questioned(world: World, **options: Any) -> tuple[PostgresIndex, Pair, Recording]:
    pair = Pair()
    recording = Recording(world.store, world.gate)
    index = world.index(pair, store=recording, question_vectors=True, **options)
    return index, pair, recording


def _orphans(world: World) -> list[tuple[Any, ...]]:
    """Question rows without their fact's state row: never written so."""
    return world.admin(
        "SELECT q.fact_id FROM fact_question q WHERE NOT EXISTS "
        "(SELECT 1 FROM fact_state s WHERE s.fact_id = q.fact_id)"
    )


def test_question_rows_are_written_for_a_described_fact_with_the_setting_on(
    world: World,
) -> None:
    """One row per question, source 'author', ordinals in the descriptor's
    order, each the question as stored with LF as a space, embedded as a
    document; one provider request for the questions. A plain fact gets
    none, and the body rows and their identity are the same either way."""
    index, pair, _ = _questioned(world)
    off = world.index()
    assert off.identity == index.identity
    assert off.question_identity == index.question_identity
    fact, plain = _described(world), world.fact("The kiln is hot.")
    assert index.project(state(fact, KILN)) == FactProjected()
    assert index.project(state(plain, "The kiln is hot.")) == FactProjected()
    assert pair.projection.calls == 2 + 1 + 2  # body, questions, body
    texts = [question.replace("\n", " ") for question in QUESTIONS]
    assert pair.projection.texts[2:4] == texts
    fingerprint = question_fingerprint(
        index.question_representation_sha256, "author", QUESTIONS
    )
    rows = _asked(world)
    assert [row[:6] for row in rows] == [
        (str(fact), "author", n, index.space, index.question_identity, fingerprint)
        for n in range(2)
    ]
    for ordinal, text in enumerate(texts):
        stored = vector_text(quantize_unit(deterministic_vector(text), DIM), unit=True)
        assert world.admin(
            "SELECT count(*) FROM fact_question WHERE fact_id = ? AND ordinal = ? "
            "AND embedding = ?::vector",
            str(fact), ordinal, stored,
        ) == [(1,)]  # fmt: skip
    assert index.coverage_audit(key()).defective == frozenset()
    # With the setting off, a described fact gets body rows alone.
    other = _described(world, "The kiln is in hall C.")
    off_pair = Pair()
    assert (
        world.index(off_pair).project(state(other, "The kiln is in hall C."))
        == FactProjected()
    )
    assert off_pair.projection.calls == 2 and _asked(world, other) == []
    assert world.held(other)[0] != ()


def test_an_unchanged_described_fact_is_reused_without_a_call_or_a_write(
    world: World,
) -> None:
    index, pair, recording = _questioned(world)
    fact = _described(world)
    assert index.project(state(fact, KILN)) == FactProjected()
    rows, calls = _asked(world), pair.projection.calls
    reads, writes = recording.reads, recording.writes
    assert index.project(state(fact, KILN)) == FactProjected()
    assert (pair.projection.calls, recording.writes) == (calls, writes)
    assert recording.reads == reads + 1  # one snapshot, four statements
    assert _asked(world) == rows


def _next_recipe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Another question recipe, as a release that changes it would give."""
    real = question_representation_sha256

    def changed(recipe: Any, pooled: str) -> str:
        return hashlib.sha256(("next" + real(recipe, pooled)).encode()).hexdigest()

    monkeypatch.setattr(pg_index, "question_representation_sha256", changed)


QUESTION_DAMAGE = {
    "width": "UPDATE fact_question SET embedding = '[1,0,0]' "
    "WHERE fact_id = ? AND ordinal = 1",
    "fingerprint": "UPDATE fact_question SET fingerprint = repeat('f', 64) "
    "WHERE fact_id = ? AND ordinal = 0",
    "identity": "UPDATE fact_question SET identity = repeat('e', 64) WHERE fact_id = ?",
    "missing_ordinal": "DELETE FROM fact_question WHERE fact_id = ? AND ordinal = 1",
    "first_ordinal": "DELETE FROM fact_question WHERE fact_id = ? AND ordinal = 0",
    "moved_ordinal": "UPDATE fact_question SET ordinal = 2 "
    "WHERE fact_id = ? AND ordinal = 1",
    "extra_ordinal": "INSERT INTO fact_question SELECT fact_id, source, 2, space, "
    "identity, fingerprint, embedding FROM fact_question "
    "WHERE fact_id = ? AND ordinal = 0",
    "questions_changed": "UPDATE fact_descriptors SET descriptor = "
    + "'\\x"
    + _descriptor("Where is the kiln now?").hex()
    + "'::bytea WHERE fact_id = ?",
}


@pytest.mark.parametrize("change", [*QUESTION_DAMAGE, "recipe"])
def test_stale_or_damaged_question_rows_are_replaced_and_the_body_reused(
    world: World, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Each departure from what the questions need is defective under the
    audit and replaced by the next projection: one provider request, the
    questions alone, and one write. The body is reused throughout, a new
    question recipe included, since it is part of the questions' identity
    only."""
    first, _, _ = _questioned(world)
    fact = _described(world)
    assert first.project(state(fact, KILN)) == FactProjected()
    body = world.held(fact)
    if change == "recipe":
        _next_recipe(monkeypatch)
    else:
        world.admin(QUESTION_DAMAGE[change], str(fact))
    index, pair, recording = _questioned(world)
    assert index.identity == first.identity
    assert (index.question_identity != first.question_identity) == (change == "recipe")
    assert index.coverage_audit(key()).defective == {str(fact)}
    writes = recording.writes
    assert index.project(state(fact, KILN)) == FactProjected()
    asked = ("Where is the kiln now?",) if change == "questions_changed" else QUESTIONS
    assert pair.projection.calls == 1
    assert pair.projection.texts == [q.replace("\n", " ") for q in asked]
    assert recording.writes == writes + 1
    assert world.held(fact) == body
    rows = _asked(world, fact)
    assert [row[2] for row in rows] == list(range(len(asked)))
    assert {row[4] for row in rows} == {index.question_identity}
    assert index.coverage_audit(key()).defective == frozenset()
    assert index.project(state(fact, KILN)) == FactProjected()
    assert pair.projection.calls == 1


def _failing_question_writes(
    monkeypatch: pytest.MonkeyPatch, index: PostgresIndex, mode: str
) -> list[bool]:
    """``_failing_writes`` for the question write, whose arguments are four."""
    real = index._replace_questions
    armed = [True]

    def wrapped(*arguments: Any) -> str | None:
        if not armed[0]:
            return real(*arguments)
        if mode == "lost_ack":
            real(*arguments)
        raise PostgresIndexError("index_store_failed")

    monkeypatch.setattr(index, "_replace_questions", wrapped)
    return armed


@pytest.mark.parametrize("mode", ["failed", "lost_ack"])
def test_a_question_write_that_fails_or_loses_its_acknowledgement_is_safe_on_retry(
    world: World, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """The body commits in its own transaction first. The question write
    fails before anything is written, or commits and its acknowledgement is
    lost: delivery keeps the outbox row either way. The retry reuses the
    body; it finds the replacement whole (no call, no write) or embeds the
    questions alone."""
    index, pair, recording = _questioned(world)
    armed = _failing_question_writes(monkeypatch, index, mode)
    fact = _described(world)
    world.enqueue(fact)
    assert deliver(world, index).failed == 1
    assert [row[:2] for row in world.outbox()] == [(str(fact), 1)]
    assert world.held(fact)[0] != ()
    assert len(_asked(world, fact)) == (2 if mode == "lost_ack" else 0)
    armed[0] = False
    calls, writes = pair.projection.calls, recording.writes
    assert deliver(world, index).delivered == 1 and world.outbox() == []
    if mode == "lost_ack":
        assert (pair.projection.calls, recording.writes) == (calls, writes)
    else:
        assert pair.projection.calls == calls + 1
        assert pair.projection.texts[-2:] == [q.replace("\n", " ") for q in QUESTIONS]
    assert len(_asked(world, fact)) == 2
    assert index.coverage_audit(key()).defective == frozenset()


@pytest.mark.parametrize("fault", [None, "unreachable", "content"])
@pytest.mark.parametrize("refused", ["The kiln", "kiln?"], ids=["body", "questions"])
def test_a_failed_embedding_tells_delivery_what_the_provider_said(
    world: World, refused: str, fault: ProviderFault | None
) -> None:
    index, pair, _ = _questioned(world)
    pair.projection.fail, pair.projection.fault = refused, fault
    fact = _described(world)

    failure = index.project(state(fact, KILN))

    assert failure == ProjectionFailed("embedding_unavailable", fault)


@pytest.mark.parametrize("chunk_size", [1, 10, 100])
@pytest.mark.parametrize(("fault", "requests"), [("unreachable", 1), (None, 3)])
def test_a_pass_stops_at_the_same_request_whatever_the_chunk_size(
    world: World, fault: ProviderFault | None, requests: int, chunk_size: int
) -> None:
    """The next pass goes on after the last fact attempted."""
    pair = Pair()
    pair.projection.fail, pair.projection.fault = "poison", fault
    index = world.index(pair)
    facts = [world.fact(f"poison {number}") for number in range(100)]
    for fact in facts:
        world.enqueue(fact)
    position = DeliveryPosition()

    for calls in (requests, 2 * requests):
        asyncio.run(
            _drain_once(
                world.transactions(),
                attic=None,
                index=index,
                clock=lambda: NOW,
                chunk_size=chunk_size,
                metrics=None,
                logger=None,
                position=position,
            )
        )
        assert pair.projection.calls == calls
        attempted = {row[0] for row in world.outbox() if row[1]}
        assert attempted == {str(fact) for fact in facts[:calls]}


def test_a_failed_question_embedding_keeps_the_body_and_the_row(
    world: World,
) -> None:
    """The provider refuses the questions: the body rows stay committed,
    no question row is written, and the outbox row is kept with the
    provider's closed code. The retry embeds the questions alone."""
    index, pair, _ = _questioned(world)
    pair.projection.fail = "kiln?"  # in the first question, not the body
    fact = _described(world)
    world.enqueue(fact)
    assert deliver(world, index).failed == 1
    assert world.outbox() == [(str(fact), 1, "embedding_unavailable")]
    body = world.held(fact)
    assert body[0] != () and _asked(world, fact) == [] and _orphans(world) == []
    pair.projection.fail = None
    calls = pair.projection.calls
    assert deliver(world, index).delivered == 1 and world.outbox() == []
    assert pair.projection.calls == calls + 1
    assert pair.projection.texts[-2:] == [q.replace("\n", " ") for q in QUESTIONS]
    assert world.held(fact) == body and len(_asked(world, fact)) == 2


@pytest.mark.parametrize("arrival", ["drift", "shutdown"])
def test_a_refusal_during_the_question_embedding_writes_nothing(
    world: World, arrival: str
) -> None:
    """Drift confirmed, or shutdown requested, while the questions are
    being embedded: nothing is written, and the code keeps the row."""
    index, pair, recording = _questioned(world)
    fact = world.fact(KILN)
    assert index.project(state(fact, KILN)) == FactProjected()  # body only
    world.admin(
        "INSERT INTO fact_descriptors VALUES (?, ?, ?)", str(fact), _descriptor(*QUESTIONS), AT
    )  # fmt: skip
    pair.projection.hold_from = pair.projection.calls + 1
    writes = recording.writes
    result: list[Any] = []
    worker = threading.Thread(
        target=lambda: result.append(index.project(state(fact, KILN)))
    )
    worker.start()
    try:
        assert pair.projection.entered.wait(5)
        if arrival == "drift":
            index.refusal = pg_index.EMBEDDING_DRIFT
        else:
            index.request_close()
    finally:
        pair.projection.release.set()
        worker.join(5)
    assert not worker.is_alive()
    code = pg_index.EMBEDDING_DRIFT if arrival == "drift" else "index_shutdown"
    assert result == [ProjectionFailed(code)]
    assert recording.writes == writes and _asked(world) == []


class _Gate:
    """The shared writer gate, held by the test at will: ``waiting`` is set
    when another thread finds it held and waits to take it."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.waiting = threading.Event()

    def __enter__(self) -> None:
        if self.lock.locked():
            self.waiting.set()
        self.lock.acquire()

    def __exit__(self, *_: object) -> None:
        self.lock.release()

    def locked(self) -> bool:
        return self.lock.locked()


def _arrive(index: PostgresIndex, arrival: str) -> str:
    """Drift confirmed, or shutdown requested; the code a projection owes."""
    if arrival == "drift":
        index.refusal = pg_index.EMBEDDING_DRIFT
        return pg_index.EMBEDDING_DRIFT
    index.request_close()
    return "index_shutdown"


def _admitted_after(gate: _Gate, index: PostgresIndex, arrival: str) -> str:
    """With the gate held by this thread: wait until delivery waits for it,
    let drift or shutdown arrive, then let delivery take it."""
    try:
        assert gate.waiting.wait(5)
        return _arrive(index, arrival)
    finally:
        gate.lock.release()


@pytest.mark.parametrize("arrival", ["drift", "shutdown"])
def test_drift_or_shutdown_while_the_question_write_waits_for_the_gate_writes_nothing(
    world: World, arrival: str
) -> None:
    """The questions are embedded and the write waits for the writer gate,
    which the test holds; drift or shutdown arrives meanwhile. Checked again
    inside the gate, nothing is written and delivery keeps the outbox row
    with the closed code."""
    gate = _Gate()
    world.gate = cast(Any, gate)
    index, pair, _ = _questioned(world)
    fact = world.fact(KILN)
    assert index.project(state(fact, KILN)) == FactProjected()  # body only
    world.admin(
        "INSERT INTO fact_descriptors VALUES (?, ?, ?)", str(fact), _descriptor(*QUESTIONS), AT
    )  # fmt: skip
    world.enqueue(fact)
    pair.projection.hold_from = pair.projection.calls + 1
    worker = threading.Thread(target=deliver, args=(world, index))
    worker.start()
    try:
        assert pair.projection.entered.wait(5)  # embedding the questions
        gate.lock.acquire()
    finally:
        pair.projection.release.set()
    code = _admitted_after(gate, index, arrival)
    worker.join(5)
    assert not worker.is_alive()
    assert _asked(world) == []
    assert world.outbox() == [(str(fact), 1, code)]


@pytest.mark.parametrize("arrival", ["drift", "shutdown"])
def test_drift_or_shutdown_during_the_reuse_read_deletes_no_stale_row(
    world: World, arrival: str
) -> None:
    """A fact with author rows and no questions: its rows are owed a
    delete, which needs no provider. Drift or shutdown arrives during the
    reuse read, while the test holds the writer gate: the delete is not
    made and delivery keeps the outbox row with the closed code."""
    gate = _Gate()
    world.gate = cast(Any, gate)
    index, _, recording = _questioned(world)
    fact = _described(world)
    assert index.project(state(fact, KILN)) == FactProjected()
    rows = _asked(world, fact)
    world.admin("DELETE FROM fact_descriptors WHERE fact_id = ?", str(fact))
    world.enqueue(fact)
    reading, read = threading.Event(), threading.Event()

    def during(sql: str) -> None:
        if sql.startswith("SELECT source, space, identity") and not reading.is_set():
            reading.set()
            assert read.wait(5)

    recording.before = during
    worker = threading.Thread(target=deliver, args=(world, index))
    worker.start()
    try:
        assert reading.wait(5)  # the reuse read is under way
        gate.lock.acquire()
    finally:
        read.set()
    code = _admitted_after(gate, index, arrival)
    worker.join(5)
    assert not worker.is_alive()
    assert _asked(world, fact) == rows
    assert world.outbox() == [(str(fact), 1, code)]


@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("arrival", ["drift", "shutdown"])
def test_drift_or_shutdown_while_the_body_write_waits_for_the_gate_writes_nothing(
    world: World, arrival: str, replacement: bool
) -> None:
    """The body is embedded and the write waits for the writer gate, which
    the test holds; drift or shutdown arrives meanwhile. Checked again
    inside the gate, no state or chunk row is written, the rows a replaced
    fact already had are left as they were, and delivery keeps the outbox
    row with the closed code."""
    gate = _Gate()
    world.gate = cast(Any, gate)
    pair = Pair()
    index = world.index(pair, store=Recording(world.store, world.gate))
    fact = world.fact(KILN)
    if replacement:  # rows of an older body: its fingerprint no longer matches
        world.rows(index, fact, "old", deterministic_vector("old"), fingerprint="old")
    before = world.held(fact)
    assert (before != ((), ())) == replacement
    world.enqueue(fact)
    pair.projection.hold_from = pair.projection.calls + 1
    worker = threading.Thread(target=deliver, args=(world, index))
    worker.start()
    try:
        assert pair.projection.entered.wait(5)  # embedding the body
        gate.lock.acquire()
    finally:
        pair.projection.release.set()
    code = _admitted_after(gate, index, arrival)
    worker.join(5)
    assert not worker.is_alive()
    assert world.held(fact) == before
    assert world.outbox() == [(str(fact), 1, code)]


@pytest.mark.parametrize("descriptor", ["absent", "subject_only", "unparsable"])
def test_stale_author_rows_go_once_the_fact_has_no_questions(
    world: World, descriptor: str
) -> None:
    """With the setting on, author rows of a fact without questions are
    defective and deleted without a provider call; an unparsable descriptor
    means no questions here (the verifier reports it). With the setting off
    they are neither judged nor touched."""
    index, pair, _ = _questioned(world)
    fact = _described(world)
    assert index.project(state(fact, KILN)) == FactProjected()
    if descriptor == "absent":
        world.admin("DELETE FROM fact_descriptors WHERE fact_id = ?", str(fact))
    else:
        raw = _descriptor(subject="the kiln") if descriptor == "subject_only" else b"{"
        world.admin(
            "UPDATE fact_descriptors SET descriptor = ? WHERE fact_id = ?",
            raw, str(fact),
        )  # fmt: skip
    off = world.index()
    assert off.coverage_audit(key()).defective == frozenset()
    assert off.project(state(fact, KILN)) == FactProjected()
    assert len(_asked(world, fact)) == 2
    assert index.coverage_audit(key()).defective == {str(fact)}
    calls = pair.projection.calls
    assert index.project(state(fact, KILN)) == FactProjected()
    assert pair.projection.calls == calls and _asked(world, fact) == []
    assert index.coverage_audit(key()).defective == frozenset()


def test_switching_off_keeps_the_rows_and_switching_back_on_reuses_them(
    world: World,
) -> None:
    index, pair, recording = _questioned(world)
    fact = _described(world)
    assert index.project(state(fact, KILN)) == FactProjected()
    rows = _asked(world)
    off_pair = Pair()
    off = world.index(off_pair)
    assert off.project(state(fact, KILN)) == FactProjected()
    assert off_pair.projection.calls == 0 and _asked(world) == rows
    again, again_pair, again_recording = _questioned(world)
    writes = again_recording.writes
    assert again.project(state(fact, KILN)) == FactProjected()
    assert again_pair.projection.calls == 0 and again_recording.writes == writes
    assert _asked(world) == rows


def test_question_rows_are_never_written_before_the_body_rows(
    world: World,
) -> None:
    """The drift check decides that a space has indexed vectors from
    fact_state alone. That holds because a fact's question rows are written
    only once its body rows are whole: a failed body writes no question."""
    index, pair, _ = _questioned(world)
    pair.projection.fail = "hall B."  # the body's text, in no question
    fact = _described(world)
    assert index.project(state(fact, KILN)) == ProjectionFailed("embedding_unavailable")
    assert pair.projection.texts[:1] == [KILN]
    assert world.held(fact) == ((), ()) and _asked(world) == []
    assert index._read_drift_store()[2] is False
    pair.projection.fail = None
    assert index.project(state(fact, KILN)) == FactProjected()
    assert len(_asked(world, fact)) == 2 and _orphans(world) == []
    assert index._read_drift_store()[2] is True


def test_clear_deletes_the_question_rows_first(world: World) -> None:
    index, _, recording = _questioned(world)
    fact = _described(world)
    assert index.project(state(fact, KILN)) == FactProjected()
    recording.sent.clear()
    index.clear(None)
    assert [sql for _, sql, _ in recording.sent] == [
        "DELETE FROM fact_question",
        "DELETE FROM fact_chunk",
        "DELETE FROM fact_state",
        "DELETE FROM embedding_reference",
        "DELETE FROM embedding_drift",
    ]
    assert world.admin(
        "SELECT (SELECT count(*) FROM fact_question), (SELECT count(*) FROM fact_state)"
    ) == [(0, 0)]


@pytest.mark.parametrize("question_vectors", [False, True])
def test_a_question_row_of_another_space_requires_a_rebuild(
    world: World, question_vectors: bool
) -> None:
    writer, _, _ = _questioned(world)
    fact = _described(world)
    assert writer.project(state(fact, KILN)) == FactProjected()
    index = world.index(question_vectors=question_vectors)
    assert index.start() is None
    world.admin("UPDATE fact_question SET space = 'another-space' WHERE ordinal = 1")
    assert index.start() == "embedding_space_rebuild_required"


def test_the_audit_owes_exactly_the_described_facts_only_with_the_setting_on(
    world: World,
) -> None:
    """Five facts, every body whole. With the setting on the audit owes the
    described fact without rows, the plain fact with author rows and the
    described fact whose rows are damaged; repair queues those three and
    delivery embeds their questions alone. With it off, it owes nothing."""
    on, _, _ = _questioned(world)
    off = world.index()
    whole = _described(world, "A whole described fact.")
    unasked = _described(world, "A described fact never asked.")
    damaged = _described(world, "A described fact with damage.")
    stale = _described(world, "A plain fact with old rows.")
    plain = world.fact("A plain fact.")
    for fact, body in (
        (whole, "A whole described fact."),
        (damaged, "A described fact with damage."),
        (stale, "A plain fact with old rows."),
    ):
        assert on.project(state(fact, body)) == FactProjected()
    world.admin("DELETE FROM fact_descriptors WHERE fact_id = ?", str(stale))
    world.admin(QUESTION_DAMAGE["missing_ordinal"], str(damaged))
    for fact, body in (
        (unasked, "A described fact never asked."),
        (plain, "A plain fact."),
    ):
        assert off.project(state(fact, body)) == FactProjected()
    owed = {str(unasked), str(damaged), str(stale)}
    assert on.coverage_audit(key()).defective == owed
    assert on.coverage_audit(key()).present == owed | {str(whole), str(plain)}
    assert off.coverage_audit(key()).defective == frozenset()
    report = repair_index(world.transactions(), on, uuid_factory=uuid4, cap=None)
    assert report.targets == 3 and {row[0] for row in world.outbox()} == owed
    pair = Pair()
    delivering = world.index(pair, question_vectors=True)
    assert deliver(world, delivering).delivered == 3
    assert pair.projection.calls == 2  # unasked and damaged: their questions
    assert set(pair.projection.texts) == {q.replace("\n", " ") for q in QUESTIONS}
    assert _asked(world, stale) == [] and on.coverage_audit(key()).defective == set()


def test_switching_on_over_the_repair_cap_queues_nothing_and_says_so(
    world: World,
) -> None:
    """A store whose described facts outnumber ``repair_cap`` when question
    vectors are switched on: the start-up pass queues nothing and logs
    ``projection_repair_over_cap`` with the count owed; ``repair-index``'s
    uncapped pass queues them all, and delivery embeds their questions."""
    off = world.index()
    facts = [_described(world, f"Described fact {n}.") for n in range(3)]
    for n, fact in enumerate(facts):
        assert off.project(state(fact, f"Described fact {n}.")) == FactProjected()
    on, pair, _ = _questioned(world)
    logged: list[tuple[Any, ...]] = []

    class Logger:
        def emit(self, event: Any, /, **fields: Any) -> None:
            logged.append((event, fields.get("remaining")))

    report = repair_index(
        world.transactions(), on, uuid_factory=uuid4, cap=2, logger=cast(Any, Logger())
    )
    assert (report.over_cap, report.enqueued, world.outbox()) == (True, 0, [])
    assert logged == [(LogEvent.PROJECTION_REPAIR_OVER_CAP, 3)]
    report = repair_index(world.transactions(), on, uuid_factory=uuid4, cap=None)
    assert report.enqueued == 3
    assert deliver(world, on).delivered == 3 and pair.projection.calls == 3
    assert len(_asked(world)) == 6


def test_recall_is_the_same_with_and_without_question_rows(
    world: World, recall_actor: Actor
) -> None:
    """Nothing reads the question rows yet: a recall whose query is one of
    the questions, word for word, answers byte for byte the same with the
    rows present and with them gone."""
    correlation = uuid4()
    index, _, _ = _questioned(world)
    bodies = ("The kiln is in hall B.", "The oven is in hall C.", "Kilns are hot.")
    for body in bodies:
        fact = _described(world, body)
        assert index.project(state(fact, body)) == FactProjected()
    assert len(_asked(world)) == 6
    memory = CairnMemory(
        world.store,
        world.transactions(),
        lambda: NOW,
        uuid4,
        SecretScreen(),
        semantic_evidence=index,
    )

    def recalled() -> str:
        answer = memory.recall(
            recall_actor,
            Recall(Scope(REALM, ()), QUESTIONS[0], relevant_only=True),
            correlation_id=correlation,
        )
        assert isinstance(answer, RecallResult) and answer.hits
        assert not answer.semantic_degraded  # body vectors were read
        return repr(answer)

    present = recalled()
    world.admin("DELETE FROM fact_question")
    assert recalled() == present


def test_derived_descriptors_get_no_question_rows_and_are_not_owed_any(
    world: World,
) -> None:
    """``cairn derive-descriptors`` (stage 5) writes derived descriptors;
    with question vectors on, only the author's questions are embedded.
    A fact whose only questions are derived gets no question row and no
    provider call for them, and neither it nor a fact with author questions
    beside derived ones is ever owed rows for the derived ones: the
    coverage audit and the reuse check read the author's descriptor alone."""
    index, pair, _ = _questioned(world)
    derived_only = world.fact("The kiln is hot.")
    both = _described(world)
    for fact in (derived_only, both):
        world.admin(
            "INSERT INTO fact_derived_descriptors "
            "(fact_id, recipe, principal_id, descriptor, recorded_at) "
            "VALUES (?, 'descriptors/v1', ?, ?, ?)",
            str(fact), str(uuid4()), _descriptor("How hot is the kiln?"), AT,
        )  # fmt: skip
    assert index.project(state(derived_only, "The kiln is hot.")) == FactProjected()
    assert index.project(state(both, KILN)) == FactProjected()
    assert _asked(world, derived_only) == []
    assert {row[1] for row in _asked(world, both)} == {"author"}
    assert index.coverage_audit(key()).defective == frozenset()
    calls = pair.projection.calls
    assert index.project(state(derived_only, "The kiln is hot.")) == FactProjected()
    assert index.project(state(both, KILN)) == FactProjected()
    assert pair.projection.calls == calls


# --- Statement vectors: the questions' code over another source ---------------

STATEMENTS = ("The kiln stands in hall B.", "Hall B holds the only kiln.")


def _state_facts(
    world: World, fact: UUID, statements: tuple[str, ...] = STATEMENTS
) -> None:
    """The fact's ``statements/v1`` row, written past the operator pass."""
    world.admin(
        "INSERT INTO fact_derived_descriptors (fact_id, recipe, principal_id, "
        "descriptor, recorded_at) VALUES (?, 'statements/v1', ?, ?, ?)",
        str(fact), str(uuid4()), statements_bytes(statements), AT,
    )  # fmt: skip


def _stated(world: World, body: str = KILN) -> UUID:
    fact = world.fact(body)
    _state_facts(world, fact)
    return fact


def _stating(world: World, **options: Any) -> tuple[PostgresIndex, Pair, Recording]:
    """An index with statement vectors on, question vectors as given."""
    pair = Pair()
    recording = Recording(world.store, world.gate)
    index = world.index(pair, store=recording, statement_vectors=True, **options)
    return index, pair, recording


def _of(rows: list[tuple[Any, ...]], source: str) -> list[tuple[Any, ...]]:
    return [row for row in rows if row[1] == source]


def test_statement_rows_are_written_with_the_setting_on_alone(world: World) -> None:
    """One row per statement, source 'statements/v1', ordinals in the row's
    order, each embedded as a document as it is stored, in one request, under
    the questions' identity. The author's questions of the same fact are
    neither read nor embedded, and a fact without statements gets no row.
    With the setting off no statement is read or embedded."""
    index, pair, recording = _stating(world)
    off_pair, off_recording = Pair(), Recording(world.store, world.gate)
    off = world.index(off_pair, store=off_recording)
    assert off.identity == index.identity
    assert off.question_identity == index.question_identity
    fact, plain = _described(world), world.fact("The kiln is hot.")
    _state_facts(world, fact)
    assert off.project(state(fact, KILN)) == FactProjected()
    assert off.coverage_audit(key()).defective == frozenset()
    assert off_pair.projection.calls == 2 and _asked(world) == []
    assert not any("fact_derived" in sql for sql, _ in off_recording.queried)
    assert not any("fact_question" in sql for sql, _ in off_recording.queried)
    assert index.project(state(fact, KILN)) == FactProjected()
    assert index.project(state(plain, "The kiln is hot.")) == FactProjected()
    assert pair.projection.calls == 1 + 2  # statements, the plain body
    assert pair.projection.texts[:2] == list(STATEMENTS)
    fingerprint = question_fingerprint(
        index.question_representation_sha256, "statements/v1", STATEMENTS
    )
    assert [row[:6] for row in _asked(world)] == [
        (
            str(fact), "statements/v1", n, index.space, index.question_identity,
            fingerprint,
        )
        for n in range(2)
    ]  # fmt: skip
    for ordinal, text in enumerate(STATEMENTS):
        stored = vector_text(quantize_unit(deterministic_vector(text), DIM), unit=True)
        assert world.admin(
            "SELECT count(*) FROM fact_question WHERE fact_id = ? AND ordinal = ? "
            "AND embedding = ?::vector",
            str(fact), ordinal, stored,
        ) == [(1,)]  # fmt: skip
    assert index.coverage_audit(key()).defective == frozenset()
    assert not any("fact_descriptors" in sql for sql, _ in recording.queried)


def test_the_largest_statements_row_is_one_request(world: World) -> None:
    index, pair, _ = _stating(world)
    fact = world.fact(KILN)
    statements = tuple(f"{n:02} ".ljust(400, "s") for n in range(16))
    _state_facts(world, fact, statements)
    assert index.project(state(fact, KILN)) == FactProjected()
    assert pair.projection.calls == 2 + 1  # body, statements
    assert pair.projection.texts[-16:] == list(statements)
    assert [row[2] for row in _asked(world)] == list(range(16))


def test_statements_that_appear_are_embedded_without_the_body(world: World) -> None:
    """A statements row is only ever inserted, so a fact projected before it
    is owed the statements alone: one request, one write, the body rows as
    they were; and nothing the next time."""
    index, pair, recording = _stating(world)
    fact = world.fact(KILN)
    assert index.project(state(fact, KILN)) == FactProjected()
    assert index.coverage_audit(key()).defective == frozenset()
    body, calls, writes = world.held(fact), pair.projection.calls, recording.writes
    _state_facts(world, fact)
    assert index.coverage_audit(key()).defective == {str(fact)}
    for _ in range(2):
        assert index.project(state(fact, KILN)) == FactProjected()
        assert pair.projection.calls == calls + 1
        assert recording.writes == writes + 1
    assert pair.projection.texts[-2:] == list(STATEMENTS)
    assert world.held(fact) == body and len(_asked(world)) == 2
    assert index.coverage_audit(key()).defective == frozenset()


STATEMENT_DAMAGE = {
    name: sql for name, sql in QUESTION_DAMAGE.items() if name != "questions_changed"
} | {
    "statements_changed": "UPDATE fact_derived_descriptors SET descriptor = "
    + "'\\x"
    + statements_bytes(("The kiln moved to hall C.",)).hex()
    + "'::bytea WHERE fact_id = ?",
}


@pytest.mark.parametrize("change", [*STATEMENT_DAMAGE, "recipe"])
def test_stale_or_damaged_statement_rows_are_replaced_and_the_body_reused(
    world: World, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """As for the questions: each departure is defective under the audit and
    replaced by one request and one write, another embedding identity of the
    questions included, and the body is never embedded again."""
    first, _, _ = _stating(world)
    fact = _stated(world)
    assert first.project(state(fact, KILN)) == FactProjected()
    body = world.held(fact)
    if change == "recipe":
        _next_recipe(monkeypatch)
    else:
        world.admin(STATEMENT_DAMAGE[change], str(fact))
    index, pair, recording = _stating(world)
    assert index.identity == first.identity
    assert index.coverage_audit(key()).defective == {str(fact)}
    writes = recording.writes
    assert index.project(state(fact, KILN)) == FactProjected()
    said = (
        ("The kiln moved to hall C.",) if change == "statements_changed" else STATEMENTS
    )
    assert pair.projection.calls == 1 and pair.projection.texts == list(said)
    assert recording.writes == writes + 1
    assert world.held(fact) == body
    rows = _asked(world)
    assert [row[1:3] for row in rows] == [
        ("statements/v1", n) for n in range(len(said))
    ]
    assert {row[4] for row in rows} == {index.question_identity}
    assert index.coverage_audit(key()).defective == frozenset()


def test_both_sources_coexist_and_leave_each_other_alone(world: World) -> None:
    """With both settings on, a fact with questions and statements holds the
    rows of each, one request a source, the author's exactly as question
    vectors alone write them. Damage to one source's rows is repaired
    without the other's being embedded or rewritten."""
    alone, alone_pair, _ = _questioned(world)
    fact = _described(world)
    _state_facts(world, fact)
    assert alone.project(state(fact, KILN)) == FactProjected()
    authored, calls = _asked(world), alone_pair.projection.calls
    assert [row[1] for row in authored] == ["author"] * 2
    texts = list(alone_pair.projection.texts)
    alone.clear(None)
    both, pair, _ = _stating(world, question_vectors=True)
    assert both.project(state(fact, KILN)) == FactProjected()
    assert pair.projection.calls == calls + 1
    assert pair.projection.texts == [*texts, *STATEMENTS]
    rows = _asked(world)
    assert _of(rows, "author") == authored
    assert len(_of(rows, "statements/v1")) == 2 and len(rows) == 4
    assert both.coverage_audit(key()).defective == frozenset()
    for source, said in (
        ("author", [q.replace("\n", " ") for q in QUESTIONS]),
        ("statements/v1", list(STATEMENTS)),
    ):
        world.admin("DELETE FROM fact_question WHERE source = ?", source)
        assert both.coverage_audit(key()).defective == {str(fact)}
        calls = pair.projection.calls
        assert both.project(state(fact, KILN)) == FactProjected()
        assert pair.projection.calls == calls + 1
        assert pair.projection.texts[-2:] == said
        assert _asked(world) == rows


def test_a_failed_statement_embedding_keeps_the_body_and_the_questions(
    world: World,
) -> None:
    """The provider refuses the statements, which come last: the body and
    question rows stay committed, no statement row is written, the outbox
    row is kept with the closed code, and the retry embeds the statements
    alone."""
    index, pair, _ = _stating(world, question_vectors=True)
    pair.projection.fail = STATEMENTS[1]
    pair.projection.fault = "content"
    fact = _described(world)
    _state_facts(world, fact)
    assert index.project(state(fact, KILN)) == ProjectionFailed(
        "embedding_unavailable", "content"
    )
    world.enqueue(fact)
    assert deliver(world, index).failed == 1
    assert world.outbox() == [(str(fact), 1, "embedding_unavailable")]
    body, authored = world.held(fact), _asked(world)
    assert body[0] != () and [row[1] for row in authored] == ["author"] * 2
    pair.projection.fail = None
    calls = pair.projection.calls
    assert deliver(world, index).delivered == 1 and world.outbox() == []
    assert pair.projection.calls == calls + 1
    assert pair.projection.texts[-2:] == list(STATEMENTS)
    assert world.held(fact) == body and _of(_asked(world), "author") == authored
    assert len(_asked(world)) == 4


@pytest.mark.parametrize("row", ["absent", "unparsable", "another recipe's"])
def test_a_fact_without_readable_statements_has_no_statement_rows(
    world: World, row: str
) -> None:
    """No row, a row that does not parse (damage met while serving: a start
    refuses the store) or a descriptor of another recipe: the projection
    embeds the body, nothing in it fails and no statement row is written. Rows left from before are defective and go
    without a request; with the setting off they are left and not judged."""
    index, pair, _ = _stating(world)
    fact, stale = world.fact(KILN), _stated(world, "The kiln is hot.")
    assert index.project(state(stale, "The kiln is hot.")) == FactProjected()
    assert len(_asked(world, stale)) == 2
    for one in (fact, stale):
        world.admin("DELETE FROM fact_derived_descriptors WHERE fact_id = ?", str(one))
        if row == "unparsable":
            _state_facts(world, one)
            world.admin(
                "UPDATE fact_derived_descriptors SET descriptor = ? WHERE fact_id = ?",
                b'{"statements":[]}', str(one),
            )  # fmt: skip
        elif row == "another recipe's":
            _derived_row(world, one, "descriptors/v1", "the kiln", QUESTIONS[:1])
    calls = pair.projection.calls
    assert index.project(state(fact, KILN)) == FactProjected()
    assert pair.projection.calls == calls + 2  # the body alone
    assert world.held(fact)[0] != () and _asked(world, fact) == []
    off = world.index()
    assert off.coverage_audit(key()).defective == frozenset()
    assert off.project(state(stale, "The kiln is hot.")) == FactProjected()
    assert len(_asked(world, stale)) == 2
    assert index.coverage_audit(key()).defective == {str(stale)}
    calls = pair.projection.calls
    assert index.project(state(stale, "The kiln is hot.")) == FactProjected()
    assert pair.projection.calls == calls and _asked(world) == []
    assert index.coverage_audit(key()).defective == frozenset()


def test_switching_statement_vectors_off_keeps_the_rows_for_later(
    world: World,
) -> None:
    index, _, _ = _stating(world)
    fact = _stated(world)
    assert index.project(state(fact, KILN)) == FactProjected()
    rows = _asked(world)
    off, off_pair, _ = _questioned(world)  # question vectors on, statements off
    assert off.coverage_audit(key()).defective == frozenset()
    assert off.project(state(fact, KILN)) == FactProjected()
    assert off_pair.projection.calls == 0 and _asked(world) == rows
    again, again_pair, again_recording = _stating(world)
    assert again.project(state(fact, KILN)) == FactProjected()
    assert (again_pair.projection.calls, again_recording.writes) == (0, 0)
    assert _asked(world) == rows


def test_repair_queues_the_facts_owed_statement_rows_within_the_cap(
    world: World,
) -> None:
    """Every body is whole when statement vectors are switched on: over the
    cap the start-up pass queues nothing and says how many are owed;
    uncapped, ``repair-index``'s pass queues those facts alone, and delivery
    embeds their statements alone."""
    off = world.index()
    bodies = {world.fact(f"Fact {n}."): f"Fact {n}." for n in range(4)}
    plain, *owed = bodies
    for fact, body in bodies.items():
        assert off.project(state(fact, body)) == FactProjected()
    for fact in owed:
        _state_facts(world, fact)
    on, pair, _ = _stating(world)
    capped = repair_index(world.transactions(), on, uuid_factory=uuid4, cap=2)
    assert (capped.over_cap, capped.targets, capped.enqueued) == (True, 3, 0)
    assert world.outbox() == []
    report = repair_index(world.transactions(), on, uuid_factory=uuid4, cap=None)
    assert report.enqueued == 3
    assert {row[0] for row in world.outbox()} == {str(fact) for fact in owed}
    assert deliver(world, on).delivered == 3 and pair.projection.calls == 3
    assert set(pair.projection.texts) == set(STATEMENTS)
    assert len(_asked(world)) == 6 and _asked(world, plain) == []
    again = repair_index(world.transactions(), on, uuid_factory=uuid4, cap=None)
    assert again.targets == 0


def test_a_rebuild_embeds_the_statements_again(world: World) -> None:
    index, pair, _ = _stating(world, question_vectors=True)
    fact = _described(world)
    _state_facts(world, fact)
    assert index.project(state(fact, KILN)) == FactProjected()
    rows, calls = _asked(world), pair.projection.calls
    stage_rebuild(
        cast(CatalogueStore, world.store), world.transactions(), index,
        uuid_factory=uuid4,
    )  # fmt: skip
    assert _asked(world) == [] and len(world.outbox()) == 1
    assert deliver(world, index).delivered == 1
    assert pair.projection.calls == 2 * calls and _asked(world) == rows


def test_recall_is_the_same_with_and_without_statement_rows(
    world: World, recall_actor: Actor
) -> None:
    """With the setting off nothing reads the statement rows: a recall whose
    query is one of the statements, word for word, answers byte for byte the
    same with the rows present and with them gone, says nothing of statements
    in its policy, and reads the table in neither case."""
    writer, _, _ = _stating(world)
    for body in ("The kiln is in hall B.", "The oven is in hall C.", "Kilns are hot."):
        assert writer.project(state(_stated(world, body), body)) == FactProjected()
    assert len(_asked(world)) == 6
    recording, memory = _recording_memory(world, world.index())
    correlation = uuid4()

    def recalled() -> str:
        answer = memory.recall(
            recall_actor,
            Recall(Scope(REALM, ()), STATEMENTS[0], relevant_only=True),
            correlation_id=correlation,
        )
        assert isinstance(answer, RecallResult) and answer.hits
        assert not answer.semantic_degraded  # body vectors were read
        assert "body vectors (pooled cosine, depth 256)" in answer.policy
        return repr(answer)

    present = recalled()
    world.admin("DELETE FROM fact_question")
    assert recalled() == present
    assert any("fact_state" in sql for sql, _ in recording.queried)
    assert not any("fact_question" in sql for sql, _ in recording.queried)


# --- Ranking by statement vectors ---------------------------------------------

_STATED_POLICY = (
    "body vectors (pooled cosine, the best 512 raised half-way to their best "
    "statement, depth 256)"
)
_STATED_SCORING = "FROM fact_question q WHERE q.source = ?"


def _ranked_by_statements(world: World, on: bool = True) -> PostgresIndex:
    """An index whose every query embeds as E0, statement vectors as given."""
    return world.index(Pair(query=Stub(lambda text: E0)), statement_vectors=on)


def _statement_rows(
    world: World,
    index: PostgresIndex,
    fact: UUID,
    *vectors: list[float],
    source: str = "statements/v1",
    space: str | None = None,
    identity: str | None = None,
) -> None:
    """Question rows written past the index, for constructed vectors."""
    for ordinal, vector in enumerate(vectors):
        world.admin(
            "INSERT INTO fact_question (fact_id, source, ordinal, space, identity, "
            "fingerprint, embedding) VALUES (?, ?, ?, ?, ?, ?, ?::vector)",
            str(fact), source, ordinal, space or index.space,
            identity or index.question_identity, "a" * 64, literal(vector),
        )  # fmt: skip


def _cosine(grade: float) -> list[float]:
    """A unit vector whose grade against E0 is ``grade``."""
    return _unit(2 * grade - 1)


def _pooled_facts(world: World, index: PostgresIndex, *grades: float) -> list[UUID]:
    """One fact per pooled grade, without a usable chunk or a query word."""
    facts = []
    for grade in grades:
        body = f"pooled {world.numbered}"
        fact = world.fact(body)
        world.rows(index, fact, body, ZERO, pooled=_cosine(grade))
        facts.append(fact)
    return facts


def _recalled(
    world: World, actor: Actor, index: PostgresIndex, **options: Any
) -> RecallResult:
    _, memory = _recording_memory(world, index)
    options = {"relevant_only": False, "budget": 1_048_576} | options
    result = memory.recall(
        actor,
        Recall(Scope(REALM, ()), "orbital", **options),
        correlation_id=UUID(int=77, version=4),
    )
    assert isinstance(result, RecallResult) and not result.semantic_degraded
    return result


def _shown_scores(result: RecallResult) -> list[tuple[UUID, float]]:
    return [(hit.fact.fact_id, hit.relevance_score) for hit in result.hits]


def _pooled_grades(index: PostgresIndex) -> dict[UUID, float]:
    evidence = index.search_with_evidence("orbital", 256, (key(),), everyone())
    return {grade.fact_id: grade.score for grade in evidence.pooled}


def test_a_better_statement_raises_its_facts_grade_half_way(
    world: World, recall_actor: Actor
) -> None:
    """Pooled grades 0.8, 0.7 and 0.5. The second fact's best statement
    grades 1.0, so it ranks at 0.7 + (1.0 - 0.7) / 2 = 0.85, above 0.8. Each
    vector score is the grade less the floor over the best less the floor,
    and vectors alone score here. The answer is the same each time."""
    on, off = _ranked_by_statements(world), _ranked_by_statements(world, on=False)
    first, second, last = _pooled_facts(world, on, 0.8, 0.7, 0.5)
    _statement_rows(world, on, second, _cosine(0.6), E0, _cosine(0.9))
    assert _pooled_grades(on) == pytest.approx({first: 0.8, second: 0.85, last: 0.5})
    assert _pooled_grades(off) == pytest.approx({first: 0.8, second: 0.7, last: 0.5})
    plain, raised = (_recalled(world, recall_actor, index) for index in (off, on))
    assert _shown_scores(plain) == [
        (first, 1.0),
        (second, pytest.approx(0.2 / 0.3, abs=2e-6)),
        (last, 0.0),
    ]
    assert _shown_scores(raised) == [
        (second, 1.0),
        (first, pytest.approx(0.3 / 0.35, abs=2e-6)),
        (last, 0.0),
    ]
    assert _STATED_POLICY in raised.policy
    assert "body vectors (pooled cosine, depth 256)" in plain.policy
    for _ in range(3):
        assert repr(_recalled(world, recall_actor, on)) == repr(raised)


def test_a_statement_no_better_than_the_body_changes_nothing(
    world: World, recall_actor: Actor
) -> None:
    """A better statement in the same store then does."""
    on = _ranked_by_statements(world)
    first, second, last = _pooled_facts(world, on, 0.8, 0.7, 0.5)
    without, grades = repr(_recalled(world, recall_actor, on)), _pooled_grades(on)
    _statement_rows(world, on, first, _cosine(0.75), _cosine(0.1))
    _statement_rows(world, on, second, _cosine(0.7))
    assert _pooled_grades(on) == grades
    assert repr(_recalled(world, recall_actor, on)) == without
    _statement_rows(world, on, last, E0)
    assert _pooled_grades(on) == pytest.approx({**grades, last: 0.75})
    assert repr(_recalled(world, recall_actor, on)) != without


def test_the_cut_to_256_is_made_over_the_raised_grades(
    world: World, recall_actor: Actor
) -> None:
    """257 facts, all within the 512. By its pooled grade ``outside`` is last,
    so it is no member; its statement takes it into the 256 and the fact then
    last goes.
    With ``relevant_only`` membership alone admits any of them."""
    on, off = _ranked_by_statements(world), _ranked_by_statements(world, on=False)
    displaced, *inside = _pooled_facts(
        world, on, *(0.6 + n / 1000 for n in range(GRADE_LIMIT))
    )
    (outside,) = _pooled_facts(world, on, 0.55)
    _statement_rows(world, on, outside, _cosine(0.75))  # raised to 0.65
    for index, absent in ((off, outside), (on, displaced)):
        members = {displaced, outside, *inside} - {absent}
        evidence = index.search_with_evidence("orbital", 256, (key(),), everyone())
        assert set(evidence.candidate_ids) == members
        assert len(evidence.pooled) == GRADE_LIMIT
        result = _recalled(world, recall_actor, index, relevant_only=True)
        assert {hit.fact.fact_id for hit in result.hits} == members
    scores = dict(_shown_scores(result))
    # The floor is now the next lowest pooled grade, 0.601, the best 0.855.
    assert scores[outside] == pytest.approx(0.049 / 0.254, abs=5e-6)


def test_equal_raised_grades_follow_the_ranking_order(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without recorded times (tools) identity decides among grades that
    quantise alike, whatever the unquantised ones say, at the cut at 256 as
    at the statement depth."""
    on, off = _ranked_by_statements(world), _ranked_by_statements(world, on=False)

    def found(index: PostgresIndex) -> tuple[UUID, ...]:
        evidence = index.search_with_evidence("orbital", 256, (key(),), everyone())
        return evidence.candidate_ids

    low, high = _pooled_facts(world, on, 0.8, 0.8000002)
    assert low < high
    grades = _pooled_grades(on)
    assert grades[low] < grades[high]
    assert found(on) == (low, high)
    # Off, the unquantised grade decides, as before there were raised grades.
    assert found(off) == (high, low)
    monkeypatch.setattr(pg_index, "GRADE_LIMIT", 1)
    assert found(on) == (low,)
    monkeypatch.undo()
    # The one place at the statement depth is the lower identity's too.
    monkeypatch.setattr(pg_index, "STATEMENT_DEPTH", 1)
    for fact in (low, high):
        _statement_rows(world, on, fact, E0)
    assert _pooled_grades(on) == pytest.approx({low: 0.9, high: grades[high]})


@pytest.mark.parametrize(
    "unusable",
    ["space", "identity", "width", "zero", "author", "other-scope", "stale-body",
     "no-state", "other-state", "unusable-pooled"],
)  # fmt: skip
def test_unusable_statement_rows_contribute_nothing(
    world: World, recall_actor: Actor, unusable: str
) -> None:
    """Each statement below would grade 1.0. Nothing of it reaches a grade,
    a member or a score, while ``control``'s usable one counts throughout."""
    on = _ranked_by_statements(world)
    _, target, control = _pooled_facts(world, on, 0.8, 0.7, 0.5)
    _statement_rows(world, on, control, E0)
    vector, change = E0, dict[str, Any]()
    if unusable == "space":
        change = {"space": "another space"}
    elif unusable == "identity":
        change = {"identity": "b" * 64}
    elif unusable == "author":
        change = {"source": "author"}
    elif unusable == "width":
        vector = [1.0, 0.0, 0.0]
    elif unusable == "zero":
        vector = ZERO
    else:
        scope = SIBLING if unusable == "other-scope" else ROOT
        target = world.fact("unlisted", scope)
        if unusable != "no-state":
            world.rows(
                on, target, "unlisted", ZERO,
                pooled=ZERO if unusable == "unusable-pooled" else _cosine(0.9),
                identity="c" * 64 if unusable == "other-state" else None,
                fingerprint="d" * 64 if unusable == "stale-body" else None,
            )  # fmt: skip
    without, grades = repr(_recalled(world, recall_actor, on)), _pooled_grades(on)
    assert grades[control] == pytest.approx(0.75)
    _statement_rows(world, on, target, vector, **change)
    assert _pooled_grades(on) == grades
    assert repr(_recalled(world, recall_actor, on)) == without


def test_an_unusable_statement_hides_no_good_one(world: World) -> None:
    """A zero vector and one of another width beside a statement at 0.9."""
    on = _ranked_by_statements(world)
    (fact,) = _pooled_facts(world, on, 0.5)
    _statement_rows(world, on, fact, ZERO, [1.0, 0.0, 0.0], _cosine(0.9))
    assert _pooled_grades(on) == pytest.approx({fact: 0.7})


def _bound_facts(recording: Recording) -> list[list[str]]:
    """The fact ids each statement read bound, after its five fixed values."""
    return [
        [str(value) for value in p[5:]]
        for q, p in recording.bound
        if _STATED_SCORING in q
    ]


def test_only_admitted_facts_statements_are_read(
    world: World, recall_actor: Actor
) -> None:
    """The read names the admitted facts and no other, on the disclosure
    read's connection: read A, the disclosure read and the re-check are all
    the reads there are. The answers equal those with the hidden facts'
    statements gone."""
    index = _ranked_by_statements(world)
    readable, hidden = _mixed(world, index)
    for fact in (*readable, *hidden):
        _statement_rows(world, index, fact, _cosine(0.95), _cosine(0.2))
    recording, memory = _recording_memory(world, index)

    def answers() -> str:
        recording.reads, recording.bound = 0, []
        result = memory.recall(
            recall_actor,
            Recall(
                Scope(REALM, ()), "q", trust_filters=_VALIDATED, relevant_only=False
            ),
            correlation_id=UUID(int=77, version=4),
        )
        assert isinstance(result, RecallResult) and not result.semantic_degraded
        assert {hit.fact.fact_id for hit in result.hits} == set(readable)
        assert _STATED_POLICY in result.policy
        (bound,) = _bound_facts(recording)
        assert sorted(bound) == sorted(str(fact) for fact in readable)
        assert recording.reads == 3
        return repr(result)

    before = answers()
    assert hidden
    for fact in hidden:
        world.admin("DELETE FROM fact_question WHERE fact_id = ?", str(fact))
    assert answers() == before


def test_a_fact_past_the_512_best_plain_grades_is_never_raised(
    world: World, recall_actor: Actor
) -> None:
    """514 facts. The 512th by plain grade has a perfect statement and enters
    the 256; the two after it have one too, are not read and stay out."""
    assert STATEMENT_DEPTH == 512
    index = _ranked_by_statements(world)
    facts = _pooled_facts(world, index, *(0.9 - n / 2000 for n in range(514)))
    for fact in facts[511:]:
        _statement_rows(world, index, fact, E0)
    recording, memory = _recording_memory(world, index)
    result = memory.recall(
        recall_actor,
        Recall(Scope(REALM, ()), "orbital", budget=1_048_576),
        correlation_id=uuid4(),
    )
    assert isinstance(result, RecallResult) and not result.semantic_degraded
    assert {hit.fact.fact_id for hit in result.hits} == {*facts[:255], facts[511]}
    bound = _bound_facts(recording)
    assert [len(ids) for ids in bound] == [400, 112]
    assert pg_index._STATEMENT_CHUNK == retrieval._SELECT_CHUNK
    assert {i for ids in bound for i in ids} == {str(fact) for fact in facts[:512]}


def test_a_stale_body_takes_no_place_among_the_512(
    world: World, recall_actor: Actor
) -> None:
    """The 512 are chosen among the facts the cut at 256 would accept. A
    fact whose stored fingerprint is not its body's has the best grade; the
    fact it would push out of the 512 is the one with a statement, which
    takes it from last to first."""
    index = _ranked_by_statements(world)
    stale = world.fact("stale")
    world.rows(index, stale, "stale", ZERO, pooled=_cosine(0.99), fingerprint="d" * 64)
    *_, last = facts = _pooled_facts(world, index, *[0.75] * 511, 0.7)
    for fact in (stale, last):
        _statement_rows(world, index, fact, E0)
    recording, memory = _recording_memory(world, index)
    result = memory.recall(
        recall_actor,
        Recall(Scope(REALM, ()), "orbital", budget=1_048_576),
        correlation_id=uuid4(),
    )
    assert isinstance(result, RecallResult) and not result.semantic_degraded
    assert result.hits[0].fact.fact_id == last
    assert {i for ids in _bound_facts(recording) for i in ids} == set(map(str, facts))
    grades = _pooled_grades(index)
    assert grades[last] == pytest.approx(0.85) and stale not in grades


def test_a_tie_at_the_statement_depth_follows_the_ranking_order(
    world: World, recall_actor: Actor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three facts of one plain grade after quantising, for one last place:
    the newest takes it, then the lower identity, whatever the unquantised
    grade says. Without recorded times identity decides among exact equals."""
    monkeypatch.setattr(pg_index, "STATEMENT_DEPTH", 2)
    index = _ranked_by_statements(world)
    first, *tied = _pooled_facts(world, index, 0.9, 0.8000002, 0.8, 0.8)
    for fact, at in zip(tied, ("10", "09", "11"), strict=True):
        world.admin(
            "UPDATE facts SET recorded_at = ? WHERE fact_id = ?",
            f"2026-11-30T{at}:00:00.000000Z", str(fact),
        )  # fmt: skip
        _statement_rows(world, index, fact, E0)
    recording, memory = _recording_memory(world, index)

    def bound() -> list[str]:
        recording.bound = []
        memory.recall(
            recall_actor,
            Recall(Scope(REALM, ()), "orbital"),
            correlation_id=uuid4(),
        )
        (ids,) = _bound_facts(recording)
        return ids

    assert bound() == [str(first), str(tied[2])]
    world.admin("UPDATE facts SET recorded_at = ?", AT)
    assert bound() == [str(first), str(tied[0])]
    world.admin(
        "UPDATE fact_state SET pooled = ?::vector WHERE fact_id = ?",
        literal(_cosine(0.8)), str(tied[0]),
    )  # fmt: skip
    evidence = index.search_with_evidence("orbital", 256, (key(),), everyone())
    grades = {grade.fact_id: grade.score for grade in evidence.pooled}
    assert [grades[fact] for fact in tied] == pytest.approx([0.9, 0.8, 0.8])


def test_the_statement_depth_is_shared_equally_among_the_partitions(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The best of each partition are raised, however they compare with
    another partition's: 0.6 here, and not 0.8 there. The odd third place
    goes to nobody."""
    monkeypatch.setattr(pg_index, "STATEMENT_DEPTH", 3)
    recording = Recording(world.store, world.gate)
    index = world.index(
        Pair(query=Stub(lambda text: E0)), store=recording, statement_vectors=True
    )
    expected: dict[UUID, float] = {}
    chosen = []
    for scope, best in ((ROOT, 0.9), (CHILD, 0.6)):
        for grade in (best, best - 0.1):
            fact = world.fact(f"in {scope} {grade}", scope)
            world.rows(index, fact, f"in {scope} {grade}", ZERO, pooled=_cosine(grade))
            _statement_rows(world, index, fact, E0)
            expected[fact] = (grade + 1) / 2 if grade == best else grade
            if grade == best:
                chosen.append(str(fact))
    evidence = index.search_with_evidence(
        "orbital", 256, (key(), key(CHILD)), everyone()
    )
    assert {g.fact_id: g.score for g in evidence.pooled} == pytest.approx(expected)
    assert _bound_facts(recording) == [chosen]


def _scoped_facts(
    world: World, index: PostgresIndex, scope: str, count: int, **options: Any
) -> list[str]:
    """Facts of ``scope``, best plain grade first, each with a statement."""
    facts = []
    for n in range(count):
        body = f"scoped {world.numbered}"
        fact = world.fact(body, scope)
        world.rows(index, fact, body, ZERO, pooled=_cosine(0.9 - n / 2000), **options)
        _statement_rows(world, index, fact, E0)
        facts.append(str(fact))
    return facts


@pytest.mark.parametrize(
    ("partitions", "share"), [(1, 512), (2, 256), (3, 170), (17, 30)]
)
def test_a_request_reads_the_statements_of_512_facts_at_most(
    world: World, partitions: int, share: int
) -> None:
    """Every partition holds one fact more than its share: the best ``share``
    of each are read and raised, no other."""
    recording = Recording(world.store, world.gate)
    index = world.index(
        Pair(query=Stub(lambda text: E0)), store=recording, statement_vectors=True
    )
    scopes = [ROOT, *(f'[{{"id":"s{n}","kind":"project"}}]' for n in range(16))]
    scopes = scopes[:partitions]
    held = [_scoped_facts(world, index, scope, share + 1) for scope in scopes]
    evidence = index.search_with_evidence(
        "orbital", 256, tuple(key(scope) for scope in scopes), everyone()
    )
    read = [fact for ids in _bound_facts(recording) for fact in ids]
    assert len(read) == len(set(read)) == partitions * share <= STATEMENT_DEPTH == 512
    assert set(read) == {fact for facts in held for fact in facts[:share]}
    grades = {str(grade.fact_id): grade.score for grade in evidence.pooled}
    for facts in held:
        assert grades[facts[0]] == pytest.approx(0.95)
        if share < GRADE_LIMIT:  # else the one past the share is cut
            assert grades[facts[share - 1]] == pytest.approx(
                (1.9 - (share - 1) / 2000) / 2
            )
            assert grades[facts[share]] == pytest.approx(0.9 - share / 2000)


def test_a_partition_without_an_eligible_hit_takes_no_share(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Of six partitions one is empty, one holds only a stale body, one only a
    fact not admitted and one only an unusable grade. The other two halve the
    budget; what the smaller leaves goes to nobody."""
    monkeypatch.setattr(pg_index, "STATEMENT_DEPTH", 6)
    recording = Recording(world.store, world.gate)
    index = world.index(
        Pair(query=Stub(lambda text: E0)), store=recording, statement_vectors=True
    )
    empty, stale, refused, unusable = (
        f'[{{"id":"{name}","kind":"project"}}]'
        for name in ("empty", "stale", "refused", "unusable")
    )
    many = _scoped_facts(world, index, ROOT, 5)
    one = _scoped_facts(world, index, CHILD, 1)
    _scoped_facts(world, index, stale, 2, fingerprint="d" * 64)
    hidden = _scoped_facts(world, index, refused, 2)
    world.rows(index, world.fact("unusable", unusable), "unusable", ZERO, pooled=ZERO)
    scopes = (empty, stale, refused, unusable, ROOT, CHILD)
    index.search_with_evidence(
        "orbital",
        256,
        tuple(map(key, scopes)),
        everyone() - {UUID(fact) for fact in hidden},
    )
    (read,) = _bound_facts(recording)
    assert sorted(read) == sorted([*many[:3], *one])


def test_the_grouped_read_gives_each_facts_best_usable_statement(
    world: World,
) -> None:
    """One row per fact, whose grade is the best of its statements' own grades
    that are numbers in [0, 1], bit for bit: the rule before the read was
    grouped. A fact with none has a NULL or NaN grade and is left out."""
    index = _ranked_by_statements(world)
    short, opposite = [1.0, 0.0, 0.0], _cosine(0.0)
    held = {
        fact: vectors
        for fact, vectors in zip(
            _pooled_facts(world, index, *[0.5] * 7),
            (
                (_cosine(0.3), _cosine(0.9), _cosine(0.7)),
                (ZERO, _cosine(0.8)),
                (_cosine(0.8), ZERO, short),
                (short, _cosine(0.2)),
                (opposite, ZERO),
                (ZERO, short),
                (short,),
            ),
            strict=True,
        )
    }
    for fact, vectors in held.items():
        _statement_rows(world, index, fact, *vectors)
    expected: dict[str, float] = {}
    for fact, score in world.admin(
        "SELECT fact_id, (2 - CASE WHEN vector_dims(embedding) = ? "
        "THEN cosine_distance(embedding, ?::text::vector) END) / 2 FROM fact_question",
        DIM, literal(E0),
    ):  # fmt: skip
        if type(score) is float and 0.0 <= score <= 1.0:
            expected[fact] = max(score, expected.get(fact, 0.0))
    assert set(expected) == {str(fact) for fact in [*held][:5]}
    prepared = index.prepare_evidence("orbital", 256, (key(),))
    chosen = tuple(map(str, held))
    rows: list[Any] = []

    class Counted:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def execute(self, sql: str, parameters: Any) -> Any:
            found = self.inner.execute(sql, parameters).fetchall()
            rows.extend(found)
            return SimpleNamespace(fetchall=lambda: found)

    with world.store.read() as connection:
        best = index._best_statements(
            cast(Any, Counted(connection)), cast(Any, prepared), chosen
        )
    assert best == expected
    assert sorted(fact for fact, _ in rows) == sorted(chosen)


def test_a_refused_facts_statement_gives_it_no_place(world: World) -> None:
    """A fact outside the admitted set takes no place, however good its
    statement; the admitted one's counts, and so does the other's once it is
    admitted."""
    on = _ranked_by_statements(world)
    kept, refused = _pooled_facts(world, on, 0.6, 0.5)
    _statement_rows(world, on, kept, _cosine(0.8))
    _statement_rows(world, on, refused, E0)
    evidence = on.search_with_evidence("orbital", 256, (key(),), frozenset({kept}))
    assert {g.fact_id: g.score for g in evidence.pooled} == pytest.approx({kept: 0.7})
    assert evidence.candidate_ids == (kept,)
    assert _pooled_grades(on) == pytest.approx({kept: 0.7, refused: 0.75})


def test_a_failed_statement_read_answers_by_words(
    world: World, recall_actor: Actor
) -> None:
    """The server refuses the statement read, which fails the disclosure
    read's transaction after admission. Nothing more is asked on it: a fresh
    read answers by words, marked degraded, in recall and in recall-page."""
    index = _ranked_by_statements(world)
    (fact,) = _pooled_facts(world, index, 0.6)
    _statement_rows(world, index, fact, E0)
    recording, memory = _recording_memory(world, index)
    asked: list[str] = []

    def refuse(sql: str) -> None:
        asked.append(sql)
        if _STATED_SCORING in sql:
            world.admin("REVOKE SELECT ON fact_question FROM cairn_app")

    recording.before = refuse
    scope = Scope(REALM, ())
    reported: list[None] = []
    recalled = memory.recall(
        recall_actor,
        Recall(scope, "pooled"),
        correlation_id=uuid4(),
        _on_semantic_invalid=lambda: reported.append(None),
    )
    assert isinstance(recalled, RecallResult) and recalled.semantic_degraded
    assert [hit.fact.fact_id for hit in recalled.hits] == [fact]
    assert recalled.policy.startswith("fused/v1: ")
    # The operator's event: without it a lost privilege leaves no trace.
    assert reported == [None]
    # Read A, the disclosure read, and the fresh one: no re-check between.
    assert recording.reads == 3
    paged = CairnMemoryPages(memory, SnapshotStore()).recall_page(
        recall_actor, RecallPage(scope, "pooled"), correlation_id=uuid4()
    )
    assert isinstance(paged, RecallPageResult) and paged.semantic_degraded
    assert [hit.memory.fact.fact_id for hit in paged.hits] == [fact]
    assert recording.reads == 6
    assert sum(_STATED_SCORING in sql for sql in asked) == 2


def test_drift_confirmed_during_the_statement_read_answers_by_words(
    world: World, recall_actor: Actor
) -> None:
    index = _ranked_by_statements(world)
    (fact,) = _pooled_facts(world, index, 0.6)
    recording, memory = _recording_memory(world, index)

    def drift(sql: str) -> None:
        if _STATED_SCORING in sql:
            _confirmed_drift(index)

    recording.before = drift
    result = memory.recall(
        recall_actor, Recall(Scope(REALM, ()), "pooled"), correlation_id=uuid4()
    )
    assert isinstance(result, RecallResult) and result.semantic_degraded
    assert [hit.fact.fact_id for hit in result.hits] == [fact]


def test_the_pages_and_suggest_rank_by_statements_too(
    world: World, recall_actor: Actor
) -> None:
    """recall-page orders as recall does and names the rule; its next page
    keeps the first page's order and policy although the statements are gone
    by then. suggest's internal recall ranks the same way, and its full
    policy is one the client's closed check accepts."""
    index = _ranked_by_statements(world)
    first, second, last = _pooled_facts(world, index, 0.8, 0.7, 0.5)
    _statement_rows(world, index, second, E0)
    scope = Scope(REALM, ())
    _, memory = _recording_memory(world, index)
    pages = CairnMemoryPages(memory, SnapshotStore())
    page = pages.recall_page(
        recall_actor, RecallPage(scope, "orbital", limit=1), correlation_id=uuid4()
    )
    assert isinstance(page, RecallPageResult) and page.next_cursor is not None
    assert [hit.memory.fact.fact_id for hit in page.hits] == [second]
    assert _STATED_POLICY in page.policy
    suggested = suggest(
        memory, recall_actor, Suggest(scope, "orbital"), correlation_id=uuid4()
    )
    assert isinstance(suggested, SuggestionResult) and suggested.policy is not None
    assert not suggested.semantic_degraded
    assert _STATED_POLICY in suggested.policy
    assert suggested.policy in recall_pipeline.fused_policies()
    assert [item.facts[0].fact.fact_id for item in suggested.items] == [
        second,
        first,
        last,
    ]
    world.admin("DELETE FROM fact_question")
    rest = pages.recall_continue(
        recall_actor, RecallContinue(scope, page.next_cursor), correlation_id=uuid4()
    )
    assert isinstance(rest, RecallPageResult)
    assert [hit.memory.fact.fact_id for hit in rest.hits] == [first, last]
    assert rest.policy == page.policy


def test_retrieve_reads_no_statement_vector(world: World) -> None:
    """retrieve's plain search keeps the pooled grade and its floor, and asks
    for no statement; recall's evidence, on the same index, does."""
    recording = Recording(world.store, world.gate)
    on = world.index(
        Pair(query=Stub(lambda text: E0)), store=recording, statement_vectors=True
    )
    off = _ranked_by_statements(world, on=False)
    _pooled_facts(world, on, 0.9, 0.8)
    (below,) = _pooled_facts(world, on, 0.5)
    _statement_rows(world, on, below, E0)
    found = off.search("orbital", 10, (key(),), **_CURRENT)
    assert on.search("orbital", 10, (key(),), **_CURRENT) == found
    assert len(found) == 2 and below not in found
    sent = [sql for sql, _ in recording.bound]
    assert any("fact_state" in sql for sql in sent)
    assert not any("fact_question" in sql for sql in sent)
    assert _pooled_grades(on)[below] == pytest.approx(0.75)
    assert _bound_facts(recording)


def test_a_damaged_body_is_owed_once_and_hides_no_other_fact(world: World) -> None:
    """The audit completes; the damaged fact is defective with a
    state row and absent without one, repair queues one row for it, and the
    rest of the partition is judged as before."""
    index = world.index()
    whole, damaged = world.fact("A whole fact."), world.fact("A damaged fact.")
    absent = world.fact("Damaged and never indexed.")
    for fact, body in ((whole, "A whole fact."), (damaged, "A damaged fact.")):
        assert index.project(state(fact, body)) == FactProjected()
    for fact in (damaged, absent):
        world.admin("UPDATE facts SET body = ? WHERE fact_id = ?", b"\xff", str(fact))
    audit = index.coverage_audit(key())
    assert audit.present == {str(whole), str(damaged)}
    assert audit.defective == {str(damaged)}
    for owed in (2, 0):
        report = repair_index(world.transactions(), index, uuid_factory=uuid4, cap=None)
        assert report.targets == owed
    assert deliver(world, index).delivered == 0
    assert {row[0] for row in world.outbox()} == {str(damaged), str(absent)}


def test_a_damaged_body_leaves_semantic_recall_whole(
    world: World, recall_actor: Actor
) -> None:
    """Scoring returns bodies too. The others keep their grades,
    nothing is marked degraded, and the damaged fact is counted."""
    index = _fixed(world)
    facts = [world.fact(f"fact {n}") for n in range(3)]
    for n, fact in enumerate(facts):
        world.rows(index, fact, f"fact {n}", NEAR, pooled=NEAR)
    world.admin("UPDATE facts SET body = ? WHERE fact_id = ?", b"\xff", str(facts[1]))
    memory = CairnMemory(
        world.store,
        world.transactions(),
        lambda: NOW,
        uuid4,
        SecretScreen(),
        semantic_evidence=index,
    )
    result = memory.recall(
        recall_actor, Recall(Scope(REALM, ()), "orbital"), correlation_id=uuid4()
    )
    assert isinstance(result, RecallResult) and not result.semantic_degraded
    assert {hit.fact.fact_id for hit in result.hits} == {facts[0], facts[2]}
    assert result.omitted.unreadable == 1
