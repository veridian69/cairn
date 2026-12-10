"""The pure recall pipeline: store-free.

Every example text is invented for these tests."""

import math
import os
import random
import subprocess
import sys
import time
import tracemalloc
from collections import OrderedDict
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from cairn.authority import lexical
from cairn.authority import recall_pipeline as rp
from cairn.authority.recall_pipeline import (
    BODY_VECTORS,
    BODY_WORDS,
    IDENTIFIERS,
    Candidate,
    Predecessor,
    VectorEvidence,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
ALICE = UUID(int=0xA)
BOB = UUID(int=0xB)


def fact(
    n: int,
    body: str,
    *,
    age: int | None = None,
    writer: UUID | None = None,
    subject: str | None = None,
    identifiers: tuple[str, ...] = (),
) -> Candidate:
    """Fact n, recorded n seconds after T0 unless ``age`` says otherwise."""
    return Candidate(
        UUID(int=n),
        body,
        T0 + timedelta(seconds=n if age is None else age),
        writer,
        subject,
        identifiers,
    )


def order(result: rp.Ranked) -> list[int]:
    return [hit.fact_id.int for hit in result.hits]


NO_VECTORS = VectorEvidence({}, frozenset())


@pytest.fixture(autouse=True)
def _empty_profile_cache() -> Iterator[None]:
    rp._reset_profile_cache()
    yield
    rp._reset_profile_cache()


# ---------------------------------------------------------------- counts


def test_counts_counts_every_occurrence_and_each_compound_part() -> None:
    assert lexical.counts("Probes probe the nginx-exporter; nginx 0.5.9") == {
        "prob": 2,
        "nginx-exporter": 1,
        "nginx": 2,
        "exporter": 1,
        "0.5.9": 1,
    }


@given(st.text(alphabet="ab .-_/:@0123456789Ss'", max_size=40))
def test_the_keys_of_counts_are_exactly_the_tokens(text: str) -> None:
    assert frozenset(lexical.counts(text)) == lexical.tokens(text)


# ---------------------------------------------------------------- query reading


def test_a_hint_overrides_the_rules() -> None:
    assert rp.read_query("what was the previous gate", "current") == "current"
    assert rp.read_query("the drill schedule", "lookup") == "lookup"


def test_an_unknown_hint_is_refused() -> None:
    with pytest.raises(ValueError, match="invalid_intent"):
        rp.read_query("the drill schedule", "latest")


def test_a_short_query_with_an_identifier_is_a_lookup() -> None:
    assert rp.read_query("what did PR 12 change") == "lookup"
    assert rp.read_query("release v3.4.1") == "lookup"


def test_a_long_query_with_an_identifier_reads_as_current() -> None:
    query = "which sprocket gauge setting did the orchard crew choose after PR 12"
    assert len(lexical.tokens(query)) > rp.LOOKUP_MAX_TOKENS
    assert rp.read_query(query) == "current"


@pytest.mark.parametrize(
    "query",
    [
        "the previous kettle colour",
        "what was it earlier",
        "the kettle we used to own",
        "what the colour changed from",
        "the originally planned route",
    ],
)
def test_history_words_make_a_history_query(query: str) -> None:
    assert rp.read_query(query) == "history"


@pytest.mark.parametrize(
    "query",
    [
        "the last Friday before Christmas",
        "how did we brew before",
        "back up the laptop before the trip",
    ],
)
def test_before_is_not_a_history_word(query: str) -> None:
    """v2.0.2: office language says "before" without asking for history,
    and the read returned superseded memories unasked."""
    assert rp.read_query(query) == "current"
    assert rp.read_query(query, "history") == "history"


def test_otherwise_a_query_reads_as_current() -> None:
    assert rp.read_query("which kettle colour is in use") == "current"
    assert rp.read_query("tools used daily") == "current"


def test_lookup_is_read_before_history() -> None:
    assert rp.read_query("previous value of PR 12") == "lookup"


# ---------------------------------------------------------------- identifiers


def test_dotted_versions_are_keys_without_their_v() -> None:
    assert {"3.4.1", "0.5.9"} <= rp.identifiers("v3.4.1 then 0.5.9", body=True)
    assert "8.5" not in rp.identifiers("release 0.8.5", body=True)
    assert "1.5" not in rp.identifiers("release 1.5.0", body=True)


def test_hex_runs_of_seven_to_forty_with_a_digit_and_a_letter() -> None:
    long = "0123456789abcdef0123456789abcdef01234567"
    assert rp.identifiers(f"commit {long}", body=True) >= {"hex:0123456"}
    assert "hex:a1b2c3d" in rp.identifiers("a1b2c3d", body=False)
    assert not any(
        key.startswith("hex:")
        for text in ("a1b2c3", long + "8", "1234567", "abcdefa")
        for key in rp.identifiers(text, body=True)
    )


def test_a_short_hash_matches_the_full_one() -> None:
    query = rp.identifiers("fixed in f00d123", body=False)
    body = rp.identifiers("merged as f00d1234567890abcdef", body=True)
    assert query & body == {"hex:f00d123"}


@pytest.mark.parametrize(
    "text", ["#42", "PR 42", "pr#42", "PR #42", "issue 42", "pull request 42"]
)
def test_numbered_references_share_one_key(text: str) -> None:
    assert "#42" in rp.identifiers(text, body=False)


def test_a_numbered_reference_followed_by_a_decimal_is_not_one() -> None:
    assert "#4" not in rp.identifiers("#4.5", body=False)


def test_a_numbered_reference_is_normalised_as_text() -> None:
    assert "#7" in rp.identifiers("#007", body=False)
    assert "#0" in rp.identifiers("PR 000", body=False)
    assert "#7" in rp.identifiers("issue \u0667", body=False)  # Arabic-Indic 7
    digits = "1" * 5000  # past Python's int and str conversion limit
    assert "#" + digits in rp.identifiers("#000" + digits, body=True)


def test_a_reference_of_thousands_of_digits_ranks_without_raising() -> None:
    long = "1" * 5000
    facts = [fact(1, f"fixed in PR {long}"), fact(2, "kettle"), fact(3, "#007")]
    # In a body: an unrelated query still profiles every admitted body.
    assert order(rp.rank("kettle", facts)) == [2]
    # In a query.
    assert order(rp.rank(f"PR 0{long}", facts))[0] == 1
    assert order(rp.rank("#7", facts)) == [3]


def test_iso_dates_are_keys_when_valid() -> None:
    assert "date:2026-03-07" in rp.identifiers("on 2026-03-07", body=False)
    assert not any(
        key.startswith("date:")
        for key in rp.identifiers("2026-13-07 and 2026-03-32", body=True)
    )


def test_an_iso_date_must_exist_in_the_calendar() -> None:
    assert "date:2028-02-29" in rp.identifiers("2028-02-29", body=False)
    for text in ("2026-02-31", "2026-02-29", "2026-04-31", "0000-01-01"):
        assert not any(
            key.startswith("date:") for key in rp.identifiers(text, body=True)
        ), text


@pytest.mark.parametrize("text", ["\u00b2:\u00b3", "10:\u2155", "\u00b2-1"])
def test_numerics_that_are_not_letters_make_no_compound(text: str) -> None:
    # Superscripts and vulgar fractions are \w and not decimal digits, but
    # str.isalpha is false for them: no key, and no lookup.
    assert rp.identifiers(text, body=True) == frozenset()
    assert rp.read_query(f"kettle {text}") == "current"


def test_a_non_ascii_letter_makes_a_compound() -> None:
    assert "caf\u00e9:2" in rp.identifiers("caf\u00e9:2", body=False)
    assert "\u00e9-1" in rp.identifiers("x-\u00e9-1", body=True)


def test_a_compound_is_a_key_and_the_body_side_adds_its_runs() -> None:
    query = rp.identifiers("restore-activate", body=False)
    assert query == {"restore-activate"}
    body = rp.identifiers("ran tern-pg-restore-activate", body=True)
    assert {"tern-pg-restore-activate", "restore-activate", "tern-pg"} <= body
    assert "restore-activate" not in rp.identifiers(
        "ran tern-pg-restore-activate", body=False
    )


def test_a_path_is_a_key_and_a_number_only_compound_is_not() -> None:
    keys = rp.identifiers("see docs/specs/teapot-v2.md and 10:30", body=False)
    assert "docs/specs/teapot-v2.md" in keys
    assert "10:30" not in keys


def test_writer_identifiers_count_casefolded() -> None:
    keys = rp.fact_keys(fact(1, "no keys here", identifiers=("Kettle Pro", "PR 7")))
    assert {"kettle pro", "#7", "pr 7"} <= keys


@pytest.mark.parametrize(
    "text",
    [
        "a-" * 32768,
        "1." * 32768,
        "pr" + " " * 65536,
        "#" * 65536,
        "0a" * 32768,
        "v" + "9" * 65535,
        "#" + "9" * 65535,
        "pr " + "0" * 65535,
        "#1" * 32768,
        "issue #" + "9" * 65534 + ".5",
    ],
)
def test_identifiers_take_linear_time(text: str) -> None:
    started = time.perf_counter()
    rp.identifiers(text, body=True)
    assert time.perf_counter() - started < 1.0


# ---------------------------------------------------------------- arithmetic


def test_bm25_matches_a_hand_computation() -> None:
    one, two, three = UUID(int=1), UUID(int=2), UUID(int=3)
    scores = rp.bm25(
        {one: {"alpha": 2, "beta": 1}, two: {"beta": 1, "gamma": 3}, three: {"d": 1}},
        {"alpha", "beta"},
    )
    # N 3, average length 8/3; df alpha 1, beta 2.
    idf_alpha, idf_beta = math.log(8 / 3), math.log(1.6)
    norm_one = 1.2 * (0.25 + 0.75 * 3 / (8 / 3))  # 1.3125
    norm_two = 1.2 * (0.25 + 0.75 * 4 / (8 / 3))  # 1.65
    assert scores.keys() == {one, two}
    assert scores[one] == pytest.approx(
        idf_alpha * 2 * 2.2 / (2 + norm_one) + idf_beta * 2.2 / (1 + norm_one),
        abs=1e-12,
    )
    assert scores[one] == pytest.approx(1.7499759352, abs=1e-9)
    assert scores[two] == pytest.approx(idf_beta * 2.2 / (1 + norm_two), abs=1e-12)
    assert scores[two] == pytest.approx(0.3901916922, abs=1e-9)


def test_bm25_of_an_empty_population_or_query_is_empty() -> None:
    assert rp.bm25({}, {"alpha"}) == {}
    assert rp.bm25({UUID(int=1): {"alpha": 1}}, set()) == {}


def test_bm25_with_only_empty_bodies_uses_the_plain_length_term() -> None:
    assert rp.bm25({UUID(int=1): {}}, {"alpha"}) == {}


def test_bm25_gives_no_score_for_a_token_counted_zero_times() -> None:
    one, two = UUID(int=1), UUID(int=2)
    assert rp.bm25({one: {"alpha": 0}}, {"alpha"}) == {}
    # Nor does it count towards df: the score is that of a population where
    # the token is absent from the first body.
    with_zero = rp.bm25({one: {"alpha": 0, "b": 1}, two: {"alpha": 1}}, {"alpha"})
    absent = rp.bm25({one: {"b": 1}, two: {"alpha": 1}}, {"alpha"})
    assert with_zero == absent and with_zero.keys() == {two}


@pytest.mark.parametrize(
    ("ranks", "active", "units"),
    [
        ([1], 1, 1_000_000),
        ([1, 1], 2, 1_000_000),
        ([1], 2, 500_000),
        ([2], 1, 983_871),  # 61/62
        ([1, 2], 2, 991_935),  # (1/61 + 1/62) * 61/2
        ([256], 3, 64_346),  # 61/316/3
        ([68], 1, 476_563),  # 61/128 = 476562.5, half up, not to even
        ([], 2, 0),
    ],
)
def test_rrf_units_by_hand(ranks: list[int], active: int, units: int) -> None:
    assert rp.rrf_units(ranks, active) == units


def test_rrf_units_is_symmetric_and_refuses_bad_ranks() -> None:
    assert rp.rrf_units([3, 17, 90], 3) == rp.rrf_units([90, 3, 17], 3)
    for ranks, active in (([0], 1), ([1, 1], 1), ([1], -1)):
        with pytest.raises(ValueError, match="invalid_rank_input"):
            rp.rrf_units(ranks, active)


# ---------------------------------------------------------------- lists and order


def test_equal_scores_order_newest_then_by_id() -> None:
    facts = [
        fact(1, "kettle", age=5),
        fact(2, "kettle", age=9),
        fact(3, "kettle", age=9),
    ]
    assert order(rp.rank("kettle", facts)) == [2, 3, 1]


def test_grades_closer_than_a_millionth_tie() -> None:
    # The older fact has the higher grade: only quantising to millionths
    # makes the two tie, so the newer comes first.
    facts = [fact(1, "alpha", age=1), fact(2, "beta", age=2)]
    vectors = VectorEvidence(
        {UUID(int=1): 0.9000002, UUID(int=2): 0.9000001}, frozenset()
    )
    result = rp.rank("gamma", facts, vectors=vectors)
    assert order(result) == [2, 1]
    # Equal quantised grades still take distinct ranks, newest first.
    assert [hit.units for hit in result.hits] == [500_000, 491_935]


def test_ungraded_members_share_the_rank_after_the_graded() -> None:
    facts = [fact(1, "a"), fact(2, "b"), fact(3, "c"), fact(4, "d")]
    vectors = VectorEvidence({UUID(int=1): 0.8}, frozenset({UUID(int=2), UUID(int=3)}))
    result = rp.rank("zzz", facts, vectors=vectors)
    units = {hit.fact_id.int: hit.units for hit in result.hits}
    # Two active lists: body words (no match) and body vectors.
    assert units == {1: 500_000, 3: 491_935, 2: 491_935}
    assert order(result) == [1, 3, 2]


def test_vector_evidence_outside_the_candidates_is_ignored() -> None:
    vectors = VectorEvidence({UUID(int=9): 0.99}, frozenset({UUID(int=8)}))
    result = rp.rank("zzz", [fact(1, "a")], vectors=vectors)
    assert result.hits == ()


def test_each_list_is_cut_at_its_depth() -> None:
    facts = [fact(n, "kettle") for n in range(1, 256 + 11)]
    result = rp.rank("kettle", facts)
    in_list = [hit for hit in result.hits if BODY_WORDS in hit.lists]
    assert len(in_list) == 256
    # Past the depth a shared token still makes a fact relevant, at score 0.
    assert len(result.hits) == len(facts)
    assert {hit.units for hit in result.hits[rp.LIST_DEPTH :]} == {0}


def test_the_identifier_and_vector_lists_keep_ranks_up_to_256() -> None:
    keyed = [fact(n, f"note{n} #7") for n in range(1, 256 + 11)]
    lookup = rp.rank("#7", keyed)
    assert sum(IDENTIFIERS in hit.lists for hit in lookup.hits) == 256
    graded = {UUID(int=n): 0.5 + n / 1000 for n in range(1, 256 + 11)}
    vectors = VectorEvidence(graded, frozenset())
    ranked = rp.rank(
        "zzz", [fact(n, f"b{n}") for n in graded_ids(graded)], vectors=vectors
    )
    assert sum(BODY_VECTORS in hit.lists for hit in ranked.hits) == 256
    # Facts sharing a rank are kept together: 300 ungraded members all hold
    # rank 11, so the list holds 310 facts.
    members = frozenset(UUID(int=1000 + n) for n in range(300))
    few = {UUID(int=n): 0.9 - n / 1000 for n in range(1, 11)}
    tied = rp.rank(
        "zzz",
        [fact(i.int, f"c{i.int}") for i in (*few, *members)],
        vectors=VectorEvidence(few, members),
    )
    assert sum(BODY_VECTORS in hit.lists for hit in tied.hits) == 310


def graded_ids(grades: Mapping[UUID, float]) -> list[int]:
    return [identity.int for identity in grades]


def test_with_vectors_body_words_order_by_bm25() -> None:
    facts = [
        fact(1, "kettle kettle kettle", age=1),
        fact(2, "kettle and one more long tail of other words here", age=2),
    ]
    with_vectors = rp.rank("kettle", facts, vectors=NO_VECTORS)
    assert order(with_vectors) == [1, 2]
    assert "BM25" in with_vectors.policy
    words_only = rp.rank("kettle", facts)
    assert order(words_only) == [2, 1]  # equal count, newest first
    assert "content-token count" in words_only.policy


def test_identifier_matches_form_a_first_tier_only_in_lookup() -> None:
    facts = [
        fact(1, "kettle", age=1, identifiers=("PR 12",)),
        fact(2, "kettle kettle kettle", age=2),
    ]
    vectors = VectorEvidence({UUID(int=2): 0.95}, frozenset())
    lookup = rp.rank("kettle PR 12", facts, vectors=vectors)
    assert lookup.intent == "lookup"
    assert order(lookup) == [1, 2]
    # Fact 1's own fused score is lower, but its displayed score is in the
    # upper band: TIER_FLOOR + fused // 2 against fused // 2.
    assert lookup.hits[0].fused < lookup.hits[1].fused
    assert [hit.units for hit in lookup.hits] == [
        rp.TIER_FLOOR + lookup.hits[0].fused // 2,
        lookup.hits[1].fused // 2,
    ]
    assert lookup.hits[0].units > lookup.hits[1].units
    assert "identifier tier first" in lookup.policy
    current = rp.rank("kettle PR 12", facts, intent="current", vectors=vectors)
    assert order(current) == [2, 1]
    assert "identifier tier first" not in current.policy


def test_graded_relevance_is_a_raw_word_an_identifier_or_any_listed_member() -> None:
    graded = {UUID(int=n): 0.99 - n / 1000 for n in range(10, 10 + 65)}
    facts = [
        fact(1, "kettle"),
        fact(2, "see #7"),
        fact(3, "the spout"),  # shares only the raw word "the"
        fact(4, "a member with no grade"),
        fact(5, "nothing here", identifiers=("issue 7",)),  # no shared word
        *(fact(n, f"filler{n}") for n in range(10, 10 + 65)),
        fact(99, "nothing shared"),
    ]
    vectors = VectorEvidence(graded, frozenset({UUID(int=4)}))
    result = rp.rank("the kettle #7", facts, intent="current", vectors=vectors)
    returned = {hit.fact_id.int: hit for hit in result.hits}
    assert {1, 2, 3, 4, 5} | set(range(10, 75)) == set(returned)
    assert returned[3].fused == 0 and returned[3].lists == ()
    assert returned[4].lists == (BODY_VECTORS,)
    everything = rp.rank(
        "the kettle #7", facts, intent="current", vectors=vectors, relevant_only=False
    )
    assert {h.fact_id.int: h.relevant for h in everything.hits}[99] is False


def test_without_vectors_relevance_is_a_content_token_or_an_identifier() -> None:
    # The words-only path's earlier reach (lexical-age/v2): a shared
    # common word alone, such as "the", does not make a fact relevant.
    facts = [
        fact(1, "kettle"),
        fact(2, "see #7"),
        fact(3, "the spout"),
        fact(5, "nothing here", identifiers=("issue 7",)),  # no shared word
    ]
    for degraded in (False, True):
        result = rp.rank("the kettle #7", facts, intent="current", degraded=degraded)
        assert set(order(result)) == {1, 2, 5}
    everything = rp.rank("the kettle #7", facts, intent="current", relevant_only=False)
    assert {h.fact_id.int: h.relevant for h in everything.hits} == {
        1: True,
        2: True,
        3: False,
        5: True,
    }


def test_members_only_relevance_is_a_content_token_an_identifier_or_a_member() -> None:
    # The legacy members-only index was lexical-age/v2 plus membership, so
    # its word rule is content tokens; ``graded`` says which source it is,
    # since a graded source can also answer with no grades.
    facts = [
        fact(1, "kettle"),
        fact(2, "see #7"),
        fact(3, "the spout"),
        fact(4, "a member"),
    ]
    members = frozenset({UUID(int=4)})
    legacy = VectorEvidence({}, members, graded=False)
    result = rp.rank("the kettle #7", facts, intent="current", vectors=legacy)
    assert set(order(result)) == {1, 2, 4}
    graded = VectorEvidence({}, members)
    result = rp.rank("the kettle #7", facts, intent="current", vectors=graded)
    assert set(order(result)) == {1, 2, 3, 4}


def test_a_non_boolean_graded_flag_is_refused() -> None:
    with pytest.raises(ValueError, match="invalid_rank_input"):
        rp.rank("kettle", [fact(1, "kettle")], vectors=VectorEvidence({}, set(), 1))  # type: ignore[arg-type]


def test_a_member_past_the_list_depth_is_relevant_without_a_rank() -> None:
    """Several partitions can bring more grades than the list's depth, and
    a full list leaves ungraded members without a rank: each stays relevant,
    as every semantic member was before, and scores nothing from vectors."""
    graded = {UUID(int=n): 0.9 - n / 1000 for n in range(1, rp.LIST_DEPTH + 2)}
    facts = [fact(n, f"filler{n}") for n in range(1, rp.LIST_DEPTH + 4)]
    member, stranger = rp.LIST_DEPTH + 2, rp.LIST_DEPTH + 3
    vectors = VectorEvidence(graded, frozenset({UUID(int=member)}))
    result = rp.rank("zzz", facts, vectors=vectors)
    assert set(order(result)) == set(range(1, member + 1))
    assert stranger not in order(result)
    by_id = {hit.fact_id.int: hit for hit in result.hits}
    assert by_id[rp.LIST_DEPTH].lists == (BODY_VECTORS,)
    for unranked in (rp.LIST_DEPTH + 1, member):
        assert by_id[unranked].lists == () and by_id[unranked].units == 0


@pytest.mark.parametrize("chunk_count", [rp.LIST_DEPTH - 1, rp.LIST_DEPTH + 1])
def test_bounded_relevance_requires_a_lexical_match_or_a_vector_slot(
    chunk_count: int,
) -> None:
    grades = {UUID(int=n): 0.5 - n / 1000 for n in range(1, chunk_count + 1)}
    older_pool, newer_pool = chunk_count + 1, chunk_count + 2
    lexical, stranger = chunk_count + 3, chunk_count + 4
    facts = [
        *(fact(n, f"filler{n}") for n in range(1, chunk_count + 1)),
        fact(older_pool, "older"),
        fact(newer_pool, "newer"),
        fact(lexical, "kettle"),
        fact(stranger, "cupboard"),
    ]
    vectors = VectorEvidence(
        grades, {UUID(int=older_pool), UUID(int=newer_pool)}, bounded_membership=True
    )
    ranked = rp.rank("kettle", facts, vectors=vectors, fold=False)
    expected = set(range(1, min(chunk_count, rp.LIST_DEPTH) + 1)) | {lexical}
    if chunk_count < rp.LIST_DEPTH:
        expected.add(newer_pool)
    assert set(order(ranked)) == expected
    assert sum(BODY_VECTORS in hit.lists for hit in ranked.hits) == rp.LIST_DEPTH


def test_a_fact_in_no_list_scores_zero_and_comes_newest_first() -> None:
    facts = [fact(1, "kettle"), fact(2, "other", age=50), fact(3, "else", age=40)]
    result = rp.rank("kettle", facts, relevant_only=False)
    assert order(result) == [1, 2, 3]
    assert [hit.units for hit in result.hits] == [1_000_000, 0, 0]
    assert result.hits[1].lists == ()


def test_hits_name_the_lists_they_hold_a_rank_in() -> None:
    vectors = VectorEvidence({UUID(int=1): 0.9}, frozenset())
    result = rp.rank(
        "kettle #7", [fact(1, "kettle #7")], intent="current", vectors=vectors
    )
    assert result.hits[0].lists == (IDENTIFIERS, BODY_WORDS, BODY_VECTORS)
    assert result.lists == (IDENTIFIERS, BODY_WORDS, BODY_VECTORS)
    assert result.hits[0].relevance_score == 1.0


# ---------------------------------------------------------------- set selection

NEAR = " ".join(f"word{n}" for n in range(20))


def test_a_near_duplicate_by_the_same_writer_folds_into_the_higher_hit() -> None:
    facts = [
        fact(1, NEAR + " kettle", writer=ALICE),
        fact(2, NEAR + " kettle extra", writer=ALICE),  # Jaccard 22/23
        fact(3, NEAR + " kettle extra", writer=BOB),
    ]
    result = rp.rank("kettle", facts)
    assert order(result) == [3, 2]
    assert result.folded == ((UUID(int=1), UUID(int=2)),)


def test_folding_needs_the_same_writer_and_a_jaccard_of_nine_tenths() -> None:
    base = " ".join(f"word{n}" for n in range(9))
    facts = [
        fact(3, base + " kettle", writer=ALICE),  # 10 tokens
        fact(2, base + " kettle more", writer=ALICE),  # 10/11 >= 0.9
        fact(1, base + " kettle more again", writer=ALICE),  # 10/12 < 0.9 of 3
    ]
    result = rp.rank("kettle", facts)
    assert result.folded == ((UUID(int=2), UUID(int=3)),)
    assert order(result) == [3, 1]
    unowned = rp.rank("kettle", [fact(1, "kettle", writer=None), fact(2, "kettle")])
    assert unowned.folded == ()


def test_a_negated_fact_never_folds_into_its_affirmation() -> None:
    # The content tokens are identical: "do" and "not" are stop words.
    facts = [
        fact(1, "Deploy the billing service on Fridays", writer=ALICE),
        fact(2, "Do not deploy the billing service on Fridays", writer=ALICE),
    ]
    result = rp.rank("billing service", facts)
    assert result.folded == ()
    assert sorted(order(result)) == [1, 2]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("kettle", "kettle never"),  # a negator that is a content token
        ("kettle", "kettle without"),
        ("kettle must", "kettle may"),  # modals are stop words
        ("kettle", "kettle no"),
        ("kettle", "kettle don't"),
        ("kettle can", "kettle can’t"),
    ],
)
def test_folding_needs_the_same_polarity_words(first: str, second: str) -> None:
    facts = [
        fact(1, f"{NEAR} {first}", writer=ALICE),
        fact(2, f"{NEAR} {second}", writer=ALICE),
    ]
    result = rp.rank("kettle", facts)
    assert result.folded == ()
    assert sorted(order(result)) == [1, 2]


def test_the_same_polarity_written_differently_still_folds() -> None:
    facts = [
        fact(1, f"{NEAR} kettle cannot", writer=ALICE),
        fact(2, f"{NEAR} kettle can not", writer=ALICE),
    ]
    result = rp.rank("kettle", facts)
    assert result.folded == ((UUID(int=1), UUID(int=2)),)


def test_the_fourth_hit_of_a_subject_moves_after_the_first_ten() -> None:
    facts = [
        fact(n, f"kettle note{n}", subject=" The  Kettle " if n > 10 else None)
        for n in range(1, 15)
    ]
    result = rp.rank("kettle", facts)
    assert result.subject_capped == (UUID(int=11),)
    assert order(result) == [14, 13, 12, 10, 9, 8, 7, 6, 5, 4, 11, 3, 2, 1]
    # Moved up the list it would outscore position ten; it shows no more.
    assert result.hits[10].units == result.hits[9].units < result.hits[10].fused


def test_nothing_eligible_disappears_when_the_cap_moves() -> None:
    facts = [
        fact(n, f"kettle note{n}", subject="kettle" if n > 6 else None)
        for n in range(1, 13)
    ]
    result = rp.rank("kettle", facts)
    # Fewer than ten others: the moved facts follow the last of them.
    assert order(result) == [12, 11, 10, 6, 5, 4, 3, 2, 1, 9, 8, 7]


def test_absent_subjects_are_never_capped() -> None:
    facts = [fact(n, f"kettle note{n}") for n in range(1, 13)]
    assert rp.rank("kettle", facts).subject_capped == ()


def test_the_subject_cap_can_drop_instead(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rp, "SUBJECT_CAP_DROPS", True)
    facts = [
        fact(n, f"kettle note{n}", subject="kettle" if n > 6 else None)
        for n in range(1, 13)
    ]
    result = rp.rank("kettle", facts)
    assert result.subject_capped == (UUID(int=9), UUID(int=8), UUID(int=7))
    assert order(result) == [12, 11, 10, 6, 5, 4, 3, 2, 1]


def test_history_places_predecessors_after_the_first_three_hits() -> None:
    facts = [fact(n, f"kettle note{n}") for n in range(1, 6)]
    old = {
        UUID(int=5): (
            Predecessor(UUID(int=50), T0),
            Predecessor(UUID(int=51), T0 + timedelta(days=1)),
        ),
        UUID(int=4): (Predecessor(UUID(int=50), T0),),
        UUID(int=2): (Predecessor(UUID(int=20), T0),),
    }
    result = rp.rank("previous kettle", facts, predecessors=old)
    assert result.intent == "history"
    assert order(result) == [5, 51, 50, 4, 3, 2, 1]
    assert [hit.superseded_by for hit in result.hits[1:3]] == [UUID(int=5)] * 2
    # A predecessor shows its successor's displayed score.
    assert result.hits[1].units == result.hits[2].units == result.hits[0].units
    assert result.hits[1].fused == 0
    current = rp.rank("kettle", facts, predecessors=old)
    assert order(current) == [5, 4, 3, 2, 1]


# ---------------------------------------------------------------- policy


def test_policy_strings_are_the_fused_family_and_enumerated() -> None:
    known = rp.fused_policies() | rp.fused_policies(relevant_only=False)
    cases = [
        rp.rank("kettle", [fact(1, "kettle")]),
        rp.rank("kettle", [fact(1, "kettle")], degraded=True),
        rp.rank("kettle #7", [fact(1, "kettle")], vectors=NO_VECTORS),
        rp.rank("kettle", [fact(1, "kettle")], relevant_only=False),
    ]
    for case in cases:
        assert case.policy.startswith("fused/v1: ")
        assert case.policy in known
    assert cases[1].policy.endswith("; semantic-unavailable")
    assert cases[2].policy == (
        "fused/v1: identifiers, body words (BM25 k1 1.2 b 0.75, scope statistics), "
        "body vectors (grade rank, depth 256); RRF k 60; identifier tier first, "
        "in the upper half of scores; ties newest then id; relevant_only: word, "
        "identifier or semantic-member match"
    )
    assert max(len(p.encode()) for p in known) < 400


def test_degraded_with_vectors_is_refused() -> None:
    with pytest.raises(ValueError, match="invalid_rank_input"):
        rp.rank("kettle", [], vectors=NO_VECTORS, degraded=True)


@pytest.mark.parametrize(
    "candidates",
    [
        [fact(1, "a"), fact(1, "b")],
        [Candidate(UUID(int=1), "a", datetime(2026, 1, 1), None)],
    ],
)
def test_bad_candidates_are_refused(candidates: list[Candidate]) -> None:
    with pytest.raises(ValueError):
        rp.rank("a", candidates)


def test_a_bad_grade_is_refused() -> None:
    with pytest.raises(ValueError, match="invalid_grade"):
        rp.rank(
            "a", [fact(1, "a")], vectors=VectorEvidence({UUID(int=1): 1.5}, frozenset())
        )


# ---------------------------------------------------------------- properties

_WORDS = ("kettle", "spout", "PR 12", "v3.4.1", "a1b2c3d", "2026-03-07", "tern-pg")
_bodies = st.lists(st.sampled_from(_WORDS), max_size=4).map(" ".join)
_facts = st.lists(
    st.tuples(
        _bodies,
        st.integers(0, 3),
        st.sampled_from((None, ALICE, BOB)),
        st.sampled_from((None, "kettle", "spout")),
        st.sampled_from((None, 0.7, 0.8, 0.8000001)),
        st.booleans(),
    ),
    max_size=14,
)
_queries = st.lists(st.sampled_from(_WORDS + ("previous",)), min_size=1, max_size=3)


def _build(
    rows: list[tuple[str, int, UUID | None, str | None, float | None, bool]],
) -> tuple[list[Candidate], VectorEvidence]:
    facts = [
        fact(n, body, age=age, writer=writer, subject=subject)
        for n, (body, age, writer, subject, _, _) in enumerate(rows, 1)
    ]
    grades = {UUID(int=n): g for n, row in enumerate(rows, 1) if (g := row[4])}
    members = frozenset(UUID(int=n) for n, row in enumerate(rows, 1) if row[5])
    return facts, VectorEvidence(grades, members)


def _bare(candidate: Candidate) -> Candidate:
    return Candidate(
        candidate.fact_id,
        candidate.body,
        candidate.recorded_at,
        None,
        candidate.subject,
        candidate.identifiers,
    )


@settings(max_examples=150, deadline=None)
@given(_facts, _queries, st.booleans(), st.booleans(), st.integers(0, 3))
def test_lazy_writers_equal_eager_writers(
    rows: list[tuple[str, int, UUID | None, str | None, float | None, bool]],
    words: list[str],
    with_vectors: bool,
    relevant_only: bool,
    copies: int,
) -> None:
    facts, vectors = _build(rows)
    # Copies widen the set past SELECTION_DEPTH now and then.
    facts += [
        fact(100 + 20 * k + n, c.body, writer=c.writer, subject=c.subject)
        for k in range(copies)
        for n, c in enumerate(facts[:20])
    ]
    query = " ".join(words)
    given_writers = {c.fact_id: c.writer for c in facts if c.writer is not None}
    calls: list[list[UUID]] = []

    def lookup(asked: Sequence[UUID]) -> dict[UUID, UUID]:
        calls.append(list(asked))
        return {i: given_writers[i] for i in asked if i in given_writers}

    evidence = vectors if with_vectors else None
    eager = rp.rank(query, facts, vectors=evidence, relevant_only=relevant_only)
    lazy = rp.rank(
        query,
        [_bare(c) for c in facts],
        vectors=evidence,
        relevant_only=relevant_only,
        writers=lookup,
    )
    assert repr(eager) == repr(lazy)
    assert len(calls) <= 1
    known = {c.fact_id for c in facts}
    for asked in calls:
        assert 0 < len(asked) <= rp.SELECTION_DEPTH
        assert len(set(asked)) == len(asked) and set(asked) <= known


def test_writers_is_called_once_with_at_most_the_selection_depth() -> None:
    facts = [fact(n, NEAR) for n in range(1, 201)]
    calls: list[list[UUID]] = []

    def lookup(asked: Sequence[UUID]) -> dict[UUID, UUID]:
        calls.append(list(asked))
        return dict.fromkeys(asked, ALICE)

    result = rp.rank("word1", facts, writers=lookup)
    ((asked,),) = [calls]
    assert asked == [hit.fact_id for hit in result.hits[:1]] + [
        f for f, _ in result.folded
    ]
    assert len(asked) == rp.SELECTION_DEPTH
    assert set(asked) <= {c.fact_id for c in facts}
    assert len(result.folded) == rp.SELECTION_DEPTH - 1


def test_a_writer_on_the_candidate_wins_over_the_callback() -> None:
    facts = [fact(1, NEAR, writer=ALICE), fact(2, NEAR), fact(3, NEAR, writer=BOB)]
    calls: list[list[UUID]] = []

    def lookup(asked: Sequence[UUID]) -> dict[UUID, UUID]:
        calls.append(list(asked))
        # Claims BOB for every fact; only fact 2 is asked, so only it counts,
        # and an id it was not asked for is ignored.
        return {**dict.fromkeys(asked, BOB), UUID(int=1): BOB}

    result = rp.rank("word1", facts, writers=lookup)
    assert calls == [[UUID(int=2)]]
    # 3 (BOB, newest) is kept; 2 (BOB by the callback) folds into it; 1 stays ALICE's.
    assert order(result) == [3, 1]
    assert result.folded == ((UUID(int=2), UUID(int=3)),)


def test_without_folding_nothing_folds_and_writers_is_never_called() -> None:
    def lookup(asked: Sequence[UUID]) -> dict[UUID, UUID]:
        raise AssertionError("writers called with folding off")

    facts = [fact(n, NEAR, writer=ALICE if n % 2 else None) for n in range(1, 6)]
    result = rp.rank("word1", facts, writers=lookup, fold=False)
    assert result.folded == ()
    assert order(result) == [5, 4, 3, 2, 1]


def test_an_invalid_writer_answer_or_fold_flag_is_refused() -> None:
    facts = [fact(1, NEAR), fact(2, NEAR)]

    def wrong(asked: Sequence[UUID]) -> Mapping[UUID, UUID]:
        return cast(Mapping[UUID, UUID], dict.fromkeys(asked, "x"))

    with pytest.raises(ValueError, match="invalid_writer"):
        rp.rank("word1", facts, writers=wrong)
    with pytest.raises(ValueError, match="invalid_rank_input"):
        rp.rank("word1", facts, fold=cast(bool, 1))


@settings(max_examples=150, deadline=None)
@given(_facts, _queries, st.booleans(), st.booleans(), st.randoms())
def test_permuting_the_input_never_changes_the_output(
    rows: list[tuple[str, int, UUID | None, str | None, float | None, bool]],
    words: list[str],
    with_vectors: bool,
    relevant_only: bool,
    rng: random.Random,
) -> None:
    facts, vectors = _build(rows)
    query = " ".join(words)
    shuffled = list(facts)
    rng.shuffle(shuffled)
    grades = list(vectors.grades.items())
    rng.shuffle(grades)
    first = rp.rank(
        query,
        facts,
        vectors=vectors if with_vectors else None,
        relevant_only=relevant_only,
    )
    second = rp.rank(
        query,
        shuffled,
        vectors=VectorEvidence(dict(grades), vectors.members) if with_vectors else None,
        relevant_only=relevant_only,
    )
    assert repr(first) == repr(second)
    assert len({hit.fact_id for hit in first.hits}) == len(first.hits)


@settings(max_examples=150, deadline=None)
@given(_facts, _queries, st.booleans())
def test_a_fact_in_no_list_changes_nothing_on_the_count_order(
    rows: list[tuple[str, int, UUID | None, str | None, float | None, bool]],
    words: list[str],
    in_scope_writer: bool,
) -> None:
    facts, _ = _build(rows)
    query = " ".join(words)
    stranger = fact(1000, "unrelated meadow", writer=ALICE if in_scope_writer else None)
    before = rp.rank(query, facts)
    after = rp.rank(query, [*facts, stranger])
    assert repr(before) == repr(after)


@settings(max_examples=150, deadline=None)
@given(_facts, _queries)
def test_a_fact_in_no_list_keeps_every_list_membership_under_bm25(
    rows: list[tuple[str, int, UUID | None, str | None, float | None, bool]],
    words: list[str],
) -> None:
    facts, vectors = _build(rows)
    query = " ".join(words)
    before = rp.rank(query, facts, vectors=vectors)
    after = rp.rank(query, [*facts, fact(1000, "unrelated meadow")], vectors=vectors)
    assert {(h.fact_id, h.lists) for h in before.hits} == {
        (h.fact_id, h.lists) for h in after.hits
    }


def test_under_bm25_a_fact_in_no_list_can_reorder_the_others() -> None:
    """By design N and the average length move every term."""
    facts = [
        fact(1, "alpha " + " ".join(f"pad{n}" for n in range(7))),
        fact(2, "beta"),
        fact(3, "beta zzz", age=0),
    ]
    stranger = fact(99, "gamma " + " ".join(f"x{n}" for n in range(30)))
    before = rp.rank("alpha beta", facts, vectors=NO_VECTORS)
    after = rp.rank("alpha beta", [*facts, stranger], vectors=NO_VECTORS)
    assert order(before)[:2] == [2, 1]
    assert order(after)[:2] == [1, 2]


# ---------------------------------------------------------------- security


def _scene() -> tuple[list[Candidate], list[Candidate], VectorEvidence]:
    visible = [
        fact(1, "rare kettle token", writer=ALICE),
        fact(2, "rare spout token", writer=BOB),
        fact(3, "PR 12 kettle", subject="kettle"),
    ]
    hidden = [
        fact(100 + n, "spout spout spout PR 12 kettle", writer=ALICE, subject="kettle")
        for n in range(20)
    ]
    vectors = VectorEvidence({UUID(int=1): 0.81, UUID(int=2): 0.8}, frozenset())
    return visible, hidden, vectors


def test_a_result_depends_only_on_the_facts_passed_in() -> None:
    visible, hidden, vectors = _scene()
    cache = OrderedDict(lexical._body_cache)
    first = repr(rp.rank("kettle spout PR 12", visible, vectors=vectors))
    hidden_grades = {**vectors.grades, **{h.fact_id: 0.99 for h in hidden}}
    widened = rp.rank(
        "kettle spout PR 12",
        [*visible, *hidden],
        vectors=VectorEvidence(hidden_grades, frozenset(hidden_grades)),
    )
    assert order(widened) != order(
        rp.rank("kettle spout PR 12", visible, vectors=vectors)
    )
    again = repr(rp.rank("kettle spout PR 12", visible, vectors=vectors))
    # Hidden grades passed with the evidence but not as candidates move nothing.
    evidence_only = repr(
        rp.rank(
            "kettle spout PR 12",
            visible,
            vectors=VectorEvidence(hidden_grades, frozenset(hidden_grades)),
        )
    )
    assert first == again == evidence_only
    assert lexical._body_cache == cache  # the pipeline reads no shared cache


def test_the_only_module_state_is_the_profile_cache() -> None:
    mutable = {
        name
        for name, value in vars(rp).items()
        if not name.startswith("__")
        and (
            isinstance(value, (dict, list, set, bytearray))
            or hasattr(value, "cache_info")
        )
    }
    assert mutable == {"_profile_cache"}
    # Its fields are what one body determines; none is a population figure.
    assert rp.BodyProfile.__slots__ == ("counts", "length", "words", "keys")


def test_a_cached_profile_cannot_be_mutated() -> None:
    facts = [fact(1, "kettle kettle spout"), fact(2, "kettle"), fact(3, "spout")]
    before = rp.rank("kettle spout", facts, vectors=NO_VECTORS)
    cached = rp.profile("kettle kettle spout")
    with pytest.raises(TypeError):
        cached.counts["kettl"] = 0  # type: ignore[index]
    with pytest.raises(AttributeError):
        cached.counts.clear()  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        cached.words.add("x")  # type: ignore[attr-defined]
    assert rp.profile("kettle kettle spout") is cached
    assert rp.rank("kettle spout", facts, vectors=NO_VECTORS) == before


def test_every_cached_profile_is_what_its_text_alone_gives() -> None:
    visible, hidden, vectors = _scene()
    rp.rank("kettle spout PR 12", [*visible, *hidden], vectors=vectors)
    assert rp._profile_cache
    for (_, body), (cached, _) in rp._profile_cache.items():
        assert cached == rp._build_profile(body)


@given(st.text(alphabet="ab .-_/:@#0123456789fPR", max_size=60))
def test_a_cache_hit_equals_a_miss(body: str) -> None:
    rp._reset_profile_cache()
    cold = rp.profile(body)
    warm = rp.profile(body)
    assert cold == warm == rp._build_profile(body)
    assert warm.tokens == lexical.tokens(body)
    assert warm.words == lexical.words(body)
    assert warm.keys == rp.identifiers(body, body=True)
    assert warm.length == sum(lexical.counts(body).values())


def test_the_profile_cache_is_bounded_and_evicts_the_oldest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rp, "_PROFILE_CACHE_MAX_BYTES", 6_000)
    for n in range(40):
        rp.profile(f"kettle spout number{n}")
    assert rp._profile_cache_bytes <= 6_000
    assert (rp.SHARED_CACHE_NAMESPACE, "kettle spout number0") not in rp._profile_cache
    assert (rp.SHARED_CACHE_NAMESPACE, "kettle spout number39") in rp._profile_cache
    assert rp._profile_cache_bytes == sum(c for _, c in rp._profile_cache.values())


def test_a_profile_cached_under_one_namespace_is_no_hit_under_another() -> None:
    first = rp.profile("kettle spout", "realm-a")
    assert list(rp._profile_cache) == [("realm-a", "kettle spout")]
    second = rp.profile("kettle spout", "realm-b")
    assert second is not first and second == first
    assert rp.profile("kettle spout", "realm-a") is first
    assert set(rp._profile_cache) == {
        ("realm-a", "kettle spout"),
        ("realm-b", "kettle spout"),
    }


def test_the_cache_namespace_never_changes_a_result() -> None:
    visible, hidden, vectors = _scene()
    facts = [*visible, *hidden]
    shared = rp.rank("kettle spout PR 12", facts, vectors=vectors)
    for namespace in ("realm-a", "realm-b", "realm-a"):
        assert (
            rp.rank(
                "kettle spout PR 12", facts, vectors=vectors, cache_namespace=namespace
            )
            == shared
        )
    assert {key[0] for key in rp._profile_cache} == {
        rp.SHARED_CACHE_NAMESPACE,
        "realm-a",
        "realm-b",
    }


class _CountingCounts(Mapping[str, int]):
    """A body's counts that count every probe the ranking makes of them."""

    probes = 0

    def __init__(self, counts: Mapping[str, int]) -> None:
        self._counts = dict(counts)

    def __getitem__(self, key: str) -> int:
        _CountingCounts.probes += 1
        return self._counts[key]

    def __contains__(self, key: object) -> bool:
        _CountingCounts.probes += 1
        return key in self._counts

    def __iter__(self) -> Iterator[str]:
        _CountingCounts.probes += len(self._counts)
        return iter(self._counts)

    def __len__(self) -> int:
        return len(self._counts)


def _distinct_words(count: int) -> list[str]:
    letters = "bcfhjkmpqvwxz"
    words: list[str] = []
    for n in range(count):
        word = ""
        for _ in range(4):
            n, digit = divmod(n, len(letters))
            word += letters[digit]
        words.append("k" + word + "k")
    return words


def test_ranking_work_grows_with_matches_not_candidates_times_query_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    words = _distinct_words(1400)
    query = " ".join(words)
    while len(query.encode()) > 8192:
        words.pop()
        query = " ".join(words)
    cues = lexical.tokens(query)
    assert len(cues) > 1000
    facts = [fact(n, f"{words[n % len(words)]} kettle spout{n}") for n in range(2000)]
    built = rp._build_profile

    def counting(
        body: str, namespace: str = rp.SHARED_CACHE_NAMESPACE
    ) -> rp.BodyProfile:
        found = built(body)
        return rp.BodyProfile(
            _CountingCounts(found.counts), found.length, found.words, found.keys
        )

    monkeypatch.setattr(rp, "profile", counting)
    for vectors in (None, NO_VECTORS):
        _CountingCounts.probes = 0
        started = time.perf_counter()
        result = rp.rank(query, facts, vectors=vectors)
        elapsed = time.perf_counter() - started
        assert len(result.hits) == 2000
        # Three tokens a body: probing every cue in every body would be
        # 2,000 times over 1,000 probes.
        assert _CountingCounts.probes <= 2000 * 3 * 3
        assert elapsed < 5.0


class _CountingWords(frozenset[str]):
    """A body's raw words that count every probe the ranking makes."""

    def __contains__(self, key: object) -> bool:
        _CountingCounts.probes += 1
        return super().__contains__(key)

    def __iter__(self) -> Iterator[str]:
        _CountingCounts.probes += len(self)
        return super().__iter__()


def test_ranking_work_with_one_query_token_does_not_grow_with_body_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The reverse of the case above: one query token, and long bodies that
    # mostly do not hold it. Probing each body's own tokens would cost about
    # 500 probes a body.
    words = _distinct_words(500)
    facts = [
        fact(n, " ".join(words) + (" kettle" if n % 10 == 0 else ""))
        for n in range(200)
    ]
    built = rp._build_profile

    def counting(
        body: str, namespace: str = rp.SHARED_CACHE_NAMESPACE
    ) -> rp.BodyProfile:
        found = built(body)
        return rp.BodyProfile(
            _CountingCounts(found.counts),
            found.length,
            _CountingWords(found.words),
            found.keys,
        )

    monkeypatch.setattr(rp, "profile", counting)
    for vectors in (None, NO_VECTORS):
        _CountingCounts.probes = 0
        result = rp.rank("kettle", facts, vectors=vectors)
        assert len(result.hits) == 20
        assert _CountingCounts.probes <= 3 * len(facts)


def test_bodies_too_long_to_cache_are_not_all_held_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every body is longer than the cache admits, so each profile lives only
    # as long as ranking holds it. Folding may hold those of the first
    # SELECTION_DEPTH facts it compares; none other may outlive its turn.
    live = peak = 0

    class Tracked(dict[str, int]):
        def __init__(self, counts: Mapping[str, int]) -> None:
            nonlocal live, peak
            super().__init__(counts)
            live += 1
            peak = max(peak, live)

        def __del__(self) -> None:
            nonlocal live
            live -= 1

    built = rp._build_profile

    def tracking(body: str) -> rp.BodyProfile:
        found = built(body)
        return rp.BodyProfile(
            Tracked(found.counts), found.length, found.words, found.keys
        )

    filler = " ".join(_distinct_words(700))
    assert len(filler) > rp._PROFILE_CACHE_MAX_LENGTH
    facts = [
        fact(n, f"kettle spout{n} {filler}", writer=ALICE if n % 2 else BOB)
        for n in range(300)
    ]
    monkeypatch.setattr(rp, "_build_profile", tracking)
    for vectors in (None, NO_VECTORS):
        live = peak = 0
        result = rp.rank("kettle", facts, vectors=vectors)
        assert len(result.hits) + len(result.folded) == len(facts)
        assert not rp._profile_cache
        assert 0 < peak <= rp.SELECTION_DEPTH + 1
        assert live == 0


def test_dense_matches_do_not_copy_term_frequencies_per_candidate() -> None:
    # 2,000 candidates share one warm, cacheable body holding all 500 query
    # tokens: a million matching pairs. A copy of each body's counts of the
    # query tokens peaked at about 33 MiB on both paths; the count order
    # needs only how many tokens a body holds, and BM25 the postings with
    # the counts alongside.
    body = " ".join(_distinct_words(500))
    assert len(body) <= rp._PROFILE_CACHE_MAX_LENGTH
    assert len(lexical.tokens(body)) == 500
    facts = [fact(n, body) for n in range(2000)]
    for vectors, bound in ((None, 4), (NO_VECTORS, 24)):
        rp.rank(body, facts, vectors=vectors)
        tracemalloc.start()
        try:
            result = rp.rank(body, facts, vectors=vectors)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert len(result.hits) == 2000
        assert peak < bound * 1024 * 1024


def test_long_bodies_and_str_subclasses_are_not_cached() -> None:
    class Text(str):
        pass

    rp.profile("x" * (rp._PROFILE_CACHE_MAX_LENGTH + 1))
    rp.profile(Text("kettle"))
    assert not rp._profile_cache


_intents = st.sampled_from((None, "current", "history", "lookup"))


@settings(max_examples=200, deadline=None)
@given(_facts, _queries, _intents, st.booleans(), st.booleans(), st.data())
def test_displayed_scores_never_rise_down_the_list(
    rows: list[tuple[str, int, UUID | None, str | None, float | None, bool]],
    words: list[str],
    intent: str | None,
    with_vectors: bool,
    relevant_only: bool,
    data: st.DataObject,
) -> None:
    facts, vectors = _build(rows)
    successors = (
        data.draw(st.lists(st.sampled_from(facts), max_size=3)) if facts else []
    )
    old = {
        f.fact_id: (Predecessor(UUID(int=500 + n), T0), Predecessor(UUID(int=600), T0))
        for n, f in enumerate(successors)
    }
    result = rp.rank(
        " ".join(words),
        facts,
        intent=intent,
        vectors=vectors if with_vectors else None,
        relevant_only=relevant_only,
        predecessors=old,
    )
    shown = [hit.units for hit in result.hits]
    assert shown == sorted(shown, reverse=True)
    assert all(0 <= units <= rp.UNIT_SCALE for units in shown)
    assert len({hit.fact_id for hit in result.hits}) == len(result.hits)
    if not relevant_only:
        # Nothing eligible disappears: every fact is a hit or folded into one.
        folded = {left for left, _ in result.folded}
        returned = {h.fact_id for h in result.hits if h.superseded_by is None}
        assert returned | folded == {f.fact_id for f in facts}
        assert not returned & folded


_FRESH = """
import sys
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID
from cairn.authority import recall_pipeline as rp
facts = [
    rp.Candidate(UUID(int=n), body, datetime(2026, 1, 1, tzinfo=UTC)
                 + timedelta(seconds=n % 3), None)
    for n, body in enumerate(
        ["rare kettle token", "rare spout token", "PR 12 kettle", "spout v3.4.1"], 1
    )
]
vectors = rp.VectorEvidence({UUID(int=1): 0.81, UUID(int=2): 0.8}, frozenset())
sys.stdout.write(repr(rp.rank("kettle spout PR 12 v3.4.1", facts, vectors=vectors)))
"""


def test_the_same_input_gives_the_same_bytes_under_any_hash_seed() -> None:
    outputs = set()
    for seed in ("0", "1", "4242"):
        environment = dict(os.environ, PYTHONHASHSEED=seed)
        outputs.add(
            subprocess.run(
                [sys.executable, "-c", _FRESH],
                capture_output=True,
                check=True,
                env=environment,
            ).stdout
        )
    assert len(outputs) == 1
    assert b"fused/v1" in outputs.pop()


# One body that holds the words of five queries, written last, against five
# short facts that each answer one of them (v2.0.1 finding: on a live
# PostgreSQL instance one such fact ranked first for all five recalls).
_STUFFED_ANSWERS = {
    "The nightly backup runs at a set time.": (
        "The nightly backup starts at 02:00 on the NAS."
    ),
    "INV-3317": "INV-3317 was paid by bank transfer on 3 December.",
    "The office printer is on a floor.": (
        "The office printer sits on the second floor by the kitchen."
    ),
    "The VPN gateway address is set.": "The VPN gateway is vpn.example.ch on port 443.",
    "The team lunch day is fixed.": "Team lunch is every Thursday at the Bistro.",
}
_STUFFED = (
    "Nightly backup runs at a set time; INV-3317; office printer on a floor; "
    "VPN gateway address set; team lunch day fixed."
)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Known weakness (v2.0.2 investigation): without vectors the body-word "
        "list counts shared content tokens with no length term and breaks ties "
        "to the newest fact; with BM25 a body holding more of the query's "
        "tokens still outscores a short answer; and in a lookup the identifier "
        "list ties on shared keys and falls to the newest fact. No change "
        "measured so far fixes this without lowering the everyday-v2 top hit."
    ),
)
@pytest.mark.parametrize("semantic", [False, True], ids=["count", "bm25"])
def test_a_keyword_stuffed_fact_does_not_outrank_each_short_answer(
    semantic: bool,
) -> None:
    facts = [fact(n, body) for n, body in enumerate(_STUFFED_ANSWERS.values(), 1)]
    facts.append(fact(99, _STUFFED))
    vectors = VectorEvidence({}, frozenset()) if semantic else None
    first: dict[str, int] = {}
    for query in _STUFFED_ANSWERS:
        result = rp.rank(query, facts, vectors=vectors, fold=False)
        # Eligible, not excluded: the stuffed fact does match every query.
        assert 99 in order(result)
        first[query] = order(result)[0]
        assert result.intent == ("lookup" if query == "INV-3317" else "current")
    assert first == {query: n for n, query in enumerate(_STUFFED_ANSWERS, 1)}
