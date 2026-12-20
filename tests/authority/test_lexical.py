"""The content-token and raw-word rules behind lexical recall."""

import re
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from sys import getsizeof
from threading import Barrier
from unittest.mock import patch

import pytest

from cairn.authority import lexical
from cairn.authority.lexical import STOP_WORDS, tokens


@pytest.fixture(autouse=True)
def _empty_body_cache() -> Iterator[None]:
    lexical._reset_body_cache()
    yield
    lexical._reset_body_cache()


@pytest.fixture(params=["cold", "warm", "evicted"])
def overlap(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str, str], int]:
    monkeypatch.setattr(lexical, "_BODY_CACHE_MAX_BYTES", 4_800)

    def run(body: str, query: str) -> int:
        lexical._reset_body_cache()
        if request.param != "cold":
            lexical.overlap(body, query)
            assert body in lexical._body_cache
        if request.param == "evicted":
            lexical.overlap("." * 4096, "filler")
            assert body not in lexical._body_cache
        return lexical.overlap(body, query)

    return run


def test_common_words_are_not_tokens() -> None:
    assert tokens("Who is in charge of the kiln?") == {"charg", "kiln"}
    assert tokens(" ".join(sorted(STOP_WORDS))) == frozenset()


def test_a_question_sharing_only_common_words_matches_nothing(
    overlap: Callable[[str, str], int],
) -> None:
    assert (
        overlap("The quince is in the larder.", "Who is in charge of Kiln Three?") == 0
    )


@pytest.mark.parametrize(
    ("query", "body"),
    [
        ("probes", "the probe address"),
        ("digests", "one digest"),
        ("vendor", "the repository vendors the chart"),
        ("changed", "the change"),
        ("released", "the release went out"),
        ("policies", "the policy"),
        ("addresses", "the address"),
    ],
)
def test_plural_and_tense_endings_fold(
    query: str, body: str, overlap: Callable[[str, str], int]
) -> None:
    assert overlap(body, query) == 1


@pytest.mark.parametrize("word", ["class", "bus", "gas", "its2", "2026", "v2"])
def test_short_double_s_and_non_alphabetic_words_stay(word: str) -> None:
    assert tokens(word) == {word}


def test_a_version_is_one_token_and_its_digits_match_nothing(
    overlap: Callable[[str, str], int],
) -> None:
    assert tokens("chart 0.5.9") == {"chart", "0.5.9"}
    assert overlap("chart 0.5.9 released", "chart 0.5.9") == 2
    assert overlap("chart 1.5.0 released", "chart 0.5.9") == 1


def test_a_date_is_one_token(overlap: Callable[[str, str], int]) -> None:
    assert tokens("26.11.2026") == {"26.11.2026"}
    assert overlap("noted on 25.11.2026", "what happened on 26.11.2026") == 0


def test_a_compound_name_matches_whole_and_by_its_words(
    overlap: Callable[[str, str], int],
) -> None:
    assert tokens("nginx-exporter") == {"nginx-exporter", "nginx", "exporter"}
    assert overlap("rename the nginx-exporter", "which exporters exist") == 1
    assert overlap("rename the nginx-exporter", "nginx-exporter") == 3
    assert tokens("scripts/vendor_chart.sh") >= {
        "scripts/vendor_chart.sh",
        "vendor",
        "chart",
    }


def test_a_number_standing_alone_is_a_token(
    overlap: Callable[[str, str], int],
) -> None:
    assert overlap("61 objects against 42", "61 objects") == 2


def test_matching_ignores_case_and_repetition(
    overlap: Callable[[str, str], int],
) -> None:
    assert overlap("Probe probe PROBE", "probe") == 1
    assert overlap("Straße", "STRASSE") == 1


def test_the_same_rule_applies_to_both_sides(
    overlap: Callable[[str, str], int],
) -> None:
    assert overlap("who owns the exporter", "the exporters' owner") == 1
    assert overlap("the exporters' owner", "who owns the exporter") == 1


def test_empty_and_punctuation_only_text_has_no_tokens() -> None:
    assert tokens("") == frozenset()
    assert tokens("?! -- ...") == frozenset()


@pytest.mark.parametrize(
    "text",
    [
        "a" * 65536,
        "1" * 65536,
        "中" * 21845,
        "a." * 32768,
        "a-" * 32767 + "a",
        "_" * 65536,
        "word " * 13000,
    ],
)
def test_the_largest_body_is_tokenised_in_linear_time(text: str) -> None:
    """An unbroken 64 KiB run once took a minute and stalled every request."""
    started = time.perf_counter()
    tokens(text)
    assert time.perf_counter() - started < 1.0


def test_an_underscore_separates_and_is_never_a_token(
    overlap: Callable[[str, str], int],
) -> None:
    assert tokens("___") == frozenset()
    assert overlap("42_", "42") == overlap("42__", "42") == 1
    assert tokens("__init__") == {"init"}
    assert tokens("vendor_chart") == {"vendor_chart", "vendor", "chart"}


def test_a_compound_part_without_a_letter_is_not_a_token(
    overlap: Callable[[str, str], int],
) -> None:
    assert tokens("0.¼.9") == {"0.¼.9"}
    assert overlap("release 1.¼.0", "release 0.¼.9") == 1
    assert tokens("v2.x") == {"v2.x", "v2", "x"}


def test_a_doubled_consonant_is_not_undone(overlap: Callable[[str, str], int]) -> None:
    assert overlap("the job is running", "run") == 0


def test_a_long_unbroken_run_is_one_token() -> None:
    assert tokens("a" * 65536) == {"a" * 65536}
    assert tokens("ab" * 4 + "." + "1" * 9) == {"abababab.111111111", "abababab"}


def test_a_query_without_content_tokens_matches_nothing() -> None:
    with patch.object(lexical, "tokens", wraps=tokens) as spy:
        assert lexical.overlap("the quince is in the larder", "") == 0
        assert lexical.overlap("the quince is in the larder", "is it in the?") == 0
        assert lexical.overlap("the quince is in the larder", " !!! ") == 0
    spy.assert_not_called()
    assert not lexical._body_cache


def test_body_cache_evicts_the_least_recently_used_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second, third = "probe x", "probe y", "probe z"
    assert lexical.overlap(first, "probe") == 1
    budget = 2 * lexical._body_cache_bytes
    monkeypatch.setattr(lexical, "_BODY_CACHE_MAX_BYTES", budget)

    assert lexical.overlap(second, "probe") == 1
    assert lexical.overlap(first, "probe") == 1
    assert lexical.overlap(third, "probe") == 1
    assert list(lexical._body_cache) == [first, third]
    assert lexical._body_cache_bytes == budget


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(" ".join(f"id{i:03}" for i in range(600)), id="identifiers"),
        pytest.param(" ".join(chr(0x4E00 + i) for i in range(2048)), id="cjk"),
    ],
)
def test_body_cache_charges_for_the_token_set_and_its_strings(body: str) -> None:
    assert lexical.overlap(body, body.split(maxsplit=1)[0]) == 1
    found = tokens(body)
    _, charge = lexical._body_cache[body]
    assert charge == (
        256 + getsizeof(body) + getsizeof(found) + sum(map(getsizeof, found))
    )


@pytest.mark.parametrize("operation", ["__setitem__", "popitem", "move_to_end"])
def test_body_cache_recovers_from_interrupted_mutation(
    operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FaultyCache(OrderedDict[str, tuple[frozenset[str], int]]):
        pass

    cache = FaultyCache()
    monkeypatch.setattr(lexical, "_body_cache", cache)
    first, second, third = "probe x", "probe y", "probe z"
    assert lexical.overlap(first, "x") == 1
    assert lexical.overlap(second, "x") == 0
    monkeypatch.setattr(lexical, "_BODY_CACHE_MAX_BYTES", lexical._body_cache_bytes)
    mutate = getattr(FaultyCache, operation)

    def fail_after_mutation(*args: object, **kwargs: object) -> None:
        mutate(*args, **kwargs)
        raise MemoryError(operation)

    with monkeypatch.context() as fault:
        fault.setattr(FaultyCache, operation, fail_after_mutation)
        with pytest.raises(MemoryError, match=operation):
            lexical.overlap(first if operation == "move_to_end" else third, "x")

    assert not cache
    assert lexical._body_cache_bytes == 0
    assert lexical.overlap(second, "x") == 0
    assert lexical.overlap(first, "x") == 1
    assert lexical.overlap(third, "x") == 0
    assert list(cache) == [first, third]
    assert lexical._body_cache_bytes == sum(size for _, size in cache.values())


def test_body_cache_thrashes_on_repeating_scans_that_exceed_its_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_scope, second_scope = ("probe x", "probe y"), ("probe z", "probe w")
    scan = first_scope + second_scope
    lexical.overlap(scan[0], "probe")
    entry_size = lexical._body_cache_bytes

    for capacity, expected_misses in [(2, 2 * len(scan)), (4, 0)]:
        lexical._reset_body_cache()
        monkeypatch.setattr(lexical, "_BODY_CACHE_MAX_BYTES", capacity * entry_size)
        for body in scan:
            assert lexical.overlap(body, "probe") == 1
        with patch.object(lexical, "tokens", wraps=tokens) as spy:
            for body in scan * 2:
                assert lexical.overlap(body, "probe") == 1
        assert spy.call_count == expected_misses


@pytest.mark.parametrize("length", [4096, 4097, 65536])
def test_body_cache_admission_limit(length: int) -> None:
    body = "probe " + "x" * (length - len("probe "))
    with patch.object(lexical, "tokens", wraps=tokens) as spy:
        assert lexical.overlap(body, "probe") == 1
        assert lexical.overlap(body, "probe") == 1
    admitted = length == 4096
    assert (body in lexical._body_cache) == admitted
    assert spy.call_count == (1 if admitted else 2)


def test_body_cache_reuses_tokens_across_queries() -> None:
    body = "probe address"
    equal_body = body.encode().decode()
    assert equal_body == body and equal_body is not body
    with patch.object(lexical, "tokens", wraps=tokens) as spy:
        assert lexical.overlap(body, "probes") == 1
        assert lexical.overlap(equal_body, "probe address") == 2
    spy.assert_called_once_with(body)


def test_body_cache_preserves_string_subclass_tokenisation() -> None:
    class CustomBody(str):
        def casefold(self) -> str:
            return "quince"

    assert lexical.overlap("probe", "probe") == 1
    assert lexical.overlap(CustomBody("probe"), "probe") == 0
    assert lexical.overlap(CustomBody("probe"), "quince") == 1


def test_body_cache_stays_within_budget_under_concurrent_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lexical, "_BODY_CACHE_MAX_BYTES", 1_400)
    shared = "shared probe"
    workers = 4
    barrier = Barrier(workers)

    def simultaneous_miss(body: str) -> frozenset[str]:
        barrier.wait(timeout=5)
        return tokens(body)

    def score_shared(_: int) -> int:
        return lexical.overlap(shared, "probe")

    def score_distinct(worker: int) -> None:
        for index in range(100):
            marker = f"marker{worker}x{index}"
            neighbour = f"marker{(worker + 1) % workers}x{index}"
            body = f"probe {marker}"
            assert lexical.overlap(body, marker) == 1
            assert lexical.overlap(body, neighbour) == 0
            with lexical._body_cache_lock:
                assert lexical._body_cache_bytes == sum(
                    size for _, size in lexical._body_cache.values()
                )
                assert lexical._body_cache_bytes <= lexical._BODY_CACHE_MAX_BYTES

    with ThreadPoolExecutor(max_workers=workers) as pool:
        with monkeypatch.context() as miss:
            miss.setattr(lexical, "tokens", simultaneous_miss)
            assert list(pool.map(score_shared, range(workers))) == [1] * workers
        assert list(lexical._body_cache) == [shared]
        assert lexical._body_cache_bytes == lexical._body_cache[shared][1]
        list(pool.map(score_distinct, range(workers)))


def _v0_11_6(body: str, query: str) -> int:
    # The literal expression of v0.11.6's graded rank, kept as the oracle.
    return len(
        set(re.findall(r"\w+", body.casefold()))
        & set(re.findall(r"\w+", query.casefold()))
    )


@pytest.mark.parametrize(
    "body,query,expected",
    [
        ("The quince is in the larder.", "Who is in charge of Kiln Three?", 2),
        ("the job is running", "the", 1),
        ("Operator's kiln", "whose kiln is it's", 2),
        ("the probe address", "probes", 0),
        ("the repository vendors the chart", "vendor", 0),
        ("release 0.5.9 is out", "is 1.5.0 out", 4),
        ("release 0.5.9", "0.5.9", 3),
        ("rename the nginx-exporter", "which exporters exist", 0),
        ("snake_case_name", "snake", 0),
        ("Straße STRASSE", "strasse", 1),
        ("kiln kiln KILN", "Kiln kiln", 1),
        ("", "", 0),
        ("the quince", " !!! ", 0),
    ],
)
def test_shared_raw_words_reproduce_v0_11_6(
    body: str, query: str, expected: int
) -> None:
    assert _shared_words(body, query) == _v0_11_6(body, query) == expected
    assert _shared_words(query, body) == expected


def _shared_words(body: str, query: str) -> int:
    return len(lexical.words(body) & lexical.words(query))


def test_raw_words_count_what_content_tokens_drop() -> None:
    # A stop-word-only match: raw words share "the", content tokens nothing.
    assert _shared_words("the larder key", "where is the kiln") == 1
    assert lexical.overlap("the larder key", "where is the kiln") == 0
    # A possessive leaves a stray "s" that matches another possessive.
    assert lexical.words("Operator's kiln") == {"operator", "s", "kiln"}
    assert _shared_words("Operator's kiln", "Val's") == 1
