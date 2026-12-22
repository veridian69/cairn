"""Recall's response shape: ``max_hit_bytes`` excerpts, the advisory
``intent`` hint and the ``omitted`` report, on both catalogue backends."""

import json
import random
import re
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from support.catalogue_fixture import Catalogue
from test_memory import _memory, _seed
from test_retrieval import (
    _CORRELATION_ID,
    _JOB,
    _NOW,
    _OUTSIDER_ID,
    _REALM,
    _SCOPE,
    _SIBLING_JOB,
    _TASK,
    _agent_actor,
    _ingest_facts,
    _insert_grant,
    _outsider_actor,
    _rows,
    _seed_outsider,
)

from cairn.authority import lexical, memory
from cairn.authority.credentials import GrantOperation
from cairn.authority.gate import Actor
from cairn.authority.memory_codec import memory_value
from cairn.authority.memory_page_types import RecallPage, RecallPageResult
from cairn.authority.memory_pages import CairnMemoryPages
from cairn.authority.memory_types import (
    BODY_MAX_BYTES,
    MAX_EXCERPT_SEARCH_BYTES,
    MAX_FACT_SUPERSEDES,
    RecallOmitted,
)
from cairn.authority.recall_pipeline import HISTORY_PREDECESSOR_HITS
from cairn.authority.recall_snapshots import SnapshotStore
from cairn.catalogue.audit import Classification, Scope
from cairn.catalogue.transactions import FailureCode, Rejected

_QUERY = "harbour crane ledger"
# Ranked first: shares all three query tokens, and is long.
_LONG = "The harbour crane ledger lists every lift. " + "Filler words pad it. " * 120
# Ranked below it: one shared token each, equal length, so they tie on size.
_SHORT = ("Harbour note alpha.", "Harbour note bravo.", "Harbour note gamma.")
# Shares no token: never eligible with relevant_only.
_UNRELATED = "Pebble inventory for the garden path."


def _recall(
    path: Path,
    *,
    budget: int = 16384,
    max_hit_bytes: int | None = None,
    intent: str | None = None,
    actor: Actor | None = None,
    query: str = _QUERY,
) -> memory.RecallResult | Rejected:
    return _memory(path).recall(
        _agent_actor() if actor is None else actor,
        memory.Recall(
            _SCOPE,
            query,
            budget,
            relevant_only=True,
            max_hit_bytes=max_hit_bytes,
            intent=intent,
        ),
        correlation_id=_CORRELATION_ID,
    )


def _ok(result: memory.RecallResult | Rejected) -> memory.RecallResult:
    assert isinstance(result, memory.RecallResult)
    return result


def _bytes(value: object) -> bytes:
    return memory._json(memory_value(value))


def _store(path: Path) -> None:
    _seed(path)
    _ingest_facts(path, bodies=(_LONG, *_SHORT, _UNRELATED))


def _sizes(path: Path) -> dict[str, int]:
    """Each eligible hit's disclosed size, by body, from an unbounded recall."""
    result = _ok(_recall(path))
    return {hit.fact.body: len(_bytes(hit)) for hit in result.hits}


def test_without_max_hit_bytes_hits_keep_their_shape_and_bytes(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _store(tmp_path)
    plain = _ok(_recall(tmp_path))
    capped = _ok(_recall(tmp_path, max_hit_bytes=65536))
    assert [hit.fact.body for hit in plain.hits][0] == _LONG
    assert all(hit.excerpt is None and hit.body_bytes is None for hit in plain.hits)
    # A cap no body exceeds changes nothing, byte for byte.
    assert _bytes(plain) == _bytes(capped)
    packet = memory_value(plain)
    assert isinstance(packet, dict)
    for hit in cast(list[dict[str, object]], packet["hits"]):
        assert "body" in hit and "excerpt" not in hit and "body_bytes" not in hit
    assert packet["omitted"] == {
        "not_returned": 0,
        "budget_skipped": 0,
        "skipped_higher_ranked": False,
        "folded": [],
        "subject_capped": 0,
        "best_skipped_score": None,
    }


@pytest.mark.parametrize(
    ("max_hit_bytes", "accepted"),
    [(255, False), (256, True), (65536, True), (65537, False), (0, False)],
)
def test_max_hit_bytes_bounds(
    catalogue: Catalogue, tmp_path: Path, max_hit_bytes: int, accepted: bool
) -> None:
    _store(tmp_path)
    result = _recall(tmp_path, max_hit_bytes=max_hit_bytes)
    if accepted:
        assert isinstance(result, memory.RecallResult)
    else:
        assert isinstance(result, Rejected)
        assert result.failure.code is FailureCode.INVALID_REQUEST


@pytest.mark.parametrize("value", [True, 256.0, "256"])
def test_max_hit_bytes_must_be_an_integer(
    catalogue: Catalogue, tmp_path: Path, value: object
) -> None:
    _store(tmp_path)
    result = _recall(tmp_path, max_hit_bytes=cast(int, value))
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.INVALID_REQUEST


def test_intent_is_validated_and_changes_nothing(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _store(tmp_path)
    unhinted = _ok(_recall(tmp_path, budget=1200))
    plain = _bytes(unhinted)
    for intent in ("current", "history", "lookup"):
        hinted = _ok(_recall(tmp_path, budget=1200, intent=intent))
        # The result names the reading used (v2.0.2); nothing else differs.
        assert hinted.intent == intent
        assert _bytes(replace(hinted, intent=unhinted.intent)) == plain
    for invalid in ("Current", "", "past"):
        result = _recall(tmp_path, intent=invalid)
        assert isinstance(result, Rejected)
        assert result.failure.code is FailureCode.INVALID_REQUEST


def _check_excerpt(hit: memory.MemoryFact, limit: int) -> bytes:
    excerpt = hit.excerpt
    assert excerpt is not None
    encoded = hit.fact.body.encode("utf-8")
    assert hit.body_bytes == len(encoded) > limit
    assert encoded[excerpt.start : excerpt.end] == excerpt.text.encode("utf-8")
    assert 0 < excerpt.end - excerpt.start <= limit
    packet = memory_value(hit)
    assert isinstance(packet, dict)
    assert "body" not in packet
    assert packet["excerpt"] == {
        "text": excerpt.text,
        "start": excerpt.start,
        "end": excerpt.end,
    }
    assert packet["body_bytes"] == len(encoded)
    return encoded


def test_excerpt_is_the_best_window_and_round_trips(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    # Multi-byte words throughout; the query's tokens sit near the end.
    body = "Ünïcødé façade €uro 東京 naïve " * 30 + "harbour crane ledger 終わり"
    _ingest_facts(tmp_path, bodies=(body,))
    (hit,) = _ok(_recall(tmp_path, max_hit_bytes=256)).hits
    encoded = _check_excerpt(hit, 256)
    assert hit.excerpt is not None
    assert "harbour crane ledger" in hit.excerpt.text
    assert hit.excerpt.text.endswith("harbour crane ledger")
    # Whole words: each edge is the body's edge or whitespace.
    assert (
        hit.excerpt.start == 0
        or encoded[hit.excerpt.start - 1 : hit.excerpt.start].isspace()
    )
    assert not hit.excerpt.text[0].isspace() and not hit.excerpt.text[-1].isspace()


def test_body_without_a_query_token_yields_its_opening_words(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    body = "  Ärger über Öl " * 40
    _ingest_facts(tmp_path, bodies=(body,))
    # relevant_only false admits it without a match, whatever its age.
    result = _memory(tmp_path).recall(
        _agent_actor(),
        memory.Recall(_SCOPE, "zeppelin", relevant_only=False, max_hit_bytes=256),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, memory.RecallResult)
    (hit,) = result.hits
    _check_excerpt(hit, 256)
    assert hit.excerpt is not None
    assert hit.excerpt.start == 2
    assert hit.excerpt.text.startswith("Ärger über Öl")


def test_a_cut_word_can_give_an_excerpt_a_query_token_its_body_lacks(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    # The body is one 257-byte word, so no whole word fits 256 bytes and
    # the fallback cuts it: the cut text is a query token the body is not.
    query = "x" * 256
    body = query + "y"
    assert lexical.tokens(body).isdisjoint(lexical.tokens(query))
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=(body,))
    result = _memory(tmp_path).recall(
        _agent_actor(),
        memory.Recall(_SCOPE, query, relevant_only=False, max_hit_bytes=256),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, memory.RecallResult)
    (hit,) = result.hits
    _check_excerpt(hit, 256)
    assert hit.excerpt is not None
    assert (hit.excerpt.start, hit.excerpt.end, hit.excerpt.text) == (0, 256, query)
    assert lexical.tokens(hit.excerpt.text) == lexical.tokens(query)


def test_best_window_ties_go_to_the_earliest_and_long_words_are_cut() -> None:
    body = "alpha " + "x" * 300 + " alpha beta"
    start, end = lexical.best_window(body, "alpha", 256)
    assert (start, end) == (0, 5)
    start, end = lexical.best_window(body, "beta", 256)
    assert body.encode()[start:end] == b"alpha beta"
    assert lexical.best_window("short body", "x", 256) == (0, 10)


def test_an_oversized_word_never_displaces_a_whole_word_match() -> None:
    # The first word is 260 bytes: cutting it would make "*...crane" match.
    body = "*" * 251 + "cranehard crane"
    assert len(body.split()[0].encode()) == 260
    start, end = lexical.best_window(body, "crane", 256)
    assert body.encode()[start:end] == b"crane"
    # No content-token match: the earliest window that fits, not the opening
    # bytes, since the 300-byte first word is in no window.
    body = "x" * 300 + " crane " + "filler " * 60
    start, end = lexical.best_window(body, "ledger", 256)
    assert body.encode()[start:end].startswith(b"crane filler")
    # A query of common words only has no content token: the same choice.
    assert lexical.best_window(body, "the of and", 256) == (start, end)


def test_a_cut_inside_a_word_only_when_no_word_fits() -> None:
    # Every word is longer than the cap: the first word, cut on a character
    # boundary, even though a later word holds the query token.
    body = "é" * 200 + " " + "crane" + "x" * 300
    assert lexical.best_window(body, "crane", 256) == (0, 256)
    body = "  a" + "é" * 200
    start, end = lexical.best_window(body, "zz", 256)
    assert (start, end) == (2, 257)
    assert body.encode()[start:end].decode() == "a" + "é" * 127
    # Whitespace only: its opening bytes, cut the same way.
    assert lexical.best_window(" " * 300, "zz", 256) == (0, 256)
    assert lexical.best_window("　" * 100, "zz", 256) == (0, 255)


_SPAN = re.compile(r"\S+")


def _naive_window(body: str, query: str, limit: int) -> tuple[int, int]:
    """The contract's rule, computed the slow way: every maximal window of
    whole words, scored by tokenising its own text."""
    encoded = body.encode()
    if len(encoded) <= limit:
        return 0, len(encoded)
    cues = lexical.tokens(query)
    spans = [
        (len(body[: m.start()].encode()), len(body[: m.end()].encode()))
        for m in _SPAN.finditer(body)
    ]
    best: tuple[int, int, int] | None = None
    for i, (start, end) in enumerate(spans):
        if end - start > limit:
            continue
        j = i
        while j + 1 < len(spans) and spans[j + 1][1] - start <= limit:
            j += 1
        text = encoded[start : spans[j][1]].decode()
        score = len(lexical.tokens(text) & cues) if cues else 0
        if best is None or score > best[0]:
            best = (score, start, spans[j][1])
    if best is not None:
        return best[1], best[2]
    start = spans[0][0] if spans else 0
    end = min(len(encoded), start + limit)
    while end < len(encoded) and encoded[end] & 0xC0 == 0x80:
        end -= 1
    return start, end


def test_best_window_agrees_with_the_naive_rule() -> None:
    vocabulary = (
        "crane", "Cranes", "harbour-crane", "harbour", "ledger", "0.5.9",
        "a.b", "東京", "naïve", "the", "crane,", "lift", "é" * 40,
        "x" * 120, "y" * 300, "Ünïcødé", "nginx-exporter", "exporter",
    )  # fmt: skip
    gaps = (" ", "  ", "\n", "\t ", "　")
    generator = random.Random(334)
    for _ in range(2500):
        count = generator.randint(1, 120)
        body = "".join(
            generator.choice(vocabulary) + generator.choice(gaps) for _ in range(count)
        )
        query = " ".join(generator.sample(vocabulary, generator.randint(0, 4)))
        limit = generator.choice((256, 300, 512, 1024))
        assert lexical.best_window(body, query, limit) == _naive_window(
            body, query, limit
        ), (body, query, limit)


def test_shortest_window_never_exceeds_the_best_window() -> None:
    vocabulary = (
        "crane", "lift", "東京", "naïve", "é" * 40, "a", "x" * 120, "y" * 300,
        "nginx-exporter",
    )  # fmt: skip
    gaps = (" ", " ", "  ", "\n", "　", " " * 100, " " * 300)
    generator = random.Random(538)
    checked = decided = 0
    for _ in range(4000):
        words = generator.sample(vocabulary, generator.randint(1, 5))
        body = generator.choice(("", " ", " " * 280)) + "".join(
            generator.choice(words) + generator.choice(gaps[: generator.randint(1, 7)])
            for _ in range(generator.randint(1, 120))
        )
        limit = generator.choice((256, 257, 300, 512, 1024))
        if len(body.encode()) <= limit:
            continue
        start, end = lexical.best_window(body, "crane lift", limit)
        least = lexical.shortest_window(body, limit)
        assert 0 <= least <= end - start, (body, limit)
        checked += 1
        decided += least > 0
    assert checked > 2000 and decided > 200
    # Ordinary text falls short of the cap by about a word, no more.
    assert lexical.shortest_window(_LONG, 1024) == 1024 - len("harbour ")
    # The edges: whitespace only, one word cut inside a character, a body
    # that is short once its outer whitespace is gone.
    for body in ("　" * 100, "東" * 100, " " * 300 + "crane", "y" * 300 + " a"):
        start, end = lexical.best_window(body, "crane", 256)
        assert lexical.shortest_window(body, 256) <= end - start


def _window_cost(size: int) -> float:
    query = " ".join(f"w{n:05d}" for n in range(size))
    body = (query + " ") * 2
    lexical.best_window(body, query, 256)  # Warm the query token cache.
    times = []
    for _ in range(3):
        began = time.process_time()
        lexical.best_window(body, query, 256)
        times.append(time.process_time() - began)
    return min(times)


def test_best_window_work_grows_linearly() -> None:
    """Body and distinct query tokens both grow fourfold. Linear work grows
    about four times; work in words times tokens, sixteen. The bound sits
    between them, far from either, so timing noise does not decide it."""
    small, large = _window_cost(1500), _window_cost(6000)
    assert large < 8 * max(small, 1e-4)


def _long(n: int) -> str:
    return f"The harbour crane ledger {n} lists every lift. " + (
        "Filler words pad it. " * 120
    )


def test_excerpts_deliver_more_hits_in_the_same_order(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=(*(_long(n) for n in range(4)), *_SHORT))
    ranked = [hit.fact.fact_id for hit in _ok(_recall(tmp_path, budget=65536)).hits]
    assert len(ranked) == 7
    budget = 6000
    whole = _ok(_recall(tmp_path, budget=budget))
    cut = _ok(_recall(tmp_path, budget=budget, max_hit_bytes=256))
    whole_ids = [hit.fact.fact_id for hit in whole.hits]
    cut_ids = [hit.fact.fact_id for hit in cut.hits]
    # Ranking is untouched: both are the full order with skips taken out.
    assert whole_ids == [identity for identity in ranked if identity in whole_ids]
    assert cut_ids == [identity for identity in ranked if identity in cut_ids]
    assert len(cut_ids) > len(whole_ids)
    assert cut.omitted.not_returned < whole.omitted.not_returned
    for hit in cut.hits:
        if len(hit.fact.body.encode()) > 256:
            _check_excerpt(hit, 256)
    assert cut.budget_consumed == sum(len(_bytes(hit)) for hit in cut.hits)
    assert cut.budget_consumed <= budget


def test_no_window_is_searched_for_a_hit_that_cannot_fit(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skipping the search changes nothing: the same hits, bytes and omitted
    counts as when every oversized eligible body is searched."""
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=(*(_long(n) for n in range(4)), *_SHORT))
    searched: list[str] = []
    search = lexical.best_window

    def counted(body: str, query: str, limit: int) -> tuple[int, int]:
        searched.append(body)
        return search(body, query, limit)

    monkeypatch.setattr(lexical, "best_window", counted)
    budgets = (1, 300, 700, 1200, 2000, 3000, 4500, 6000, 16384)
    shortcut = {}
    for budget in budgets:
        shortcut[budget] = _bytes(
            _ok(_recall(tmp_path, budget=budget, max_hit_bytes=256))
        )
        if budget == 1:
            assert searched == []
    # Room is what remains after earlier hits: with one excerpt admitted and
    # less than any excerpt's size left, no later body is searched, although
    # the whole budget would hold another.
    searched.clear()
    first = _ok(_recall(tmp_path, budget=16384, max_hit_bytes=256)).hits[0]
    assert first.excerpt is not None
    room = len(_bytes(first)) + 100
    searched.clear()
    tight = _ok(_recall(tmp_path, budget=room, max_hit_bytes=256))
    assert [hit.fact.fact_id for hit in tight.hits][0] == first.fact.fact_id
    assert len(searched) == 1
    assert memory._min_excerpt_size(first, cast(int, first.body_bytes)) < room
    with monkeypatch.context() as patched:
        patched.setattr(memory, "_min_excerpt_size", lambda *args: 0)
        patched.setattr(lexical, "shortest_window", lambda *args: 0)
        for budget in budgets:
            searched.clear()
            assert (
                _bytes(_ok(_recall(tmp_path, budget=budget, max_hit_bytes=256)))
                == shortcut[budget]
            ), budget
            assert len(searched) == 4, budget


def test_leftover_room_that_no_window_fits_searches_nothing(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Room for a record but not for its window: every body used to be
    searched, however many there were, and none fitted."""
    _seed(tmp_path)
    _ingest_facts(tmp_path, bodies=tuple(_long(n) for n in range(12)))
    searched: list[str] = []
    search = lexical.best_window

    def counted(body: str, query: str, limit: int) -> tuple[int, int]:
        searched.append(body)
        return search(body, query, limit)

    monkeypatch.setattr(lexical, "best_window", counted)
    full = _ok(_recall(tmp_path, budget=65536, max_hit_bytes=1024))
    first = full.hits[0]
    least = memory._min_excerpt_size(first, cast(int, first.body_bytes))
    searched.clear()
    result = _ok(_recall(tmp_path, budget=least + 300, max_hit_bytes=1024))
    assert result.hits == ()
    skipped = result.omitted.budget_skipped
    assert skipped == len(full.hits) > 1
    assert searched == []
    assert result.omitted.excerpt_skipped == 0


def _page_ids(path: Path) -> set[UUID]:
    pages = CairnMemoryPages(_memory(path), SnapshotStore())
    result = pages.recall_page(
        _agent_actor(),
        RecallPage(_SCOPE, _QUERY, budget=1_048_576, limit=100),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, RecallPageResult)
    return {hit.memory.fact.fact_id for hit in result.hits}


def test_the_search_bound_reports_what_it_leaves_out(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path)
    _ingest_facts(
        tmp_path, bodies=(*(_long(n) for n in range(6)), "Harbour note alpha.")
    )
    budget = 65536
    full = _ok(_recall(tmp_path, budget=budget, max_hit_bytes=256))
    long_hits = [hit for hit in full.hits if hit.excerpt is not None]
    short = full.hits[-1]
    assert len(long_hits) >= 4 and short.excerpt is None
    # Exactly enough for all of them changes nothing; one byte less leaves
    # out the last.
    total = sum(cast(int, hit.body_bytes) for hit in long_hits)
    monkeypatch.setattr(memory, "MAX_EXCERPT_SEARCH_BYTES", total)
    assert _bytes(_ok(_recall(tmp_path, budget=budget, max_hit_bytes=256))) == _bytes(
        full
    )
    monkeypatch.setattr(memory, "MAX_EXCERPT_SEARCH_BYTES", total - 1)
    folded = full.omitted.not_returned
    result = _ok(_recall(tmp_path, budget=budget, max_hit_bytes=256))
    left_out = long_hits[-1]
    # The short hit ranked below it is still returned.
    assert result.hits == (*long_hits[:-1], short)
    assert result.omitted == replace(
        full.omitted,
        not_returned=folded + 1,
        excerpt_skipped=1,
        skipped_higher_ranked=True,
        best_skipped_score=left_out.relevance_score,
    )
    # The budget left nothing out, and says so; it counts the hits alone.
    assert not result.budget_exhausted
    for packet, count in ((full, None), (result, 1)):
        assert packet.budget_consumed == sum(len(_bytes(h)) for h in packet.hits)
        # On the wire the count is there only when something was left out.
        report = cast(dict[str, object], memory_value(packet.omitted))
        assert report.get("excerpt_skipped") == count
        assert ("excerpt_skipped" in report) == (count is not None)
    assert _bytes(_ok(_recall(tmp_path, budget=budget, max_hit_bytes=256))) == _bytes(
        result
    )
    # The advice holds: recall-page reaches it.
    assert left_out.fact.fact_id in _page_ids(tmp_path)
    # A recall without the cap never counts one. It is no remedy at the real
    # bound: the whole bodies ranked above fill the largest budget first.
    assert _ok(_recall(tmp_path, budget=budget)).omitted.excerpt_skipped == 0
    # Both counts at once, and the best score of either: nothing searched
    # leaves every long hit unknown, and the budget skips the short one.
    monkeypatch.setattr(memory, "MAX_EXCERPT_SEARCH_BYTES", 0)
    none = _ok(
        _recall(tmp_path, budget=len(_bytes(long_hits[0])) + 200, max_hit_bytes=256)
    )
    assert none.omitted.excerpt_skipped == len(long_hits)
    assert none.omitted.best_skipped_score == long_hits[0].relevance_score
    # A hit that cannot fit is a budget skip, bound reached or not.
    tight = _ok(_recall(tmp_path, budget=1, max_hit_bytes=256))
    assert tight.omitted.excerpt_skipped == 0
    assert tight.omitted.budget_skipped == len(full.hits)
    assert tight.budget_exhausted


def test_the_search_bound_covers_every_predecessor_and_maximum_bodies(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A predecessor is not counted in omitted, so none may be left out here.
    leading = HISTORY_PREDECESSOR_HITS * (1 + MAX_FACT_SUPERSEDES)
    assert leading * BODY_MAX_BYTES <= MAX_EXCERPT_SEARCH_BYTES
    fitting = MAX_EXCERPT_SEARCH_BYTES // BODY_MAX_BYTES
    _seed(tmp_path)
    for start in range(0, fitting + 3, 10):
        _ingest_facts(
            tmp_path,
            bodies=tuple(
                # Words of their own, so none folds into another.
                (f"crane {n} " + " ".join(f"w{n}x{k}" for k in range(9000)))[
                    :BODY_MAX_BYTES
                ]
                for n in range(start, min(start + 10, fitting + 3))
            ),
        )
    searched: list[int] = []
    search = lexical.best_window

    def counted(body: str, query: str, limit: int) -> tuple[int, int]:
        searched.append(len(body.encode()))
        return search(body, query, limit)

    monkeypatch.setattr(lexical, "best_window", counted)
    result = _ok(_recall(tmp_path, budget=1_048_576, max_hit_bytes=256))
    assert searched == [BODY_MAX_BYTES] * fitting
    assert len(result.hits) == fitting
    assert result.omitted == RecallOmitted(
        3, 0, False, best_skipped_score=result.omitted.best_skipped_score,
        excerpt_skipped=3,
    )  # fmt: skip
    best = result.omitted.best_skipped_score
    assert best is not None and best <= result.hits[-1].relevance_score


def test_omitted_counts_a_skipped_higher_ranked_fact(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _store(tmp_path)
    sizes = _sizes(tmp_path)
    budget = sum(sizes[body] for body in _SHORT)
    full = _ok(_recall(tmp_path))
    assert full.hits[0].fact.body == _LONG
    result = _ok(_recall(tmp_path, budget=budget))
    assert {hit.fact.body for hit in result.hits} == set(_SHORT)
    assert result.budget_exhausted
    # The skipped fact shows the score it has when returned, above the hits.
    best = full.hits[0].relevance_score
    assert result.omitted == RecallOmitted(1, 1, True, best_skipped_score=best)
    assert best > min(hit.relevance_score for hit in result.hits)


def test_omitted_counts_a_skipped_lowest_ranked_fact(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _store(tmp_path)
    full = _ok(_recall(tmp_path))
    ranked = [hit.fact.body for hit in full.hits]
    assert ranked[0] == _LONG and len(ranked) == 4
    budget = sum(len(_bytes(hit)) for hit in full.hits[:3])
    result = _ok(_recall(tmp_path, budget=budget))
    assert [hit.fact.body for hit in result.hits] == ranked[:3]
    # The best omitted score is the next candidate's, and no higher than
    # the last returned hit's.
    best = full.hits[3].relevance_score
    assert result.omitted == RecallOmitted(1, 1, False, best_skipped_score=best)
    assert best <= result.hits[-1].relevance_score


def test_omitted_is_zero_when_everything_eligible_fits(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _store(tmp_path)
    result = _ok(_recall(tmp_path))
    # The unrelated fact is not eligible with relevant_only and is not counted.
    assert len(result.hits) == 4
    assert result.omitted == RecallOmitted(0, 0, False)
    tight = _ok(_recall(tmp_path, budget=1))
    assert tight.hits == ()
    # Nothing returned: the best skip is the first-ranked fact.
    assert tight.omitted == RecallOmitted(
        4, 4, False, best_skipped_score=result.hits[0].relevance_score
    )


def test_response_is_byte_identical_with_and_without_hidden_facts(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Facts the caller may not read change nothing it receives, omitted
    counts and best_skipped_score included: above its clearance, in a
    sibling or child scope, or recorded after its now. Among them are facts
    that would rank above every readable one and not fit the budget."""
    _store(tmp_path)
    _seed_outsider(tmp_path)
    _insert_grant(
        tmp_path,
        grant_id=uuid4(),
        principal_id=_OUTSIDER_ID,
        segments=(),
        read_clearance=Classification.INTERNAL,
        operations=frozenset({GrantOperation.RETRIEVE}),
    )
    sizes = _sizes(tmp_path)
    budget = sum(sizes[body] for body in _SHORT)

    def read() -> tuple[bytes, bytes]:
        return (
            _bytes(_ok(_recall(tmp_path, budget=budget, actor=_outsider_actor()))),
            _bytes(
                _ok(
                    _recall(
                        tmp_path,
                        budget=budget,
                        max_hit_bytes=256,
                        actor=_outsider_actor(),
                    )
                )
            ),
        )

    before = read()
    first = _ok(_recall(tmp_path, budget=budget, actor=_outsider_actor()))
    # A skip below 1, so a hidden fact's higher score could not hide behind
    # the ceiling: the outsider's three best fit and its fourth is skipped.
    full = _ok(_recall(tmp_path, actor=_outsider_actor()))
    low_budget = sum(len(_bytes(hit)) for hit in full.hits[:3])
    low = _ok(_recall(tmp_path, budget=low_budget, actor=_outsider_actor()))
    assert low.omitted.best_skipped_score == full.hits[3].relevance_score < 1
    assert first.omitted.best_skipped_score is not None
    assert first.omitted == RecallOmitted(
        1, 1, True, best_skipped_score=first.omitted.best_skipped_score
    )

    hidden = ("Harbour crane ledger hidden.", _LONG + " hidden", "harbour hidden")
    _ingest_facts(tmp_path, bodies=hidden, classification=Classification.RESTRICTED)
    _ingest_facts(tmp_path, bodies=hidden, scope=Scope(_REALM, (_SIBLING_JOB,)))
    _ingest_facts(tmp_path, bodies=hidden, scope=Scope(_REALM, (_JOB, _TASK)))
    _ingest_facts(tmp_path, bodies=hidden, now=_NOW + timedelta(hours=1))
    # The agent, cleared for restricted, does see the restricted ones: each
    # is a hit or, as a near duplicate by the same writer, folded into one
    # (counted in not_returned; nothing is skipped for budget here).
    agent = _ok(_recall(tmp_path))
    assert agent.omitted.budget_skipped == 0
    # Folded facts are not budget skips and give no score.
    assert agent.omitted.best_skipped_score is None
    assert len(agent.hits) + agent.omitted.not_returned == 4 + len(hidden)

    assert read() == before
    after = _ok(_recall(tmp_path, budget=budget, actor=_outsider_actor()))
    assert after.omitted == first.omitted
    low_after = _ok(_recall(tmp_path, budget=low_budget, actor=_outsider_actor()))
    assert low_after.omitted == low.omitted


def test_audit_names_a_fact_returned_as_an_excerpt(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _store(tmp_path)
    result = _ok(_recall(tmp_path, max_hit_bytes=256))
    excerpted = {hit.fact.fact_id for hit in result.hits if hit.excerpt is not None}
    assert len(excerpted) == 1
    events = [
        json.loads(cast(bytes, row[0]))
        for row in _rows(
            tmp_path,
            "SELECT canonical_event FROM audit_events ORDER BY chain_kind, sequence",
        )
    ]
    (event,) = [
        e
        for e in events
        if e["action_code"] == "memory-recall" and e["outcome"] == "allow"
    ]
    affected = set(event["affected_fact_ids"])
    assert {str(identity) for identity in excerpted} <= affected
    assert affected == {str(hit.fact.fact_id) for hit in result.hits}
