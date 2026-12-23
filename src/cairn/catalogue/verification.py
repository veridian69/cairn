import hashlib
import json
import threading
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from typing import Any, Literal, cast
from uuid import RFC_4122, UUID, uuid4

from cairn.catalogue import descriptors as descriptor_rules
from cairn.catalogue import postgres_verifier
from cairn.catalogue.audit import (
    CUSTODY_CHECKPOINT_REASON,
    ZERO_HASH,
    ActionKind,
    AuditDraft,
    AuditEvent,
    AuditValueError,
    ChainKind,
    Outcome,
    Scope,
    ScopeRole,
    ScopeSegment,
    canonical_audit_bytes,
    commits_custody,
    hash_audit_event,
    parse_canonical_audit_bytes,
)
from cairn.catalogue.custody_binding import (
    READ_ROWS,
    Covered,
    Row,
    RowKey,
    StoredResult,
    TextKey,
    checkpoint_digest,
    covered_by_checkpoint,
    covered_rows,
    custody_digest,
    kept_text_hashes,
    read_results,
    read_rows,
    text_hashes,
    with_text_hashes,
)
from cairn.catalogue.errors import CatalogueStorageError
from cairn.catalogue.migration_common import _CATALOGUE_FORMAT, MigrationError
from cairn.catalogue.pg_statements import StatementRefused
from cairn.catalogue.postgres_store import PostgresStore
from cairn.catalogue.proposal_verification import (
    ProposalVerificationError,
    verify_proposals,
)
from cairn.catalogue.session_verification import (
    SessionVerificationError,
    verify_sessions,
)
from cairn.catalogue.store import (
    UNDECODABLE_TEXT,
    UTF8_HEX,
    CatalogueStore,
    StoreCommitUnknown,
    StoreConnection,
    StoreContention,
    StoreError,
    StoreFenced,
    StoreUnavailable,
    StoreWriteConnection,
)
from cairn.catalogue.timestamps import canonical_timestamp, parse_timestamp
from cairn.catalogue.transactions import invalidation_command_digest
from cairn.projection.models import EmbeddingRecipe, resolve_embedding_recipe
from cairn.runtime.config import CairnConfig
from cairn.runtime.lease import LeaseError

# Re-derived rather than trusted, for the same reason the enum and octet
# bounds are: a catalogue restored with checks suspended can carry values its
# CHECKs would refuse. The policy is applied to every total CHECK this
# phase depends on, not to some of them.
_MAX_SCOPE_SEGMENTS = 16

# The closed sets behind the grant model's three enum-valued JSON columns.
#
# Restated rather than imported for the same reason the bound above is
# re-derived: this phase has to detect a catalogue carrying values the live
# vocabulary would now refuse, and importing that vocabulary would hide
# exactly the drift it exists to find.
#
# _GRANT_OPERATIONS has a second, independent reason — GrantOperation lives
# in cairn.authority, and the catalogue layer must not import the authority
# layer above it. _CLASSIFICATIONS has no such excuse: Classification lives
# in cairn.catalogue.audit, the same layer, already imported at the top of
# this file. Re-derivation is the whole of its justification.
#
# Both are pinned against their enums in tests/catalogue/test_verification.py,
# so adding a member to either is a failing test rather than a verify that
# starts rejecting healthy catalogues — the false positive that would be
# worse for a verification tool than the false negative it was added to fix.
_GRANT_OPERATIONS = (
    "audit-read",
    "grant-manage",
    "ingest",
    "invalidate",
    "promote",
    "retrieve",
)
_CLASSIFICATIONS = ("public", "internal", "restricted")
# What the scope-index rebuild, an offline command, may leave its write
# transaction idle between two statements on PostgreSQL: ten minutes, the
# allowance the both-backend fixture gives it (REBUILD_WRITE_IDLE_MS).
_REBUILD_WRITE_IDLE_MS = 600_000
# PostgreSQL's paged custody reads (slice 5, design note 2, decisions 3 and
# 4): a metadata page of keys and octet lengths, and payload ranges of the
# page's contiguous eligible rows, whose payloads together stay within the
# selected budget. A payload larger than the record bound is never fetched,
# so every range holds at least one row.
_PAGE_ROWS = 256
_RANGE_BYTES = 16 * 1024 * 1024
_PAYLOAD_MAX = 1_048_576
_DIGEST_LENGTH = 32
# A statement timeout (57014) and a lock timeout (55P03), as a read raises
# them (StoreError with that sqlstate): the catalogue was not read, so they
# are catalogue_unavailable, never a finding (decision 7).
_UNREAD_STATES = frozenset({"57014", "55P03"})


class VerificationError(Exception):
    """``detail``, when set, is the closed start-up refusal code of the
    store behind a ``catalogue_unavailable`` (``LeaseError.detail``).
    ``event``, when set, is the audit event a finding is about."""

    def __init__(
        self,
        code: str,
        *,
        detail: str | None = None,
        event: AuditEvent | None = None,
    ) -> None:
        self.code = code
        self.detail = detail
        self.event = event
        super().__init__(f"catalogue verification error: {code}")


# How many affected facts an ``UnreadableTexts`` names.
UNREADABLE_NAMED = 100


@dataclass(frozen=True, slots=True)
class UnreadableTexts:
    """The stored texts that are not valid UTF-8, each of which fails its
    read as ``store_value_unreadable``: how many fact ``bodies`` and how
    many invalidation ``reasons``, the ``facts`` they belong to, and the
    first ``UNREADABLE_NAMED`` of those by id, never by content."""

    bodies: int
    reasons: int
    facts: int
    fact_ids: tuple[str, ...]

    def payload(self) -> dict[str, object]:
        return {
            "bodies": self.bodies,
            "reasons": self.reasons,
            "facts": self.facts,
            "fact_ids": list(self.fact_ids),
        }


class UnreadableTextError(VerificationError):
    def __init__(self, unreadable: UnreadableTexts) -> None:
        self.unreadable = unreadable
        super().__init__("stored_text_unreadable")


# How a row of ``cairn.text_hashes`` differs from what the custody digests
# prove: a hash they cover is not there or is another, or they do not cover it.
type TextHashFault = Literal["missing", "wrong", "uncovered"]
# How many faults a ``TextHashError`` names; its counts are exact.
TEXT_HASHES_NAMED = 100


class TextHashError(VerificationError):
    """``faults``: the fact, the text (``body`` or ``reason``) and the fault
    of each row, sorted."""

    def __init__(self, faults: tuple[tuple[str, str, TextHashFault], ...]) -> None:
        self.faults = faults
        super().__init__("custody_text_hash_invalid")

    def payload(self) -> dict[str, object]:
        kinds = [fault for _, _, fault in self.faults]
        return {
            "missing": kinds.count("missing"),
            "wrong": kinds.count("wrong"),
            "uncovered": kinds.count("uncovered"),
            "rows": [
                {"fact_id": fact_id, "text": text, "fault": fault}
                for fact_id, text, fault in self.faults[:TEXT_HASHES_NAMED]
            ],
        }


# What a verification does about stored text that is not valid UTF-8: refuse
# the catalogue (``UnreadableTextError``), give the count in the report, or
# not look. A server's start does not look, because one damaged text must not
# stop it, nor does the scope-index rebuild, the repair of another finding.
# Those two do not check the kept hashes either (``TextHashError``): a wrong
# one harms no read, and the digests still find what it would hide.
type StoredText = Literal["refuse", "report", "skip"]


@dataclass(frozen=True, slots=True)
class AtticSearchCheck:
    """``cairn verify``'s check of the Attic's search rows on PostgreSQL
    (design, "Verification"; plan slice 5, PR 5.5c), run only after custody
    has verified and never at start. Each payload row is one of:
    ``searchable`` (its vector equals the builder's), ``unsearchable`` (no
    vector, and the builder raises the limit error), ``missing`` (no search
    row) or ``mismatched`` (any other disagreement); the last two are
    search drift. ``complete`` is False when a builder or read failure
    stopped the check, and the counts are then those of the rows judged
    before it."""

    complete: bool
    searchable: int
    unsearchable: int
    missing: int
    mismatched: int

    @property
    def outcome(self) -> str:
        if not self.complete:
            return "search_check_incomplete"
        if self.missing or self.mismatched:
            return "search_drift"
        return "search_consistent"


@dataclass(frozen=True, slots=True)
class IndexCoverageCheck:
    """``cairn verify``'s counts of the semantic index on PostgreSQL with
    ``semantic:`` (plan slice 6, decision 9), run only after custody has
    verified and never at start: catalogue facts ``indexed``, ``missing``
    from the index and ``defective`` there, as start-up repair's audit finds
    them. Read only; repair and ``repair-index`` requeue. ``complete`` is
    False when a read failure stopped the audit, and the counts are then
    zero."""

    complete: bool
    indexed: int
    missing: int
    defective: int

    @property
    def outcome(self) -> str:
        if not self.complete:
            return "index_check_incomplete"
        if self.missing or self.defective:
            return "index_behind"
        return "index_consistent"


# How many looped fact identities a report names; the counts are exact.
SUPERSESSION_NAMED = 100


@dataclass(frozen=True, slots=True)
class SupersessionCheck:
    """Invalidations whose ``superseded_by`` never leads to a replacement:
    a fact superseded by itself, or facts that supersede each other in a
    ring. ``correct`` refuses to write either from v2.0.2; rows stored
    before that are reported here and are never a finding, since the rows
    are append-only and an instance holding one must still start.
    ``fact_ids`` names at most ``SUPERSESSION_NAMED`` of them, sorted."""

    outcome: str
    self_superseded: int
    looped: int
    fact_ids: tuple[str, ...]


def supersession_check(replaced_by: Mapping[str, str | None]) -> SupersessionCheck:
    """``replaced_by`` maps each invalidated fact to its ``superseded_by``.
    Linear: every chain is walked once, and a walk that meets a fact of its
    own path has found a ring, which is exactly that path's tail."""
    alone = sorted(fact for fact, by in replaced_by.items() if by == fact)
    settled: set[str] = set(alone)
    ringed: set[str] = set()
    for start in replaced_by:
        path: list[str] = []
        position: dict[str, int] = {}
        current: str | None = start
        while current is not None and current in replaced_by:
            if current in settled:
                break
            if current in position:
                ringed.update(path[position[current] :])
                break
            position[current] = len(path)
            path.append(current)
            current = replaced_by[current]
        settled.update(path)
    looped = sorted(ringed)
    return SupersessionCheck(
        outcome="supersession_loops" if alone or looped else "supersession_consistent",
        self_superseded=len(alone),
        looped=len(looped),
        fact_ids=tuple(sorted([*alone, *looped])[:SUPERSESSION_NAMED]),
    )


@dataclass(frozen=True, slots=True)
class VerificationReport:
    schema_version: int
    instance_id: UUID
    realm_count: int
    event_count: int
    idempotency_count: int
    principal_count: int
    credential_count: int
    grant_count: int
    assertion_count: int
    fact_count: int
    invalidation_count: int
    evidence_count: int
    evidence_outbox_depth: int
    projection_outbox_depth: int
    # Only a run of ``verify_catalogue`` on PostgreSQL sets it.
    attic_search: AtticSearchCheck | None = None
    # Only a run of ``verify_catalogue`` with ``semantic:`` sets it.
    index_coverage: IndexCoverageCheck | None = None
    # Set by every verification; defaulted for reports built elsewhere.
    supersession: SupersessionCheck | None = None
    # Set by a verification asked to report them, though there be none.
    unreadable_texts: UnreadableTexts | None = None
    # The committed custody mutations that no custody digest covers: those of
    # a catalogue from before v3.3.0 until its first start. Never a finding.
    unbound_write_count: int = 0


@dataclass(frozen=True, slots=True)
class _CustodyInventory:
    assertion_count: int
    fact_count: int
    invalidation_count: int
    supersession: SupersessionCheck
    evidence_count: int
    evidence_outbox_depth: int
    projection_outbox_depth: int


@dataclass(frozen=True, slots=True)
class _StoredFact:
    realm_id: str
    recorded_at: str
    # The action that writes a fact of this provenance, and the principal the
    # catalogue attributes it to: its assertion's, or its promoter.
    action_code: str
    principal_id: str | None
    # None for a promoted fact.
    assertion_id: str | None


@dataclass(frozen=True, slots=True)
class _StoredEvidence:
    realm_id: str
    payload_digest: bytes
    payload_length: int | None


@dataclass(frozen=True, slots=True)
class _VerifiedAudit:
    events: dict[str, AuditEvent]
    heads: dict[tuple[str, str], tuple[int, bytes]]


class CustodyCoverage:
    """Which custody mutations the digests of a catalogue's events cover, from
    its events in the order of each chain. ``unbound``: by realm, those that
    no event binds yet. ``checkpoints``: each with what it covers."""

    def __init__(self) -> None:
        self.unbound: dict[str, list[AuditDraft]] = {}
        self.checkpoints: list[tuple[AuditEvent, Covered]] = []
        self._bound: set[str] = set()

    def add(self, event: AuditEvent) -> None:
        """Once an event of a realm's chain carries a custody digest, the
        realm's checkpoint included, every later committed custody mutation
        of that chain does. So a second checkpoint covers nothing, and one
        that covers nothing is refused, like one that names a principal or
        gives another reason than Cairn does."""
        draft = event.draft
        realm = draft.chain_identity
        if draft.custody_digest is None:
            if commits_custody(draft):
                if realm in self._bound:
                    raise VerificationError("custody_binding_missing", event=event)
                self.unbound.setdefault(realm, []).append(draft)
            return
        self._bound.add(realm)
        if not commits_custody(draft):
            earlier = self.unbound.pop(realm, None)
            if (
                earlier is None
                or draft.principal_id is not None
                or draft.reason_code != CUSTODY_CHECKPOINT_REASON
            ):
                raise VerificationError("custody_checkpoint_invalid", event=event)
            self.checkpoints.append((event, covered_by_checkpoint(earlier)))


@dataclass(frozen=True, slots=True)
class VerifiedCustody:
    """What a verification found and the checkpoint is written from: the
    coverage, the head of each chain, what a digest covers of each stored
    result, by its mutation, and by realm the digest that its checkpoint gets,
    all from the one snapshot that was judged."""

    coverage: CustodyCoverage
    heads: dict[tuple[str, str], tuple[int, bytes]]
    results: dict[str, StoredResult]
    digests: dict[str, bytes]


@dataclass(frozen=True, slots=True)
class _ParsedAudit:
    row: tuple[object, ...]
    event: AuditEvent
    canonical: bytes
    event_hash: bytes


def verify_catalogue(
    config: CairnConfig, *, stored_text: StoredText = "refuse"
) -> VerificationReport:
    """``verify_store`` on the catalogue ``config`` names, as its owner:
    the store comes from ``open_owner``. A refusal of ownership is
    ``catalogue_unavailable``; a ``ConfigError`` of the PostgreSQL login
    propagates. This is the entry point for ``cairn verify``, which asks
    for the Attic's search check."""
    # Imported here: ownership imports this package.
    from cairn.runtime.ownership import open_owner

    owner = None
    try:
        owner = open_owner(config)
        owned = owner.acquire()
        return verify_store(
            owned.store,
            config.instance_id,
            search=True,
            semantic_recipe=resolve_embedding_recipe(config)
            if config.semantic_enabled
            else None,
            stored_text=stored_text,
        )
    except LeaseError as error:
        if error.code == "instance_mismatch":
            # The owner's own comparison, made before it published (I-41).
            raise VerificationError("instance_mismatch") from error
        raise VerificationError("catalogue_unavailable", detail=error.detail) from error
    finally:
        if owner is not None:
            try:
                owner.release()
            except LeaseError as error:
                raise VerificationError("catalogue_unavailable") from error


def verify_store(
    target: PostgresStore,
    instance_id: UUID,
    *,
    search: bool = False,
    semantic_recipe: EmbeddingRecipe | None = None,
    check_audit_heads: Callable[[list[Any]], None] | None = None,
    on_custody: Callable[[VerifiedCustody], None] | None = None,
    stored_text: StoredText = "refuse",
) -> VerificationReport:
    """Verify a store against the caller's published ownership lease.

    With ``search``, the Attic's search rows are checked after the custody
    checks pass and the snapshot closes (``_verify_attic_search``); its
    outcome is the report's ``attic_search`` and is never a finding. A
    start does not ask for it. With ``semantic_recipe`` the semantic index's
    counts follow in the same way (``index_coverage``), for that recipe's
    embedding space.

    ``on_custody`` receives what the custody checkpoint is written from. The
    caller uses it only once this has returned, which confirms the ownership.

    Ownership is confirmed again when the run has ended, with every
    transaction of it closed, and that governs every outcome: a report, or
    a finding raised at any point, of a run that was no longer the owner
    is discarded and the run is ``catalogue_unavailable``. A migration or
    a new owner may have changed the catalogue under it, and what it read
    is then no evidence of damage. The one finding that is not about the
    catalogue, ``packaged_migrations_invalid``, a fault of this
    installation's own files, is reported whoever the owner is."""
    report: VerificationReport | None = None
    finding: VerificationError | None = None
    try:
        report = _verify_store(
            target,
            instance_id,
            search=search,
            semantic_recipe=semantic_recipe,
            check_audit_heads=check_audit_heads,
            on_custody=on_custody,
            stored_text=stored_text,
        )
    except VerificationError as error:
        if error.code == "packaged_migrations_invalid":
            raise
        finding = error
    owned = True
    try:
        postgres_verifier.confirm_owned(target)
    except postgres_verifier.PostgresUnavailable:
        owned = False
    if not owned:
        raise VerificationError("catalogue_unavailable")
    if finding is not None:
        raise finding
    assert report is not None
    return report


def _verify_store(
    target: PostgresStore,
    instance_id: UUID,
    *,
    search: bool = False,
    semantic_recipe: EmbeddingRecipe | None = None,
    check_audit_heads: Callable[[list[Any]], None] | None = None,
    on_custody: Callable[[VerifiedCustody], None] | None = None,
    stored_text: StoredText = "refuse",
) -> VerificationReport:
    try:
        with postgres_verifier.open_verification_connection(target) as connection:
            report = _verify_connection(
                connection,
                instance_id,
                check_audit_heads=check_audit_heads,
                on_custody=on_custody,
                stored_text=stored_text,
            )
            _confirm_unchanged(connection)
        if search:
            report = replace(report, attic_search=_verify_attic_search(target))
        if semantic_recipe is not None:
            report = replace(
                report, index_coverage=_verify_index_coverage(target, semantic_recipe)
            )
        return report
    except VerificationError:
        raise
    except postgres_verifier.EngineCheckFailed as error:
        # The engine refused the catalogue before it opened it.
        raise VerificationError(error.code) from error
    except (CatalogueStorageError, postgres_verifier.PostgresUnavailable) as error:
        raise VerificationError("catalogue_unavailable") from error
    except (StoreError, TypeError, ValueError) as error:
        raise VerificationError("catalogue_invalid") from error


def _verify_connection(
    connection: StoreConnection,
    instance_id: UUID,
    *,
    verify_scope_index: bool = True,
    check_audit_heads: Callable[[list[Any]], None] | None = None,
    on_custody: Callable[[VerifiedCustody], None] | None = None,
    stored_text: StoredText = "refuse",
) -> VerificationReport:
    _verify_migrations(connection)
    _verify_engine(connection)
    realm_count = _verify_identity(connection, instance_id)
    audit = _verify_audit(connection, verify_scope_index=verify_scope_index)
    heads = _verify_heads(connection, instance_id, audit)
    if check_audit_heads is not None:
        check_audit_heads(heads)
    descriptor_evidence: dict[str, str] = {}
    receipted: set[tuple[str, str, str, str]] = set()
    results: dict[str, StoredResult] = {}
    idempotency_count = _verify_idempotency(
        connection, audit.events, descriptor_evidence, receipted, results
    )
    principal_count, credential_count, grant_count = _verify_authority(connection)
    custody = _verify_custody(connection, audit.events, descriptor_evidence, receipted)
    _verify_memory(connection, audit.events)
    try:
        verify_sessions(connection, instance_id, audit.events)
    except SessionVerificationError as error:
        raise VerificationError("session_integrity_invalid") from error
    try:
        verify_proposals(connection, instance_id, audit.events)
    except ProposalVerificationError as error:
        raise VerificationError("proposal_integrity_invalid") from error
    # After every check that names a more particular fault.
    coverage = _verify_custody_present(audit.events)
    proven: dict[TextKey, bytes] | None = None if stored_text == "skip" else {}
    _verify_custody_digests(connection, audit.events, results, proven)
    for event, covered in coverage.checkpoints:
        _verify_checkpoint(connection, event, covered, lambda _: results, proven)
    if proven is not None:
        _verify_text_hashes(connection, proven)
    # Last, so an undecodable text hides no other finding.
    unreadable = None if stored_text == "skip" else _unreadable_texts(connection)
    if stored_text == "refuse" and unreadable is not None:
        if unreadable.facts:
            raise UnreadableTextError(unreadable)
        unreadable = None
    if on_custody is not None:
        digests = _checkpoint_digests(connection, coverage, results)
        on_custody(VerifiedCustody(coverage, audit.heads, results, digests))
    return VerificationReport(
        schema_version=postgres_verifier.current_schema_version(),
        instance_id=instance_id,
        realm_count=realm_count,
        event_count=len(audit.events),
        idempotency_count=idempotency_count,
        principal_count=principal_count,
        credential_count=credential_count,
        grant_count=grant_count,
        assertion_count=custody.assertion_count,
        fact_count=custody.fact_count,
        invalidation_count=custody.invalidation_count,
        evidence_count=custody.evidence_count,
        evidence_outbox_depth=custody.evidence_outbox_depth,
        projection_outbox_depth=custody.projection_outbox_depth,
        supersession=custody.supersession,
        unreadable_texts=unreadable,
        unbound_write_count=sum(map(len, coverage.unbound.values())),
    )


def _verify_engine(connection: StoreConnection) -> None:
    try:
        postgres_verifier.check_engine(connection)
    except postgres_verifier.EngineCheckFailed as error:
        raise VerificationError(error.code) from error


def _confirm_unchanged(connection: StoreConnection) -> None:
    """Confirm the live schema definition, identity and state still match."""
    try:
        postgres_verifier.confirm_unchanged(connection)
    except postgres_verifier.EngineCheckFailed as error:
        raise VerificationError(error.code) from error


def _verify_migrations(connection: StoreConnection) -> None:
    try:
        expected_rows, expected_schema = postgres_verifier.expected_history()
    except MigrationError as error:
        raise VerificationError("packaged_migrations_invalid") from error
    try:
        identity = postgres_verifier.read_schema_identity(connection)
        rows = connection.execute(
            "SELECT version, name, sql_sha256 FROM schema_migrations ORDER BY version"
        ).fetchall()
        schema = postgres_verifier.read_schema(connection)
    except StoreError as error:
        raise VerificationError("migration_history_invalid") from error
    identity_failure = postgres_verifier.schema_identity_failure(identity)
    if identity_failure is not None:
        raise VerificationError(identity_failure)
    if rows != expected_rows:
        raise VerificationError("migration_history_invalid")
    if schema != expected_schema:
        raise VerificationError("catalogue_schema_invalid")


def _verify_identity(connection: StoreConnection, instance_id: UUID) -> int:
    try:
        metadata = connection.execute(
            "SELECT format, instance_id, created_at FROM catalogue_metadata"
        ).fetchall()
        realms = connection.execute(
            "SELECT realm_id, created_at FROM realms ORDER BY realm_id"
        ).fetchall()
    except StoreError as error:
        raise VerificationError("catalogue_identity_invalid") from error
    expected_id = str(instance_id)
    if len(metadata) != 1 or metadata[0][0] != _CATALOGUE_FORMAT:
        raise VerificationError("catalogue_identity_invalid")
    if metadata[0][1] != expected_id:
        raise VerificationError("instance_mismatch")
    if not _canonical_timestamp(metadata[0][2]):
        raise VerificationError("catalogue_identity_invalid")
    for realm_id, created_at in realms:
        if not _valid_realm(realm_id) or not _canonical_timestamp(created_at):
            raise VerificationError("catalogue_identity_invalid")
    return len(realms)


def _verify_audit(
    connection: StoreConnection,
    *,
    verify_scope_index: bool,
) -> _VerifiedAudit:
    try:
        rows = connection.execute(
            "SELECT chain_kind, chain_identity, sequence, event_id, recorded_at, "
            "previous_hash, event_hash, action_kind, action_code, outcome, "
            "reason_code, canonical_event FROM audit_events "
            "ORDER BY chain_kind, chain_identity, sequence"
        ).fetchall()
    except StoreError as error:
        raise VerificationError("audit_event_invalid") from error
    parsed: list[_ParsedAudit] = []
    event_ids: set[str] = set()
    for row in rows:
        if len(row) != 12 or type(row[11]) is not bytes:
            raise VerificationError("audit_event_invalid")
        try:
            event = parse_canonical_audit_bytes(row[11])
            canonical = canonical_audit_bytes(event)
            event_hash = hash_audit_event(event)
        except AuditValueError as error:
            raise VerificationError("audit_event_invalid") from error
        event_id = str(event.event_id)
        if event_id in event_ids:
            raise VerificationError("audit_event_invalid")
        event_ids.add(event_id)
        parsed.append(
            _ParsedAudit(
                row=row,
                event=event,
                canonical=canonical,
                event_hash=event_hash,
            )
        )

    for item in parsed:
        event = item.event
        draft = event.draft
        projection = (
            draft.chain_kind.value,
            draft.chain_identity,
            event.sequence,
            str(event.event_id),
            canonical_timestamp(event.recorded_at),
            event.previous_hash,
            item.event_hash,
            draft.action_kind.value,
            draft.action_code,
            draft.outcome.value,
            draft.reason_code,
            item.canonical,
        )
        if item.row != projection:
            raise VerificationError("audit_projection_invalid")

    if verify_scope_index:
        for item in parsed:
            _verify_scope_projection(connection, item.event)

    events: dict[str, AuditEvent] = {}
    heads: dict[tuple[str, str], tuple[int, bytes]] = {}
    for item in parsed:
        event = item.event
        draft = event.draft
        chain = (draft.chain_kind.value, draft.chain_identity)
        prior_sequence, prior_hash = heads.get(chain, (0, ZERO_HASH))
        if event.sequence != prior_sequence + 1 or event.previous_hash != prior_hash:
            raise VerificationError("audit_chain_invalid")
        events[str(event.event_id)] = event
        heads[chain] = (event.sequence, item.event_hash)
    return _VerifiedAudit(events=events, heads=heads)


def _verify_scope_projection(
    connection: StoreConnection,
    event: AuditEvent,
) -> None:
    draft = event.draft
    try:
        actual = connection.execute(
            "SELECT role, ordinal, segment_kind, segment_id "
            "FROM audit_scope_index WHERE chain_kind = ? "
            "AND chain_identity = ? AND sequence = ? ORDER BY role, ordinal",
            (draft.chain_kind.value, draft.chain_identity, event.sequence),
        ).fetchall()
    except StoreError as error:
        raise VerificationError("scope_index_invalid") from error
    if actual != _scope_rows(event):
        raise VerificationError("scope_index_invalid")


def _scope_rows(event: AuditEvent) -> list[tuple[str, int, str | None, str | None]]:
    expected: list[tuple[str, int, str | None, str | None]] = []
    for role, scope in (
        (ScopeRole.SOURCE, event.draft.source_scope),
        (ScopeRole.REQUESTED, event.draft.requested_scope),
        (ScopeRole.TARGET, event.draft.target_scope),
    ):
        if scope is None:
            continue
        if not scope.segments:
            expected.append((role.value, -1, None, None))
        else:
            expected.extend(_scope_segments(role, scope))
    return sorted(expected)


def _scope_segments(
    role: ScopeRole,
    scope: Scope,
) -> list[tuple[str, int, str, str]]:
    return [
        (role.value, ordinal, segment.kind, segment.identifier)
        for ordinal, segment in enumerate(scope.segments)
    ]


def _verify_heads(
    connection: StoreConnection,
    instance_id: UUID,
    audit: _VerifiedAudit,
) -> list[Any]:
    try:
        realms = [row[0] for row in connection.execute("SELECT realm_id FROM realms")]
        rows = connection.execute(
            "SELECT chain_kind, chain_identity, last_sequence, last_hash "
            "FROM audit_heads ORDER BY chain_kind, chain_identity"
        ).fetchall()
    except StoreError as error:
        raise VerificationError("audit_head_invalid") from error
    expected_chains = {("instance", str(instance_id))}
    expected_chains.update(("realm", realm) for realm in realms)
    if {(row[0], row[1]) for row in rows} != expected_chains:
        raise VerificationError("audit_head_invalid")
    for chain_kind, chain_identity, sequence, event_hash in rows:
        expected = audit.heads.get((chain_kind, chain_identity), (0, ZERO_HASH))
        if (sequence, event_hash) != expected:
            raise VerificationError("audit_head_invalid")
    if not set(audit.heads).issubset(expected_chains):
        raise VerificationError("audit_chain_invalid")
    return rows


def _verify_idempotency(
    connection: StoreConnection,
    events: dict[str, AuditEvent],
    descriptor_evidence: dict[str, str],
    receipted: set[tuple[str, str, str, str]],
    results: dict[str, StoredResult],
) -> int:
    """Fills ``descriptor_evidence``, ``receipted`` with what each
    committed ``invalidate`` and its stored result say of a row: the fact,
    the realm, the principal and the time, and ``results`` with what a
    custody digest covers of each stored result, by its mutation."""
    try:
        rows = connection.execute(
            "SELECT principal_id, operation, idempotency_key, command_digest, "
            "result_schema, result_bytes, result_digest, mutation_id, "
            "original_event_id, created_at FROM idempotency_records "
            "ORDER BY principal_id, operation, idempotency_key"
        ).fetchall()
    except StoreError as error:
        raise VerificationError("idempotency_invalid") from error
    parents: list[tuple[dict[str, Any], AuditEvent]] = []
    children: dict[tuple[str, str], tuple[bytes, bytes, AuditEvent]] = {}
    # Every correction a superseding ingest recorded names that ingest in its
    # own hashed event. Counting them here, from the chain, is what makes the
    # stored receipt answer for all of them: a receipt edited to drop one, or
    # to drop the list, leaves a linked event that nothing claims.
    linked: dict[str, int] = {}
    for candidate in events.values():
        parent_id = candidate.draft.parent_mutation_id
        if parent_id is not None:
            linked[str(parent_id)] = linked.get(str(parent_id), 0) + 1
    for row in rows:
        if len(row) != 10:
            raise VerificationError("idempotency_invalid")
        (
            principal_id,
            operation,
            idempotency_key,
            command_digest,
            result_schema,
            result_bytes,
            result_digest,
            mutation_id,
            original_event_id,
            created_at,
        ) = row
        if (
            not _canonical_uuid(principal_id)
            or not _valid_label(operation)
            or not _canonical_idempotency_uuid(idempotency_key)
            or not _digest(command_digest)
            or type(result_schema) is not str
            or type(result_bytes) is not bytes
            or type(result_digest) is not bytes
            or hashlib.sha256(result_bytes).digest() != result_digest
            or not _canonical_uuid(mutation_id)
            or not _canonical_timestamp(created_at)
        ):
            raise VerificationError("idempotency_invalid")
        event = events.get(cast(str, original_event_id))
        if event is None:
            raise VerificationError("idempotency_invalid")
        draft = event.draft
        if (
            str(draft.principal_id) != principal_id
            or str(draft.idempotency_key) != idempotency_key
            or str(draft.mutation_id) != mutation_id
            or draft.command_digest != command_digest
            # The writer stamps the row with its event's own time.
            or created_at != canonical_timestamp(event.recorded_at)
        ):
            raise VerificationError("idempotency_invalid")
        results[mutation_id] = StoredResult(operation, result_schema, result_digest)
        # Proposal recorded results use a flat receipt. Their independent
        # verifier checks the complete canonical result and actual command.
        if not (
            operation in ("memory-propose", "memory-proposal-reject")
            and result_schema == "cairn.proposal.recorded/v1"
        ):
            document = _verify_result_bytes(result_bytes, mutation_id, command_digest)
            result = document.get("result")
            # Before the dispatch below: the label is not hash-chained, so it
            # must not decide whether the evidence is checked. Only an ingest
            # records descriptors, and its label is its event's action.
            if isinstance(result, dict) and "descriptor_sha256" in result:
                if operation != "ingest":
                    raise VerificationError("idempotency_invalid")
                _collect_descriptor_evidence(
                    result,
                    result_schema,
                    event,
                    descriptor_evidence,
                )
            # By the event, for the same reason.
            if _commits(draft, "invalidate"):
                if not isinstance(result, dict) or not _canonical_timestamp(
                    result.get("invalidated_at")
                ):
                    raise VerificationError("idempotency_invalid")
                receipted.update(
                    (
                        str(fact_id),
                        draft.chain_identity,
                        principal_id,
                        result["invalidated_at"],
                    )
                    for fact_id in draft.affected_fact_ids
                )
            if operation == "ingest":
                if isinstance(result, dict) and "supersessions" in result:
                    if result_schema != "cairn.authority.assertion/v1":
                        raise VerificationError("idempotency_invalid")
                    parents.append((result, event))
            elif (
                operation == "invalidate"
                and result_schema == "cairn.authority.invalidation/v1"
            ):
                children[principal_id, idempotency_key] = (
                    command_digest,
                    result_bytes,
                    event,
                )
    # Every ingest commits its event and its stored result together, and no
    # release removes one, so an event without its record is a deletion:
    # descriptor evidence that went with the record would leave no trace.
    recorded = {cast(str, row[8]) for row in rows}
    for event_id, event in events.items():
        if _commits(event.draft, "ingest") and event_id not in recorded:
            raise VerificationError("idempotency_invalid")
    for result, parent in parents:
        _verify_superseding_result(connection, result, parent, children)
        if linked.pop(str(parent.draft.mutation_id), 0) != len(result["supersessions"]):
            raise VerificationError("idempotency_invalid")
    if linked:
        raise VerificationError("idempotency_invalid")
    return len(rows)


def _verify_superseding_result(
    connection: StoreConnection,
    result: dict[str, Any],
    parent: AuditEvent,
    children: dict[tuple[str, str], tuple[bytes, bytes, AuditEvent]],
) -> None:
    draft = parent.draft
    fact_ids = [str(fact_id) for fact_id in draft.affected_fact_ids]
    entries = result["supersessions"]
    if (
        draft.chain_kind != ChainKind.REALM
        or draft.action_kind != ActionKind.DATA
        or draft.action_code != "ingest"
        or draft.outcome != Outcome.ALLOW
        or draft.reason_code != "assertion_ingested"
        or [result.get("assertion_id")]
        != [str(id_) for id_ in draft.affected_assertion_ids]
        or "evidence_id" not in result
        or result["evidence_id"]
        != (str(draft.evidence_reference) if draft.evidence_reference else None)
        or result.get("fact_ids") != fact_ids
        or not isinstance(entries, list)
        or not entries
    ):
        raise VerificationError("idempotency_invalid")
    replacements: set[str] = set()
    for offset, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise VerificationError("idempotency_invalid")
        replacement = entry.get("fact_id")
        targets = entry.get("supersedes")
        # The preview that omitted child keys cannot replay. No released
        # catalogue contains that receipt shape.
        key = entry.get("child_key")
        if (
            not _canonical_uuid(replacement)
            or replacement not in fact_ids
            or replacement in replacements
            or not _canonical_idempotency_uuid(key)
            or not isinstance(targets, list)
            or not targets
            or not all(_canonical_uuid(target) for target in targets)
            or targets != sorted(set(targets))
        ):
            raise VerificationError("idempotency_invalid")
        replacements.add(replacement)
        # The preview with child keys stored only sorted targets. Those are
        # enough to rederive the digest when the input was already sorted.
        ordered = entry.get("command_fact_ids", targets)
        if (
            not isinstance(ordered, list)
            or not all(_canonical_uuid(target) for target in ordered)
            or sorted(ordered) != targets
        ):
            raise VerificationError("idempotency_invalid")
        child = children.get((str(draft.principal_id), cast(str, key)))
        if child is None:
            raise VerificationError("idempotency_invalid")
        digest, raw, event = child
        child_draft = event.draft
        if (
            event.sequence != parent.sequence + offset
            or child_draft.parent_mutation_id != draft.mutation_id
            or child_draft.chain_kind != ChainKind.REALM
            or child_draft.chain_identity != draft.chain_identity
            or child_draft.requested_scope != draft.requested_scope
            or child_draft.correlation_id != draft.correlation_id
            or child_draft.action_kind != ActionKind.DATA
            or child_draft.action_code != "invalidate"
            or child_draft.outcome != Outcome.ALLOW
            or child_draft.reason_code
            not in ("facts_invalidated", "own_facts_superseded")
            or [str(fact_id) for fact_id in child_draft.affected_fact_ids] != targets
        ):
            raise VerificationError("idempotency_invalid")
        _verify_superseding_command(
            connection,
            str(draft.principal_id),
            replacement,
            ordered,
            targets,
            digest,
            json.loads(raw).get("result"),
        )


def _verify_superseding_command(
    connection: StoreConnection,
    principal_id: str,
    replacement: str,
    ordered: list[str],
    targets: list[str],
    digest: bytes,
    result: object,
) -> None:
    if (
        not isinstance(result, dict)
        or result.get("fact_ids") != targets
        or not _canonical_timestamp(result.get("invalidated_at"))
    ):
        raise VerificationError("idempotency_invalid")
    invalidated_at = result["invalidated_at"]
    reason: str | None = None
    for target in targets:
        try:
            row = connection.execute(
                "SELECT superseded_by, principal_id, reason, invalidated_at "
                "FROM fact_invalidations WHERE fact_id = ?",
                (target,),
            ).fetchone()
        except StoreError as error:
            raise VerificationError("idempotency_invalid") from error
        if row is None or (row[0], row[1], row[3]) != (
            replacement,
            principal_id,
            invalidated_at,
        ):
            raise VerificationError("idempotency_invalid")
        # Left to ``_unreadable_texts``. The command gave every target one
        # reason, so any target's that can be read still answers for all.
        if row[2] is UNDECODABLE_TEXT:
            continue
        if type(row[2]) is not str or reason not in (None, row[2]):
            raise VerificationError("idempotency_invalid")
        reason = row[2]
    # The writer stamps the replacement fact and its child invalidation with
    # one clock reading, so a child time moved in both receipt and rows still
    # disagrees with the fact's own recording time.
    try:
        fact = connection.execute(
            "SELECT realm_id, scope_segments, classification, recorded_at FROM facts WHERE fact_id = ?",
            (replacement,),
        ).fetchone()
    except StoreError as error:
        raise VerificationError("idempotency_invalid") from error
    if fact is None or fact[3] != invalidated_at:
        raise VerificationError("idempotency_invalid")
    if (
        reason is not None
        and invalidation_command_digest(ordered, reason, replacement) != digest
    ):
        raise VerificationError("idempotency_invalid")


def _verify_result_bytes(
    result_bytes: bytes,
    mutation_id: str,
    command_digest: bytes,
) -> dict[str, Any]:
    try:
        document = json.loads(result_bytes.decode("utf-8", errors="strict"))
        canonical = json.dumps(
            document,
            allow_nan=False,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    except (ValueError, RecursionError) as error:
        raise VerificationError("idempotency_invalid") from error
    if canonical != result_bytes or not isinstance(document, dict):
        raise VerificationError("idempotency_invalid")
    receipt = document.get("mutation_receipt")
    if receipt != {
        "command_digest": command_digest.hex(),
        "mutation_id": mutation_id,
    }:
        raise VerificationError("idempotency_invalid")
    return document


def _verify_authority(connection: StoreConnection) -> tuple[int, int, int]:
    principals = _verify_principals(connection)
    credentials = _verify_credentials(connection)
    grants = _verify_grants(connection, principals)
    _verify_credential_revocations(connection, credentials)
    _verify_grant_revocations(connection, grants)
    return len(principals), len(credentials), len(grants)


def _verify_principals(connection: StoreConnection) -> dict[str, str]:
    try:
        rows = connection.execute(
            "SELECT principal_id, kind, label, created_at FROM principals "
            "ORDER BY principal_id"
        ).fetchall()
    except StoreError as error:
        raise VerificationError("authority_value_invalid") from error
    principals: dict[str, str] = {}
    for principal_id, kind, label, created_at in rows:
        if (
            kind not in ("human", "workload")
            or not _valid_label(label)
            or not _canonical_timestamp(created_at)
        ):
            raise VerificationError("authority_value_invalid")
        principals[cast(str, principal_id)] = cast(str, kind)
    return principals


def _verify_credentials(connection: StoreConnection) -> dict[str, str]:
    """A credential row's values.

    ``principal_id`` is selected here and nowhere else in this phase. It is
    the column ``cairn.authority.credentials.authenticate`` and
    ``gate._stored_credential_uuid`` both refuse as
    ``credential_uuid_malformed``, and from slice 5 it sits on the
    authentication path of every request — so without this an operator whose
    every request fails would run ``cairn verify`` and be told the catalogue
    is clean, which is finding A's argument one table over.

    Deliberately not added to ``_verify_principals``. ``principals.principal_id``
    is the parent of five foreign keys — ``credentials``, ``grants``
    (twice), ``assertions``, ``facts.promoted_by`` and
    ``fact_invalidations`` — and the engine's foreign-key check has already
    proven every child value equals a parent value. Validating it there would
    therefore make all five of those downstream checks unreachable, turning
    proven checks into dead code and their tamper cases into tests that pass
    for a different reason. Measured, not assumed: see the fix-wave report.
    A principal referenced by nothing is the only row that check would add,
    and no command ever reads one, so it cannot fail while verify says clean.
    """
    try:
        rows = connection.execute(
            "SELECT credential_id, principal_id, verifier, created_at, expires_at "
            "FROM credentials ORDER BY credential_id"
        ).fetchall()
    except StoreError as error:
        raise VerificationError("authority_value_invalid") from error
    credentials: dict[str, str] = {}
    for credential_id, principal_id, verifier, created_at, expires_at in rows:
        if type(verifier) is not bytes or len(verifier) != 32:
            raise VerificationError("authority_verifier_invalid")
        # ck_credentials_credential_id is the same shape-only GLOB the grant
        # columns carry; principal_id has no CHECK of its own at all, only
        # the foreign key.
        if not _canonical_uuid(credential_id) or not _canonical_uuid(principal_id):
            raise VerificationError("authority_value_invalid")
        if not _canonical_timestamp(created_at) or (
            expires_at is not None and not _canonical_timestamp(expires_at)
        ):
            raise VerificationError("authority_value_invalid")
        credentials[cast(str, credential_id)] = cast(str, created_at)
    return credentials


def _verify_grants(
    connection: StoreConnection, principals: dict[str, str]
) -> dict[str, str]:
    """A grant row's values, checked against what ``gate._row_to_grant``
    refuses at read time.

    Those three reading guards — ``_stored_grant_uuid``,
    ``_stored_grant_operations``/``_stored_grant_classifications`` and
    ``_stored_grant_segments`` — each exist because a ``grants`` CHECK
    constrains shape without constraining meaning, and each names this phase
    as the detector an operator is meant to reach for. Without the same three
    checks here, a catalogue holding such a row fails every authorising
    command with ``invalid_request`` while ``cairn verify`` reports it clean,
    which is the one answer verification must never give.
    """
    try:
        rows = connection.execute(
            "SELECT grant_id, principal_id, scope_segments, operations, "
            "read_clearance, write_classifications, delegable_operations, "
            "issued_by, expires_at, created_at FROM grants ORDER BY grant_id"
        ).fetchall()
    except StoreError as error:
        raise VerificationError("authority_value_invalid") from error
    grants: dict[str, str] = {}
    for (
        grant_id,
        principal_id,
        scope_segments,
        operations,
        read_clearance,
        write_classifications,
        delegable_operations,
        issued_by,
        expires_at,
        created_at,
    ) in rows:
        segments = _canonical_json_array(scope_segments)
        if segments is None:
            raise VerificationError("authority_json_not_canonical")
        # ck_grants_scope_segments bounds the array and its length and says
        # nothing about the elements. The verifier checks each segment.
        if not _valid_scope_segments(segments):
            raise VerificationError("authority_value_invalid")
        operation_values = _canonical_string_set(operations)
        classification_values = _canonical_string_set(write_classifications)
        if operation_values is None or classification_values is None:
            raise VerificationError("authority_json_not_canonical")
        delegable_values: list[str] | None = None
        if delegable_operations is not None:
            delegable_values = _canonical_string_set(delegable_operations)
            if delegable_values is None:
                raise VerificationError("authority_json_not_canonical")
        # Canonicality and sortedness are not membership: the three enum-
        # valued JSON columns have no IN-list CHECK to re-derive, so a
        # spelling outside the closed set survives every constraint and only
        # fails when a command reads it.
        if (
            _outside_set(operation_values, _GRANT_OPERATIONS)
            or _outside_set(classification_values, _CLASSIFICATIONS)
            or (
                delegable_values is not None
                and _outside_set(delegable_values, _GRANT_OPERATIONS)
            )
        ):
            raise VerificationError("authority_value_invalid")
        has_grant_manage = "grant-manage" in operation_values
        if has_grant_manage != (delegable_values is not None) or (
            delegable_values is not None and "grant-manage" in delegable_values
        ):
            raise VerificationError("authority_delegable_inconsistent")
        # The three UUID columns: their GLOBs constrain shape only, and the
        # dashes are not pinned to the canonical positions.
        if (
            not _canonical_uuid(grant_id)
            or not _canonical_uuid(principal_id)
            or (issued_by is not None and not _canonical_uuid(issued_by))
        ):
            raise VerificationError("authority_value_invalid")
        if read_clearance not in _CLASSIFICATIONS:
            raise VerificationError("authority_value_invalid")
        if not _canonical_timestamp(created_at) or (
            expires_at is not None and not _canonical_timestamp(expires_at)
        ):
            raise VerificationError("authority_value_invalid")
        if principals.get(cast(str, principal_id)) == "workload" and expires_at is None:
            raise VerificationError("authority_workload_expiry_missing")
        grants[cast(str, grant_id)] = cast(str, created_at)
    return grants


def _outside_set(values: list[str], allowed: tuple[str, ...]) -> bool:
    return any(value not in allowed for value in values)


def _verify_credential_revocations(
    connection: StoreConnection, credentials: dict[str, str]
) -> None:
    try:
        rows = connection.execute(
            "SELECT credential_id, revoked_at FROM credential_revocations"
        ).fetchall()
    except StoreError as error:
        raise VerificationError("authority_value_invalid") from error
    for credential_id, revoked_at in rows:
        if not _canonical_timestamp(revoked_at):
            raise VerificationError("authority_value_invalid")
        created_at = credentials.get(cast(str, credential_id))
        if created_at is not None and cast(str, revoked_at) < created_at:
            raise VerificationError("authority_revocation_inconsistent")


def _verify_grant_revocations(
    connection: StoreConnection, grants: dict[str, str]
) -> None:
    try:
        rows = connection.execute(
            "SELECT grant_id, revoked_at FROM grant_revocations"
        ).fetchall()
    except StoreError as error:
        raise VerificationError("authority_value_invalid") from error
    for grant_id, revoked_at in rows:
        if not _canonical_timestamp(revoked_at):
            raise VerificationError("authority_value_invalid")
        created_at = grants.get(cast(str, grant_id))
        if created_at is not None and cast(str, revoked_at) < created_at:
            raise VerificationError("authority_revocation_inconsistent")


def _verify_custody(
    connection: StoreConnection,
    events: dict[str, AuditEvent],
    descriptor_evidence: dict[str, str],
    receipted: set[tuple[str, str, str, str]],
) -> _CustodyInventory:
    """Verify assertions, facts, invalidations, evidence, payload copies and
    the two outbox queues in the same snapshot. Read the evidence outbox
    in pages. Check Attic custody in this order: a payload for an
    external-custody record, a damaged payload, duplicate outbox entries,
    disagreement between the copies, and custody lost.

    The order is a dependency order, not a preference. Evidence records name
    assertions, facts name both, invalidations name facts, and the outbox rows
    name evidence and facts — so each phase returns the realms and values the
    next one needs to cross-check against, and a reference can only ever be
    judged against a row already verified.

    What this phase deliberately does not do is re-derive what
    the engine's foreign-key check has already proven in ``_verify_engine``. An
    invalidation for a missing fact, an orphan outbox row and a
    ``superseded_by`` naming no fact are all reported there as
    ``foreign_key_failed``; a second check of the same thing here could not be
    proven by deleting it, because the foreign-key phase would fail the test
    either way. Every reference check below is therefore about agreement the
    schema cannot express — realm agreement, digest agreement, and a
    ``mutation_id`` with no foreign key by design.
    """
    assertions, authors = _verify_assertions(connection)
    evidence = _verify_evidence_records(connection, assertions)
    facts = _verify_facts(connection, assertions, authors, evidence)
    invalidations, supersession = _verify_invalidations(
        connection, facts, events, receipted
    )
    _verify_descriptors(connection, facts, descriptor_evidence)
    _verify_derived_descriptors(connection, facts, events)
    mutations = _audit_mutation_ids(events)
    outbox_depth = _paged_evidence_outbox(connection, evidence, mutations)
    _verify_attic_payloads(connection, evidence)
    _verify_outbox_unique(connection)
    _verify_copies_agree(connection)
    _verify_custody_held(connection)
    projection_outbox_depth = _verify_projection_outbox(connection, mutations)
    # Last, so a row's own fault is reported before its accounting.
    _verify_facts_accounted(facts, events)
    return _CustodyInventory(
        assertion_count=len(assertions),
        fact_count=len(facts),
        invalidation_count=invalidations,
        supersession=supersession,
        evidence_count=len(evidence),
        evidence_outbox_depth=outbox_depth,
        projection_outbox_depth=projection_outbox_depth,
    )


def _audit_mutation_ids(events: dict[str, AuditEvent]) -> set[str]:
    """Every mutation identity the verified audit chain attests to (P-17).

    The outbox tables carry ``mutation_id`` without a foreign key precisely so
    that a row whose mutation never happened is detectable rather than
    structurally impossible. These identities come from events already parsed
    and hash-chained by ``_verify_audit``, so membership here also settles the
    column's form: a value that is not a canonical UUID cannot be in this set.
    """
    return {
        str(event.draft.mutation_id)
        for event in events.values()
        if event.draft.mutation_id is not None
    }


def _verify_assertions(
    connection: StoreConnection,
) -> tuple[dict[str, str], dict[str, str]]:
    """Each assertion's realm, and its principal."""
    try:
        rows = connection.execute(
            f"SELECT assertion_id, realm_id, {connection.octets('scope_segments')}, "
            "classification, source_type, principal_id, observed_at, "
            f"{connection.octets('metadata')}, recorded_at FROM assertions "
            "ORDER BY assertion_id"
        ).fetchall()
    except StoreError as error:
        raise VerificationError("custody_value_invalid") from error
    assertions: dict[str, str] = {}
    authors: dict[str, str] = {}
    for (
        assertion_id,
        realm_id,
        scope_segments,
        classification,
        source_type,
        principal_id,
        observed_at,
        metadata,
        recorded_at,
    ) in rows:
        _verify_scope_segments(scope_segments)
        if metadata is not None and not _canonical_json_column(metadata):
            raise VerificationError("custody_json_not_canonical")
        if (
            not _canonical_uuid(assertion_id)
            # principals.principal_id is validated nowhere else: _verify_
            # principals reads the row but never its identity, so a
            # malformed-but-schema-legal one would otherwise survive here.
            or not _canonical_uuid(principal_id)
            or classification not in ("public", "internal", "restricted")
            or source_type not in ("agent-claim", "verified-check", "human")
            or not _canonical_timestamp(recorded_at)
            or (observed_at is not None and not _canonical_timestamp(observed_at))
        ):
            raise VerificationError("custody_value_invalid")
        assertions[cast(str, assertion_id)] = cast(str, realm_id)
        authors[cast(str, assertion_id)] = cast(str, principal_id)
    return assertions, authors


def _verify_evidence_records(
    connection: StoreConnection, assertions: dict[str, str]
) -> dict[str, _StoredEvidence]:
    try:
        rows = connection.execute(
            f"SELECT evidence_id, realm_id, {connection.octets('scope_segments')}, "
            "classification, payload_digest, assertion_id, payload_length, "
            f"{connection.octet_length('external_uri')}, recorded_at "
            "FROM evidence_records ORDER BY evidence_id"
        ).fetchall()
    except StoreError as error:
        raise VerificationError("custody_value_invalid") from error
    evidence: dict[str, _StoredEvidence] = {}
    for (
        evidence_id,
        realm_id,
        scope_segments,
        classification,
        payload_digest,
        assertion_id,
        payload_length,
        uri_length,
        recorded_at,
    ) in rows:
        _verify_scope_segments(scope_segments)
        # The URI itself is never read, only its octet length: it is not the
        # verifier's to disclose, and length() answers the only question this
        # phase asks of it. Its own CHECK excludes whitespace and control
        # characters, so unlike the canonical-JSON columns above there is no
        # undecodable-byte gap left behind by reading it this way.
        exact = (
            assertion_id is not None
            and payload_length is not None
            and uri_length is None
        )
        external = (
            assertion_id is None and payload_length is None and uri_length is not None
        )
        if exact == external:
            raise VerificationError("custody_custody_form_invalid")
        if (
            not _canonical_uuid(evidence_id)
            or not _digest(payload_digest)
            or classification not in ("public", "internal", "restricted")
            or not _canonical_timestamp(recorded_at)
            or (exact and not 1 <= cast(int, payload_length) <= 1048576)
            or (external and not 1 <= cast(int, uri_length) <= 2048)
        ):
            raise VerificationError("custody_value_invalid")
        if _realm_disagrees(assertions.get(cast(str, assertion_id)), realm_id):
            raise VerificationError("custody_reference_invalid")
        evidence[cast(str, evidence_id)] = _StoredEvidence(
            realm_id=cast(str, realm_id),
            payload_digest=cast(bytes, payload_digest),
            payload_length=cast("int | None", payload_length),
        )
    return evidence


def _verify_facts(
    connection: StoreConnection,
    assertions: dict[str, str],
    authors: dict[str, str],
    evidence: dict[str, _StoredEvidence],
) -> dict[str, _StoredFact]:
    try:
        rows = connection.execute(
            f"SELECT fact_id, realm_id, {connection.octets('scope_segments')}, "
            f"{connection.octet_length('body')}, trust, classification, assertion_id, "
            "derived_from, promoted_by, evidence_id, valid_from, valid_to, "
            "recorded_at FROM facts ORDER BY fact_id"
        ).fetchall()
    except StoreError as error:
        raise VerificationError("custody_value_invalid") from error
    facts: dict[str, _StoredFact] = {}
    lineage: list[tuple[str, str]] = []
    for (
        fact_id,
        realm_id,
        scope_segments,
        body_length,
        trust,
        classification,
        assertion_id,
        derived_from,
        promoted_by,
        evidence_id,
        valid_from,
        valid_to,
        recorded_at,
    ) in rows:
        _verify_scope_segments(scope_segments)
        # The body is never selected, only measured: verification must not
        # handle fact bodies. ``_unreadable_texts`` judges its encoding.
        ingested = (
            assertion_id is not None
            and derived_from is None
            and promoted_by is None
            and evidence_id is None
        )
        promoted = (
            assertion_id is None
            and derived_from is not None
            and promoted_by is not None
            and evidence_id is not None
        )
        if ingested == promoted:
            raise VerificationError("custody_provenance_invalid")
        if (
            not _canonical_uuid(fact_id)
            or (promoted and not _canonical_uuid(promoted_by))
            or not 1 <= cast(int, body_length) <= 65536
            or trust not in ("candidate", "validated", "failed-approach")
            or classification not in ("public", "internal", "restricted")
            or not _canonical_timestamp(recorded_at)
            or (valid_from is not None and not _canonical_timestamp(valid_from))
            or (valid_to is not None and not _canonical_timestamp(valid_to))
        ):
            raise VerificationError("custody_value_invalid")
        if (
            valid_from is not None
            and valid_to is not None
            and cast(str, valid_from) >= cast(str, valid_to)
        ):
            raise VerificationError("custody_temporal_invalid")
        if _realm_disagrees(assertions.get(cast(str, assertion_id)), realm_id):
            raise VerificationError("custody_reference_invalid")
        if _realm_disagrees(_evidence_realm(evidence, evidence_id), realm_id):
            raise VerificationError("custody_reference_invalid")
        if promoted:
            lineage.append((cast(str, derived_from), cast(str, realm_id)))
        facts[cast(str, fact_id)] = _StoredFact(
            realm_id=cast(str, realm_id),
            recorded_at=cast(str, recorded_at),
            action_code="promote" if promoted else "ingest",
            principal_id=(
                cast(str, promoted_by)
                if promoted
                else authors.get(cast(str, assertion_id))
            ),
            assertion_id=cast("str | None", assertion_id),
        )

    # Deferred: a source may sort after the fact derived from it, so realm
    # agreement along the lineage can only be judged once every fact is known.
    for derived_from, realm_id in lineage:
        source = facts.get(derived_from)
        if source is not None and source.realm_id != realm_id:
            raise VerificationError("custody_reference_invalid")
    return facts


def _verify_facts_accounted(
    facts: dict[str, _StoredFact], events: dict[str, AuditEvent]
) -> None:
    """Every fact is named by an audited write of its principal and realm.

    Retrieval serves a fact for its row alone. One function writes the rows,
    for an ingest (``remember`` and a session's turn commit among them) or a
    promotion (an accepted proposal among them), and each records an allowed
    event of that action on the fact's realm chain, in the same transaction,
    naming the fact and its principal. The provenance says which action to
    expect, because the first promotions named their source facts too. An
    ingest's event also names the one assertion it wrote, which every fact of
    it points at. What the row says beyond that is the custody digest's
    (``_verify_custody_digests``), which only a version-three event carries.
    """
    accounted = {
        action_code: _audited_facts(events, action_code)
        for action_code in ("ingest", "promote")
    }
    asserted = {
        (str(fact_id), str(assertion_id), draft.chain_identity, str(draft.principal_id))
        for event in events.values()
        if _commits(draft := event.draft, "ingest")
        for assertion_id in draft.affected_assertion_ids
        for fact_id in draft.affected_fact_ids
    }
    for fact_id, fact in facts.items():
        if (fact.realm_id, fact.principal_id) not in accounted[fact.action_code].get(
            fact_id, ()
        ):
            raise VerificationError("custody_fact_unaccounted")
        # One event must say all of it: two that each say a part do not add up.
        if fact.assertion_id is not None and (
            (fact_id, fact.assertion_id, fact.realm_id, fact.principal_id)
            not in asserted
        ):
            raise VerificationError("custody_fact_unaccounted")


def _verify_invalidations(
    connection: StoreConnection,
    facts: dict[str, _StoredFact],
    events: dict[str, AuditEvent],
    receipted: set[tuple[str, str, str, str]],
) -> tuple[int, SupersessionCheck]:
    try:
        rows = connection.execute(
            "SELECT fact_id, invalidated_at, principal_id, superseded_by, "
            f"{connection.octet_length('reason')} FROM fact_invalidations ORDER BY fact_id"
        ).fetchall()
    except StoreError as error:
        raise VerificationError("custody_value_invalid") from error
    # Retrieval suppresses a fact for its row here alone, so every row has to
    # be one an audited correction wrote: a standalone invalidate, a
    # ``correct``, or a superseding ``remember``'s child, all of which record
    # an ``invalidate`` naming the fact and the row's principal.
    accounted = _audited_facts(events, "invalidate")
    for fact_id, invalidated_at, principal_id, superseded_by, reason_length in rows:
        if (
            not _canonical_uuid(principal_id)
            or not _canonical_timestamp(invalidated_at)
            or not 1 <= cast(int, reason_length) <= 4096
        ):
            raise VerificationError("custody_value_invalid")
        fact = facts.get(cast(str, fact_id))
        if fact is None:
            continue
        # Canonical timestamps sort lexicographically, which is only sound
        # because the canonicality of both has just been established.
        if cast(str, invalidated_at) < fact.recorded_at:
            raise VerificationError("custody_temporal_invalid")
        superseded = (
            None if superseded_by is None else facts.get(cast(str, superseded_by))
        )
        if superseded is not None and superseded.realm_id != fact.realm_id:
            raise VerificationError("custody_reference_invalid")
        # Last, so a row's own fault is reported before its accounting.
        if (fact.realm_id, principal_id) not in accounted.get(cast(str, fact_id), ()):
            raise VerificationError("custody_invalidation_unaccounted")
        # The writer gives the row and its stored result one time, and stores
        # both or neither, so a result that is gone fails here as well. A row
        # and a result changed together still agree; the custody digest of a
        # version-three event covers both.
        if (fact_id, fact.realm_id, principal_id, invalidated_at) not in receipted:
            raise VerificationError("custody_invalidation_unaccounted")
    return len(rows), supersession_check(
        {cast(str, row[0]): cast("str | None", row[3]) for row in rows}
    )


def _verify_custody_present(events: dict[str, AuditEvent]) -> CustodyCoverage:
    """``CustodyCoverage`` of ``events``, which holds each chain in its
    sequence."""
    coverage = CustodyCoverage()
    for event in events.values():
        coverage.add(event)
    return coverage


def _verify_custody_digests(
    connection: StoreConnection,
    events: dict[str, AuditEvent],
    results: dict[str, StoredResult],
    proven: dict[TextKey, bytes] | None = None,
) -> None:
    """Every mutation's custody digest is that of the rows its event names and
    of its stored result (``cairn.catalogue.custody_binding``). Read in batches of
    events that name ``READ_ROWS`` rows, or one event that names more.
    ``proven``, when given, receives the SHA-256 the digests prove of each
    text they cover."""
    batch: list[tuple[AuditEvent, tuple[RowKey, ...]]] = []
    size = 0
    for event in events.values():
        # A checkpoint names no row: ``_verify_checkpoint`` judges it.
        if event.draft.custody_digest is None or not commits_custody(event.draft):
            continue
        rows = covered_rows(event.draft)
        if batch and size + len(rows) > READ_ROWS:
            _verify_custody_batch(connection, batch, results, proven)
            batch, size = [], 0
        batch.append((event, rows))
        size += len(rows)
    _verify_custody_batch(connection, batch, results, proven)


def _verify_custody_batch(
    connection: StoreConnection,
    batch: list[tuple[AuditEvent, tuple[RowKey, ...]]],
    results: dict[str, StoredResult],
    proven: dict[TextKey, bytes] | None,
) -> None:
    try:
        stored = read_rows(connection, (row for _, rows in batch for row in rows))
        undamaged: dict[RowKey, Row] | None = None
        for event, rows in batch:
            draft = event.draft
            mutation_id = str(draft.mutation_id)
            result = results.get(mutation_id)
            if result is None or not all(row in stored for row in rows):
                raise VerificationError("custody_binding_mismatch", event=event)
            agreeing: Mapping[RowKey, Row] = stored
            if custody_digest(rows, stored, mutation_id, result) != (
                draft.custody_digest
            ):
                # A text that is not valid UTF-8 is ``_unreadable_texts``'s to
                # report, and a start does not refuse one. Its kept hash takes
                # its place here, so that the digest finds any other change. A
                # text that can be read never gets that: it was changed.
                if undamaged is None:
                    undamaged = _with_kept_hashes(connection, stored)
                agreeing = undamaged
                if custody_digest(rows, undamaged, mutation_id, result) != (
                    draft.custody_digest
                ):
                    raise VerificationError("custody_binding_mismatch", event=event)
            if proven is not None:
                proven.update(text_hashes(rows, agreeing))
    except StoreError as error:
        raise _custody_failure(error, "custody_value_invalid") from error


def _checkpoint_digests(
    connection: StoreConnection,
    coverage: CustodyCoverage,
    results: dict[str, StoredResult],
) -> dict[str, bytes]:
    """By realm, the digest of the checkpoint that its unbound mutations get."""
    try:
        return {
            realm: checkpoint_digest(
                connection, covered_by_checkpoint(drafts), lambda _: results
            )
            for realm, drafts in coverage.unbound.items()
        }
    except StoreError as error:
        raise _custody_failure(error, "custody_value_invalid") from error


def _verify_checkpoint(
    connection: StoreConnection,
    event: AuditEvent,
    covered: Covered,
    results: Callable[[Sequence[str]], Mapping[str, StoredResult]],
    proven: dict[TextKey, bytes] | None,
) -> None:
    """A checkpoint's digest is that of what it covers, judged as
    ``_verify_custody_batch`` judges a mutation's: only a text that is not
    valid UTF-8 may have its kept hash in its place."""
    for kept in (False, True):
        hashes: dict[TextKey, bytes] | None = None if proven is None else {}
        try:
            found = checkpoint_digest(
                connection,
                covered,
                results,
                partial(_checkpoint_page, connection, kept, hashes),
            )
        except StoreError as error:
            raise _custody_failure(error, "custody_value_invalid") from error
        if found == event.draft.custody_digest:
            if proven is not None and hashes is not None:
                proven.update(hashes)
            return
    raise VerificationError("custody_binding_mismatch", event=event)


def _checkpoint_page(
    connection: StoreConnection,
    kept: bool,
    hashes: dict[TextKey, bytes] | None,
    stored: dict[RowKey, Row],
) -> Mapping[RowKey, Row]:
    """A page of a checkpoint's rows, with the kept hashes of damaged texts if
    ``kept``. ``hashes``, when given, receives the SHA-256 of each text."""
    judged = _with_kept_hashes(connection, stored) if kept else stored
    if hashes is not None:
        hashes.update(text_hashes(judged, judged))
    return judged


def verify_written_checkpoint(
    connection: StoreConnection, custody: VerifiedCustody, realm: str
) -> None:
    """In the transaction that wrote the realm's checkpoint: the one event
    after the head that ``custody`` verified is a checkpoint, and its digest
    is that of the rows and the stored results as they are now. Of those
    before that head, nothing is read again: the chain's hash fixes them."""
    chain = (ChainKind.REALM.value, realm)
    sequence, head = custody.heads[chain]
    try:
        rows = connection.execute(
            "SELECT event_hash, canonical_event FROM audit_events "
            "WHERE chain_kind = ? AND chain_identity = ? AND sequence > ? "
            "ORDER BY sequence",
            (*chain, sequence),
        ).fetchall()
    except StoreError as error:
        raise _custody_failure(error, "audit_event_invalid") from error
    if len(rows) != 1:
        raise VerificationError("audit_chain_invalid")
    try:
        event = parse_canonical_audit_bytes(rows[0][1])
        event_hash = hash_audit_event(event)
    except AuditValueError as error:
        raise VerificationError("audit_event_invalid") from error
    if (event.sequence, event.previous_hash, event_hash) != (
        sequence + 1,
        head,
        rows[0][0],
    ):
        raise VerificationError("audit_chain_invalid", event=event)
    known = len(custody.coverage.checkpoints)
    custody.coverage.add(event)
    if len(custody.coverage.checkpoints) != known + 1:
        raise VerificationError("custody_checkpoint_invalid", event=event)
    written, covered = custody.coverage.checkpoints[-1]
    _verify_checkpoint(
        connection, written, covered, partial(read_results, connection), None
    )


def _with_kept_hashes(
    connection: StoreConnection, stored: dict[RowKey, Row]
) -> dict[RowKey, Row]:
    """``stored`` with the kept hash, where there is one, of each text that is
    not valid UTF-8."""
    damaged: set[TextKey] = set()
    for table, text, read in (
        ("facts", "body", _bodies_valid),
        ("fact_invalidations", "reason", _reasons_valid),
    ):
        keys = [key for found, key in stored if found == table]
        for start in range(0, len(keys), READ_ROWS):
            for key, valid in read(connection, keys[start : start + READ_ROWS]):
                # The store gives a boolean as 1 or 0.
                if valid != 1:
                    damaged.add((key, text))
    kept = kept_text_hashes(connection, sorted({key for key, _ in damaged}))
    return with_text_hashes(
        stored, {text: sha256 for text, sha256 in kept.items() if text in damaged}
    )


def _bodies_valid(connection: StoreConnection, keys: Sequence[str]) -> list[Any]:
    placeholders = ", ".join("?" for _ in keys)
    return connection.execute(
        "SELECT fact_id, encode(body, 'hex') ~ ? "
        f"FROM facts WHERE fact_id IN ({placeholders})",
        (UTF8_HEX, *keys),
    ).fetchall()


def _reasons_valid(connection: StoreConnection, keys: Sequence[str]) -> list[Any]:
    placeholders = ", ".join("?" for _ in keys)
    return connection.execute(
        "SELECT fact_id, encode(reason, 'hex') ~ ? "
        f"FROM fact_invalidations WHERE fact_id IN ({placeholders})",
        (UTF8_HEX, *keys),
    ).fetchall()


def _hash_page(connection: StoreConnection, text: str, after: str) -> list[Any]:
    return connection.execute(
        "SELECT fact_id, sha256 FROM text_hashes "
        "WHERE text = ? AND fact_id > ? ORDER BY fact_id LIMIT ?",
        (text, after, _PAGE_ROWS),
    ).fetchall()


def _verify_text_hashes(
    connection: StoreConnection, proven: dict[TextKey, bytes]
) -> None:
    """``cairn.text_hashes`` holds the hash of each text in ``proven``, which
    this consumes, and no other row: one that no custody digest covers proves
    nothing, and stops the write that would add the row for its text."""
    faults: list[tuple[str, str, TextHashFault]] = []
    for text in ("body", "reason"):
        # Sorts before every fact_id.
        after = ""
        while True:
            try:
                page = _hash_page(connection, text, after)
            except StoreError as error:
                raise _custody_failure(error, "custody_value_invalid") from error
            if not page:
                break
            for fact_id, sha256 in page:
                expected = proven.pop((fact_id, text), None)
                if expected is None:
                    faults.append((fact_id, text, "uncovered"))
                elif sha256 != expected:
                    faults.append((fact_id, text, "wrong"))
            after = cast(str, page[-1][0])
    faults.extend((fact_id, text, "missing") for fact_id, text in proven)
    if faults:
        raise TextHashError(tuple(sorted(faults)))


def _body_page(connection: StoreConnection, after: str) -> list[Any]:
    return connection.execute(
        "SELECT fact_id, encode(body, 'hex') ~ ? FROM facts "
        "WHERE fact_id > ? ORDER BY fact_id LIMIT ?",
        (UTF8_HEX, after, _PAGE_ROWS),
    ).fetchall()


def _reason_page(connection: StoreConnection, after: str) -> list[Any]:
    return connection.execute(
        "SELECT fact_id, encode(reason, 'hex') ~ ? FROM fact_invalidations "
        "WHERE fact_id > ? ORDER BY fact_id LIMIT ?",
        (UTF8_HEX, after, _PAGE_ROWS),
    ).fetchall()


def _unreadable_texts(connection: StoreConnection) -> UnreadableTexts:
    """The fact bodies and invalidation reasons that are not valid UTF-8.
    The server judges each value and only keys and verdicts cross, so no
    text leaves the database."""
    found: list[list[str]] = []
    for read_page in (_body_page, _reason_page):
        keys: list[str] = []
        found.append(keys)
        # Sorts before every fact_id, which custody has found canonical.
        after = ""
        while True:
            try:
                page = read_page(connection, after)
            except StoreError as error:
                raise _custody_failure(error, "custody_value_invalid") from error
            if not page:
                break
            # The store gives a boolean as 1 or 0.
            keys.extend(cast(str, key) for key, valid in page if valid != 1)
            after = cast(str, page[-1][0])
    bodies, reasons = found
    facts = sorted({*bodies, *reasons})
    return UnreadableTexts(
        len(bodies), len(reasons), len(facts), tuple(facts[:UNREADABLE_NAMED])
    )


def _commits(draft: AuditDraft, action_code: str) -> bool:
    """Whether an event records a committed ``action_code`` mutation:
    allowed, on a realm chain. A replay names the original mutation and
    wrote nothing."""
    return (
        draft.chain_kind == ChainKind.REALM
        and draft.action_kind == ActionKind.DATA
        and draft.action_code == action_code
        and draft.outcome == Outcome.ALLOW
        and draft.mutation_id is not None
        and draft.replay_of_mutation_id is None
    )


def _audited_facts(
    events: dict[str, AuditEvent], action_code: str
) -> dict[str, set[tuple[str, str]]]:
    """The realm and principal of each committed ``action_code`` event that
    names a fact, keyed by that fact. A replay wrote nothing, so it accounts
    for no row."""
    accounted: dict[str, set[tuple[str, str]]] = {}
    for event in events.values():
        draft = event.draft
        if not _commits(draft, action_code) or draft.principal_id is None:
            continue
        for fact_id in draft.affected_fact_ids:
            accounted.setdefault(str(fact_id), set()).add(
                (draft.chain_identity, str(draft.principal_id))
            )
    return accounted


def _collect_descriptor_evidence(
    result: dict[str, Any],
    result_schema: object,
    event: AuditEvent,
    evidence: dict[str, str],
) -> None:
    """An ingest's stored ``descriptor_sha256``: per described fact of that
    ingest, sorted, the SHA-256 of the descriptor bytes it wrote. Collected
    only from an assertion result whose original event is a successful
    realm ``ingest`` naming exactly the result's assertion and facts, so a
    stored result cannot claim a fact another ingest wrote: the event is
    hash-chained, and binds the stored result only from version three on
    (``_verify_custody_digests``). A fact claimed by
    two results, or not one of that event's facts, is
    ``idempotency_invalid``."""
    entries = result["descriptor_sha256"]
    fact_ids = result.get("fact_ids")
    draft = event.draft
    if (
        result_schema != "cairn.authority.assertion/v1"
        or draft.chain_kind != ChainKind.REALM
        or draft.action_kind != ActionKind.DATA
        or draft.action_code != "ingest"
        or draft.outcome != Outcome.ALLOW
        or draft.reason_code != "assertion_ingested"
        or [result.get("assertion_id")]
        != [str(identity) for identity in draft.affected_assertion_ids]
        or fact_ids != [str(identity) for identity in draft.affected_fact_ids]
    ):
        raise VerificationError("idempotency_invalid")
    if not isinstance(entries, list) or not entries or not isinstance(fact_ids, list):
        raise VerificationError("idempotency_invalid")
    seen: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"fact_id", "sha256"}:
            raise VerificationError("idempotency_invalid")
        fact_id, sha256 = entry["fact_id"], entry["sha256"]
        if (
            not _canonical_uuid(fact_id)
            or fact_id not in fact_ids
            or fact_id in evidence
            or not isinstance(sha256, str)
            or len(sha256) != 64
            or sha256.strip("0123456789abcdef")
        ):
            raise VerificationError("idempotency_invalid")
        evidence[fact_id] = sha256
        seen.append(fact_id)
    if seen != sorted(seen):
        raise VerificationError("idempotency_invalid")


def _descriptor_page(connection: StoreConnection, after: object) -> list[Any]:
    if after is None:
        return connection.execute(
            "SELECT d.fact_id, octet_length(d.descriptor), "
            "d.recorded_at = f.recorded_at, f.assertion_id IS NOT NULL "
            "FROM fact_descriptors d "
            "JOIN facts f ON f.fact_id = d.fact_id ORDER BY d.fact_id LIMIT ?",
            (_PAGE_ROWS,),
        ).fetchall()
    return connection.execute(
        "SELECT d.fact_id, octet_length(d.descriptor), "
        "d.recorded_at = f.recorded_at, f.assertion_id IS NOT NULL "
        "FROM fact_descriptors d "
        "JOIN facts f ON f.fact_id = d.fact_id WHERE d.fact_id > ? "
        "ORDER BY d.fact_id LIMIT ?",
        (after, _PAGE_ROWS),
    ).fetchall()


def _descriptor_range(connection: StoreConnection, span: "_Span") -> dict[object, Any]:
    """The table has no CHECK on a descriptor's length, and the scope-index
    rebuild reads committed state, so a row can be here that the metadata
    page did not hold: the join gives NULL for one over the bound, whose
    key ``_matched`` still sees."""
    if span.after is None:
        rows = connection.execute(
            "SELECT k.fact_id, d.descriptor FROM fact_descriptors k "
            "LEFT JOIN fact_descriptors d ON d.fact_id = k.fact_id "
            "AND CAST(octet_length(d.descriptor) AS bigint) <= ? "
            "WHERE k.fact_id <= ? ORDER BY k.fact_id",
            (descriptor_rules.MAX_DESCRIPTOR_BYTES, span.last),
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT k.fact_id, d.descriptor FROM fact_descriptors k "
            "LEFT JOIN fact_descriptors d ON d.fact_id = k.fact_id "
            "AND CAST(octet_length(d.descriptor) AS bigint) <= ? "
            "WHERE k.fact_id > ? AND k.fact_id <= ? ORDER BY k.fact_id",
            (descriptor_rules.MAX_DESCRIPTOR_BYTES, span.after, span.last),
        ).fetchall()
    return _matched(rows, span)


def _verify_descriptors(
    connection: StoreConnection,
    facts: dict[str, _StoredFact],
    evidence: dict[str, str],
) -> None:
    """``fact_descriptors``, paged in the verification snapshot like the
    other custody reads, each length checked before any descriptor bytes
    are fetched. A row must be the canonical bytes of a legal descriptor
    (the shared rules of ``cairn.catalogue.descriptors``, else
    ``custody_value_invalid``), of an ingested fact, at exactly that fact's
    ``recorded_at`` (compared in SQL), and must match exactly the SHA-256 the ingest that
    wrote the fact recorded for it in its stored result (else
    ``custody_reference_invalid``): a row with no such record, a record
    with no row, and changed bytes all fail.

    What the binding proves: each row is the one the fact's own ingest
    committed with it, in the same transaction. What it does not: a row and
    the idempotency record rewritten consistently are not detected here. The
    custody digest of a version-three event covers the record's result and
    finds that (``_verify_custody_digests``)."""
    pending = dict(evidence)
    after: object = None
    while True:
        try:
            page = _descriptor_page(connection, after)
        except StoreError as error:
            raise _custody_failure(error, "custody_value_invalid") from error
        if not page:
            break
        # Only bounded values cross: the key (the fact's, 36 characters by
        # its CHECK), a length, and two flags computed in SQL, so neither
        # the row's own timestamp text nor any descriptor byte is fetched
        # before the whole page is judged.
        for fact_id, length, same_time, ingested in page:
            if (
                type(length) is not int
                or not descriptor_rules.MIN_DESCRIPTOR_BYTES
                <= length
                <= descriptor_rules.MAX_DESCRIPTOR_BYTES
            ):
                raise VerificationError("custody_value_invalid")
            if (
                cast(str, fact_id) not in facts
                # The store gives a boolean as 1 or 0; NULL, a missing
                # fact time, is neither.
                or same_time != 1
                or ingested != 1
                or fact_id not in pending
            ):
                raise VerificationError("custody_reference_invalid")
        for span in _spans(after, [(row[0], row[1], True) for row in page]):
            try:
                fetched = _descriptor_range(connection, span)
            except StoreError as error:
                raise _custody_failure(error, "custody_value_invalid") from error
            for fact_id, (descriptor,) in fetched.items():
                if descriptor_rules.parse_stored(descriptor) is None:
                    raise VerificationError("custody_value_invalid")
                if descriptor_rules.digest(cast(bytes, descriptor)) != pending.pop(
                    cast(str, fact_id)
                ):
                    raise VerificationError("custody_reference_invalid")
        after = page[-1][0]
    if pending:
        raise VerificationError("custody_reference_invalid")


# Realm, fact, recorded time, principal and binding digest.
type _Binding = tuple[str, str, str, str, bytes]


def _derivation_events(events: dict[str, AuditEvent]) -> list[AuditEvent]:
    return [
        event
        for event in events.values()
        if event.draft.action_code == descriptor_rules.DERIVE_ACTION
    ]


def _derived_bindings(events: dict[str, AuditEvent]) -> Counter[_Binding]:
    """What each derivation event (``derive-descriptors``) attests: the
    realm, the one fact, its time, the attributed principal and the binding
    digest. An event of that action in any other form is one Cairn did not
    write: a local operator action (no credential verifier, no grant) at
    the realm's root scope, naming one fact, no source or target scope, no
    affected grant, no idempotency key and no mutation."""
    bound: Counter[_Binding] = Counter()
    for event in _derivation_events(events):
        draft = event.draft
        if (
            draft.chain_kind is not ChainKind.REALM
            or draft.action_kind is not ActionKind.ADMINISTRATION
            or draft.outcome is not Outcome.ALLOW
            or draft.reason_code != descriptor_rules.DERIVE_REASON
            or draft.principal_id is None
            or draft.credential_verifier_id is not None
            or draft.grant_id is not None
            or draft.requested_scope != Scope(draft.chain_identity, ())
            or draft.source_scope is not None
            or draft.target_scope is not None
            or len(draft.affected_fact_ids) != 1
            or draft.affected_grant_ids
            or draft.idempotency_key is not None
            or draft.mutation_id is not None
            or draft.command_digest is None
        ):
            raise VerificationError("custody_reference_invalid")
        bound[
            (
                draft.chain_identity,
                str(draft.affected_fact_ids[0]),
                canonical_timestamp(event.recorded_at),
                str(draft.principal_id),
                draft.command_digest,
            )
        ] += 1
    return bound


def _derived_page(
    connection: StoreConnection, after: tuple[str, str] | None
) -> list[Any]:
    if after is None:
        return connection.execute(
            "SELECT fact_id, recipe, principal_id, recorded_at, "
            "octet_length(descriptor) FROM fact_derived_descriptors "
            "ORDER BY fact_id, recipe LIMIT ?",
            (_PAGE_ROWS,),
        ).fetchall()
    return connection.execute(
        "SELECT fact_id, recipe, principal_id, recorded_at, "
        "octet_length(descriptor) FROM fact_derived_descriptors "
        "WHERE fact_id > ? OR (fact_id = ? AND recipe > ?) "
        "ORDER BY fact_id, recipe LIMIT ?",
        (after[0], after[0], after[1], _PAGE_ROWS),
    ).fetchall()


def _verify_derived_descriptors(
    connection: StoreConnection,
    facts: dict[str, _StoredFact],
    events: dict[str, AuditEvent],
) -> None:
    """``fact_derived_descriptors``, paged by key, each length checked before
    its bytes are fetched. A row must name a known recipe and an ingested
    fact, hold the canonical bytes of a legal descriptor
    (``custody_value_invalid`` otherwise), and be bound by exactly one
    derivation event in the fact's realm chain, at the row's own time, for
    that fact, naming the row's principal, whose digest
    (``descriptor_rules.derived_binding``) covers the fact, the recipe, the
    principal and the bytes; an event that binds no row fails too
    (``custody_reference_invalid``)."""
    pending = _derived_bindings(events)
    after: tuple[str, str] | None = None
    while True:
        try:
            page = _derived_page(connection, after)
        except StoreError as error:
            raise _custody_failure(error, "custody_value_invalid") from error
        if not page:
            break
        for fact_id, recipe, principal_id, recorded_at, length in page:
            if (
                type(length) is not int
                or not descriptor_rules.MIN_DESCRIPTOR_BYTES
                <= length
                <= descriptor_rules.MAX_DESCRIPTOR_BYTES
                or recipe not in descriptor_rules.DERIVED_RECIPES
                or type(principal_id) is not str
                or type(recorded_at) is not str
            ):
                raise VerificationError("custody_value_invalid")
            stored = facts.get(cast(str, fact_id))
            if stored is None:
                raise VerificationError("custody_reference_invalid")
            try:
                fetched = connection.execute(
                    "SELECT descriptor FROM fact_derived_descriptors "
                    "WHERE fact_id = ? AND recipe = ?",
                    (fact_id, recipe),
                ).fetchall()
            except StoreError as error:
                raise _custody_failure(error, "custody_value_invalid") from error
            descriptor = fetched[0][0] if len(fetched) == 1 else None
            if isinstance(descriptor, memoryview):
                descriptor = bytes(descriptor)
            if descriptor_rules.parse_stored(descriptor) is None:
                raise VerificationError("custody_value_invalid")
            key = (
                stored.realm_id,
                cast(str, fact_id),
                recorded_at,
                principal_id,
                descriptor_rules.derived_binding(
                    cast(str, fact_id),
                    cast(str, recipe),
                    principal_id,
                    cast(bytes, descriptor),
                ),
            )
            if pending[key] != 1:
                raise VerificationError("custody_reference_invalid")
            del pending[key]
        after = (cast(str, page[-1][0]), cast(str, page[-1][1]))
    if pending:
        raise VerificationError("custody_reference_invalid")


# --- PostgreSQL's custody reads (slice 5, design note 2) ---------------------
#
# Each runs in the verifier's one read-only snapshot (or, in the scope-index
# rebuild, in its write transaction, which holds the gate). A table that
# carries payloads is read in metadata pages of keys and octet lengths, never
# a payload or a digest; then the page's eligible rows, a range of contiguous
# keys at a time. A row that is not eligible is judged from its metadata and
# never fetched, and a range ends at it: the next range starts after it, so
# that within the snapshot the keys between a range's bounds are exactly the
# rows listed for it. Bounds are exclusive below and inclusive above, with
# the key's own ordering and collation (work_id is COLLATE "C"); the first
# page and a range starting at its first key have no lower bound, so a key
# that sorts first, whatever it is, is still read.


def _custody_failure(error: StoreError, code: str) -> VerificationError:
    """The finding ``code`` for a custody read that failed, except a
    statement or lock timeout or a lost connection, mapped first: the
    catalogue was not read, which is ``catalogue_unavailable`` (decision 7)."""
    if (
        isinstance(error, StoreUnavailable)
        or getattr(error, "sqlstate", None) in _UNREAD_STATES
    ):
        return VerificationError("catalogue_unavailable")
    return VerificationError(code)


@dataclass(frozen=True, slots=True)
class _Span:
    """One payload range: the keys after ``after`` (exclusive; None for a
    range from the first key of all) up to ``last`` (inclusive), which
    within the snapshot are exactly ``keys``."""

    after: object
    last: object
    keys: tuple[object, ...]


def _spans(after: object, rows: list[tuple[object, int, bool]]) -> list[_Span]:
    """The payload ranges of one metadata page, ``rows`` its (key, payload
    octet length, eligible) in key order and ``after`` the key the page
    started after (None for the first page). Contiguous eligible rows only,
    whose lengths sum to at most ``_RANGE_BYTES``: a range ends before a
    row that would pass the budget and at each row that is not eligible,
    and the next starts after the key before it."""
    spans: list[_Span] = []
    keys: list[object] = []
    start: object = None
    total = 0
    previous = after
    for key, length, eligible in rows:
        if keys and (not eligible or total + length > _RANGE_BYTES):
            spans.append(_Span(start, keys[-1], tuple(keys)))
            keys = []
        if eligible:
            if not keys:
                start, total = previous, 0
            keys.append(key)
            total += length
        previous = key
    if keys:
        spans.append(_Span(start, keys[-1], tuple(keys)))
    return spans


def _matched(rows: list[Any], span: _Span) -> dict[object, Any]:
    """A range's rows by key, each key's columns after the first. Within the
    snapshot a range holds exactly its listed keys; rows that do not are
    two states of the catalogue, which proves no damage, so they are
    ``catalogue_unavailable`` (the scope-index rebuild reads committed
    state, under the gate, and so would see only a change made outside
    Cairn)."""
    if tuple(row[0] for row in rows) != span.keys:
        raise VerificationError("catalogue_unavailable")
    return {row[0]: row[1:] for row in rows}


def _outbox_page(connection: StoreConnection, after: object) -> list[Any]:
    if after is None:
        return connection.execute(
            "SELECT work_id, kind, evidence_id, mutation_id, octet_length(payload), "
            "created_at, attempts, last_attempt_at FROM evidence_outbox "
            "ORDER BY work_id LIMIT ?",
            (_PAGE_ROWS,),
        ).fetchall()
    return connection.execute(
        "SELECT work_id, kind, evidence_id, mutation_id, octet_length(payload), "
        "created_at, attempts, last_attempt_at FROM evidence_outbox "
        "WHERE work_id > ? ORDER BY work_id LIMIT ?",
        (after, _PAGE_ROWS),
    ).fetchall()


def _outbox_range(connection: StoreConnection, span: _Span) -> dict[object, Any]:
    if span.after is None:
        rows = connection.execute(
            "SELECT work_id, payload FROM evidence_outbox WHERE work_id <= ? "
            "ORDER BY work_id",
            (span.last,),
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT work_id, payload FROM evidence_outbox "
            "WHERE work_id > ? AND work_id <= ? ORDER BY work_id",
            (span.after, span.last),
        ).fetchall()
    return _matched(rows, span)


def _paged_evidence_outbox(
    connection: StoreConnection,
    evidence: dict[str, _StoredEvidence],
    mutations: set[str],
) -> int:
    """Verify the evidence outbox in ``work_id`` order, using metadata pages
    and payload ranges. An entry's length is judged from
    its metadata before its bytes are read, so an entry longer than the
    record bound is ``custody_outbox_invalid`` unfetched; an entry's range
    is fetched when the walk reaches it, the previous range released
    first. The metadata page, which carries no payload, is held with the
    current range until the page advances, and is released before the next
    page's statement. ``_outbox_range`` fetches a range's payloads;
    ``_outbox_copy_intact`` alone unpacks and hashes one, so that no payload
    outlives its range into the next statement."""
    depth = 0
    after: object = None
    try:
        while page := _outbox_page(connection, after):
            spans = _spans(
                after,
                [
                    (row[0], row[4], type(row[4]) is int and row[4] <= _PAYLOAD_MAX)
                    for row in page
                ],
            )
            span_of = {key: span for span in spans for key in span.keys}
            fetched: dict[object, Any] = {}
            for (
                work_id,
                kind,
                evidence_id,
                mutation_id,
                length,
                created_at,
                attempts,
                last_attempt_at,
            ) in page:
                depth += 1
                _verify_outbox_row(
                    work_id=work_id,
                    mutation_id=mutation_id,
                    created_at=created_at,
                    attempts=attempts,
                    last_attempt_at=last_attempt_at,
                    mutations=mutations,
                )
                if kind != "store-payload":
                    raise VerificationError("custody_value_invalid")
                record = evidence.get(cast(str, evidence_id))
                if record is None:
                    continue
                # A record's length is 1 to 1 MiB (_verify_evidence_records),
                # so an entry that matches it is eligible and in a range.
                if record.payload_length != length:
                    raise VerificationError("custody_outbox_invalid")
                if work_id not in fetched:
                    fetched = {}
                    fetched = _outbox_range(connection, span_of[work_id])
                if not _outbox_copy_intact(fetched, work_id, record):
                    raise VerificationError("custody_outbox_invalid")
            after = page[-1][0]
            del page, spans, span_of, fetched
    except StoreError as error:
        raise _custody_failure(error, "custody_value_invalid") from error
    return depth


def _outbox_copy_intact(
    fetched: dict[object, Any], work_id: object, record: _StoredEvidence
) -> bool:
    """Whether the fetched entry's bytes have the record's digest. Its
    locals, the payload among them, end with it."""
    (payload,) = fetched[work_id]
    return record.payload_digest == hashlib.sha256(payload).digest()


def _attic_page(connection: StoreConnection, after: object) -> list[Any]:
    if after is None:
        return connection.execute(
            "SELECT id, evidence_id, octet_length(payload), octet_length(digest) "
            "FROM attic_payloads ORDER BY id LIMIT ?",
            (_PAGE_ROWS,),
        ).fetchall()
    return connection.execute(
        "SELECT id, evidence_id, octet_length(payload), octet_length(digest) "
        "FROM attic_payloads WHERE id > ? ORDER BY id LIMIT ?",
        (after, _PAGE_ROWS),
    ).fetchall()


def _attic_range(connection: StoreConnection, span: _Span) -> dict[object, Any]:
    if span.after is None:
        rows = connection.execute(
            "SELECT id, payload, digest FROM attic_payloads WHERE id <= ? ORDER BY id",
            (span.last,),
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT id, payload, digest FROM attic_payloads "
            "WHERE id > ? AND id <= ? ORDER BY id",
            (span.after, span.last),
        ).fetchall()
    return _matched(rows, span)


def _verify_attic_payloads(
    connection: StoreConnection, evidence: dict[str, _StoredEvidence]
) -> None:
    """Check 2, the payload rows, against the evidence map. A row of an
    external-custody record is ``custody_payload_unexpected``, from its
    metadata. A row whose length is not its record's or whose digest is
    not 32 bytes is ``custody_payload_invalid`` unfetched; so is a row
    whose bytes' SHA-256 differs from the record's or from the row's own
    ``digest``. The pass completes before it raises, so that an unexpected
    row anywhere wins over damage found before it. The foreign key holds
    every row to a record (the engine phase), and a row with none would be
    judged damaged."""
    unexpected = False
    invalid = False
    after: object = None
    try:
        while page := _attic_page(connection, after):
            records: dict[object, _StoredEvidence] = {}
            judged: list[tuple[object, int, bool]] = []
            for key, evidence_id, length, digest_length in page:
                record = evidence.get(cast(str, evidence_id))
                if record is not None and record.payload_length is None:
                    unexpected = True
                    judged.append((key, length, False))
                    continue
                # A record's length is 1 to 1 MiB (_verify_evidence_records),
                # so a row of its length is within the payload bound.
                if (
                    record is not None
                    and length == record.payload_length
                    and digest_length == _DIGEST_LENGTH
                ):
                    records[key] = record
                    judged.append((key, length, True))
                else:
                    invalid = True
                    judged.append((key, length, False))
            spans = _spans(after, judged)
            after = page[-1][0]
            del page, judged
            for span in spans:
                fetched: dict[object, Any] = {}
                fetched = _attic_range(connection, span)
                for key in span.keys:
                    if not _attic_copy_intact(fetched, key, records[key]):
                        invalid = True
                del fetched
    except StoreError as error:
        raise _custody_failure(error, "custody_value_invalid") from error
    if unexpected:
        raise VerificationError("custody_payload_unexpected")
    if invalid:
        raise VerificationError("custody_payload_invalid")


def _attic_copy_intact(
    fetched: dict[object, Any], key: object, record: _StoredEvidence
) -> bool:
    """Whether the fetched row's bytes have the record's digest and its own.
    Its locals, the payload and the digests among them, end with it, so
    none outlives the range into the next statement."""
    payload, digest = fetched[key]
    actual = hashlib.sha256(payload).digest()
    return actual == record.payload_digest and actual == digest


def _verify_outbox_unique(connection: StoreConnection) -> None:
    """Check 3: no evidence identity has two outbox entries."""
    try:
        duplicate = connection.execute(
            "SELECT evidence_id FROM evidence_outbox GROUP BY evidence_id "
            "HAVING count(*) >= 2 LIMIT 1"
        ).fetchone()
    except StoreError as error:
        raise _custody_failure(error, "custody_value_invalid") from error
    if duplicate is not None:
        raise VerificationError("custody_outbox_duplicate")


def _verify_copies_agree(connection: StoreConnection) -> None:
    """Check 4: an outbox entry and the payload row of its evidence hold the
    same bytes, compared on the server. Two copies that both passed the
    checks before match the record's digest, so this fails through the
    whole verifier only on a SHA-256 collision; it is proved alone."""
    try:
        differing = connection.execute(
            "SELECT o.work_id FROM evidence_outbox o JOIN attic_payloads p "
            "ON p.evidence_id = o.evidence_id WHERE NOT (o.payload = p.payload) "
            "LIMIT 1"
        ).fetchone()
    except StoreError as error:
        raise _custody_failure(error, "custody_value_invalid") from error
    if differing is not None:
        raise VerificationError("custody_copies_disagree")


def _verify_custody_held(connection: StoreConnection) -> None:
    """Check 5: every exact-custody record has its payload in the outbox or
    in the Attic."""
    try:
        lost = connection.execute(
            "SELECT r.evidence_id FROM evidence_records r "
            "WHERE r.payload_length IS NOT NULL AND NOT EXISTS "
            "(SELECT 1 FROM evidence_outbox o WHERE o.evidence_id = r.evidence_id) "
            "AND NOT EXISTS "
            "(SELECT 1 FROM attic_payloads p WHERE p.evidence_id = r.evidence_id) "
            "LIMIT 1"
        ).fetchone()
    except StoreError as error:
        raise _custody_failure(error, "custody_value_invalid") from error
    if lost is not None:
        raise VerificationError("custody_payload_missing")


# --- PostgreSQL's search check, ``cairn verify`` only (slice 5, PR 5.5c) -------
#
# After custody has verified and its snapshot has closed, each in a read of
# its own (design note 5, decision 13): the Attic's metadata pages and
# payload ranges as custody reads them, the page's search rows (key and
# whether a vector is held, never the vector), and for each present row the
# builder's verdict (``pg_attic.search_row_verdict``). Nothing is written,
# and no payload, text or vector is reported.


def _verify_attic_search(target: CatalogueStore) -> AtticSearchCheck:
    """Every payload row's search row against the builder. A payload with
    no search row is ``missing`` and its bytes are not fetched. A seam
    failure stops the check, incomplete, with the counts so far, except a
    statement the store refuses before sending, a defect that goes on as
    ``_verify_store`` maps any. A read refused because another owner has
    taken the catalogue since custody verified (``StoreFenced``) is
    ``catalogue_unavailable``, and so is a range that returns other keys, as
    custody's."""
    # Imported here: the builder is the evidence package's, which imports
    # this one.
    from cairn.evidence.pg_attic import search_row_verdict

    counts = {"searchable": 0, "unsearchable": 0, "missing": 0, "mismatched": 0}
    after: object = None
    try:
        while True:
            with target.read() as connection:
                page = _attic_page(connection, after)
                if not page:
                    break
                stored = _search_rows(connection, after, page[-1][0])
            judged = [(key, length, key in stored) for key, _, length, _ in page]
            counts["missing"] += sum(1 for _, _, present in judged if not present)
            spans = _spans(after, judged)
            after = page[-1][0]
            del page, judged
            for span in spans:
                with target.read() as connection:
                    fetched = _attic_range(connection, span)
                for key in span.keys:
                    verdict = search_row_verdict(
                        target, cast(int, key), fetched[key][0], stored_null=stored[key]
                    )
                    counts[verdict] += 1
                del fetched
    except StoreFenced as error:
        raise VerificationError("catalogue_unavailable") from error
    except StoreError as error:
        if isinstance(error, StatementRefused):
            raise
        return AtticSearchCheck(complete=False, **counts)
    return AtticSearchCheck(complete=True, **counts)


def _verify_index_coverage(
    target: CatalogueStore, recipe: EmbeddingRecipe
) -> IndexCoverageCheck:
    """The start-up repair's audit, counted (``repair.coverage_counts``)
    through an index that calls no provider and reads no key. A read refused
    because another owner has taken the catalogue is
    ``catalogue_unavailable``, as the Attic's check makes it; any other
    failure of the store or the index leaves the check incomplete."""
    # Imported here: the projection package imports this one.
    from cairn.catalogue.transactions import (
        CatalogueTransactionError,
        CatalogueTransactions,
    )
    from cairn.projection.pg_index import (
        REBUILD_REQUIRED,
        PostgresIndexError,
        offline_index,
    )
    from cairn.projection.repair import coverage_counts

    transactions = CatalogueTransactions(
        target,
        writer_gate=threading.Lock(),
        clock=lambda: datetime.now(UTC),
        uuid_factory=uuid4,
    )
    index = offline_index(
        transactions, "test" if recipe.route == "test" else "production", recipe=recipe
    )
    try:
        index.check_space()
        counts = coverage_counts(transactions, index)
    except StoreFenced as error:
        raise VerificationError("catalogue_unavailable") from error
    except StoreError as error:
        if isinstance(error, StatementRefused):
            raise
        return IndexCoverageCheck(False, 0, 0, 0)
    except PostgresIndexError as error:
        if error.code == REBUILD_REQUIRED:
            raise VerificationError(REBUILD_REQUIRED) from None
        return IndexCoverageCheck(False, 0, 0, 0)
    except (
        StoreContention,
        StoreCommitUnknown,
        CatalogueTransactionError,
    ):
        return IndexCoverageCheck(False, 0, 0, 0)
    finally:
        index.close()
    return IndexCoverageCheck(True, counts.indexed, counts.missing, counts.defective)


def _search_rows(
    connection: StoreConnection, after: object, last: object
) -> dict[object, bool]:
    """The search rows of one Attic page's keys, each with whether it holds
    no vector (the store reads a boolean as 1 or 0)."""
    if after is None:
        rows = connection.execute(
            "SELECT payload_id, vector IS NULL FROM attic_search WHERE payload_id <= ?",
            (last,),
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT payload_id, vector IS NULL FROM attic_search "
            "WHERE payload_id > ? AND payload_id <= ?",
            (after, last),
        ).fetchall()
    return {row[0]: row[1] == 1 for row in rows}


def _verify_projection_outbox(connection: StoreConnection, mutations: set[str]) -> int:
    try:
        rows = connection.execute(
            "SELECT work_id, kind, mutation_id, created_at, attempts, "
            "last_attempt_at FROM projection_outbox ORDER BY work_id"
        ).fetchall()
    except StoreError as error:
        raise VerificationError("custody_value_invalid") from error
    for work_id, kind, mutation_id, created_at, attempts, last_attempt_at in rows:
        if kind not in (
            "fact-ingested",
            "fact-promoted",
            "fact-invalidated",
            "fact-rebuild",
        ):
            raise VerificationError("custody_value_invalid")
        _verify_outbox_row(
            work_id=work_id,
            mutation_id=mutation_id,
            created_at=created_at,
            attempts=attempts,
            last_attempt_at=last_attempt_at,
            mutations=mutations,
            # I-68, amended: a rebuild row descends from no mutation, so
            # there is no audit event whose mutation identity it could
            # match. The null is the row's assertion that it has none, and
            # is checked here rather than trusted from the CHECK — this
            # phase exists to disbelieve the schema.
            expect_mutation=kind != "fact-rebuild",
        )
    return len(rows)


def _verify_outbox_row(
    *,
    work_id: object,
    mutation_id: object,
    created_at: object,
    attempts: object,
    last_attempt_at: object,
    mutations: set[str],
    expect_mutation: bool = True,
) -> None:
    """The columns both queues share (P-17), checked identically for each.

    ``expect_mutation`` is false only for the projection outbox's
    ``fact-rebuild`` rows, which have no mutation to name; every evidence
    row and every custody projection row still has to match an audited
    mutation identity.
    """
    if (
        not _canonical_uuid(work_id)
        or not _canonical_timestamp(created_at)
        or (last_attempt_at is not None and not _canonical_timestamp(last_attempt_at))
    ):
        raise VerificationError("custody_value_invalid")
    if cast(int, attempts) < 0:
        raise VerificationError("custody_outbox_invalid")
    if expect_mutation:
        if mutation_id not in mutations:
            raise VerificationError("custody_outbox_invalid")
    elif mutation_id is not None:
        raise VerificationError("custody_outbox_invalid")


def _realm_disagrees(referenced_realm: str | None, realm_id: object) -> bool:
    """Whether a custody reference crosses a realm boundary.

    Absence is not disagreement, and is deliberately not reported here: a
    reference naming no row has already failed the engine's foreign-key check
    in ``_verify_engine``, the same division ``_verify_credential_revocations``
    draws for a missing credential. What this phase adds is the part no
    foreign key can express — that the row it names is in the *same realm*.
    Every writer enforces it (promotion refuses a cross-realm target as
    ``target_not_ancestor``, invalidation refuses a cross-realm
    ``superseded_by`` as ``superseded_by_unknown``) and nothing durable does,
    which is exactly the gap scope isolation cannot afford.
    """
    return referenced_realm is not None and referenced_realm != realm_id


def _evidence_realm(
    evidence: dict[str, _StoredEvidence], evidence_id: object
) -> str | None:
    record = None if evidence_id is None else evidence.get(cast(str, evidence_id))
    return None if record is None else record.realm_id


def _verify_scope_segments(value: object) -> None:
    """A custody ``scope_segments`` column, read as raw octets.

    ``json_valid()`` accepts an invalid UTF-8 byte inside a JSON string
    literal, so a value every CHECK admits can still be octets the driver
    refuses to decode — selecting the column as TEXT raises inside the driver
    before any check of ours could run. Reading the octets keeps that
    corruption here, where it is a canonicality failure like any other.

    The element rule itself lives in ``_valid_scope_segments``: the authority
    phase needs the identical rule on ``grants.scope_segments`` and only the
    code differs, so it is stated once.
    """
    if not _canonical_json_column(value):
        raise VerificationError("custody_json_not_canonical")
    documents = json.loads(cast(bytes, value))
    if type(documents) is not list or not _valid_scope_segments(documents):
        raise VerificationError("custody_value_invalid")


def _valid_scope_segments(documents: list[object]) -> bool:
    """Whether a decoded ``scope_segments`` array is a scope path.

    Canonical JSON is necessary but not sufficient: ``[1,2,3]`` is perfectly
    canonical and no segment path at all. ``cairn.authority.mutations.
    _stored_scope``, ``cairn.authority.gate._stored_grant_segments`` and
    ``cairn.evidence.reconciliation._stored_segments`` all refuse such a row
    at read time and all name this phase as the authoritative detector, so the
    rule is reconstructed here from the same ``ScopeSegment`` they use rather
    than restated as a fourth copy.
    """
    if len(documents) > _MAX_SCOPE_SEGMENTS:
        return False
    for document in documents:
        # The key set is checked before the values are read, so a segment
        # missing ``id`` is refused here rather than raising KeyError below.
        if type(document) is not dict or set(document) != {"kind", "id"}:
            return False
        try:
            ScopeSegment(kind=document["kind"], identifier=document["id"])
        except AuditValueError:
            return False
    return True


def _canonical_json_column(value: object) -> bool:
    """Whether a column's raw octets are exactly what ``json.dumps`` canonical
    settings produce. Takes bytes, not text, for the decoding reason above."""
    if type(value) is not bytes:
        return False
    try:
        text = value.decode("utf-8", errors="strict")
        canonical = json.dumps(
            json.loads(text),
            allow_nan=False,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (ValueError, RecursionError):
        return False
    return canonical == text


def _canonical_json_array(value: object) -> list[object] | None:
    if type(value) is not str:
        return None
    try:
        parsed = json.loads(value)
        canonical = json.dumps(
            parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
    except (ValueError, RecursionError):
        return None
    if canonical != value or type(parsed) is not list:
        return None
    return cast(list[object], parsed)


def _canonical_string_set(value: object) -> list[str] | None:
    parsed = _canonical_json_array(value)
    if parsed is None or any(type(item) is not str for item in parsed):
        return None
    strings = cast(list[str], parsed)
    if strings != sorted(strings):
        return None
    return strings


def _canonical_uuid(value: object) -> bool:
    if type(value) is not str or not value.isascii():
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return parsed.version == 4 and parsed.variant == RFC_4122 and str(parsed) == value


def _canonical_idempotency_uuid(value: object) -> bool:
    if type(value) is not str or not value.isascii():
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return parsed.variant == RFC_4122 and str(parsed) == value


def _canonical_timestamp(value: object) -> bool:
    if type(value) is not str or len(value) != 27 or not value.endswith("Z"):
        return False
    try:
        parsed = parse_timestamp(value)
    except CatalogueStorageError:
        return False
    return canonical_timestamp(parsed) == value


def _valid_realm(value: object) -> bool:
    return _valid_label(value) and len(cast(str, value)) <= 63


def _valid_label(value: object) -> bool:
    if type(value) is not str or not value or not value.isascii():
        return False
    return (
        value[0].islower()
        and value[0].isalpha()
        and value[-1].isalnum()
        and value == value.lower()
        and all(character.isalnum() or character == "-" for character in value)
    )


def _digest(value: object) -> bool:
    return type(value) is bytes and len(value) == 32


def _rebuild_scope_index(config: CairnConfig) -> VerificationReport:
    """``rebuild_scope_index_store`` on the catalogue ``config`` names, as
    its owner, from ``open_owner``. On PostgreSQL its store has an offline
    command's write idle allowance, since the rebuild re-verifies the
    whole catalogue inside its write transaction."""
    # Imported here: ownership imports this package.
    from cairn.runtime.ownership import open_owner

    owner = None
    try:
        owner = open_owner(config, write_idle_timeout_ms=_REBUILD_WRITE_IDLE_MS)
        owned = owner.acquire()
        return rebuild_scope_index_store(owned.store, config.instance_id)
    except VerificationError:
        raise
    except LeaseError as error:
        if error.code == "instance_mismatch":
            # The owner's own comparison, made before it published (I-41).
            raise VerificationError("instance_mismatch") from error
        raise VerificationError("catalogue_unavailable", detail=error.detail) from error
    except (CatalogueStorageError, StoreError, StoreContention) as error:
        raise VerificationError("catalogue_unavailable") from error
    finally:
        if owner is not None:
            try:
                owner.release()
            except LeaseError as error:
                raise VerificationError("catalogue_unavailable") from error


def rebuild_scope_index_store(
    target: PostgresStore, instance_id: UUID
) -> VerificationReport:
    """Rebuild under the caller's published ownership lease.
    Failure to open or write the store, including contention, is
    ``catalogue_unavailable``."""
    try:
        with postgres_verifier.open_verification_connection(
            target, write=True
        ) as connection:
            return _rebuild_scope_index_locked(
                cast(StoreWriteConnection, connection), instance_id
            )
    except VerificationError:
        raise
    except postgres_verifier.EngineCheckFailed as error:
        # The engine refused the catalogue before it opened it.
        raise VerificationError(error.code) from error
    except (
        CatalogueStorageError,
        StoreError,
        StoreCommitUnknown,
        StoreContention,
        postgres_verifier.PostgresUnavailable,
    ) as error:
        raise VerificationError("catalogue_unavailable") from error


def _rebuild_scope_index_locked(
    connection: StoreWriteConnection,
    instance_id: UUID,
) -> VerificationReport:
    """Verifies everything but the index, then replaces the index, in the
    one write transaction the caller opened. The gate excludes other store
    writers and Cairn's migration runner until commit. The runner takes it
    before it changes an
    existing catalogue; the engine's closing check, before the commit,
    refuses a catalogue whose definition or identity a session outside
    Cairn changed meanwhile; and the lease is resampled last, so a run
    that is no longer the owner commits nothing."""
    report = _verify_connection(
        connection,
        instance_id,
        verify_scope_index=False,
        stored_text="skip",
    )
    events = connection.execute(
        "SELECT canonical_event FROM audit_events "
        "ORDER BY chain_kind, chain_identity, sequence"
    ).fetchall()
    try:
        connection.execute("DELETE FROM audit_scope_index")
        for (canonical_event,) in events:
            event = parse_canonical_audit_bytes(canonical_event)
            coordinates = (
                event.draft.chain_kind.value,
                event.draft.chain_identity,
                event.sequence,
            )
            connection.executemany(
                "INSERT INTO audit_scope_index (chain_kind, "
                "chain_identity, sequence, role, ordinal, segment_kind, "
                "segment_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(*coordinates, *row) for row in _scope_rows(event)],
            )
        _confirm_unchanged(connection)
        # Resample lease ownership immediately before the commit.
        postgres_verifier.confirm_owned_write(connection)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return report


def _verify_memory(connection: StoreConnection, events: dict[str, AuditEvent]) -> None:
    """Reconcile immutable opinions against facts, evidence and their audited receipt."""
    mutations = {
        str(event.draft.mutation_id): event
        for event in events.values()
        if event.draft.outcome.value == "allow" and event.draft.mutation_id is not None
    }
    links: dict[str, tuple[str, str, str, str, str, str]] = {}
    invalid_reason = False
    for row in connection.execute(
        "SELECT relationship_id, realm_id, scope_segments, left_fact_id, right_fact_id, classification, principal_id, reason, recorded_at, mutation_id FROM memory_disagreements"
    ):
        (
            identity,
            realm,
            segments,
            left,
            right,
            classification,
            principal,
            reason,
            recorded,
            mutation,
        ) = cast(tuple[str, str, str, str, str, str, str, object, str, str], row)
        _verify_memory_value(
            identity, segments, classification, principal, reason, recorded, mutation
        )
        invalid_reason |= not isinstance(reason, str)
        if left == right:
            raise VerificationError("memory_reference_invalid")
        for endpoint in (left, right):
            fact = connection.execute(
                "SELECT realm_id, scope_segments, classification, recorded_at FROM facts WHERE fact_id = ?",
                (endpoint,),
            ).fetchone()
            if (
                fact is None
                or fact[0] != realm
                or fact[1] != segments
                or _CLASSIFICATIONS.index(fact[2])
                > _CLASSIFICATIONS.index(classification)
                or fact[3] > recorded
            ):
                raise VerificationError("memory_reference_invalid")
        _verify_memory_receipt(
            connection,
            mutations,
            identity,
            mutation,
            principal,
            realm,
            segments,
            recorded,
            "memory-disagree",
            (left, right),
        )
        links[identity] = (realm, segments, left, right, classification, recorded)
    for row in connection.execute(
        "SELECT relationship_id, disagreement_id, evidence_id, selected_fact_id, classification, principal_id, reason, recorded_at, mutation_id FROM memory_resolutions"
    ):
        (
            identity,
            disagreement,
            evidence,
            selected,
            classification,
            principal,
            reason,
            recorded,
            mutation,
        ) = cast(tuple[str, str, str, str | None, str, str, object, str, str], row)
        link = links.get(disagreement)
        if link is None:
            raise VerificationError("memory_reference_invalid")
        realm, segments, left, right, link_classification, link_recorded = link
        _verify_memory_value(
            identity, segments, classification, principal, reason, recorded, mutation
        )
        invalid_reason |= not isinstance(reason, str)
        if (
            selected not in (None, left, right)
            or _CLASSIFICATIONS.index(classification)
            < _CLASSIFICATIONS.index(link_classification)
            or recorded < link_recorded
        ):
            raise VerificationError("memory_reference_invalid")
        evidence_row = connection.execute(
            "SELECT realm_id, scope_segments, classification, recorded_at FROM evidence_records WHERE evidence_id = ?",
            (evidence,),
        ).fetchone()
        if evidence_row is None:
            raise VerificationError("memory_reference_invalid")
        evidence_segments = json.loads(evidence_row[1])
        if (
            evidence_row[0] != realm
            or json.loads(segments)[: len(evidence_segments)] != evidence_segments
            or _CLASSIFICATIONS.index(evidence_row[2])
            > _CLASSIFICATIONS.index(classification)
            or evidence_row[3] > recorded
        ):
            raise VerificationError("memory_reference_invalid")
        _verify_memory_receipt(
            connection,
            mutations,
            identity,
            mutation,
            principal,
            realm,
            segments,
            recorded,
            "memory-resolve",
            (left, right),
        )
    # Reasons do not participate in the reference or receipt checks. Report
    # unreadable octets after those checks have had a chance to find damage.
    if invalid_reason:
        raise VerificationError("memory_value_invalid")


def _verify_memory_value(
    identity: str,
    segments: str,
    classification: str,
    principal: str,
    reason: object,
    recorded: str,
    mutation: str,
) -> None:
    if (
        not all(_canonical_uuid(value) for value in (identity, principal, mutation))
        or not _canonical_timestamp(recorded)
        or classification not in _CLASSIFICATIONS
        or (isinstance(reason, str) and not 1 <= len(reason.encode()) <= 4096)
    ):
        raise VerificationError("memory_value_invalid")
    # Not ``_verify_scope_segments``: its codes name the custody tables.
    documents = _canonical_json_array(segments)
    if documents is None or not _valid_scope_segments(documents):
        raise VerificationError("memory_value_invalid")


def _verify_memory_receipt(
    connection: StoreConnection,
    mutations: dict[str, AuditEvent],
    identity: str,
    mutation: str,
    principal: str,
    realm: str,
    segments: str,
    recorded: str,
    operation: str,
    endpoints: tuple[str, str],
) -> None:
    event = mutations.get(mutation)
    if event is None:
        raise VerificationError("memory_audit_invalid")
    draft = event.draft
    requested = draft.requested_scope
    if (
        draft.action_code != operation
        or str(draft.principal_id) != principal
        or requested is None
        or requested.realm != realm
        or json.loads(segments)
        != [{"kind": s.kind, "id": s.identifier} for s in requested.segments]
        or canonical_timestamp(event.recorded_at) < recorded
        or tuple(sorted(endpoints)) != tuple(str(f) for f in draft.affected_fact_ids)
    ):
        raise VerificationError("memory_audit_invalid")
    result = connection.execute(
        "SELECT operation, result_bytes FROM idempotency_records WHERE mutation_id = ?",
        (mutation,),
    ).fetchall()
    if (
        len(result) != 1
        or result[0][0] != operation
        or json.loads(result[0][1]).get("relationship_id") != identity
    ):
        raise VerificationError("memory_audit_invalid")
