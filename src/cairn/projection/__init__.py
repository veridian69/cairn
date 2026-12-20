"""Cairn retrieval-index projection: the adapter protocol and its frozen
result values, and the partition identity."""

from cairn.projection.adapter import (
    FactProjected,
    IndexAdapter,
    ProjectedFactState,
    ProjectionFailed,
)
from cairn.projection.partition import (
    canonical_partition,
    canonical_segments_json,
)

__all__ = [
    "FactProjected",
    "IndexAdapter",
    "ProjectedFactState",
    "ProjectionFailed",
    "canonical_partition",
    "canonical_segments_json",
]
