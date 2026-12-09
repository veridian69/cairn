"""The SQLite schema-13 move inventory and backend-independent row digest."""

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from cairn.legacy_sqlite import SourceError
from cairn.legacy_sqlite.schema13 import UTF8_BYTES_COLUMNS

# PostgreSQL baseline order. The load uses this order for immediate keys.
CATALOGUE_COPIES = (
    "catalogue_metadata",
    "realms",
    "audit_heads",
    "audit_events",
    "audit_scope_index",
    "principals",
    "credentials",
    "grants",
    "credential_revocations",
    "grant_revocations",
    "assertions",
    "evidence_records",
    "facts",
    "fact_invalidations",
    "evidence_outbox",
    "idempotency_records",
    "memory_disagreements",
    "memory_resolutions",
    "memory_session_operations",
    "memory_sessions",
    "memory_session_turns",
    "memory_session_preparations",
    "memory_session_abandonments",
    "memory_session_visits",
    "memory_session_acknowledgements",
    "memory_session_terminals",
    "memory_session_commit_claims",
    "memory_proposals",
    "memory_proposal_decisions",
)
CATALOGUE_EXCLUSIONS = frozenset(
    {
        "schema_migrations",  # Checked on read and retained in the move receipt.
        "projection_outbox",  # PostgreSQL startup repair finds the work.
        "projection_extraction_cache",  # Graphiti cache.
        "projection_embedding_cache",  # Embeddings are rebuilt on the target.
    }
)

# The Attic's payloads table is in a separate SQLite file. Its FTS data is rebuilt.
ATTIC_COPY = ("payloads", "attic_payloads")
type TargetTable = tuple[str, str]
# created-empty: custody with no schema-13 source, so a moved store starts
# with none and the target must hold none before the load. Unlike
# target-local, the backup carries it.
type Disposition = Literal[
    "copied", "seeded", "rebuilt", "target-local", "created-empty"
]
TARGET_TABLES: dict[TargetTable, Disposition] = {
    **{("cairn", table): "copied" for table in CATALOGUE_COPIES},
    ("cairn", ATTIC_COPY[1]): "copied",
    ("cairn", "schema_migrations"): "seeded",
    ("cairn", "store_marker"): "seeded",
    ("cairn", "instance_gate"): "seeded",
    # Never copied: the receipt is written when the moved store is activated,
    # after its verification.
    ("cairn", "store_activation"): "target-local",
    ("cairn", "projection_outbox"): "rebuilt",
    ("cairn", "projection_extraction_cache"): "target-local",
    ("cairn", "projection_embedding_cache"): "target-local",
    # Recall v2 descriptors: no SQLite source; facts arrive without any.
    ("cairn", "fact_descriptors"): "created-empty",
    ("cairn", "fact_derived_descriptors"): "created-empty",
    ("cairn_index", "attic_search"): "rebuilt",
    ("cairn_index", "fact_state"): "rebuilt",
    ("cairn_index", "fact_chunk"): "rebuilt",
    # Question vectors: embedded again from the moved descriptors, which a
    # move from SQLite never has.
    ("cairn_index", "fact_question"): "rebuilt",
    # The drift check's references are taken from the provider at the first
    # start, and a moved store holds no drift marker.
    ("cairn_index", "embedding_reference"): "rebuilt",
    ("cairn_index", "embedding_drift"): "rebuilt",
}
IDENTITY_COLUMNS = {
    ("cairn", "projection_outbox"): "sequence",
    ("cairn", "attic_payloads"): "id",
}


def target_type(table: str, column: str, declared_type: str) -> str:
    """Map a frozen SQLite declaration to the PostgreSQL baseline type."""
    if declared_type == "TEXT" and (table, column) in UTF8_BYTES_COLUMNS:
        return "bytea"
    return {"INTEGER": "bigint", "TEXT": "text", "BLOB": "bytea"}[declared_type]


type RowValue = int | str | bytes | memoryview | None


@dataclass(frozen=True, slots=True)
class TableDigest:
    row_count: int
    sha256: str


def digest_rows(rows: Iterable[Sequence[RowValue]]) -> TableDigest:
    """Hash rows in primary-key order, with values in the same column order.

    Each row is one compact UTF-8 JSON array followed by LF. Binary values
    use a tagged lowercase hex string. The tag distinguishes bytes from
    TEXT and preserves binary values through both database drivers.
    """
    digest = None
    try:
        digest = hashlib.sha256()
        row_count = 0
        for row in rows:
            try:
                digest.update(_encode_row(row))
            except Exception:
                break
            finally:
                del row
            row_count += 1
        else:
            return TableDigest(row_count, digest.hexdigest())
    except UnicodeEncodeError:
        pass
    finally:
        del rows, digest
    raise SourceError("source_text_invalid")


def _encode_row(row: Sequence[RowValue]) -> bytes:
    try:
        return (
            json.dumps(
                [
                    {"bytes": bytes(value).hex()}
                    if isinstance(value, (bytes, memoryview))
                    else value
                    for value in row
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
    finally:
        del row
