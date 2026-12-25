"""The Attic's search rows on PostgreSQL, filled after custody commits
(slice 5, PR 5.5r; design note 5).

Every case runs through the ``catalogue`` fixture's store as ``cairn_app``,
with delivery's real path seeding the payloads. What a search row holds is
read by an observer on the superuser's own session: absent, NULL, or its
lexemes with their positions, through ``unnest(vector)``.

Fault tools (``support.catalogue_scan``): ``failing_at`` with 54000;
``timing_out_at``, which sets a one-millisecond statement timeout before
one send in that statement's own transaction; ``_intercepting`` with
``every``, the persistent variant, which here sends every P of chosen
payloads with a key no payload has, so that the foreign key refuses it; and
a superuser session holding the gate row. The cooldown and the budget run
on an injected clock.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import anyio
import pytest
from support.catalogue_fixture import Catalogue
from support.catalogue_scan import (
    FaultError,
    _diagnosis,
    _intercepting,
    failing_at,
    recording,
    timing_out_at,
)
from support.pg_custody import EXACT, NOW, World, canary_in, canary_probe, world_for
from support.pg_statements import SEARCH_CANDIDATES
from support.tamper import connect as pg_connect

from cairn.catalogue import verification
from cairn.catalogue.sql_scan import to_numbered
from cairn.catalogue.transactions import CatalogueTransactions
from cairn.catalogue.verification import AtticSearchCheck, VerificationError
from cairn.evidence.adapter import FetchedPayload
from cairn.evidence.delivery import deliver_evidence_outbox
from cairn.evidence.pg_attic import PostgresAttic
from cairn.runtime import delivery as runtime_delivery
from cairn.runtime.delivery import _drain_once, run_delivery_loop
from cairn.runtime.logging import SafeLogger

pytestmark = pytest.mark.postgres

P, C, N = (SEARCH_CANDIDATES[name] for name in "PCN")
R1A = (
    "SELECT p.id, p.evidence_id, p.payload FROM attic_payloads p "
    "WHERE NOT EXISTS (SELECT 1 FROM attic_search s "
    "WHERE s.payload_id = p.id) ORDER BY p.id LIMIT ?"
)
R1B = (
    "SELECT p.id, p.evidence_id, p.payload FROM attic_payloads p "
    "WHERE p.id > ? AND NOT EXISTS (SELECT 1 FROM attic_search s "
    "WHERE s.payload_id = p.id) ORDER BY p.id LIMIT ?"
)
K = "SELECT payload_id FROM attic_search WHERE payload_id = ?"
SITES = {
    f"src/cairn/evidence/pg_attic.py::{site}"
    for site in (
        "PostgresAttic._candidates#1",
        "_vector_limited#1",
        "PostgresAttic._index.<locals>.work#1",
        "PostgresAttic._index.<locals>.work#2",
        "PostgresAttic._index.<locals>.work#3",
    )
}
SECOND = UUID("44444444-4444-4444-8444-444444444444")
THIRD = UUID("45555555-5555-4555-8555-555555555555")

SENTENCE = b"the quick brown fox jumps over the lazy dog "
# About 1 MiB of prose, whole sentences: its vector is representable.
PROSE = SENTENCE * (1_048_576 // len(SENTENCE))
PROSE_WORDS = {"the", "quick", "brown", "fox", "jumps", "over", "lazy", "dog"}
LONG_WORD = b"a" * 4096


def _word(number: int) -> str:
    letters = []
    for _ in range(8):
        number, letter = divmod(number, 26)
        letters.append(chr(ord("a") + letter))
    return "".join(letters)


# PR 5.0's limit input: 110,000 distinct 8-letter words, 989,999 bytes,
# whose vector cannot be represented (54000).
LIMIT = " ".join(_word(number) for number in range(110_000)).encode()


@pytest.fixture
def world(catalogue: Catalogue) -> World:
    return world_for(catalogue)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Kept(logging.Handler):
    """The safe logger's records: level and the fields it set."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[tuple[int, dict[str, Any]]] = []

    def emit(self, record: logging.LogRecord) -> None:
        fields = {
            k: v for k, v in asdict(cast(Any, record.msg)).items() if v is not None
        }
        self.lines.append((record.levelno, fields))


def _logger() -> tuple[SafeLogger, Kept]:
    kept = Kept()
    inner = logging.Logger("test.search-repair", level=logging.DEBUG)
    inner.addHandler(kept)
    return SafeLogger(inner), kept


def _not_indexed(evidence: UUID, kind: str, code: str) -> tuple[int, dict[str, Any]]:
    return (
        logging.WARNING,
        {
            "event": "evidence_search_not_indexed",
            "evidence_id": str(evidence),
            "exception_type": kind,
            "adapter_code": code,
        },
    )


def _identity(number: int) -> UUID:
    return UUID(f"6{number:07x}-1111-4111-8111-111111111111")


def _seed(world: World, *payloads: bytes, first: int = 1) -> list[int]:
    """Each payload under an identity of its own, delivered by delivery's
    real path, in this order; their payload row ids."""
    identities = []
    for number, payload in enumerate(payloads, first):
        identity = _identity(number)
        world.add_record(identity, payload)
        world.enqueue(number, payload, identity, f"2026-11-29T12:00:00.{number:06d}Z")
        identities.append(identity)
    report = deliver_evidence_outbox(world.transactions, world.attic, clock=lambda: NOW)
    assert report.delivered == len(payloads)
    return [_payload_id(world, identity) for identity in identities]


def _payload_id(world: World, identity: UUID) -> int:
    ((found,),) = world.rows(
        "SELECT id FROM attic_payloads WHERE evidence_id = ?", (str(identity),)
    )
    return int(found)


def _search(world: World) -> dict[int, dict[str, list[int]] | None]:
    """Each search row by payload id: None when NULL, else its lexemes with
    their positions."""
    conninfo = world.catalogue.database("main").conninfo()
    with pg_connect(conninfo) as connection:
        found: dict[int, dict[str, list[int]] | None] = {
            payload_id: None if null else {}
            for payload_id, null in connection.execute(
                "SELECT payload_id, vector IS NULL FROM cairn_index.attic_search"
            )
        }
        for payload_id, lexeme, positions in connection.execute(
            "SELECT s.payload_id, u.lexeme, u.positions "
            "FROM cairn_index.attic_search s, unnest(s.vector) u"
        ):
            lexemes = found[payload_id]
            assert lexemes is not None
            lexemes[lexeme] = list(positions)
    return found


def _bigint(value: int) -> bytes:
    """A bigint parameter's binary wire form."""
    return value.to_bytes(8, "big", signed=True)


def _wire(*statements: str) -> set[str]:
    return {to_numbered(statement)[0] for statement in statements}


def _texts(fault_or_sent: Any) -> set[str]:
    sent = getattr(fault_or_sent, "sent", fault_or_sent)
    return {text for text, _ in sent.statements}


@contextmanager
def _p_failing_for(
    world: World, *payload_ids: int
) -> Iterator[tuple[list[int], list[tuple[int, Any, Any]]]]:
    """Every P for these payloads goes out with the key -1, which no payload
    has, so that the foreign key refuses it (23503) in the row's own write;
    every other send as made. Yields the payload ids failed, one per send,
    and for each such send its payload id, bound values and server results
    (status, SQLSTATE, constraint)."""
    keys = {_bigint(payload_id): payload_id for payload_id in payload_ids}
    failed: list[int] = []
    refused: list[tuple[int, Any, Any]] = []

    def act(sending: Callable[[Any], Any], pgconn: Any, values: Any) -> Any:
        chosen = list(values or ())
        if not (chosen and chosen[0] in keys):
            return sending(chosen)
        failed.append(keys[chosen[0]])
        chosen[0] = _bigint(-1)
        results = sending(chosen)
        refused.append((failed[-1], chosen, [_diagnosis(r) for r in results]))
        return results

    with _intercepting(world.catalogue.path("main"), P, act, every=True):
        yield failed, refused


@contextmanager
def _observing(world: World, statement: str) -> Iterator[list[tuple[Any, Any]]]:
    """Every send of ``statement``, as made: its bound values and server
    results (status, SQLSTATE, constraint)."""
    seen: list[tuple[Any, Any]] = []

    def act(sending: Callable[[Any], Any], pgconn: Any, values: Any) -> Any:
        results = sending(values)
        seen.append((list(values or ()), [_diagnosis(r) for r in results]))
        return results

    with _intercepting(world.catalogue.path("main"), statement, act, every=True):
        yield seen


# --- Classification (decision 5) ------------------------------------------------


def test_prose_a_long_word_and_the_limit_text_are_classified_by_c(
    world: World,
) -> None:
    """1 MiB of prose is Indexed; one 4,096-byte word is Indexed with an
    empty vector, not NULL; the limit text is Unsearchable: C raises 54000
    for real and N commits."""
    prose, long_word, limit = _seed(world, PROSE, LONG_WORD, LIMIT)
    logger, kept = _logger()
    assert world.attic.repair_search(logger=logger) == (3, 0)
    found = _search(world)
    assert set(found) == {prose, long_word, limit}
    assert set(found[prose] or {}) == PROSE_WORDS
    assert found[long_word] == {}
    assert found[limit] is None
    assert kept.lines == []


def test_a_failing_p_after_a_successful_c_is_not_indexed_not_null(
    world: World,
) -> None:
    """P's text replaced with the limit text over a prose payload: C has
    succeeded, so P's 54000 leaves the row missing and due, with one safe
    line, and no NULL is written."""
    _seed(world, SENTENCE)
    logger, kept = _logger()
    with failing_at(world.catalogue.path("main"), P, 2, LIMIT, None, sqlstate="54000"):
        assert world.attic.repair_search(logger=logger) == (0, 0)
    assert _search(world) == {}
    assert kept.lines == [_not_indexed(_identity(1), "StoreError", "54000")]


def test_a_timeout_of_c_is_not_indexed_and_sends_no_write(world: World) -> None:
    _seed(world, PROSE)
    logger, kept = _logger()
    with timing_out_at(world.catalogue.path("main"), C) as fault:
        assert world.attic.repair_search(logger=logger) == (0, 0)
    assert not _texts(fault) & _wire(K, P, N)
    assert _search(world) == {}
    assert kept.lines == [_not_indexed(_identity(1), "StoreError", "57014")]


def test_a_timeout_that_never_fires_fails_its_block(world: World) -> None:
    """The tool's own guard: a send it was told to time out that never
    came (one C in the pass, the second asked for) fails the block."""
    _seed(world, SENTENCE)
    with pytest.raises(FaultError, match="did not time out"):
        with timing_out_at(world.catalogue.path("main"), C, occurrence=2):
            assert world.attic.repair_search(logger=None) == (1, 0)


def test_a_row_written_between_r1b_and_k_is_skipped(world: World) -> None:
    """Eleven payloads: the first pass takes a full page, so the second
    reads R1b. A fixture row written just before that pass's C is found by
    K: nothing is sent to write, and no 23505 is met."""
    ids = _seed(world, *(SENTENCE for _ in range(11)))
    logger, kept = _logger()
    assert world.attic.repair_search(logger=logger) == (10, 1)
    conninfo = world.catalogue.database("main").conninfo()

    def act(sending: Callable[[Any], Any], pgconn: Any, values: Any) -> Any:
        with pg_connect(conninfo, autocommit=True) as admin:
            admin.execute(
                "INSERT INTO cairn_index.attic_search (payload_id) VALUES (%s)",
                (ids[10],),
            )
        return sending(values)

    with _intercepting(world.catalogue.path("main"), C, act) as fault:
        assert world.attic.repair_search(logger=logger) == (0, 0)
    texts = _texts(fault)
    assert _wire(R1B, C, K) <= texts
    assert not texts & _wire(P, N)
    assert _search(world)[ids[10]] is None
    assert kept.lines == []


def test_the_gate_row_held_stops_the_pass_with_nothing_written(
    world: World,
) -> None:
    """The write's fence waits for the gate row and its lock timeout ends
    it: the write was never admitted, so the row is not examined, not
    cooled and not logged, and the next pass indexes it."""
    _seed(world, SENTENCE)
    store = world.catalogue.timed("main", statement_timeout_ms=500, lock_timeout_ms=500)
    transactions = CatalogueTransactions(
        store,
        writer_gate=threading.Lock(),
        clock=lambda: NOW,
        uuid_factory=lambda: EXACT,
    )
    attic = PostgresAttic(transactions)
    logger, kept = _logger()
    conninfo = world.catalogue.database("main").conninfo()
    with pg_connect(conninfo) as session:
        session.execute("SELECT * FROM cairn.instance_gate FOR UPDATE")
        assert attic.repair_search(logger=logger) == (0, 1)
        session.rollback()
    assert _search(world) == {}
    assert kept.lines == []
    assert attic.repair_search(logger=logger) == (1, 0)


# --- Advancing past failures (decision 9) -----------------------------------------


def test_a_persistently_failing_payload_cools_and_blocks_nothing(
    world: World,
) -> None:
    """One of three due payloads fails at every P: the other two are
    indexed in the same pass, and the failing one stays due, not attempted
    again before the clock passes ten minutes, and attempted after."""
    first, failing, third = _seed(world, SENTENCE, SENTENCE, SENTENCE)
    clock = Clock()
    logger, kept = _logger()
    with _p_failing_for(world, failing) as (failed, _):
        assert world.attic.repair_search(logger=logger, clock=clock) == (2, 0)
        assert set(_search(world)) == {first, third}
        clock.now = 599.0
        assert world.attic.repair_search(logger=logger, clock=clock) == (0, 0)
        assert failed == [failing]
        clock.now = 600.5
        assert world.attic.repair_search(logger=logger, clock=clock) == (0, 0)
    assert failed == [failing, failing]
    line = _not_indexed(_identity(2), "StoreConstraintViolation", "23503")
    assert kept.lines == [line, line]
    assert failing not in _search(world)


def test_a_full_page_of_cooling_rows_is_passed_over(world: World) -> None:
    """Ten payloads fail and cool, and the cursor wraps. A healthy payload
    delivered after the wrap sits behind them: the next pass examines the
    ten and moves past them, and the pass after indexes it, before any
    cooldown has expired."""
    ids = _seed(world, *(SENTENCE for _ in range(10)))
    clock = Clock()
    logger, kept = _logger()
    with _p_failing_for(world, *ids) as (failed, _):
        assert world.attic.repair_search(logger=logger, clock=clock) == (0, 1)
    assert failed == ids
    assert world.attic.repair_search(logger=logger, clock=clock) == (0, 0)
    (healthy,) = _seed(world, SENTENCE, first=11)
    with recording(world.catalogue.path("main")) as sent:
        assert world.attic.repair_search(logger=logger, clock=clock) == (0, 1)
    assert not _texts(sent) & _wire(C, K, P, N)
    assert world.attic.repair_search(logger=logger, clock=clock) == (1, 0)
    assert set(_search(world)) == {healthy}
    assert len(kept.lines) == 10


def test_a_short_page_stopped_by_a_write_timeout(world: World) -> None:
    """Three rows, the second's P timed out (57014, contention in a
    write): that row is cooled and logged, the cursor moves past it and the
    pass stops. The next pass indexes the third and wraps."""
    first, slow, third = _seed(world, SENTENCE, PROSE, SENTENCE)
    clock = Clock()
    logger, kept = _logger()
    with timing_out_at(world.catalogue.path("main"), P, occurrence=2):
        assert world.attic.repair_search(logger=logger, clock=clock) == (1, 1)
    assert set(_search(world)) == {first}
    assert kept.lines == [_not_indexed(_identity(2), "StoreContention", "57014")]
    with recording(world.catalogue.path("main")) as sent:
        assert world.attic.repair_search(logger=logger, clock=clock) == (1, 0)
    # R1b after the timed-out row: its id and the page size, as bound.
    assert (to_numbered(R1B)[0], (_bigint(slow), _bigint(10))) in sent.statements
    assert set(_search(world)) == {first, third}
    with recording(world.catalogue.path("main")) as sent:
        assert world.attic.repair_search(logger=logger, clock=clock) == (0, 0)
    assert _wire(R1A) <= _texts(sent)
    assert slow not in _search(world)


# --- The budget (decision 8; build condition 2) -----------------------------------


def test_a_slow_candidate_read_still_starts_a_row(world: World) -> None:
    """The candidate read uses up the whole budget (the clock moves two
    seconds at its send): the budget starts after it, so rows still start."""
    _seed(world, SENTENCE, SENTENCE)
    clock = Clock()

    def act(sending: Callable[[Any], Any], pgconn: Any, values: Any) -> Any:
        clock.now += 2.0
        return sending(values)

    with _intercepting(world.catalogue.path("main"), R1A, act):
        assert world.attic.repair_search(logger=None, clock=clock) == (2, 0)


def test_the_budget_stops_further_rows_only(world: World) -> None:
    """The first row's C moves the clock past the budget: that row runs to
    its end and is indexed, the second does not start and stays due."""
    first, second = _seed(world, SENTENCE, SENTENCE)
    clock = Clock()

    def act(sending: Callable[[Any], Any], pgconn: Any, values: Any) -> Any:
        clock.now += 2.0
        return sending(values)

    with _intercepting(world.catalogue.path("main"), C, act):
        assert world.attic.repair_search(logger=None, clock=clock) == (1, 1)
    assert set(_search(world)) == {first}
    assert world.attic.repair_search(logger=None, clock=clock) == (1, 0)
    assert set(_search(world)) == {first, second}


# --- The loop (decisions 3 and 11) ------------------------------------------------


def _loop(
    world: World, attic: PostgresAttic, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    """Runs the real loop, evidence delivery on PostgreSQL and no index,
    and returns what it did in order: ``repair <report>`` after each repair
    pass, ``sleep <seconds>`` when it asks to wait. The repair runs on a
    clock that does not move, so that the budget never cuts a pass. It
    stops at the first wait or after six passes; ten seconds is only a
    safety bound."""
    events: list[str] = []
    done = threading.Event()

    def note(event: str) -> None:
        events.append(event)
        if event.startswith("sleep") or len(events) >= 6:
            done.set()

    real = attic.repair_search

    def repair(*, logger: SafeLogger | None) -> tuple[int, int]:
        report = real(logger=logger, clock=lambda: 0.0)
        note(f"repair {report}")
        return report

    class Waits:
        def __getattr__(self, name: str) -> Any:
            return getattr(anyio, name)

        def move_on_after(self, seconds: float) -> anyio.CancelScope:
            note(f"sleep {seconds}")
            return anyio.move_on_after(seconds)

    monkeypatch.setattr(attic, "repair_search", repair)
    monkeypatch.setattr(runtime_delivery, "anyio", Waits())

    async def exercise() -> None:
        async with anyio.create_task_group() as scope:
            scope.start_soon(
                lambda: run_delivery_loop(
                    world.transactions,
                    attic=attic,
                    index=None,
                    interval_seconds=30.0,
                    clock=lambda: NOW,
                )
            )
            await anyio.to_thread.run_sync(lambda: done.wait(10))
            scope.cancel_scope.cancel()

    anyio.run(exercise)
    return events


def test_catch_up_after_a_restart_redrains_until_indexed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """25 payloads delivered with no search rows, then a fresh adapter on
    the real loop: three passes, each straight after the last while rows
    are being indexed, then a sleep."""
    ids = _seed(world, *(SENTENCE for _ in range(25)))
    events = _loop(world, PostgresAttic(world.transactions), monkeypatch)
    assert events == ["repair (10, 1)", "repair (10, 1)", "repair (5, 0)", "sleep 30.0"]
    assert set(_search(world)) == set(ids)


def test_repair_due_with_an_empty_outbox_and_only_failing_rows_sleeps(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full page of failing payloads and nothing in the outbox: the pass
    reports a row due and none indexed, and the loop sleeps its interval."""
    ids = _seed(world, *(SENTENCE for _ in range(10)))
    with _p_failing_for(world, *ids):
        events = _loop(world, world.attic, monkeypatch)
    assert events == ["repair (0, 1)", "sleep 30.0"]


def test_repair_follows_delivery_in_one_pass(world: World) -> None:
    """A payload delivered by a pass is indexed by the same pass, and the
    pass counts both."""
    _record_and_enqueue(world)
    report = anyio.run(
        lambda: _drain_once(
            world.transactions,
            attic=world.attic,
            index=None,
            clock=lambda: NOW,
            metrics=None,
            logger=None,
        )
    )
    assert report == (2, 0)
    assert list(_search(world)) == [_payload_id(world, _identity(1))]


def _record_and_enqueue(world: World) -> None:
    world.add_record(_identity(1), SENTENCE)
    world.enqueue(1, SENTENCE, _identity(1))


def test_delivery_sends_nothing_to_the_search_table(world: World) -> None:
    """Delivery unchanged (decision 1): a delivery run sends no statement
    that touches attic_search, and builds no row."""
    _record_and_enqueue(world)
    with recording(world.catalogue.path("main")) as sent:
        report = deliver_evidence_outbox(
            world.transactions, world.attic, clock=lambda: NOW
        )
    assert report.delivered == 1
    assert not [text for text in _texts(sent) if "attic_search" in text]
    assert _search(world) == {}


# --- The fold and the stored bytes (decision 6) --------------------------------------


def test_the_stored_bytes_are_the_admitted_bytes_after_a_fold(world: World) -> None:
    """A NUL, an e with a combining acute and an invalid byte: the payload
    row and fetch() keep the admitted bytes; the vector holds the folded
    word and the two words the NUL separates."""
    payload = b"before\x00after cafe\xcc\x81 \xff"
    (payload_id,) = _seed(world, payload)
    assert world.attic.repair_search(logger=None) == (1, 0)
    ((stored,),) = world.rows(
        "SELECT payload FROM attic_payloads WHERE id = ?", (payload_id,)
    )
    assert stored == payload
    assert world.attic.fetch(_identity(1)) == FetchedPayload(payload=payload)
    assert _search(world) == {payload_id: {"before": [1], "after": [2], "cafe": [3]}}


# --- Leakage (plan, "Global constraints") ---------------------------------------------


def _repaired(world: World, payload: bytes) -> list[str]:
    """The canary payload Indexed (EXACT); the limit text Unsearchable
    (SECOND); a payload whose every P is refused Not indexed (THIRD). Each
    case carries its own marker, the probe's canary with a suffix, so the
    probe's scans find any of them. Positive controls, each on its own
    case: every stored payload holds its marker; the vector holds the
    first; the over-limit C bound the second and its server result was
    54000; the refused P, by its bound key, bound the third and its result
    was 23503, which the one safe line for THIRD names; the statement log's
    are the probe's."""
    codes: list[str] = []
    canary = payload.split(b" ", 1)[0].decode()
    markers = {EXACT: canary, SECOND: canary + "over", THIRD: canary + "refused"}
    copies = {
        EXACT: payload,
        SECOND: payload.replace(canary.encode(), markers[SECOND].encode())
        + b" "
        + LIMIT,
        THIRD: payload.replace(canary.encode(), markers[THIRD].encode()),
    }
    for number, (identity, data) in enumerate(copies.items(), 1):
        if identity != EXACT:
            world.add_record(identity, data)
        world.enqueue(number, data, identity, f"2026-11-29T12:00:00.{number:06d}Z")
    delivery = deliver_evidence_outbox(
        world.transactions, world.attic, clock=lambda: NOW
    )
    if delivery.delivered != 3:
        return ["canaries_not_delivered"]
    indexed, unsearchable, failing = (_payload_id(world, i) for i in copies)
    stored = {UUID(e): data for e, data, _ in world.payloads()}
    if any(markers[i].encode() not in stored[i] for i in copies):
        codes.append("marker_not_stored")
    logger, kept = _logger()
    with (
        _observing(world, C) as computed,
        _p_failing_for(world, failing) as (
            failed,
            refused,
        ),
    ):
        report = world.attic.repair_search(logger=logger)
    if report != (2, 0) or failed != [failing]:
        codes.append("repair_not_as_expected")
    found = _search(world)
    vector = found.get(indexed)
    if vector is None or canary not in vector:
        codes.append("canary_vector_missing")
    if unsearchable not in found or found[unsearchable] is not None:
        codes.append("unsearchable_not_null")
    if failing in found:
        codes.append("failing_row_written")
    over = [r for values, r in computed if markers[SECOND].encode() in values[0]]
    if over != [[("FATAL_ERROR", "54000", None)]]:
        codes.append("over_limit_send_not_observed")
    if [
        (payload_id, markers[THIRD].encode() in values[1], results)
        for payload_id, values, results in refused
    ] != [(failing, True, [("FATAL_ERROR", "23503", "fk_attic_search_payload")])]:
        codes.append("refused_send_not_observed")
    if [line for _, line in kept.lines] != [
        _not_indexed(THIRD, "StoreConstraintViolation", "23503")[1]
    ]:
        codes.append("not_indexed_line_missing")
    if canary_in(repr(kept.lines), canary):
        codes.append("canary_in_safe_log")
    return codes


def test_the_repaired_canaries_reach_no_diagnostic(
    catalogue: Catalogue,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Indexed, Unsearchable and Not indexed markers are absent from the
    application's logging, stdout and stderr, the statement log (which must
    hold R1a, C, K, P and N, each run) and the server log's delta, as text
    and as bytea hex."""
    codes = canary_probe(catalogue, tmp_path, capfd, _repaired, SITES)
    if codes:
        pytest.fail(", ".join(codes), pytrace=False)


# --- The verifier's search check, cairn verify only (PR 5.5c) -----------------------
#
# ``verification._verify_attic_search`` on the world's store, after the
# repair pass has built the rows and a superuser session has changed some of
# them offline. The whole verifier, and cairn verify's output, are tested on
# a verifiable catalogue in tests/catalogue/test_pg_verifier.py.

E, S = (SEARCH_CANDIDATES[name] for name in "ES")
OTHER_WORDS = "other words"


def _offline(world: World, sql: str, *parameters: object) -> None:
    """One change to the search table, as its owner could make offline."""
    conninfo = world.catalogue.database("main").conninfo()
    with pg_connect(conninfo, autocommit=True) as admin:
        admin.execute(sql, parameters)


def _checked(world: World) -> AtticSearchCheck:
    return verification._verify_attic_search(world.catalogue.store("main"))


def _check(
    searchable: int, unsearchable: int, missing: int, mismatched: int
) -> AtticSearchCheck:
    return AtticSearchCheck(True, searchable, unsearchable, missing, mismatched)


def test_the_search_check_tells_each_row_state_apart(world: World) -> None:
    """Rows as the repair pass built them (the five holding a vector, the
    4,096-byte word's empty one among them, and the limit texts' two NULL
    rows) count as five searchable and two unsearchable. Then, offline: a
    vector set NULL where one can be built, a vector of other words, a
    vector where none can be built, and a row deleted. The counts become
    three mismatched and one missing, search drift; E is sent for exactly
    the four rows still holding a vector, one of them meeting 54000; and
    the search rows read the same before and after the check (a write
    that left every value as it was would not be seen here)."""
    prose, word, limit, nulled, other, vectored, deleted = _seed(
        world, PROSE, LONG_WORD, LIMIT, SENTENCE, SENTENCE, LIMIT, SENTENCE
    )
    assert world.attic.repair_search(logger=None) == (7, 0)
    consistent = _checked(world)
    assert consistent == _check(5, 2, 0, 0)
    assert consistent.outcome == "search_consistent"
    table = "cairn_index.attic_search"
    _offline(world, f"UPDATE {table} SET vector = NULL WHERE payload_id = %s", nulled)
    _offline(
        world,
        f"UPDATE {table} SET vector = to_tsvector('simple', %s) WHERE payload_id = %s",
        OTHER_WORDS,
        other,
    )
    _offline(
        world,
        f"UPDATE {table} SET vector = to_tsvector('simple', %s) WHERE payload_id = %s",
        OTHER_WORDS,
        vectored,
    )
    _offline(world, f"DELETE FROM {table} WHERE payload_id = %s", deleted)
    before = _search(world)
    with _observing(world, E) as compared:
        drift = _checked(world)
    assert drift == _check(2, 1, 1, 3)
    assert drift.outcome == "search_drift"
    # E ran for the four rows holding a vector, and only for them; the one
    # where none can be built raised 54000, a mismatch, not an incomplete
    # check. The check wrote nothing.
    assert sorted(values[1] for values, _ in compared) == sorted(
        _bigint(key) for key in (prose, word, other, vectored)
    )
    assert [results for _, results in compared].count(
        [("FATAL_ERROR", "54000", None)]
    ) == 1
    assert _search(world) == before
    assert before[limit] is None and before[nulled] is None


@pytest.mark.parametrize("page_rows", [1, 2])
def test_the_search_check_pages_and_never_fetches_a_missing_row(
    world: World, monkeypatch: pytest.MonkeyPatch, page_rows: int
) -> None:
    """With pages of one and two rows, five payloads take several pages,
    the later ones read after the last key: every row is judged once, and
    the payload with no search row is counted missing and never fetched."""
    ids = _seed(world, *(SENTENCE for _ in range(5)))
    assert world.attic.repair_search(logger=None) == (5, 0)
    _offline(
        world, "DELETE FROM cairn_index.attic_search WHERE payload_id = %s", ids[2]
    )
    monkeypatch.setattr(verification, "_PAGE_ROWS", page_rows)
    fetched: list[int] = []
    real = verification._attic_range

    def spied(connection: Any, span: Any) -> Any:
        fetched.extend(span.keys)
        return real(connection, span)

    monkeypatch.setattr(verification, "_attic_range", spied)
    with recording(world.catalogue.path("main")) as sent:
        assert _checked(world) == _check(4, 0, 1, 0)
    assert sorted(fetched) == sorted(ids[:2] + ids[3:])
    assert _wire(S) <= _texts(sent)


def test_a_row_between_the_page_and_its_range_is_unavailable(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each is a read of its own, so the row can be a new one."""
    _seed(world, SENTENCE, SENTENCE)
    assert world.attic.repair_search(logger=None) == (2, 0)
    read_page = verification._attic_page
    monkeypatch.setattr(
        verification,
        "_attic_page",
        lambda connection, after: read_page(connection, after)[after is None :],
    )
    with pytest.raises(VerificationError) as caught:
        _checked(world)
    assert caught.value.code == "catalogue_unavailable"


@pytest.mark.parametrize(
    ("statement", "payloads", "occurrence", "found"),
    [
        (E, (PROSE, PROSE, SENTENCE), 2, _check(1, 0, 0, 0)),
        (C, (LIMIT, SENTENCE, SENTENCE), 1, _check(0, 0, 0, 0)),
    ],
    ids=["E", "C"],
)
def test_a_builder_timeout_makes_the_check_incomplete(
    world: World,
    statement: str,
    payloads: tuple[bytes, ...],
    occurrence: int,
    found: AtticSearchCheck,
) -> None:
    """A statement timeout at the second row's comparison, or at C for a
    first row with no vector, stops the check: incomplete, with the counts
    of the rows judged before it, and not drift. Healthy rows follow the
    timed-out one, so a check that went on past the error would count
    them."""
    _seed(world, *payloads)
    assert world.attic.repair_search(logger=None) == (len(payloads), 0)
    # Without the timeout every row is judged.
    limited = int(statement == C)
    assert _checked(world) == _check(len(payloads) - limited, limited, 0, 0)
    with timing_out_at(world.catalogue.path("main"), statement, occurrence=occurrence):
        incomplete = _checked(world)
    assert incomplete == replace(found, complete=False)
    assert incomplete.outcome == "search_check_incomplete"


def _verified(world: World, payload: bytes) -> list[str]:
    """The canary payload searchable (EXACT); markers in the limit text
    unsearchable (SECOND); in a sentence whose vector was set NULL offline,
    so that C runs on it (THIRD); and in the limit text with a vector set
    offline, so that E's 54000 is met (FOURTH). Positive controls: the
    check's counts, and E's server result for FOURTH."""
    fourth = UUID("46666666-6666-4666-8666-666666666666")
    codes: list[str] = []
    canary = payload.split(b" ", 1)[0].decode()
    copies = {
        EXACT: payload,
        SECOND: canary.encode() + b"over " + LIMIT,
        THIRD: canary.encode() + b"nulled " + SENTENCE,
        fourth: canary.encode() + b"vectored " + LIMIT,
    }
    for number, (identity, data) in enumerate(copies.items(), 1):
        if identity != EXACT:
            world.add_record(identity, data)
        world.enqueue(number, data, identity, f"2026-11-29T12:00:00.{number:06d}Z")
    if (
        deliver_evidence_outbox(
            world.transactions, world.attic, clock=lambda: NOW
        ).delivered
        != 4
    ):
        return ["canaries_not_delivered"]
    if world.attic.repair_search(logger=None) != (4, 0):
        codes.append("repair_not_as_expected")
    table = "cairn_index.attic_search"
    _offline(
        world,
        f"UPDATE {table} SET vector = NULL WHERE payload_id = %s",
        _payload_id(world, THIRD),
    )
    _offline(
        world,
        f"UPDATE {table} SET vector = to_tsvector('simple', %s) WHERE payload_id = %s",
        OTHER_WORDS,
        _payload_id(world, fourth),
    )
    with _observing(world, E) as compared:
        check = _checked(world)
    if check != _check(1, 1, 0, 2):
        codes.append("check_not_as_expected")
    vectored = (canary + "vectored").encode()
    if [results for values, results in compared if vectored in values[0]] != [
        [("FATAL_ERROR", "54000", None)]
    ] or [results for _, results in compared].count(
        [("FATAL_ERROR", "54000", None)]
    ) != 1:
        codes.append("over_limit_comparison_not_observed")
    if canary_in(repr(check), canary):
        codes.append("canary_in_report")
    return codes


def test_the_checked_canaries_reach_no_diagnostic(
    catalogue: Catalogue,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Searchable, unsearchable and mismatched markers, E's limit error
    among them, are absent from the application's logging, stdout and
    stderr, the statement log (which must hold the check's page of search
    rows, its range, C and E, each run) and the server log's delta."""
    sites = {
        "src/cairn/catalogue/verification.py::_search_rows#1",
        "src/cairn/catalogue/verification.py::_attic_range#1",
        "src/cairn/evidence/pg_attic.py::_vector_limited#1",
        "src/cairn/evidence/pg_attic.py::_vector_agrees#1",
    }
    codes = canary_probe(catalogue, tmp_path, capfd, _verified, sites)
    if codes:
        pytest.fail(", ".join(codes), pytrace=False)
