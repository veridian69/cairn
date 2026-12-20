"""Partition identity (P-39 as amended 9 August 2026).

The Cairn partition identity is I-78's ``(realm_id, scope_segments)``
pair, canonically encoded as the realm identifier and the canonical
``scope_segments`` JSON joined by a single ``\\n`` — the same JSON the
catalogue stores, so at delivery time the stored column is the encoding.

The canonical encoding contains a scope path and must never be logged
(I-32).
"""

import json

from cairn.catalogue.audit import ScopeSegment


def canonical_segments_json(segments: tuple[ScopeSegment, ...]) -> str:
    """The canonical ``scope_segments`` JSON — byte-identical to the
    catalogue's stored column, which ``cairn.authority.mutations`` writes
    through the same sorted-key minified encoding. A test pins the two
    against each other so this cannot drift silently."""
    documents = [
        {"kind": segment.kind, "id": segment.identifier} for segment in segments
    ]
    return json.dumps(
        documents, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def canonical_partition(realm_id: str, segments_json: str) -> str:
    """The canonical encoding of the partition identity. ``segments_json``
    is the canonical JSON — a stored ``scope_segments`` column value, or
    ``canonical_segments_json`` output; the two are the same bytes."""
    return f"{realm_id}\n{segments_json}"
