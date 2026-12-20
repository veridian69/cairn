"""Expected PostgreSQL catalogue columns, keys and indexes.

These declarations describe the application-facing catalogue schema. Tests
compare them with the live system catalogues after provisioning.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    not_null: bool
    identity: str

    @property
    def collation(self) -> str | None:
        return "C" if self.type == "text" else None


IDENTITIES = frozenset({("projection_outbox", "sequence"), ("attic_payloads", "id")})


def _columns(table: str, declaration: str) -> tuple[Column, ...]:
    """Columns in storage order. Text is the default type and ? marks nullability."""
    result = []
    for token in declaration.split():
        name, _, type_name = token.partition(":")
        result.append(
            Column(
                name.removesuffix("?"),
                type_name or "text",
                not name.endswith("?"),
                "a" if (table, name) in IDENTITIES else "",
            )
        )
    return tuple(result)


COLUMNS = {
    table: _columns(table, declaration)
    for table, declaration in {
        "catalogue_metadata": "singleton:bigint format instance_id created_at",
        "schema_migrations": "version:bigint name sql_sha256:bytea applied_at",
        "realms": "realm_id created_at",
        "audit_heads": "chain_kind chain_identity last_sequence:bigint last_hash:bytea",
        "audit_events": """
            chain_kind chain_identity sequence:bigint event_id recorded_at
            previous_hash:bytea event_hash:bytea action_kind action_code outcome
            reason_code canonical_event:bytea
        """,
        "audit_scope_index": """
            chain_kind chain_identity sequence:bigint role ordinal:bigint
            segment_kind? segment_id?
        """,
        "principals": "principal_id kind label created_at",
        "credentials": "credential_id principal_id verifier:bytea created_at expires_at?",
        "grants": """
            grant_id principal_id realm_id scope_segments operations read_clearance
            write_classifications delegable_operations? issued_by? expires_at? created_at
        """,
        "credential_revocations": "credential_id revoked_at revoked_by? reason_code",
        "grant_revocations": "grant_id revoked_at revoked_by? reason_code",
        "assertions": """
            assertion_id realm_id scope_segments classification source_type
            principal_id observed_at? metadata? recorded_at
        """,
        "evidence_records": """
            evidence_id realm_id scope_segments classification payload_digest:bytea
            assertion_id? payload_length?:bigint external_uri? recorded_at
        """,
        "facts": """
            fact_id realm_id scope_segments body:bytea trust classification
            assertion_id? derived_from? promoted_by? evidence_id? valid_from?
            valid_to? recorded_at
        """,
        "fact_invalidations": "fact_id invalidated_at principal_id superseded_by? reason:bytea",
        "evidence_outbox": """
            work_id kind evidence_id mutation_id payload:bytea created_at
            attempts:bigint last_attempt_at? last_failure_code?
        """,
        "projection_outbox": """
            sequence:bigint work_id kind fact_id mutation_id? created_at
            attempts:bigint last_attempt_at? last_failure_code?
        """,
        "idempotency_records": """
            principal_id operation idempotency_key command_digest:bytea result_schema
            result_bytes:bytea result_digest:bytea mutation_id original_event_id created_at
        """,
        "projection_extraction_cache": "cache_key fact_id payload created_at",
        "projection_embedding_cache": "cache_key payload created_at",
        "memory_disagreements": """
            relationship_id realm_id scope_segments left_fact_id right_fact_id
            classification principal_id reason:bytea recorded_at mutation_id
        """,
        "memory_resolutions": """
            relationship_id disagreement_id evidence_id selected_fact_id? classification
            principal_id reason:bytea recorded_at mutation_id
        """,
        "memory_session_operations": """
            mutation_id principal_id operation idempotency_key command_digest:bytea recorded_at
        """,
        "memory_sessions": "session_id instance_id principal_id realm_id scope_segments classification mutation_id",
        "memory_session_turns": "session_id turn_id attempt_id replaces_turn_id? mutation_id",
        "memory_session_preparations": "session_id turn_id payload:bytea payload_digest:bytea mutation_id",
        "memory_session_abandonments": "session_id turn_id reason:bytea mutation_id",
        "memory_session_visits": "session_id visit_id watermark:bigint issued_at mutation_id",
        "memory_session_acknowledgements": "session_id visit_id mutation_id",
        "memory_session_terminals": """
            session_id turn_id preparation_mutation_id preparation_digest:bytea state
            mutation_id principal_id operation idempotency_key command_digest:bytea
            recorded_at result:bytea custody_mutation_id? custody_event_id? custody_assertion_id?
        """,
        "memory_session_commit_claims": """
            principal_id operation idempotency_key command_digest:bytea session_id turn_id
            preparation_mutation_id preparation_digest:bytea mutation_id
        """,
        "memory_proposals": """
            proposal_id source_fact_id realm_id scope_segments target_segments classification
            reason:bytea principal_id operation idempotency_key command_digest:bytea
            mutation_id recorded_at
        """,
        "memory_proposal_decisions": """
            proposal_id state principal_id operation idempotency_key command_digest:bytea
            mutation_id recorded_at reason?:bytea evidence_id? promoted_fact_id? target_classification?
        """,
        "store_marker": "singleton:bigint marker:bigint",
        "instance_gate": "singleton:bigint epoch:bigint run_id?",
        "store_activation": "singleton:bigint run_id archive_sha256?:bytea created_at",
        "attic_payloads": "id:bigint evidence_id payload:bytea digest:bytea",
        "fact_descriptors": "fact_id descriptor:bytea recorded_at",
        "fact_derived_descriptors": "fact_id recipe principal_id descriptor:bytea recorded_at",
    }.items()
}

PRIMARY_KEYS = {
    table: tuple(columns.split())
    for table, columns in {
        "catalogue_metadata": "singleton",
        "schema_migrations": "version",
        "realms": "realm_id",
        "audit_heads": "chain_kind chain_identity",
        "audit_events": "chain_kind chain_identity sequence",
        "audit_scope_index": "chain_kind chain_identity sequence role ordinal",
        "principals": "principal_id",
        "credentials": "credential_id",
        "grants": "grant_id",
        "credential_revocations": "credential_id",
        "grant_revocations": "grant_id",
        "assertions": "assertion_id",
        "evidence_records": "evidence_id",
        "facts": "fact_id",
        "fact_invalidations": "fact_id",
        "evidence_outbox": "work_id",
        "projection_outbox": "sequence",
        "idempotency_records": "principal_id operation idempotency_key",
        "projection_extraction_cache": "cache_key fact_id",
        "projection_embedding_cache": "cache_key",
        "memory_disagreements": "relationship_id",
        "memory_resolutions": "relationship_id",
        "memory_session_operations": "mutation_id",
        "memory_sessions": "session_id",
        "memory_session_turns": "session_id turn_id",
        "memory_session_preparations": "session_id turn_id",
        "memory_session_abandonments": "session_id turn_id",
        "memory_session_visits": "session_id visit_id",
        "memory_session_acknowledgements": "mutation_id",
        "memory_session_terminals": "session_id turn_id",
        "memory_session_commit_claims": "principal_id idempotency_key",
        "memory_proposals": "proposal_id",
        "memory_proposal_decisions": "proposal_id",
        "store_marker": "singleton",
        "instance_gate": "singleton",
        "store_activation": "singleton",
        "attic_payloads": "id",
        "fact_descriptors": "fact_id",
        "fact_derived_descriptors": "fact_id recipe",
    }.items()
}

# Named indexes declared separately from PRIMARY KEY or UNIQUE constraints.
EXPLICIT_INDEXES = {
    name: (table, tuple(columns.split()), unique)
    for name, table, columns, unique in (
        ("uq_schema_migrations_name", "schema_migrations", "name", True),
        ("uq_audit_events_event_id", "audit_events", "event_id", True),
        (
            "ix_audit_events_recorded_at",
            "audit_events",
            "recorded_at chain_kind chain_identity sequence",
            False,
        ),
        (
            "ix_audit_scope_index_lookup",
            "audit_scope_index",
            "role ordinal segment_kind segment_id chain_kind chain_identity sequence",
            False,
        ),
        ("uq_principals_label", "principals", "label", True),
        ("ix_evidence_records_assertion", "evidence_records", "assertion_id", False),
        ("ix_facts_assertion", "facts", "assertion_id", False),
        ("ix_facts_derived_from", "facts", "derived_from", False),
        ("ix_facts_recorded_fact", "facts", "recorded_at fact_id", False),
        (
            "ix_fact_invalidations_superseded_fact",
            "fact_invalidations",
            "superseded_by fact_id",
            False,
        ),
        ("ix_evidence_outbox_created", "evidence_outbox", "created_at", False),
        ("ix_evidence_outbox_evidence", "evidence_outbox", "evidence_id", False),
        ("ix_projection_outbox_created", "projection_outbox", "created_at", False),
        ("ix_projection_outbox_fact_kind", "projection_outbox", "fact_id kind", False),
        (
            "uq_idempotency_records_mutation_id",
            "idempotency_records",
            "mutation_id",
            True,
        ),
        ("memory_disagreements_left", "memory_disagreements", "left_fact_id", False),
        ("memory_disagreements_right", "memory_disagreements", "right_fact_id", False),
        (
            "memory_resolutions_disagreement",
            "memory_resolutions",
            "disagreement_id",
            False,
        ),
        (
            "memory_session_acknowledgements_session",
            "memory_session_acknowledgements",
            "session_id",
            False,
        ),
        (
            "memory_session_preparation_binding",
            "memory_session_preparations",
            "session_id turn_id mutation_id payload_digest",
            True,
        ),
    )
}

UNIQUE_CONSTRAINTS = {
    table: tuple(tuple(columns.split()) for columns in declarations)
    for table, declarations in {
        "projection_outbox": ("work_id",),
        "memory_sessions": ("mutation_id",),
        "memory_session_turns": (
            "mutation_id",
            "session_id attempt_id",
            "session_id replaces_turn_id",
        ),
        "memory_session_preparations": ("mutation_id",),
        "memory_session_abandonments": ("mutation_id",),
        "memory_session_visits": ("mutation_id", "session_id watermark"),
        "memory_session_terminals": (
            "preparation_mutation_id",
            "mutation_id",
            "custody_mutation_id",
            "custody_event_id",
            "custody_assertion_id",
        ),
        "memory_session_commit_claims": ("mutation_id",),
        "memory_proposals": ("mutation_id",),
        "memory_proposal_decisions": ("mutation_id", "promoted_fact_id"),
        "attic_payloads": ("evidence_id",),
    }.items()
}


@dataclass(frozen=True)
class ForeignKey:
    table: str
    columns: tuple[str, ...]
    parent: str
    parent_columns: tuple[str, ...]
    deferrable: bool
    deferred: bool
    name: str
    on_update: str = "NO ACTION"
    on_delete: str = "NO ACTION"


def _reference(
    table: str,
    columns: str,
    parent: str,
    parent_columns: str | None = None,
    *,
    immediate: bool = False,
    deferred: bool = False,
    name: str = "",
) -> ForeignKey:
    return ForeignKey(
        table,
        tuple(columns.split()),
        parent,
        tuple(parent_columns.split()) if parent_columns else tuple(columns.split()),
        immediate or deferred,
        deferred,
        name,
    )


def _mutation_keys(table: str, command_name: str) -> tuple[ForeignKey, ForeignKey]:
    return (
        _reference(
            table,
            "mutation_id",
            "idempotency_records",
            deferred=True,
            name=f"{table}_mutation_id_fkey",
        ),
        _reference(
            table,
            "principal_id operation idempotency_key",
            "idempotency_records",
            deferred=True,
            name=command_name,
        ),
    )


FOREIGN_KEYS = (
    _reference(
        "audit_scope_index", "chain_kind chain_identity sequence", "audit_events"
    ),
    _reference("credentials", "principal_id", "principals"),
    _reference("grants", "principal_id", "principals"),
    _reference("grants", "realm_id", "realms"),
    _reference("grants", "issued_by", "principals", "principal_id"),
    _reference("credential_revocations", "credential_id", "credentials"),
    _reference("credential_revocations", "revoked_by", "principals", "principal_id"),
    _reference("grant_revocations", "grant_id", "grants"),
    _reference("grant_revocations", "revoked_by", "principals", "principal_id"),
    _reference("assertions", "realm_id", "realms"),
    _reference("assertions", "principal_id", "principals"),
    _reference("evidence_records", "realm_id", "realms"),
    _reference("evidence_records", "assertion_id", "assertions"),
    _reference("facts", "realm_id", "realms"),
    _reference("facts", "assertion_id", "assertions"),
    _reference("facts", "derived_from", "facts", "fact_id", immediate=True),
    _reference("facts", "promoted_by", "principals", "principal_id"),
    _reference("facts", "evidence_id", "evidence_records"),
    _reference("fact_invalidations", "fact_id", "facts"),
    _reference("fact_invalidations", "principal_id", "principals"),
    _reference("fact_invalidations", "superseded_by", "facts", "fact_id"),
    _reference("evidence_outbox", "evidence_id", "evidence_records"),
    _reference("projection_outbox", "fact_id", "facts"),
    _reference("idempotency_records", "original_event_id", "audit_events", "event_id"),
    _reference("memory_disagreements", "realm_id", "realms"),
    _reference("memory_disagreements", "left_fact_id", "facts", "fact_id"),
    _reference("memory_disagreements", "right_fact_id", "facts", "fact_id"),
    _reference("memory_disagreements", "principal_id", "principals"),
    _reference(
        "memory_resolutions",
        "disagreement_id",
        "memory_disagreements",
        "relationship_id",
    ),
    _reference("memory_resolutions", "evidence_id", "evidence_records"),
    _reference("memory_resolutions", "selected_fact_id", "facts", "fact_id"),
    _reference("memory_resolutions", "principal_id", "principals"),
    _reference("memory_session_operations", "principal_id", "principals"),
    *_mutation_keys(
        "memory_session_operations",
        "memory_session_operations_principal_id_operation_idempoten_fkey",
    ),
    _reference("memory_sessions", "principal_id", "principals"),
    _reference("memory_sessions", "realm_id", "realms"),
    _reference("memory_sessions", "mutation_id", "memory_session_operations"),
    _reference("memory_session_turns", "session_id", "memory_sessions"),
    _reference("memory_session_turns", "mutation_id", "memory_session_operations"),
    _reference(
        "memory_session_turns",
        "session_id replaces_turn_id",
        "memory_session_turns",
        "session_id turn_id",
        immediate=True,
    ),
    _reference(
        "memory_session_preparations", "mutation_id", "memory_session_operations"
    ),
    _reference(
        "memory_session_preparations", "session_id turn_id", "memory_session_turns"
    ),
    _reference(
        "memory_session_abandonments", "mutation_id", "memory_session_operations"
    ),
    _reference(
        "memory_session_abandonments", "session_id turn_id", "memory_session_turns"
    ),
    _reference("memory_session_visits", "session_id", "memory_sessions"),
    _reference("memory_session_visits", "mutation_id", "memory_session_operations"),
    _reference(
        "memory_session_acknowledgements", "mutation_id", "memory_session_operations"
    ),
    _reference(
        "memory_session_acknowledgements",
        "session_id visit_id",
        "memory_session_visits",
    ),
    _reference(
        "memory_session_terminals",
        "preparation_mutation_id",
        "memory_session_preparations",
        "mutation_id",
    ),
    _reference("memory_session_terminals", "principal_id", "principals"),
    _reference(
        "memory_session_terminals",
        "custody_mutation_id",
        "idempotency_records",
        "mutation_id",
    ),
    _reference(
        "memory_session_terminals", "custody_event_id", "audit_events", "event_id"
    ),
    _reference(
        "memory_session_terminals", "custody_assertion_id", "assertions", "assertion_id"
    ),
    _reference(
        "memory_session_terminals", "session_id turn_id", "memory_session_preparations"
    ),
    _reference(
        "memory_session_terminals",
        "session_id turn_id preparation_mutation_id preparation_digest",
        "memory_session_preparations",
        "session_id turn_id mutation_id payload_digest",
    ),
    *_mutation_keys(
        "memory_session_terminals",
        "memory_session_terminals_principal_id_operation_idempotenc_fkey",
    ),
    _reference("memory_session_commit_claims", "principal_id", "principals"),
    _reference(
        "memory_session_commit_claims",
        "session_id turn_id preparation_mutation_id preparation_digest",
        "memory_session_preparations",
        "session_id turn_id mutation_id payload_digest",
    ),
    *_mutation_keys(
        "memory_session_commit_claims",
        "memory_session_commit_claims_principal_id_operation_idempo_fkey",
    ),
    _reference("memory_proposals", "source_fact_id", "facts", "fact_id"),
    _reference("memory_proposals", "realm_id", "realms"),
    _reference("memory_proposals", "principal_id", "principals"),
    *_mutation_keys(
        "memory_proposals",
        "memory_proposals_principal_id_operation_idempotency_key_fkey",
    ),
    _reference("memory_proposal_decisions", "proposal_id", "memory_proposals"),
    _reference("memory_proposal_decisions", "principal_id", "principals"),
    _reference("memory_proposal_decisions", "evidence_id", "evidence_records"),
    _reference("memory_proposal_decisions", "promoted_fact_id", "facts", "fact_id"),
    *_mutation_keys(
        "memory_proposal_decisions",
        "memory_proposal_decisions_principal_id_operation_idempoten_fkey",
    ),
    _reference("attic_payloads", "evidence_id", "evidence_records"),
    _reference("fact_descriptors", "fact_id", "facts"),
    _reference("fact_derived_descriptors", "fact_id", "facts"),
    _reference("fact_derived_descriptors", "principal_id", "principals"),
)
