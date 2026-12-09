"""``PostgresAttic`` and ``cairn.attic_payloads`` on PostgreSQL (slice 5,
PR 5.1a; design note 1, decisions 5, 8, 16 and 17), and the storage and
privilege boundary of ``cairn_index.attic_search`` (PR 5.3b1; design note
3, decisions 17 and 18, build condition 2).

Every case runs as ``cairn_app`` through the ``catalogue`` fixture's store.
Fixture rows are legal writes of ``cairn_app`` (``catalogue.tamper``'s
``ordinary``); a payload row the application would never write is written in
the narrowest mode that stores it. The adapter's statements are in the
packaged registry as declared PostgreSQL-only sites (design note 1b); only
a test's own statements extend it here.
"""

from __future__ import annotations

import inspect
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from support import pg_catalogue
from support.catalogue_fixture import Catalogue, SqliteRefused
from support.pg_custody import (
    EXACT,
    EXTERNAL,
    INSTANCE_ID,
    NOW,
    OTHER,
    PAYLOAD,
    UNRECORDED,
    World,
    canary_in,
    canary_probe,
)
from support.pg_custody import digest as _digest
from support.pg_custody import world_for as _world
from support.pg_statements import (
    SEARCH_CANDIDATES,
    PolicyRefusal,
    read_statement_log,
)

from cairn.authority import retrieval
from cairn.catalogue.store import StoreConstraintViolation
from cairn.catalogue.transactions import CatalogueTransactions
from cairn.evidence.adapter import (
    FetchedPayload,
    PayloadAbsent,
    PayloadCorrupt,
    PayloadStored,
)
from cairn.evidence.attic import AtticStorageError, SqliteAttic
from cairn.evidence.pg_attic import PostgresAttic
from cairn.evidence.reconciliation import DisclosedEvidence

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("store_backend", ["postgres"]),
]

SITE = "tests/evidence/test_pg_attic.py"

# Design note 1, decision 7: delivery's confirmation, which proves the
# copy it deletes the outbox entry for, as delivery writes it; a packaged
# statement, run here as the note's first build proof (decision 8).
GUARDED_DELETE = (
    "DELETE FROM evidence_outbox WHERE work_id = ? AND evidence_id = ? "
    "AND attempts = ? AND EXISTS (SELECT 1 FROM attic_payloads p "
    "WHERE p.evidence_id = evidence_outbox.evidence_id "
    "AND p.payload = evidence_outbox.payload AND p.digest = ?) "
    "RETURNING work_id"
)


@pytest.fixture
def world(catalogue: Catalogue) -> World:
    return _world(catalogue)


def _closed(error: AtticStorageError, code: str) -> None:
    """The closed code and nothing else: no cause, no context, no value."""
    assert error.code == code
    assert error.args == (f"attic storage error: {code}",)
    assert error.__cause__ is None and error.__context__ is None


# --- Exact bytes ---------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"\xc3\x28 invalid \xa0\xa1 UTF-8 \xff", id="invalid-utf8"),
        pytest.param(b"before\x00after\x00", id="nul"),
        pytest.param(bytes(range(256)) * 4096, id="one-mib"),
    ],
)
def test_the_bytes_stored_are_the_bytes_fetched(
    catalogue: Catalogue, payload: bytes
) -> None:
    world = _world(catalogue, payload)
    assert world.attic.store(EXACT, payload) == PayloadStored()
    assert world.attic.fetch(EXACT) == FetchedPayload(payload=payload)
    assert world.payloads() == [(str(EXACT), payload, _digest(payload))]


def test_a_second_store_of_the_same_bytes_keeps_the_one_row(world: World) -> None:
    assert world.attic.store(EXACT, PAYLOAD) == PayloadStored()
    (first,) = world.rows("SELECT id FROM attic_payloads")
    assert world.attic.store(EXACT, PAYLOAD) == PayloadStored()
    assert world.rows("SELECT id FROM attic_payloads") == [first]


def test_nothing_stored_is_absent(world: World) -> None:
    assert world.attic.fetch(EXACT) == PayloadAbsent()


# --- What store() admits (decision 16) -----------------------------------------


def test_one_entry_with_the_same_bytes_is_stored_and_both_copies_kept(
    world: World,
) -> None:
    work_id = world.enqueue(1, PAYLOAD)
    assert world.attic.store(EXACT, PAYLOAD) == PayloadStored()
    assert world.payloads() == [(str(EXACT), PAYLOAD, _digest(PAYLOAD))]
    assert world.outbox() == [(work_id, PAYLOAD)]


@pytest.mark.parametrize("entries", [[OTHER], [PAYLOAD, PAYLOAD]], ids=["other", "two"])
def test_a_mismatching_entry_or_two_entries_are_refused_before_any_write(
    world: World, entries: list[bytes]
) -> None:
    kept = [(world.enqueue(n, bytes_), bytes_) for n, bytes_ in enumerate(entries)]
    assert world.attic.store(EXACT, PAYLOAD) == PayloadCorrupt()
    assert world.payloads() == []
    assert world.outbox() == sorted(kept)


@pytest.mark.parametrize(
    ("evidence_id", "payload"),
    [
        pytest.param(EXTERNAL, PAYLOAD, id="external-custody"),
        pytest.param(UNRECORDED, PAYLOAD, id="no-record"),
        pytest.param(EXACT, OTHER, id="other-bytes"),
    ],
)
def test_bytes_the_record_does_not_describe_are_refused(
    world: World, evidence_id: UUID, payload: bytes
) -> None:
    assert world.attic.store(evidence_id, payload) == PayloadCorrupt()
    assert world.payloads() == []


def test_bytes_of_the_records_digest_but_another_length_are_refused(
    catalogue: Catalogue,
) -> None:
    """The record holds these bytes' digest: only the length differs."""
    world = _world(catalogue, PAYLOAD, length=len(PAYLOAD) + 1)
    assert world.attic.store(EXACT, PAYLOAD) == PayloadCorrupt()
    assert world.payloads() == []


# --- What store_in compares (decision 5) ---------------------------------------


@pytest.mark.parametrize(
    "digest",
    [_digest(OTHER), _digest(PAYLOAD)],
    ids=["its-own-digest", "the-records-digest"],
)
def test_a_differing_stored_copy_is_corrupt_and_kept(
    world: World, digest: bytes
) -> None:
    """Equal digests are not taken for equal bytes: the bytes decide."""
    world.insert_payload(OTHER, digest)
    assert world.attic.store(EXACT, PAYLOAD) == PayloadCorrupt()
    assert world.payloads() == [(str(EXACT), OTHER, digest)]


def test_equal_bytes_beside_a_wrong_digest_are_corrupt_and_kept(world: World) -> None:
    world.insert_payload(PAYLOAD, bytes(32))
    assert world.attic.store(EXACT, PAYLOAD) == PayloadCorrupt()
    assert world.payloads() == [(str(EXACT), PAYLOAD, bytes(32))]
    assert world.attic.fetch(EXACT) == PayloadCorrupt()


@pytest.mark.parametrize(
    ("payload", "digest"),
    [
        pytest.param(PAYLOAD, _digest(OTHER), id="wrong-digest"),
        pytest.param(PAYLOAD, None, id="no-digest"),
        pytest.param(bytearray(PAYLOAD), _digest(PAYLOAD), id="not-bytes"),
        # A length the table's CHECK would refuse, under its true digest:
        # refused here, so that the CHECK never is.
        pytest.param(b"", _digest(b""), id="empty"),
        pytest.param(bytes(1_048_577), _digest(bytes(1_048_577)), id="over-the-bound"),
    ],
)
def test_store_in_writes_no_pair_that_is_not_bytes_and_their_digest(
    world: World, payload: Any, digest: Any
) -> None:
    """A second check, the caller's against the record being the first:
    a written row can never be corrected."""
    result = world.transactions.execute_compound(
        lambda tx: world.attic.store_in(tx, EXACT, payload, digest)
    )
    assert result == PayloadCorrupt()
    assert world.payloads() == []


def test_store_in_writes_in_the_callers_transaction(world: World) -> None:
    """A rolled-back caller keeps nothing of what the adapter wrote."""

    class Abort(Exception):
        pass

    def work(tx: Any) -> None:
        assert world.attic.store_in(tx, EXACT, PAYLOAD, _digest(PAYLOAD)) == (
            PayloadStored()
        )
        assert tx.query(
            "SELECT payload, digest FROM attic_payloads WHERE evidence_id = ?",
            (str(EXACT),),
        ) == ((PAYLOAD, _digest(PAYLOAD)),)
        raise Abort

    with pytest.raises(Abort):
        world.transactions.execute_compound(work)
    assert world.payloads() == []


# --- What fetch() checks -------------------------------------------------------


def test_a_payload_altered_afterwards_is_corrupt_on_fetch(world: World) -> None:
    assert world.attic.store(EXACT, PAYLOAD) == PayloadStored()
    # The row's trigger refuses the change; data mode holds triggers off.
    with world.catalogue.tamper("main", "data") as connection:
        connection.execute(
            "UPDATE attic_payloads SET payload = ? WHERE evidence_id = ?",
            (OTHER, str(EXACT)),
        )
        assert connection.refusals == ["refused:23Q01"]
    assert world.attic.fetch(EXACT) == PayloadCorrupt()


def test_a_store_that_cannot_be_reached_raises_only_the_closed_codes(
    catalogue: Catalogue,
) -> None:
    store = catalogue.broken("gone")
    attic = PostgresAttic(
        CatalogueTransactions(
            store,
            writer_gate=threading.Lock(),
            clock=lambda: NOW,
            uuid_factory=lambda: INSTANCE_ID,
        )
    )
    with pytest.raises(AtticStorageError) as fetched:
        attic.fetch(EXACT)
    _closed(fetched.value, "attic_fetch_failed")
    with pytest.raises(AtticStorageError) as stored:
        attic.store(EXACT, PAYLOAD)
    _closed(stored.value, "attic_store_failed")


# --- The search query (slice 5, design note 4) ---------------------------------
#
# Each difference from SQLite's FTS5 that decision 7 lists for Operator is pinned
# by one representative case, PostgreSQL's answer beside SQLite's real
# Attic's; cases that match alike are pinned as parity. Payloads are stored
# through store() and made searchable by repair passes, as delivery and the
# loop do; every statement runs as cairn_app.


def _ids(count: int) -> list[UUID]:
    return [UUID(f"{n:08x}-5555-4555-8555-555555555555") for n in range(1, count + 1)]


def _searchable(world: World, *payloads: bytes) -> list[UUID]:
    """Each payload under an exact record of its own, stored in order (so
    payload ids ascend in that order) and indexed by repair passes."""
    identities = _ids(len(payloads))
    for identity, payload in zip(identities, payloads, strict=True):
        world.add_record(identity, payload)
        assert world.attic.store(identity, payload) == PayloadStored()
    for _ in range(20):
        if world.attic.repair_search(logger=None)[1] == 0:
            return identities
    raise AssertionError("the repair pass did not finish in 20 passes")


def _sqlite_answer(
    directory: Path, payloads: tuple[bytes, ...], query: str
) -> tuple[int, ...] | str:
    """What SQLite's real Attic, in a file of its own, answers: the indexes
    of the payloads it matches, or its closed code."""
    attic = SqliteAttic(directory)
    identities = _ids(len(payloads))
    for identity, payload in zip(identities, payloads, strict=True):
        assert attic.store(identity, payload) == PayloadStored()
    try:
        found = attic.search(query, 10)
    except AtticStorageError as error:
        return error.code
    return tuple(identities.index(identity) for identity in found)


_PAST_255 = b"alpha " * 300 + b"omega"
_PAST_16383 = b"filler " * 16_400 + b"alpha omega"

# (payloads, query, PostgreSQL's matches, SQLite's answer), one
# representative case per difference of decision 7 that a small payload
# shows. The long word and the oversized vector are left to
# test_pg_search_repair.py's over-limit and NULL-row tests and to
# test_a_null_vector_never_matches below.
_DIFFERENCES: dict[
    str, tuple[tuple[bytes, ...], str, tuple[int, ...], tuple[int, ...] | str]
] = {
    # Every combining mark is removed, where unicode61 keeps this one's.
    "o-with-two-marks": (("tộc".encode(), b"tac"), "toc", (0,), ()),
    # A hyphenated word is a phrase of the whole and its parts.
    "foo-bar": ((b"foo-bar", b"foo bar"), "foo-bar", (0,), "invalid_query"),
    # AND, NOT and NEAR are words.
    "and-is-a-word": (
        (b"alpha beta", b"alpha and beta"),
        "alpha AND beta",
        (1,),
        (0, 1),
    ),
    # * is a separator: no prefix match.
    "no-prefix": ((b"terminal", b"term"), "term*", (1,), (0, 1)),
    # col: is no column filter; both words are required.
    "column-filter": ((b"alpha", b"col alpha"), "col:alpha", (1,), "invalid_query"),
    # + is punctuation, not FTS5's phrase join.
    "plus": ((b"beta then alpha", b"gamma"), "alpha + beta", (0,), ()),
    # Infix or outside quotes is OR in any case, and a folded mark makes it.
    "infix-or": ((b"alpha", b"beta", b"gamma"), "alpha or beta", (0, 1), ()),
    "folded-or": ((b"alpha", b"beta", b"gamma"), "alpha oŕ beta", (0, 1), ()),
    # Bare -word excludes, matching every vector without it, an empty one
    # included.
    "exclusion": ((b"alpha", b"beta", b"..."), "-alpha", (1, 2), "invalid_query"),
    # An unbalanced quote is the phrase, where FTS5 refuses the query.
    "unbalanced-quote": (
        (b"alpha beta", b"beta alpha"),
        '"alpha beta',
        (0,),
        "invalid_query",
    ),
    # No lexeme: an empty tsquery, which matches nothing.
    "no-lexeme": ((b"alpha", b"..."), "!!! ...", (), "invalid_query"),
    # A URL is one token and its host another: no word of it alone.
    "url": (
        (b"see https://example.com/docs/page today", b"gamma"),
        "example",
        (),
        (0,),
    ),
    # An e-mail address is one token.
    "e-mail": ((b"write to alice@example.com today", b"gamma"), "alice", (), (0,)),
    # A word keeps its first 255 positions only, so a phrase past them misses.
    "past-255-positions": ((_PAST_255, b"gamma"), '"alpha omega"', (), (0,)),
    # No position is above 16,383, so a phrase past it misses.
    "past-position-16383": ((_PAST_16383, b"gamma"), '"alpha omega"', (), (0,)),
}


# For each case whose PostgreSQL answer is no match: a query PostgreSQL does
# match against the first payload, so that a miss cannot pass on an index
# that holds nothing.
_CONTROLS = {
    "no-lexeme": "alpha",
    "url": "example.com",
    "e-mail": "alice@example.com",
    "past-255-positions": "alpha omega",
    "past-position-16383": "alpha omega",
}


@pytest.mark.parametrize("case", _DIFFERENCES)
def test_each_difference_from_fts5_is_pinned(
    world: World, tmp_path: Path, case: str
) -> None:
    """PostgreSQL's answer, and SQLite's real Attic's, which differs. A
    PostgreSQL miss follows its control's hit on the same payload."""
    payloads, query, matched, sqlite = _DIFFERENCES[case]
    identities = _searchable(world, *payloads)
    if not matched:
        assert world.attic.search(_CONTROLS[case], 10) == (identities[0],)
    assert world.attic.search(query, 10) == tuple(identities[i] for i in matched)
    assert _sqlite_answer(tmp_path, payloads, query) == sqlite != matched


# Cases that match identically on both: not differences.
_PARITY: dict[str, tuple[tuple[bytes, ...], str, tuple[int, ...]]] = {
    # The query is folded as the text is, and unicode61 removes the accent.
    "folded-cafe": (("Café au lait".encode(), b"tea"), "CAFÉ", (0,)),
    # An apostrophe splits a word on both, and the phrase meets it.
    "quoted-apostrophe": ((b"I can't say", b"can say"), '"can\'t"', (0,)),
}


@pytest.mark.parametrize(
    ("payloads", "query", "matched"), _PARITY.values(), ids=_PARITY
)
def test_each_parity_case_matches_as_on_sqlite(
    world: World,
    tmp_path: Path,
    payloads: tuple[bytes, ...],
    query: str,
    matched: tuple[int, ...],
) -> None:
    identities = _searchable(world, *payloads)
    assert world.attic.search(query, 10) == tuple(identities[i] for i in matched)
    assert _sqlite_answer(tmp_path, payloads, query) == matched


def test_a_stored_payload_is_unsearchable_until_a_repair_pass(world: World) -> None:
    """Decision 7's lag: stored as delivery stores it but not yet indexed
    is no hit; after a repair pass it is."""
    (identity,) = _ids(1)
    world.add_record(identity, b"alpha")
    assert world.attic.store(identity, b"alpha") == PayloadStored()
    assert world.attic.search("alpha", 10) == ()
    assert world.attic.repair_search(logger=None) == (1, 0)
    assert world.attic.search("alpha", 10) == (identity,)


def test_three_matches_and_a_limit_of_two_give_the_two_lowest_payload_ids(
    world: World,
) -> None:
    """Payload id order, not identity order: the identities are stored in
    descending order, and the search rows are inserted highest first, so
    that neither order is the payload ids'."""
    identities = list(reversed(_ids(3)))
    for identity in identities:
        world.add_record(identity, b"shared word")
        assert world.attic.store(identity, b"shared word") == PayloadStored()
    stored = world.rows("SELECT id FROM attic_payloads ORDER BY id DESC")
    with world.catalogue.tamper("main") as connection:
        for (payload_id,) in stored:
            connection.execute(
                "INSERT INTO attic_search (payload_id, vector) "
                "VALUES (?, to_tsvector('simple', 'shared word'))",
                (payload_id,),
            )
    assert world.attic.search("shared", 2) == tuple(identities[:2])
    assert world.attic.search("shared", 3) == tuple(identities)


def test_the_next_page_starts_after_the_payload_id_given(world: World) -> None:
    """``search_after`` (PR 5.4b): the same matches in the same order, each
    with its payload id, from the first above the position through the
    bound; 0 is the first page, a page after the last match is empty, and
    a match above the bound is not on any page. The bound is the highest
    payload id with a search row, 0 before there is one."""
    assert world.attic.search_bound() == 0
    identities = _searchable(world, b"shared one", b"other", b"shared two", b"shared")
    ids = [row[0] for row in world.rows("SELECT id FROM attic_payloads ORDER BY id")]
    bound = world.attic.search_bound()
    assert bound == ids[3]
    first = world.attic.search_after("shared", 2, 0, bound)
    assert first == ((ids[0], identities[0]), (ids[2], identities[2]))
    page = world.attic.search_after("shared", 2, ids[2], bound)
    assert page == ((ids[3], identities[3]),)
    assert world.attic.search_after("shared", 2, ids[3], bound) == ()
    assert world.attic.search_after("shared", 2, 0, ids[2]) == first
    assert world.attic.search_after("shared", 2, ids[0], ids[2]) == first[1:]
    assert [identity for _, identity in first] == list(world.attic.search("shared", 2))


def test_a_match_indexed_above_the_bound_is_not_paged(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retrieval's scan (PR 5.4b), over this Attic with pages of two and
    every candidate rejected: a matching payload whose search row is
    written after the bound was read, before the first page, has an id
    above the bound, so it is on no page and the scan still ends after the
    pages up to the bound. An empty index is no page at all."""
    monkeypatch.setattr(retrieval, "_ATTIC_PAGE", 2)
    pages: list[tuple[int, int]] = []
    seen: list[UUID] = []
    search_after = world.attic.search_after

    def reject(candidates: Sequence[UUID], most: int) -> tuple[DisclosedEvidence, ...]:
        seen.extend(candidates)
        return ()

    def paged(
        query: str, limit: int, after: int, through: int
    ) -> tuple[tuple[int, UUID], ...]:
        pages.append((after, through))
        if len(pages) == 1:
            with world.catalogue.tamper("main") as connection:
                connection.execute(
                    "INSERT INTO attic_search (payload_id, vector) "
                    "VALUES (?, to_tsvector('simple', 'shared'))",
                    (late_id,),
                )
        return search_after(query, limit, after, through)

    monkeypatch.setattr(world.attic, "search_after", paged)
    assert retrieval._paged_evidence(world.attic, "shared", 1, reject) == ()
    assert pages == []

    early = _searchable(world, b"shared", b"shared", b"shared")
    late = UUID("ffffffff-6666-4666-8666-666666666666")
    world.add_record(late, b"shared")
    assert world.attic.store(late, b"shared") == PayloadStored()
    ids = [row[0] for row in world.rows("SELECT id FROM attic_payloads ORDER BY id")]
    late_id = ids[3]

    assert retrieval._paged_evidence(world.attic, "shared", 1, reject) == ()
    assert seen == early
    assert pages == [(0, ids[2]), (ids[1], ids[2])]
    assert world.attic.search("shared", 10) == (*early, late)


def test_a_null_vector_never_matches(world: World) -> None:
    """A payload left unsearchable on purpose (a NULL vector) is never a
    hit, even for an exclusion, which matches every vector it can."""
    (indexed,) = _searchable(world, b"beta")
    unsearchable = UUID("ffffffff-5555-4555-8555-555555555555")
    world.add_record(unsearchable, b"gamma")
    assert world.attic.store(unsearchable, b"gamma") == PayloadStored()
    (payload_id,) = world.rows(
        "SELECT id FROM attic_payloads WHERE evidence_id = ?", (str(unsearchable),)
    )[0]
    with world.catalogue.tamper("main") as connection:
        connection.execute(
            "INSERT INTO attic_search (payload_id) VALUES (?)", (payload_id,)
        )
    assert world.attic.search("-alpha", 10) == (indexed,)


@pytest.mark.parametrize(
    ("query", "limit", "code"),
    [
        (b"bytes", 10, "query_too_large"),
        ("é" * 4097, 10, "query_too_large"),
        ("x" * 8193, 10, "query_too_large"),
        ("lone \ud800 surrogate", 10, "invalid_query"),
        ("alpha", True, "invalid_limit"),
        ("alpha", 0, "invalid_limit"),
        ("-" * 8191 + "a", 10, "attic_search_failed"),
    ],
    ids=[
        "not-text",
        "over-the-bound-in-bytes",
        "over-the-bound",
        "lone-surrogate",
        "boolean-limit",
        "zero-limit",
        "in-bound-but-operationally-refused",
    ],
)
def test_the_search_raises_only_its_closed_codes(
    world: World, query: object, limit: object, code: str
) -> None:
    """SQLite's exact-type checks and codes, the bound measured in bytes
    before the fold; invalid_query only for text with no UTF-8 encoding;
    and a query within the bound that the server refuses (54000) is a
    failed search."""
    _searchable(world, b"alpha")
    with pytest.raises(AtticStorageError) as refused:
        world.attic.search(query, limit)  # type: ignore[arg-type]
    _closed(refused.value, code)
    with pytest.raises(AtticStorageError) as paged:
        world.attic.search_after(query, limit, 0, 10)  # type: ignore[arg-type]
    _closed(paged.value, code)


@pytest.mark.parametrize("value", [True, -1, "0"], ids=["boolean", "negative", "text"])
@pytest.mark.parametrize("which", ["after", "through"])
def test_a_position_that_is_not_a_payload_id_is_an_invalid_limit(
    world: World, value: object, which: str
) -> None:
    _searchable(world, b"alpha")
    after, through = (value, 10) if which == "after" else (0, value)
    with pytest.raises(AtticStorageError) as refused:
        world.attic.search_after("alpha", 10, after, through)  # type: ignore[arg-type]
    _closed(refused.value, "invalid_limit")


def test_a_store_that_cannot_be_reached_fails_the_search_with_its_code(
    catalogue: Catalogue,
) -> None:
    attic = PostgresAttic(
        CatalogueTransactions(
            catalogue.broken("gone"),
            writer_gate=threading.Lock(),
            clock=lambda: NOW,
            uuid_factory=lambda: INSTANCE_ID,
        )
    )
    with pytest.raises(AtticStorageError) as refused:
        attic.search("evidence", 10)
    _closed(refused.value, "attic_search_failed")
    with pytest.raises(AtticStorageError) as paged:
        attic.search_after("evidence", 10, 0, 10)
    _closed(paged.value, "attic_search_failed")
    with pytest.raises(AtticStorageError) as bounded:
        attic.search_bound()
    _closed(bounded.value, "attic_search_failed")


def _search_canary(world: World, payload: bytes) -> list[str]:
    """The canary is the payload's first word and the whole query."""
    canary = payload.split(b" ", 1)[0].decode()
    if world.attic.store(EXACT, payload) != PayloadStored():
        return ["canary_not_stored"]
    if world.attic.repair_search(logger=None) != (1, 0):
        return ["canary_not_indexed"]
    if world.attic.search(canary, 10) != (EXACT,):
        return ["canary_not_found"]
    page = world.attic.search_after(canary, 10, 0, world.attic.search_bound())
    if [identity for _, identity in page] != [EXACT]:
        return ["canary_not_found_on_a_page"]
    return []


def test_a_canary_query_reaches_no_diagnostic(
    catalogue: Catalogue,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """The query text is absent from the application's logging, stdout
    and stderr, the statement log (which must hold the search) and the
    server log's delta; the canary-bearing payload is the hit."""
    codes = canary_probe(
        catalogue,
        tmp_path,
        capfd,
        _search_canary,
        {
            "src/cairn/evidence/pg_attic.py::PostgresAttic.search#1",
            "src/cairn/evidence/pg_attic.py::PostgresAttic.search_after#1",
            "src/cairn/evidence/pg_attic.py::PostgresAttic.search_bound#1",
        },
    )
    if codes:
        pytest.fail(", ".join(codes), pytrace=False)


# --- The table -----------------------------------------------------------------


@pytest.fixture
def owner(world: World) -> Iterator[psycopg.Connection[Any]]:
    """The schema owner's session: it holds every privilege on the table,
    so what refuses it is the table's own triggers and keys."""
    assert world.attic.store(EXACT, PAYLOAD) == PayloadStored()
    database = world.catalogue.database("main")
    with psycopg.connect(database.owner.conninfo().reveal()) as connection:
        yield connection


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE cairn.attic_payloads SET payload = payload",
        "DELETE FROM cairn.attic_payloads",
        # The search vectors reference the payloads (slice 5), so a plain
        # TRUNCATE is the engine's to refuse first (below); CASCADE reaches
        # the table's own trigger.
        "TRUNCATE cairn.attic_payloads CASCADE",
    ],
    ids=["update", "delete", "truncate"],
)
def test_a_stored_payload_is_never_changed_or_removed(
    owner: psycopg.Connection[Any], world: World, statement: str
) -> None:
    with pytest.raises(psycopg.IntegrityError) as refused:
        owner.execute(statement)
    assert refused.value.sqlstate == "23Q01"
    assert refused.value.diag.message_primary == "immutable_attic_payload"
    owner.rollback()
    assert world.payloads() == [(str(EXACT), PAYLOAD, _digest(PAYLOAD))]


def test_a_plain_truncate_of_the_payloads_is_refused_as_referenced(
    owner: psycopg.Connection[Any], world: World
) -> None:
    with pytest.raises(psycopg.errors.FeatureNotSupported) as refused:
        owner.execute("TRUNCATE cairn.attic_payloads")
    assert refused.value.sqlstate == "0A000"
    assert refused.value.diag.message_detail == (
        'Table "attic_search" references "attic_payloads".'
    )
    owner.rollback()
    assert world.payloads() == [(str(EXACT), PAYLOAD, _digest(PAYLOAD))]


def test_a_payload_needs_its_record(owner: psycopg.Connection[Any]) -> None:
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as refused:
        owner.execute(
            "INSERT INTO cairn.attic_payloads (evidence_id, payload, digest) "
            "VALUES (%s, %s, %s)",
            (str(UNRECORDED), PAYLOAD, _digest(PAYLOAD)),
        )
    assert refused.value.diag.constraint_name == "fk_attic_payloads_evidence"


def test_the_application_inserts_and_reads_and_the_backup_reads(world: World) -> None:
    table, sequence = "cairn.attic_payloads", "cairn.attic_payloads_id_seq"
    held = {
        (role, privilege): world.rows(
            "SELECT has_table_privilege(?::name, ?::text, ?::text)",
            (role, table, privilege),
        )[0][0]
        for role in (pg_catalogue.APP, pg_catalogue.BACKUP)
        for privilege in (
            "SELECT",
            "INSERT",
            "UPDATE",
            "DELETE",
            "TRUNCATE",
            "REFERENCES",
            "TRIGGER",
        )
    }
    assert {key for key, granted in held.items() if granted} == {
        (pg_catalogue.APP, "SELECT"),
        (pg_catalogue.APP, "INSERT"),
        (pg_catalogue.BACKUP, "SELECT"),
    }
    on_sequence = {
        (role, privilege): world.rows(
            "SELECT has_sequence_privilege(?::name, ?::text, ?::text)",
            (role, sequence, privilege),
        )[0][0]
        for role in (pg_catalogue.APP, pg_catalogue.BACKUP)
        for privilege in ("USAGE", "SELECT", "UPDATE")
    }
    assert {key for key, granted in on_sequence.items() if granted} == {
        (pg_catalogue.BACKUP, "SELECT")
    }


# --- The registry --------------------------------------------------------------


def test_an_insert_that_overrides_the_identity_is_refused(catalogue: Catalogue) -> None:
    """With OVERRIDING SYSTEM VALUE cairn_app could choose an id (PR 5.0,
    section E); the policy refuses any query that overrides."""
    with pytest.raises(PolicyRefusal) as refused:
        catalogue.extend(
            [
                "INSERT INTO attic_payloads (id, evidence_id, payload, digest) "
                "OVERRIDING SYSTEM VALUE VALUES (?, ?, ?, ?)"
            ],
            SITE,
        )
    # 2 is OVERRIDING_SYSTEM_VALUE in the server's OverridingKind.
    assert (refused.value.rule, refused.value.detail) == (
        "field_value",
        "QUERY.override = 2",
    )


def test_the_guarded_confirmation_registers_and_its_digest_predicate_holds(
    catalogue: Catalogue,
) -> None:
    """Decision 8's first build proof, and no more: the policy admits
    decision 7's DELETE, cairn_app runs it, and with one equal copy a
    wrong digest removes nothing. Its byte comparison and its correlation
    to the entry's own identity are isolated in ``test_pg_delivery.py``
    (``…does_not_prove…[wrote-other-bytes]``,
    ``test_an_equal_copy_of_another_identity_proves_nothing``)."""
    world = _world(catalogue, PAYLOAD)
    work_id = world.enqueue(1, PAYLOAD)
    assert world.attic.store(EXACT, PAYLOAD) == PayloadStored()

    def confirm(digest: bytes) -> Any:
        return world.transactions.execute_compound(
            lambda tx: tx.query(GUARDED_DELETE, (work_id, str(EXACT), 0, digest))
        )

    assert confirm(bytes(32)) == ()
    assert world.outbox() == [(work_id, PAYLOAD)]
    assert confirm(_digest(PAYLOAD)) == ((work_id,),)
    assert world.outbox() == []


# --- The search table (PR 5.3b1; design note 3, decisions 17 to 19) -----------
#
# The repair batch's statements (design note 5, PR 5.5r) are packaged and
# run here on their own; the repair itself is tested in
# test_pg_search_repair.py. The read is the repair's recheck, K.

P, C, N = (SEARCH_CANDIDATES[name] for name in "PCN")
SEARCH_READ = "SELECT payload_id FROM attic_search WHERE payload_id = ?"
SECOND = UUID("44444444-4444-4444-8444-444444444444")


def _search_world(catalogue: Catalogue, payload: bytes = PAYLOAD) -> tuple[World, int]:
    """A world with one stored payload, and that payload's row id."""
    world = _world(catalogue, payload)
    assert world.attic.store(EXACT, payload) == PayloadStored()
    ((payload_id,),) = world.rows(
        "SELECT id FROM attic_payloads WHERE evidence_id = ?", (str(EXACT),)
    )
    return world, int(payload_id)


def _vectors(world: World) -> list[tuple[Any, ...]]:
    """What the search rows hold, read by the database's superuser, whose
    session is the fixture's and no store's."""
    database = world.catalogue.database("main")
    with psycopg.connect(database.conninfo().reveal()) as connection:
        return connection.execute(
            "SELECT payload_id, vector::text FROM cairn_index.attic_search "
            "ORDER BY payload_id"
        ).fetchall()


def test_the_search_candidates_run_as_the_application(catalogue: Catalogue) -> None:
    """Each new shape is registered and executed as cairn_app through the
    store: P persists a vector, C computes one from no table, N persists a
    NULL vector, and the application reads its rows back."""
    world, first = _search_world(catalogue)
    world.add_record(SECOND, OTHER)
    assert world.attic.store(SECOND, OTHER) == PayloadStored()
    ((second,),) = world.rows(
        "SELECT id FROM attic_payloads WHERE evidence_id = ?", (str(SECOND),)
    )

    def work(tx: Any) -> Any:
        tx.execute(P, (first, "Two words, two"))
        tx.execute(N, (second,))
        return (
            tx.query(C, ("one two three two",)),
            tx.query(SEARCH_READ, (first,)),
            tx.query(SEARCH_READ, (second,)),
        )

    assert world.transactions.execute_compound(work) == (
        ((3,),),
        ((first,),),
        ((second,),),
    )
    assert _vectors(world) == [(first, "'two':1,3 'words':2"), (second, None)]


def test_an_orphan_vector_is_refused_by_the_key(catalogue: Catalogue) -> None:
    """Decision 17: the key is immediate and crosses the two schemas; the
    refusal names the key, through the store as cairn_app."""
    world, payload_id = _search_world(catalogue)
    for text, values in ((P, (payload_id + 1, "words")), (N, (payload_id + 1,))):

        def orphan(tx: Any, text: str = text, values: tuple[Any, ...] = values) -> None:
            tx.execute(text, values)

        with pytest.raises(StoreConstraintViolation) as refused:
            world.transactions.execute_compound(orphan)
        assert (vars(refused.value)["sqlstate"], refused.value.name) == (
            "23503",
            "fk_attic_search_payload",
        )
    assert _vectors(world) == []


def test_the_application_inserts_and_reads_the_vectors_and_the_backup_reads(
    catalogue: Catalogue,
) -> None:
    """Decision 18, as real sessions find it: cairn_app may read and
    insert, cairn_backup may read, and neither may write otherwise. The
    exact grant sets, columns included, are pinned in test_pg_privileges.py
    (``test_the_search_tables_grants_are_exactly_decision_18s``), whose
    probes also show each refusal is the privilege's, not a later check's."""
    world, payload_id = _search_world(catalogue)
    world.transactions.execute_compound(
        lambda tx: tx.execute(P, (payload_id, "kept words"))
    )
    database = world.catalogue.database("main")
    writes = {
        "insert": "INSERT INTO cairn_index.attic_search (payload_id) VALUES (%s)",
        "update": "UPDATE cairn_index.attic_search SET vector = NULL "
        "WHERE payload_id = %s",
        "delete": "DELETE FROM cairn_index.attic_search WHERE payload_id = %s",
        "truncate": "TRUNCATE cairn_index.attic_search",
    }
    refused: dict[tuple[str, str], str | None] = {}
    for role, login in (("app", database.app), ("backup", database.backup)):
        with psycopg.connect(login.conninfo().reveal()) as connection:
            rows = connection.execute(
                "SELECT payload_id FROM cairn_index.attic_search"
            ).fetchall()
            assert rows == [(payload_id,)], role
            connection.rollback()
            for verb, statement in writes.items():
                if (role, verb) == ("app", "insert"):
                    continue
                parameters = () if verb == "truncate" else (payload_id,)
                try:
                    connection.execute(statement, parameters)
                except psycopg.Error as error:
                    refused[role, verb] = error.sqlstate
                else:
                    refused[role, verb] = None
                connection.rollback()
    assert refused == {
        **{("app", verb): "42501" for verb in ("update", "delete", "truncate")},
        **{("backup", verb): "42501" for verb in writes},
    }
    assert _vectors(world) == [(payload_id, "'kept':1 'words':2")]


def _search_refusals(world: World, payload: bytes) -> list[str]:
    """A canary vector, stored by P as cairn_app, then every refusal the
    table can give it: the primary key's and the foreign key's through the
    store, and the privileges' of cairn_app and cairn_backup on their own
    sessions, each value bound, never written into the text. The canary
    must be in the row (the positive control) and in no exception's text,
    representation, arguments, diagnostics or chain."""
    codes: list[str] = []
    canary = payload.split(b" ", 1)[0].decode()
    text = payload.decode()
    if world.attic.store(EXACT, payload) != PayloadStored():
        return ["canary_not_stored"]
    ((payload_id,),) = world.rows("SELECT id FROM attic_payloads")
    world.transactions.execute_compound(lambda tx: tx.execute(P, (payload_id, text)))
    if not any(canary_in(str(vector), canary) for _, vector in _vectors(world)):
        codes.append("canary_vector_missing")
    # The statement log the probe scans holds the canary P's success: a
    # logger that recorded nothing would make that scan vacuous.
    log = world.catalogue.statement_log
    if log is None or [P] not in [r["shape"] for r in read_statement_log(log)]:
        codes.append("canary_vector_not_logged")

    # Each refusal with the SQLSTATE it must have, so that none is another.
    expected = {"duplicate": "23505", "orphan": "23503"}
    failures: dict[str, BaseException | None] = {}
    for label, values in (("duplicate", (payload_id, text)), ("orphan", (-1, text))):

        def persist(tx: Any, values: tuple[Any, ...] = values) -> None:
            tx.execute(P, values)

        try:
            world.transactions.execute_compound(persist)
        except Exception as error:  # noqa: BLE001 - examined below
            failures[label] = error
        else:
            failures[label] = None
    database = world.catalogue.database("main")
    sessions = {
        "app": (
            database.app,
            (
                "UPDATE cairn_index.attic_search "
                "SET vector = to_tsvector('simple', %s)",
                "DELETE FROM cairn_index.attic_search "
                "WHERE vector @@ plainto_tsquery('simple', %s)",
            ),
        ),
        "backup": (
            database.backup,
            (
                "INSERT INTO cairn_index.attic_search (payload_id, vector) "
                "VALUES (1, to_tsvector('simple', %s))",
                "UPDATE cairn_index.attic_search "
                "SET vector = to_tsvector('simple', %s)",
            ),
        ),
    }
    for role, (login, statements) in sessions.items():
        with psycopg.connect(login.conninfo().reveal()) as connection:
            for number, statement in enumerate(statements):
                label = f"{role}_{number}"
                expected[label] = "42501"
                try:
                    connection.execute(statement, (text,))
                except psycopg.Error as refusal:
                    failures[label] = refusal
                else:
                    failures[label] = None
                connection.rollback()
    # The scan's positive control: a chained exception that carries it.
    try:
        try:
            raise ValueError(canary)
        except ValueError as inner:
            raise RuntimeError("outer") from inner
    except RuntimeError as control:
        if not _carries(control, canary):
            codes.append("refusal_scan_control_missed")
    for label, failure in failures.items():
        if failure is None:
            codes.append(f"not_refused_{label}")
            continue
        if (
            vars(failure).get("sqlstate", getattr(failure, "sqlstate", None))
            != (expected[label])
        ):
            codes.append(f"refused_otherwise_{label}")
        if _carries(failure, canary):
            codes.append(f"canary_in_refusal_{label}")
    return codes


def _carries(error: BaseException, canary: str) -> bool:
    """Whether the canary is in the exception or its chain: text,
    representation, arguments and, for a server error, its diagnostics."""
    seen: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in seen:
        seen.append(current)
        current = current.__cause__ or current.__context__
    texts = [
        part for each in seen for part in (str(each), repr(each), *map(repr, each.args))
    ]
    for each in seen:
        if isinstance(each, psycopg.Error):
            texts += [
                str(getattr(each.diag, name) or "")
                for name in (
                    "message_primary",
                    "message_detail",
                    "message_hint",
                    "context",
                    "internal_query",
                )
            ]
    return any(canary_in(part, canary) for part in texts)


def test_a_canary_vector_reaches_no_refusal_and_no_diagnostic(
    catalogue: Catalogue,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """PR 5.3b1's leakage gate: a canary vector stored by P is absent from
    the primary-key, foreign-key and privilege refusals of the table, from
    the server-log delta, the statement log (which must hold the canary P)
    and the application's output."""
    codes = canary_probe(catalogue, tmp_path, capfd, _search_refusals, set())
    if codes:
        pytest.fail(", ".join(codes), pytrace=False)


# --- One catalogue -------------------------------------------------------------


def test_the_adapter_takes_its_store_from_its_transactions(store_backend: str) -> None:
    """It cannot be given a read store of another catalogue than the one
    it writes: the constructor has no such parameter. (Static; the
    module's PostgreSQL parametrisation is all ``store_backend`` gives.)"""
    assert store_backend == "postgres"
    assert list(inspect.signature(PostgresAttic).parameters) == ["transactions"]


# --- No payload in a diagnostic (plan, "Global constraints") -------------------


# The whole probe runs behind one reporting boundary. ``_canary_probe``
# holds every raw value (the canary, the payload, the log texts) in its own
# frame, catches whatever is raised inside it, drains the captured streams on
# every exit and returns closed codes only. The test fails with those codes
# and nothing else, so no failure of it, with any pytest option, can print
# what it was looking for.


_ADAPTER_SITES = {
    "src/cairn/evidence/pg_attic.py::" + site
    for site in (
        "record_digest#1",
        "PostgresAttic.store.<locals>.work#1",
        "PostgresAttic.store_in#1",
        "PostgresAttic.store_in#2",
        "PostgresAttic.fetch#1",
    )
}


def _store_and_fetch(world: World, payload: bytes) -> list[str]:
    codes = []
    if world.attic.store(EXACT, payload) != PayloadStored():
        codes.append("canary_not_stored")
    if world.attic.fetch(EXACT) != FetchedPayload(payload=payload):
        codes.append("canary_not_fetched")
    return codes


def test_a_canary_payload_reaches_no_diagnostic(
    catalogue: Catalogue,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    codes = canary_probe(catalogue, tmp_path, capfd, _store_and_fetch, _ADAPTER_SITES)
    if codes:
        pytest.fail(", ".join(codes), pytrace=False)


# --- The run-time check against a SQLite fallback (plan, PR 5.1 step 7) --------


def test_the_sqlite_attic_is_refused_beside_a_postgres_catalogue(
    world: World, tmp_path: Path
) -> None:
    """Slice 4's run-time check (C1), through ``SqliteAttic`` itself: its
    ``file:`` URI is refused before SQLite opens anything, in a PostgreSQL
    case, whatever its query says."""
    with SqliteRefused([tmp_path]) as refusal:
        with pytest.raises(pytest.fail.Exception, match="a file: URI"):
            SqliteAttic(tmp_path).fetch(EXACT)
    assert [what for what in refusal.refused if "a file: URI" in what]
    assert not list(tmp_path.glob("attic.sqlite3-*"))
