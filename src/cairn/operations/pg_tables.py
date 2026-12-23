"""The PostgreSQL tables and their original cutover dispositions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from cairn.catalogue.pg_migration import PgMigrationSet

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
    ("cairn", "fact_descriptors"): "created-empty",
    ("cairn", "fact_derived_descriptors"): "created-empty",
    ("cairn", "text_hashes"): "created-empty",
    ("cairn_index", "attic_search"): "rebuilt",
    ("cairn_index", "fact_state"): "rebuilt",
    ("cairn_index", "fact_chunk"): "rebuilt",
    ("cairn_index", "fact_question"): "rebuilt",
    # The drift check's references are taken from the provider at the first
    # start, and a moved store holds no drift marker.
    ("cairn_index", "embedding_reference"): "rebuilt",
    ("cairn_index", "embedding_drift"): "rebuilt",
}

# Every identity sequence, under the table that owns it: a sequence comes and
# goes with its table, so the set at any version follows from the tables
# (``sequences_of``). A step that creates a table with an identity column adds
# its entry here. The entry of a table that a later step drops stays, because
# bundles from before that step still hold the sequence.
TABLE_SEQUENCES: dict[TargetTable, tuple[str, ...]] = {
    ("cairn", "attic_payloads"): ("attic_payloads_id_seq",),
    ("cairn", "projection_outbox"): ("projection_outbox_sequence_seq",),
}


def sequences_of(tables: frozenset[TargetTable]) -> frozenset[TargetTable]:
    """The sequences ``tables`` own, each as (schema, name)."""
    return frozenset(
        (schema, sequence)
        for schema, table in tables
        for sequence in TABLE_SEQUENCES.get((schema, table), ())
    )


def tables_at(migration_set: PgMigrationSet, version: int) -> frozenset[TargetTable]:
    """The tables a catalogue holds at packaged schema ``version``.

    ``TARGET_TABLES`` is the head's set, read when called. An earlier
    version's is derived from it backwards, one step at a time: a step's
    ``created`` tables leave the set and its ``dropped`` tables return. A
    step whose declared tables disagree with the set after it (a created
    table absent, or a dropped one present) means that ``TARGET_TABLES``
    and the manifest have drifted apart: ``invalid_manifest``.
    """
    from cairn.catalogue.pg_migration import PgMigrationError

    if type(version) is not int or not 1 <= version <= migration_set.head:
        raise ValueError("version is a packaged schema version")
    tables = frozenset(TARGET_TABLES)
    for migration in reversed(migration_set.migrations[version:]):
        step = migration.tables
        if step is None:
            raise PgMigrationError("invalid_manifest")
        created = {_split(name) for name in step.created}
        dropped = {_split(name) for name in step.dropped}
        if not created <= tables or dropped & tables:
            raise PgMigrationError("invalid_manifest")
        tables = (tables - created) | dropped
    return tables


def _split(qualified: str) -> TargetTable:
    schema, _, table = qualified.partition(".")
    return schema, table
