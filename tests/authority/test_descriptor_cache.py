"""The parsed-descriptor cache returns exactly what parsing returns."""

import pytest

from cairn.authority import descriptor_cache
from cairn.catalogue.descriptors import canonical_bytes, document, parse_stored

GOOD = canonical_bytes(document("kettle care", ("Who descales the kettle?",), ("k-7",)))
OTHER = canonical_bytes(document("lid", ("Where is the kettle lid?",), None))
BAD = b'{"subject": "kettle"}'  # not canonical


@pytest.fixture(autouse=True)
def _empty() -> None:
    descriptor_cache._reset()


def test_a_hit_equals_a_miss() -> None:
    miss = descriptor_cache.parsed(GOOD, "realm-a")
    hit = descriptor_cache.parsed(GOOD, "realm-a")
    assert miss == hit == parse_stored(GOOD)
    assert hit is miss  # the second came from the cache


def test_a_refused_value_is_refused_every_time_and_never_cached() -> None:
    for _ in range(2):
        assert descriptor_cache.parsed(BAD, "realm-a") is None
    assert descriptor_cache._cache == {}
    for odd in ("text", bytearray(GOOD), b"x" * 4096):
        assert descriptor_cache.parsed(odd, "realm-a") == parse_stored(odd)
    assert descriptor_cache._cache == {}


def test_an_entry_under_one_realm_is_no_hit_under_another() -> None:
    first = descriptor_cache.parsed(GOOD, "realm-a")
    second = descriptor_cache.parsed(GOOD, "realm-b")
    assert first == second
    assert first is not second
    assert set(descriptor_cache._cache) == {("realm-a", GOOD), ("realm-b", GOOD)}


def test_the_cache_is_bounded_and_evicts_the_oldest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    descriptor_cache.parsed(GOOD, "r")
    size = descriptor_cache._charged
    monkeypatch.setattr(descriptor_cache, "_MAX_BYTES", size + 1)
    descriptor_cache.parsed(OTHER, "r")
    assert list(descriptor_cache._cache) == [("r", OTHER)]
    assert descriptor_cache.parsed(GOOD, "r") == parse_stored(GOOD)
