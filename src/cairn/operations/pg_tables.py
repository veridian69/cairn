"""The PostgreSQL tables and their original cutover dispositions."""

from typing import Literal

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
type TargetTable = tuple[str, str]
# created-empty: custody with no schema-13 source, so a moved store starts
# with none and the target must hold none before the load. Unlike
# target-local, the backup carries it.
type Disposition = Literal[
    "copied", "seeded", "rebuilt", "target-local", "created-empty"
]
TARGET_TABLES: dict[TargetTable, Disposition] = {
    **{("cairn", table): "copied" for table in CATALOGUE_COPIES},
    ("cairn", "attic_payloads"): "copied",
    ("cairn", "schema_migrations"): "seeded",
    ("cairn", "store_marker"): "seeded",
    ("cairn", "instance_gate"): "seeded",
    # Never copied: the receipt is written when the moved store is activated,
    # after its verification.
    ("cairn", "store_activation"): "target-local",
    ("cairn", "projection_outbox"): "rebuilt",
    ("cairn", "projection_extraction_cache"): "target-local",
    ("cairn", "projection_embedding_cache"): "target-local",
    ("cairn", "fact_descriptors"): "created-empty",
    ("cairn", "fact_derived_descriptors"): "created-empty",
    ("cairn_index", "attic_search"): "rebuilt",
    ("cairn_index", "fact_state"): "rebuilt",
    ("cairn_index", "fact_chunk"): "rebuilt",
    ("cairn_index", "fact_question"): "rebuilt",
    # The drift check's references are taken from the provider at the first
    # start, and a moved store holds no drift marker.
    ("cairn_index", "embedding_reference"): "rebuilt",
    ("cairn_index", "embedding_drift"): "rebuilt",
}
