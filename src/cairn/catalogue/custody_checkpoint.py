"""The custody checkpoint: one ``bind-custody`` event in each realm that has
committed custody mutations no digest covers, as a catalogue from before
v3.3.0 has. A server's start writes it, once its verification has passed and
before anything is served; no other command does.

All realms are bound in one transaction, so a crash or a failure before its
commit leaves the catalogue as it was, and the next start begins again. After
a commit whose outcome is unknown the next start finds every checkpoint or
none. The transaction holds the store's write lock, the row of
``cairn.instance_gate``, from its admission to its end: no writer, new owner
or migration gets past it.

The new event must follow the chain head that the verification found, and
before the commit the verifier's own code recomputes the digest from the rows
and the stored results. The digest itself comes from the verification, taken in
the snapshot that it judged. So a row that something outside Cairn changes
between the two is not bound unjudged: the digests differ, nothing is written,
and the next start judges what is there then.
"""

from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic
from uuid import UUID

from cairn.catalogue.audit import (
    CUSTODY_CHECKPOINT_ACTION,
    CUSTODY_CHECKPOINT_REASON,
    ActionKind,
    AuditDraft,
    ChainKind,
    Outcome,
    Scope,
)
from cairn.catalogue.custody_binding import (
    covered_by_checkpoint,
    keep_text_hashes,
)
from cairn.catalogue.store import (
    StoreConstraintViolation,
    StoreContention,
    StoreError,
    StoreFenced,
)
from cairn.catalogue.transactions import (
    CatalogueTransactionError,
    CatalogueTransactions,
    CompoundTransaction,
)
from cairn.catalogue.verification import (
    VerificationError,
    VerifiedCustody,
    verify_written_checkpoint,
)

# What the closing check says when what was written is not what was verified.
_DISAGREES = frozenset(
    {
        "audit_chain_invalid",
        "audit_event_invalid",
        "custody_binding_mismatch",
        "custody_checkpoint_invalid",
    }
)


@dataclass(frozen=True, slots=True)
class Checkpoint:
    """A realm's checkpoint as committed: how many mutations it covers and how
    many rows they name. ``duration_ms`` is that of the whole transaction,
    which the checkpoints of one start share."""

    realm: str
    writes: int
    rows: int
    duration_ms: float


def write_custody_checkpoints(
    transactions: CatalogueTransactions,
    custody: VerifiedCustody,
    *,
    uuid_factory: Callable[[], UUID],
    stopping: Callable[[], bool] = lambda: False,
) -> tuple[Checkpoint, ...]:
    """A checkpoint for each realm of ``custody`` with unbound mutations, all
    committed or none. ``VerificationError``: ``custody_checkpoint_failed`` if
    a checkpoint does not verify or cannot be written, ``custody_value_invalid``
    if PostgreSQL cannot read a covered row, and ``catalogue_unavailable`` for
    a store failure, a lost ownership or a commit of unknown outcome, and if
    ``stopping`` says, last thing before the commit, that the server's exit was
    asked for."""
    planned = {
        realm: covered_by_checkpoint(drafts)
        for realm, drafts in sorted(custody.coverage.unbound.items())
    }
    if not planned:
        return ()

    def work(transaction: CompoundTransaction) -> None:
        connection = transaction.connection
        for realm, covered in planned.items():
            keep_text_hashes(connection, covered.rows)
            transaction.append(_draft(realm, custody.digests[realm], uuid_factory()))
        for realm in planned:
            verify_written_checkpoint(connection, custody, realm)
        if stopping():
            raise VerificationError("catalogue_unavailable")

    started = monotonic()
    try:
        transactions.execute_compound(work)
    except VerificationError as error:
        if error.code in _DISAGREES:
            raise VerificationError("custody_checkpoint_failed") from error
        raise
    except (StoreError, StoreContention, StoreFenced) as error:
        refused = isinstance(error, StoreConstraintViolation)
        raise VerificationError(
            "custody_checkpoint_failed" if refused else "catalogue_unavailable"
        ) from error
    except CatalogueTransactionError as error:
        if error.code == "commit_outcome_unknown":
            raise VerificationError("catalogue_unavailable") from error
        raise VerificationError("custody_checkpoint_failed") from error
    duration_ms = (monotonic() - started) * 1000
    return tuple(
        Checkpoint(realm, len(covered.mutations), len(covered.rows), duration_ms)
        for realm, covered in planned.items()
    )


def _draft(realm: str, digest: bytes, correlation_id: UUID) -> AuditDraft:
    return AuditDraft(
        chain_kind=ChainKind.REALM,
        chain_identity=realm,
        principal_id=None,
        credential_verifier_id=None,
        grant_id=None,
        action_kind=ActionKind.SYSTEM,
        action_code=CUSTODY_CHECKPOINT_ACTION,
        source_scope=None,
        requested_scope=None,
        target_scope=Scope(realm, ()),
        outcome=Outcome.ALLOW,
        reason_code=CUSTODY_CHECKPOINT_REASON,
        affected_assertion_ids=(),
        affected_fact_ids=(),
        affected_evidence_ids=(),
        affected_grant_ids=(),
        classification_transition=None,
        trust_transition=None,
        evidence_reference=None,
        evidence_digest=None,
        correlation_id=correlation_id,
        idempotency_key=None,
        mutation_id=None,
        command_digest=None,
        replay_of_mutation_id=None,
        safe_request_fingerprint=None,
        custody_digest=digest,
    )
