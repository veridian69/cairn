"""P-39 as amended: the partition identity and its canonical encoding."""

from cairn.authority.mutations import _segments_column
from cairn.catalogue.audit import ScopeSegment
from cairn.projection.partition import canonical_partition, canonical_segments_json

SEGMENTS = (
    ScopeSegment("repo", "api"),
    ScopeSegment("job", "build:42/step@2+x%7E"),
)


def test_the_canonical_segments_json_matches_the_stored_column() -> None:
    """The canonical encoding must be byte-identical to what the
    catalogue stores, or an upgrade-vs-fresh instance could partition the
    same scope twice. Pinned against the authority module's own writer,
    which every ``scope_segments`` column goes through."""
    assert canonical_segments_json(SEGMENTS) == _segments_column(SEGMENTS)


def test_the_canonical_partition_is_realm_newline_json() -> None:
    encoded = canonical_partition("acme", canonical_segments_json(SEGMENTS))

    realm, _, segments_json = encoded.partition("\n")
    assert realm == "acme"
    assert segments_json == canonical_segments_json(SEGMENTS)


def test_the_realm_root_partition_is_the_empty_array() -> None:
    assert canonical_partition("acme", canonical_segments_json(())) == "acme\n[]"


def test_distinct_partitions_have_distinct_encodings() -> None:
    """The I-78 invariant in Operator's terms: distinct Cairn partitions map
    deterministically and unambiguously to distinct keys. Sibling,
    ancestor, cross-realm and realm-root partitions must all separate."""
    api = canonical_partition("acme", canonical_segments_json(SEGMENTS[:1]))
    sibling = canonical_partition(
        "acme", canonical_segments_json((ScopeSegment("repo", "web"),))
    )
    deeper = canonical_partition("acme", canonical_segments_json(SEGMENTS))
    root = canonical_partition("acme", canonical_segments_json(()))
    other_realm = canonical_partition("beta", canonical_segments_json(SEGMENTS[:1]))

    assert len({api, sibling, deeper, root, other_realm}) == 5
    assert api == canonical_partition("acme", canonical_segments_json(SEGMENTS[:1]))
