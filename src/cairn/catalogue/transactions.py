import hashlib
import json
from _thread import LockType
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from cairn.catalogue.audit import (
    AuditDraft,
    AuditEvent,
    ChainKind,
    Outcome,
    Scope,
    ScopeRole,
    canonical_audit_bytes,
    commits_custody,
    hash_audit_event,
)
from cairn.catalogue.custody_binding import (
    StoredResult,
    covered_rows,
    custody_digest,
    keep_text_hashes,
    read_rows,
)
from cairn.catalogue.store import (
    CatalogueStore,
    StoreCommitUnknown,
    StoreContention,
    StoreError,
    StoreFenced,
    StoreUnavailable,
    StoreWriteConnection,
)
from cairn.catalogue.timestamps import canonical_timestamp


class CatalogueTransactionError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"catalogue transaction error: {code}")


# Loss of commit acknowledgement, injected or reported by the store. It
# is the seam's exception; the older name stays for the callers and tests
# that raise it.
CommitAmbiguity = StoreCommitUnknown


# The typed busy or locked timeout (I-49). It is the seam's exception; the
# older name stays for the callers and transports that render it.
CatalogueContention = StoreContention


CONTENTION_MESSAGE = "The catalogue is briefly unavailable for writes."
UNAVAILABLE_MESSAGE = "The catalogue is briefly unavailable."

# The store unreachable, or this process fenced from it: both heal, by the
# server returning or by the replacement owner serving, so the transports
# render them as they render contention, with no denial audit event.
CatalogueUnavailable = (StoreUnavailable, StoreFenced)


@dataclass(frozen=True, slots=True)
class AuditReceipt:
    event_id: UUID
    chain_kind: ChainKind
    chain_identity: str
    sequence: int
    recorded_at: datetime
    event_hash: bytes


@dataclass(frozen=True, slots=True)
class MutationReceipt:
    mutation_id: UUID
    command_digest: bytes


def invalidation_command_digest(
    fact_ids: Sequence[str], reason: str, superseded_by: str | None
) -> bytes:
    document = {
        "command": "invalidate",
        "schema": "cairn.authority/v1",
        # A reordered batch is a different command.
        "fact_ids": list(fact_ids),
        "reason": reason,
        "superseded_by": superseded_by,
    }
    return hashlib.sha256(
        json.dumps(
            document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).digest()


@dataclass(frozen=True, slots=True)
class Committed[T]:
    value: T
    mutation_receipt: MutationReceipt
    audit_receipt: AuditReceipt


@dataclass(frozen=True, slots=True)
class Replayed[T]:
    value: T
    mutation_receipt: MutationReceipt
    audit_receipt: AuditReceipt


class RetryClass(StrEnum):
    NEVER = "never"
    SAME_REQUEST = "same-request"
    AFTER_DELAY = "after-delay"


class FailureCode(StrEnum):
    INVALID_REQUEST = "invalid_request"
    AUTHENTICATION_FAILED = "authentication_failed"
    AUTHORISATION_DENIED = "authorisation_denied"
    SECRET_REJECTED = "secret_rejected"
    NOT_FOUND = "not_found"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    EVIDENCE_PENDING = "evidence_pending"
    EVIDENCE_CORRUPT = "evidence_corrupt"
    INDEX_PENDING = "index_pending"
    STALE_INDEX = "stale_index"
    DEPENDENCY_UNAVAILABLE = "dependency_unavailable"
    INSTANCE_MISMATCH = "instance_mismatch"
    INTERNAL_ERROR = "internal_error"


@dataclass(frozen=True, slots=True)
class FailureDetail:
    """The bounded disclosure I-72 permits on a ``secret_rejected`` failure.

    Only a policy version, a rule identity and a field path — never the
    matched text, which ``SecretFinding`` does not carry either. It rides on
    the failure rather than on ``Rejected`` because I-72 makes ``detail`` part
    of the failure body, and it rides at all because the field path is
    deliberately absent from the denial audit event (P-26): without this the
    seam would know which field to name and have no way to say so.
    """

    policy: str
    rule: str
    field_path: str


@dataclass(frozen=True, slots=True)
class StableFailure:
    code: FailureCode
    safe_message: str
    correlation_id: UUID
    retry: RetryClass
    # Absent on every failure but the two I-72 licenses, which is why it is
    # defaulted rather than required: a caller reading ``detail`` on an
    # arbitrary failure would be reading a disclosure I-26 does not permit.
    detail: FailureDetail | None = None


def contention_failure(correlation_id: UUID) -> StableFailure:
    """The one rendering of ``CatalogueContention`` both transports share:
    ``dependency_unavailable`` with the after-delay retry class, exactly
    the I-49 promise P-65 discharges. Below ``StableFailure`` rather than
    beside its exception, because the return annotation is evaluated at
    definition time."""
    return StableFailure(
        code=FailureCode.DEPENDENCY_UNAVAILABLE,
        safe_message=CONTENTION_MESSAGE,
        correlation_id=correlation_id,
        retry=RetryClass.AFTER_DELAY,
    )


def unavailable_failure(correlation_id: UUID) -> StableFailure:
    """The one rendering of ``CatalogueUnavailable`` the transports share:
    ``contention_failure``'s code and after-delay retry class, with a
    message that does not say the reads still work."""
    return StableFailure(
        code=FailureCode.DEPENDENCY_UNAVAILABLE,
        safe_message=UNAVAILABLE_MESSAGE,
        correlation_id=correlation_id,
        retry=RetryClass.AFTER_DELAY,
    )


@dataclass(frozen=True, slots=True)
class Rejected:
    failure: StableFailure
    audit_receipt: AuditReceipt


type MutationOutcome[T] = Committed[T] | Replayed[T] | Rejected


@dataclass(slots=True)
class RequestCommit:
    """Whether the current request has committed its caller's own write, or
    failed at that commit without the server's refusal.

    The foundation middleware sets a fresh one for each request, and
    ``mutate_idempotent`` alone marks it. An object, not a bare flag: the
    write runs in a worker thread, on a copy of the request's context, which
    a set would not leave but a change to a shared object does. A denial, an
    idempotency conflict and a read's audit event also commit, and mark
    nothing: there is no stored result to return for them.
    """

    mutation: bool = False


# Unset outside a request (the CLI, the delivery loops): nothing is marked.
REQUEST_COMMIT: ContextVar[RequestCommit | None] = ContextVar(
    "cairn_request_commit", default=None
)


def internal_error_retry() -> RetryClass:
    """The retry class of an ``internal_error`` answer to this request.

    Once the caller's write is committed, or its commit failed without the
    server's refusal, repeating the call with the same idempotency key returns
    the stored result or performs what is missing, and writes nothing twice.
    ``never`` means that this request did not commit the write.
    """
    commit = REQUEST_COMMIT.get()
    if commit is not None and commit.mutation:
        return RetryClass.SAME_REQUEST
    return RetryClass.NEVER


def _mark_request(outcome: MutationOutcome[object]) -> None:
    commit = REQUEST_COMMIT.get()
    if commit is not None and not isinstance(outcome, Rejected):
        commit.mutation = True


class MutationRejection(Exception):
    """Raised by a mutation callback to deny its own request in place.

    The mutation's writes are rolled back; ``denial_draft`` is then appended
    durably in its own transaction and surfaces as ``Rejected``.

    This denial handling is specific to ``mutate_idempotent``: raised inside
    ``execute_compound``'s callback instead, it propagates raw with no denial
    event appended at all, since ``execute_compound`` has no ``except
    MutationRejection`` handler of its own. It is only meaningful when raised
    from within a ``mutate_idempotent`` mutation callback.
    """

    def __init__(self, failure: StableFailure, denial_draft: AuditDraft) -> None:
        self.failure = failure
        self.denial_draft = denial_draft
        super().__init__("mutation rejected")


@dataclass(frozen=True, slots=True)
class _StoredMutation:
    command_digest: object
    result_schema: object
    result_bytes: object
    result_digest: object
    mutation_id: object

    def replay[T](
        self,
        command_digest: bytes,
        result_schema: str,
        decode: Callable[[bytes], tuple[T, MutationReceipt]],
    ) -> tuple[T, MutationReceipt]:
        if (
            self.command_digest != command_digest
            or self.result_schema != result_schema
            or type(self.result_bytes) is not bytes
            or type(self.result_digest) is not bytes
            or hashlib.sha256(self.result_bytes).digest() != self.result_digest
            or type(self.mutation_id) is not str
        ):
            raise CatalogueTransactionError("idempotency_record_corrupt")
        value, receipt = decode(self.result_bytes)
        if (
            receipt.command_digest != command_digest
            or str(receipt.mutation_id) != self.mutation_id
        ):
            raise CatalogueTransactionError("idempotency_result_corrupt")
        return value, receipt


class _GuardedTransaction:
    def __init__(self, connection: StoreWriteConnection) -> None:
        self._connection = connection
        self._active = True

    def _require_active(self) -> None:
        if not self._active:
            raise CatalogueTransactionError("transaction_expired")

    def execute(self, sql: str, parameters: Sequence[object] = ()) -> None:
        self._require_active()
        self._connection.execute(sql, parameters)

    def query(
        self,
        sql: str,
        parameters: Sequence[object] = (),
    ) -> tuple[tuple[object, ...], ...]:
        self._require_active()
        return tuple(self._connection.execute(sql, parameters).fetchall())

    def replay_child[T](
        self,
        *,
        principal_id: UUID,
        operation: str,
        key: UUID,
        command_digest: bytes,
        result_schema: str,
        decode: Callable[[bytes], tuple[T, MutationReceipt]],
    ) -> T:
        """Read a matching child receipt under its parent's writer lock."""
        self._require_active()

        def missing() -> T:
            raise CatalogueTransactionError("idempotency_record_corrupt")

        return CatalogueTransactions._mutate_idempotent(
            self._connection,
            principal_id,
            operation,
            key,
            on_stored=lambda stored: stored.replay(
                command_digest, result_schema, decode
            )[0],
            on_new=missing,
        )

    @contextmanager
    def attempt(self) -> Iterator[None]:
        """The connection's savepoint: a constraint violation inside undoes
        only what ran inside and leaves the transaction usable. Authority
        is checked when the attempt is entered, not when it is made."""
        self._require_active()
        with self._connection.attempt():
            yield

    def expire(self) -> None:
        self._active = False


@dataclass(frozen=True, slots=True)
class _MutationRecord:
    draft: AuditDraft
    operation: str
    result_schema: str
    result_bytes: bytes


class _MutationTransaction(_GuardedTransaction):
    """Carries the mutation identity the enclosing ``mutate_idempotent`` has
    already assigned, so a mutation can stamp it onto rows it writes —
    outbox work referencing the mutation that produced it (P-17) cannot be
    written after the fact, and the identity is fixed before the callback
    runs."""

    def __init__(
        self,
        connection: StoreWriteConnection,
        mutation_id: UUID,
        uuid_factory: Callable[[], UUID],
    ) -> None:
        super().__init__(connection)
        self.mutation_id = mutation_id
        self._uuid_factory = uuid_factory
        self.deferred_mutations: list[_MutationRecord] = []

    def defer_mutation[T](
        self,
        draft: AuditDraft,
        *,
        operation: str,
        command_digest: bytes,
        result_schema: str,
        value: T,
        encode: Callable[[T, MutationReceipt], bytes],
    ) -> tuple[UUID, MutationReceipt]:
        """Stage an individual mutation's audit event and idempotency record
        after the primary event, under the same commit. The server allocates
        the key because this mutation has no separate request. Its receipt
        identifies any rows the caller writes on its behalf. Its event names
        this transaction's own mutation as its parent."""
        self._require_active()
        receipt = MutationReceipt(self._uuid_factory(), command_digest)
        key = self._uuid_factory()
        self.deferred_mutations.append(
            _MutationRecord(
                replace(
                    draft,
                    idempotency_key=key,
                    mutation_id=receipt.mutation_id,
                    command_digest=command_digest,
                    replay_of_mutation_id=None,
                    parent_mutation_id=self.mutation_id,
                ),
                operation,
                result_schema,
                encode(value, receipt),
            )
        )
        return key, receipt


class CompoundTransaction(_GuardedTransaction):
    def __init__(
        self,
        connection: StoreWriteConnection,
        append: Callable[[StoreWriteConnection, AuditDraft], AuditReceipt],
    ) -> None:
        super().__init__(connection)
        self._append = append

    @property
    def connection(self) -> StoreWriteConnection:
        """For the custody checkpoint, whose statements take a connection."""
        self._require_active()
        return self._connection

    def append(self, draft: AuditDraft) -> AuditReceipt:
        self._require_active()
        return self._append(self._connection, draft)


class CatalogueTransactions:
    def __init__(
        self,
        store: CatalogueStore,
        *,
        writer_gate: LockType,
        clock: Callable[[], datetime],
        uuid_factory: Callable[[], UUID],
        commit: Callable[[StoreWriteConnection], None] | None = None,
    ) -> None:
        self._store = store
        self._writer_gate = writer_gate
        self._clock = clock
        self._uuid_factory = uuid_factory
        self._commit = _commit if commit is None else commit

    @property
    def store(self) -> CatalogueStore:
        """The store every transaction of this object runs on, for a
        reader that must see the same catalogue it writes."""
        return self._store

    def append_audit(self, draft: AuditDraft) -> AuditReceipt:
        with self._writer_gate:
            with self._store.write() as connection:
                return self._append_in_transaction(connection, draft, begin=False)

    def reject(
        self,
        draft: AuditDraft,
        failure: StableFailure,
    ) -> Rejected:
        audit_receipt = self.append_audit(draft)
        return Rejected(failure=failure, audit_receipt=audit_receipt)

    def mutate_idempotent[T](
        self,
        draft: AuditDraft,
        *,
        principal_id: UUID,
        operation: str,
        idempotency_key: UUID,
        command_digest: bytes,
        result_schema: str,
        mutation: Callable[[_MutationTransaction], T],
        encode: Callable[[T, MutationReceipt], bytes],
        decode: Callable[[bytes], tuple[T, MutationReceipt]],
        restate_identities: Callable[[AuditDraft, T], AuditDraft] | None = None,
        reauthorise: Callable[[_GuardedTransaction], None] | None = None,
        authorise_replay: Callable[[_GuardedTransaction, T], None] | None = None,
    ) -> MutationOutcome[T]:
        """``restate_identities`` rewrites the *replay* event's identity fields
        from the decoded stored result. Any caller whose draft names identities
        it minted for this request must supply it — see ``_replay_or_reject``
        for why omitting it produces a false audit record.

        ``reauthorise`` is an optional gate evaluated under the write lock
        before both fresh mutation and replay lookup. Memory/v1 uses this to
        close revocation races on replay; existing v1 callers retain their
        accepted outer-gate and mutation-callback behaviour unchanged.
        ``authorise_replay`` is also under the write lock, after a matching
        receipt is decoded, for checks that need its original identities.
        """
        with self._writer_gate:
            with self._store.write() as connection:
                try:
                    if reauthorise is not None:
                        guard = _GuardedTransaction(connection)
                        try:
                            reauthorise(guard)
                        finally:
                            guard.expire()
                    outcome = self._apply_idempotent(
                        connection,
                        draft,
                        principal_id=principal_id,
                        operation=operation,
                        idempotency_key=idempotency_key,
                        command_digest=command_digest,
                        result_schema=result_schema,
                        mutation=mutation,
                        encode=encode,
                        decode=decode,
                        restate_identities=restate_identities,
                        authorise_replay=authorise_replay,
                    )
                    # Only the commit's own loss is resolved: one raised
                    # by the callbacks above is handled as any failure.
                    try:
                        self._commit(connection)
                    except (StoreError, StoreContention, StoreFenced):
                        # The seam's word that nothing was committed.
                        raise
                    except Exception as error:
                        _mark_request(outcome)
                        if not isinstance(error, CommitAmbiguity):
                            raise
                    else:
                        _mark_request(outcome)
                        return outcome
                except MutationRejection as rejection:
                    connection.rollback()
                    return Rejected(
                        failure=rejection.failure,
                        audit_receipt=self._append_in_transaction(
                            connection,
                            rejection.denial_draft,
                            begin=True,
                        ),
                    )
                except BaseException:
                    connection.rollback()
                    raise
                # The lost commit closed the connection, so rollback sends
                # nothing. Leave the store block before resolving the outcome.
                connection.rollback()
            # The failed write's block has been left, so its connection is
            # back with the store, and the writer gate is still held.
            return self._resolve_commit_ambiguity(
                draft,
                outcome,
                principal_id=principal_id,
                operation=operation,
                idempotency_key=idempotency_key,
                command_digest=command_digest,
            )

    def execute_compound[T](
        self,
        work: Callable[[CompoundTransaction], T],
    ) -> T:
        """Runs ``work`` and commits it, or rolls it back and raises.
        ``commit_outcome_unknown`` is the loss of this commit alone: what
        ``work`` raises, a ``StoreCommitUnknown`` included, is raised as it
        is, and this commit was then never sent."""
        with self._writer_gate:
            with self._store.write() as connection:
                transaction = CompoundTransaction(connection, self._append)
                try:
                    result = work(transaction)
                    try:
                        self._commit(connection)
                    except CommitAmbiguity as error:
                        raise CatalogueTransactionError(
                            "commit_outcome_unknown"
                        ) from error
                    return result
                except BaseException:
                    connection.rollback()
                    raise
                finally:
                    transaction.expire()

    def _resolve_commit_ambiguity[T](
        self,
        draft: AuditDraft,
        outcome: MutationOutcome[T],
        *,
        principal_id: UUID,
        operation: str,
        idempotency_key: UUID,
        command_digest: bytes,
    ) -> MutationOutcome[T]:
        """A commit whose outcome is unknown, resolved in one transaction
        of ``resolve()``, after the failed write's block was left and under
        the writer gate.

        Only a fresh commit is proved, by its idempotency row read under the
        store's write lock, which the failed writer held until its commit or
        its abort ended: the row must hold the command digest, the mutation
        and the original audit event as that commit wrote them. A replay or
        a conflict is never proved from the row, which exists either way.
        Otherwise, if the store's owner is still this process, the ERROR
        event ``commit_ambiguous`` is appended and committed, and then the
        caller gets ``commit_outcome_unknown``, whatever became of that.

        Not getting the lock is ``StoreContention``, raised by the
        transaction's admission, as before the seam: retrying with the same
        idempotency key is safe, because it replays a commit that took
        effect and performs one that did not. Any other failure to begin the
        transaction, any failure once it has begun, contention included,
        and any failure of its end is ``commit_outcome_unknown``: a store
        raises only the seam's exceptions from ``resolve()``, and a store
        that no longer owns the catalogue refuses the commit as well.
        """
        ambiguous = replace(
            draft,
            principal_id=principal_id,
            outcome=Outcome.ERROR,
            reason_code="commit_ambiguous",
            idempotency_key=idempotency_key,
            mutation_id=None,
            # A conflict's digest covers unscreened text: see
            # _replay_or_reject.
            command_digest=None if isinstance(outcome, Rejected) else command_digest,
            replay_of_mutation_id=None,
            # P-16 permits evidence fields only on a data-plane allow
            # event; see _replay_or_reject for why turning an allow draft
            # into a non-allow one must clear them.
            evidence_reference=None,
            evidence_digest=None,
        )
        admitted = proved = False
        try:
            with self._store.resolve() as connection:
                admitted = True
                if isinstance(outcome, Committed):
                    row = connection.execute(
                        "SELECT command_digest, mutation_id, original_event_id "
                        "FROM idempotency_records WHERE principal_id = ? "
                        "AND operation = ? AND idempotency_key = ?",
                        (str(principal_id), operation, str(idempotency_key)),
                    ).fetchone()
                    proved = row is not None and tuple(row) == (
                        command_digest,
                        str(outcome.mutation_receipt.mutation_id),
                        str(outcome.audit_receipt.event_id),
                    )
                if not proved and connection.owned:
                    self._append(connection, ambiguous)
                    connection.commit()
        except StoreContention:
            if not admitted:
                raise
        except (
            StoreError,
            StoreFenced,
            StoreCommitUnknown,
            CatalogueTransactionError,
        ):
            pass
        if proved:
            return outcome
        raise CatalogueTransactionError("commit_outcome_unknown")

    @staticmethod
    def _mutate_idempotent[T](
        connection: StoreWriteConnection,
        principal_id: UUID,
        operation: str,
        key: UUID,
        *,
        on_stored: Callable[[_StoredMutation], T],
        on_new: Callable[[], T],
    ) -> T:
        row = connection.execute(
            "SELECT command_digest, result_schema, result_bytes, result_digest, "
            "mutation_id FROM idempotency_records "
            "WHERE principal_id = ? AND operation = ? AND idempotency_key = ?",
            (str(principal_id), operation, str(key)),
        ).fetchone()
        return on_new() if row is None else on_stored(_StoredMutation(*row))

    def _apply_idempotent[T](
        self,
        connection: StoreWriteConnection,
        draft: AuditDraft,
        *,
        principal_id: UUID,
        operation: str,
        idempotency_key: UUID,
        command_digest: bytes,
        result_schema: str,
        mutation: Callable[[_MutationTransaction], T],
        encode: Callable[[T, MutationReceipt], bytes],
        decode: Callable[[bytes], tuple[T, MutationReceipt]],
        restate_identities: Callable[[AuditDraft, T], AuditDraft] | None,
        authorise_replay: Callable[[_GuardedTransaction, T], None] | None,
    ) -> MutationOutcome[T]:
        def replay(existing: _StoredMutation) -> Replayed[T] | Rejected:
            return self._replay_or_reject(
                connection,
                draft,
                existing=existing,
                principal_id=principal_id,
                idempotency_key=idempotency_key,
                command_digest=command_digest,
                result_schema=result_schema,
                decode=decode,
                restate_identities=restate_identities,
                authorise_replay=authorise_replay,
            )

        def commit_new() -> Committed[T]:
            mutation_receipt = MutationReceipt(
                mutation_id=self._uuid_factory(),
                command_digest=command_digest,
            )
            effective_draft = replace(
                draft,
                principal_id=principal_id,
                idempotency_key=idempotency_key,
                mutation_id=mutation_receipt.mutation_id,
                command_digest=command_digest,
                replay_of_mutation_id=None,
            )
            transaction = _MutationTransaction(
                connection, mutation_receipt.mutation_id, self._uuid_factory
            )
            try:
                value = mutation(transaction)
            finally:
                transaction.expire()
            audit_receipt = self._record_mutation(
                connection,
                _MutationRecord(
                    effective_draft,
                    operation,
                    result_schema,
                    encode(value, mutation_receipt),
                ),
            )
            for record in transaction.deferred_mutations:
                self._record_mutation(connection, record)
            return Committed(
                value=value,
                mutation_receipt=mutation_receipt,
                audit_receipt=audit_receipt,
            )

        return self._mutate_idempotent(
            connection,
            principal_id,
            operation,
            idempotency_key,
            on_stored=replay,
            on_new=commit_new,
        )

    def _record_mutation(
        self, connection: StoreWriteConnection, record: _MutationRecord
    ) -> AuditReceipt:
        draft = record.draft
        _validate_result_bytes(record.result_bytes)
        result_digest = hashlib.sha256(record.result_bytes).digest()
        if commits_custody(draft):
            draft = _bound(
                connection,
                draft,
                StoredResult(record.operation, record.result_schema, result_digest),
            )
        audit_receipt = self._append(connection, draft)
        connection.execute(
            "INSERT INTO idempotency_records ("
            "principal_id, operation, idempotency_key, command_digest, "
            "result_schema, result_bytes, result_digest, mutation_id, "
            "original_event_id, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(draft.principal_id),
                record.operation,
                str(draft.idempotency_key),
                draft.command_digest,
                record.result_schema,
                record.result_bytes,
                result_digest,
                str(draft.mutation_id),
                str(audit_receipt.event_id),
                canonical_timestamp(audit_receipt.recorded_at),
            ),
        )
        return audit_receipt

    def _replay_or_reject[T](
        self,
        connection: StoreWriteConnection,
        draft: AuditDraft,
        *,
        existing: _StoredMutation,
        principal_id: UUID,
        idempotency_key: UUID,
        command_digest: bytes,
        result_schema: str,
        decode: Callable[[bytes], tuple[T, MutationReceipt]],
        restate_identities: Callable[[AuditDraft, T], AuditDraft] | None,
        authorise_replay: Callable[[_GuardedTransaction, T], None] | None,
    ) -> Replayed[T] | Rejected:
        if existing.command_digest != command_digest:
            failure = StableFailure(
                code=FailureCode.IDEMPOTENCY_CONFLICT,
                safe_message="The idempotency key was used for another request.",
                correlation_id=draft.correlation_id,
                retry=RetryClass.NEVER,
            )
            conflict_draft = replace(
                draft,
                principal_id=principal_id,
                outcome=Outcome.DENY,
                reason_code="idempotency_conflict",
                idempotency_key=idempotency_key,
                mutation_id=None,
                # The custody screen need not have read the refused
                # command, and a digest of a short text can be confirmed by
                # guessing, so the event holds none (I-31).
                command_digest=None,
                replay_of_mutation_id=None,
                # The caller's draft describes the mutation it *would* have
                # made, so a mutation that creates or cites evidence hands one
                # in with both P-16 fields set. Turning it into a denial
                # without clearing them would breach the rule that only a
                # data-plane allow event carries evidence fields, and
                # AuditDraft would refuse to be constructed at all — turning a
                # clean idempotency conflict into a raw AuditValueError.
                # Clearing is also the honest record: this event refuses a
                # different command, whose evidence is not this evidence.
                evidence_reference=None,
                evidence_digest=None,
                # Same reasoning for the identity sets: an audit event
                # records effect, not intent, and on a conflict nothing was
                # affected. Three of the four sets only ever hold identities
                # minted for this request; revoke-grant's names a real,
                # pre-existing row, so clearing it forgoes naming the
                # attempted target — accepted by P-35 (Operator, 6 August 2026):
                # the closed cairn.audit/v1 value has no field for an
                # attempted target, and reopening I-54 is out of scope per
                # P-26. The event names the key, not the refused command. The
                # residual forensic gap is confined to conflicts, which mean
                # a key was reused with a different command — overwhelmingly
                # a client defect; a hostile revocation attempt with a fresh
                # key still produces an ordinary deny event naming the grant.
                affected_assertion_ids=(),
                affected_fact_ids=(),
                affected_evidence_ids=(),
                affected_grant_ids=(),
            )
            return Rejected(
                failure=failure,
                audit_receipt=self._append(connection, conflict_draft),
            )
        value, mutation_receipt = existing.replay(command_digest, result_schema, decode)
        if authorise_replay is not None:
            guard = _GuardedTransaction(connection)
            try:
                authorise_replay(guard, value)
            finally:
                guard.expire()
        replay_draft = replace(
            draft,
            principal_id=principal_id,
            reason_code="idempotent_replay",
            idempotency_key=idempotency_key,
            mutation_id=None,
            command_digest=command_digest,
            replay_of_mutation_id=mutation_receipt.mutation_id,
        )
        if restate_identities is not None:
            # The caller's draft describes the mutation this replay did *not*
            # perform. A replay re-runs everything up to this point, including
            # minting identities for the rows it would have written — and none
            # of those rows exist, because the mutation callback never ran. An
            # event citing them would be a false record, and the audit chain is
            # the load-bearing artefact.
            #
            # They cannot simply be cleared: a replay stays an *allow* event,
            # and P-16 requires both evidence fields on an allow promote event.
            # So they are restated from the decoded stored result, which is the
            # only surviving record of what actually happened — not a second
            # source of truth, but the original one.
            replay_draft = restate_identities(replay_draft, value)
        return Replayed(
            value=value,
            mutation_receipt=mutation_receipt,
            audit_receipt=self._append(connection, replay_draft),
        )

    def _append_in_transaction(
        self,
        connection: StoreWriteConnection,
        draft: AuditDraft,
        *,
        begin: bool,
    ) -> AuditReceipt:
        if begin:
            connection.begin()
        try:
            receipt = self._append(connection, draft)
            # An audit-only append has no idempotency row to prove its
            # commit by, so a lost one is not resolved: the caller is told
            # the event may or may not exist. Only the commit's own loss
            # is reported so.
            try:
                connection.commit()
            except CommitAmbiguity as error:
                raise CatalogueTransactionError("commit_outcome_unknown") from error
            return receipt
        except BaseException:
            connection.rollback()
            raise

    def _append(
        self,
        connection: StoreWriteConnection,
        draft: AuditDraft,
    ) -> AuditReceipt:
        head = connection.execute(
            "SELECT last_sequence, last_hash FROM audit_heads "
            "WHERE chain_kind = ? AND chain_identity = ?",
            (draft.chain_kind.value, draft.chain_identity),
        ).fetchone()
        if (
            not isinstance(head, tuple)
            or len(head) != 2
            or type(head[0]) is not int
            or type(head[1]) is not bytes
            or len(head[1]) != 32
        ):
            raise CatalogueTransactionError("audit_chain_unavailable")
        previous_sequence = head[0]
        previous_hash = head[1]
        event = AuditEvent(
            draft=draft,
            sequence=previous_sequence + 1,
            event_id=self._uuid_factory(),
            recorded_at=self._clock(),
            previous_hash=previous_hash,
        )
        canonical_event = canonical_audit_bytes(event)
        event_hash = hash_audit_event(event)
        connection.execute(
            "INSERT INTO audit_events ("
            "chain_kind, chain_identity, sequence, event_id, recorded_at, "
            "previous_hash, event_hash, action_kind, action_code, outcome, "
            "reason_code, canonical_event"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                draft.chain_kind.value,
                draft.chain_identity,
                event.sequence,
                str(event.event_id),
                canonical_timestamp(event.recorded_at),
                event.previous_hash,
                event_hash,
                draft.action_kind.value,
                draft.action_code,
                draft.outcome.value,
                draft.reason_code,
                canonical_event,
            ),
        )
        self._insert_scope(
            connection,
            event,
            ScopeRole.SOURCE,
            draft.source_scope,
        )
        self._insert_scope(
            connection,
            event,
            ScopeRole.REQUESTED,
            draft.requested_scope,
        )
        self._insert_scope(
            connection,
            event,
            ScopeRole.TARGET,
            draft.target_scope,
        )
        self._verify_inserted_event(
            connection,
            event,
            canonical_event,
            event_hash,
        )
        updated = connection.execute(
            "UPDATE audit_heads SET last_sequence = ?, last_hash = ? "
            "WHERE chain_kind = ? AND chain_identity = ? "
            "AND last_sequence = ? AND last_hash = ?",
            (
                event.sequence,
                event_hash,
                draft.chain_kind.value,
                draft.chain_identity,
                previous_sequence,
                previous_hash,
            ),
        )
        if updated.rowcount != 1:
            raise CatalogueTransactionError("stale_audit_head")
        return AuditReceipt(
            event_id=event.event_id,
            chain_kind=draft.chain_kind,
            chain_identity=draft.chain_identity,
            sequence=event.sequence,
            recorded_at=event.recorded_at,
            event_hash=event_hash,
        )

    @staticmethod
    def _verify_inserted_event(
        connection: StoreWriteConnection,
        event: AuditEvent,
        canonical_event: bytes,
        event_hash: bytes,
    ) -> None:
        draft = event.draft
        row = connection.execute(
            "SELECT event_id, recorded_at, previous_hash, event_hash, "
            "action_kind, action_code, outcome, reason_code, canonical_event "
            "FROM audit_events WHERE chain_kind = ? AND chain_identity = ? "
            "AND sequence = ?",
            (draft.chain_kind.value, draft.chain_identity, event.sequence),
        ).fetchone()
        if row != (
            str(event.event_id),
            canonical_timestamp(event.recorded_at),
            event.previous_hash,
            event_hash,
            draft.action_kind.value,
            draft.action_code,
            draft.outcome.value,
            draft.reason_code,
            canonical_event,
        ):
            raise CatalogueTransactionError("audit_projection_mismatch")
        expected: list[tuple[str, int, str | None, str | None]] = []
        for role, scope in (
            (ScopeRole.SOURCE, draft.source_scope),
            (ScopeRole.REQUESTED, draft.requested_scope),
            (ScopeRole.TARGET, draft.target_scope),
        ):
            if scope is None:
                continue
            if not scope.segments:
                expected.append((role.value, -1, None, None))
            else:
                expected.extend(
                    (
                        role.value,
                        ordinal,
                        segment.kind,
                        segment.identifier,
                    )
                    for ordinal, segment in enumerate(scope.segments)
                )
        rows = connection.execute(
            "SELECT role, ordinal, segment_kind, segment_id "
            "FROM audit_scope_index WHERE chain_kind = ? "
            "AND chain_identity = ? AND sequence = ? "
            "ORDER BY role, ordinal",
            (draft.chain_kind.value, draft.chain_identity, event.sequence),
        ).fetchall()
        if rows != sorted(expected):
            raise CatalogueTransactionError("audit_projection_mismatch")

    @staticmethod
    def _insert_scope(
        connection: StoreWriteConnection,
        event: AuditEvent,
        role: ScopeRole,
        scope: Scope | None,
    ) -> None:
        if scope is None:
            return
        coordinates = (
            event.draft.chain_kind.value,
            event.draft.chain_identity,
            event.sequence,
            role.value,
        )
        if not scope.segments:
            connection.execute(
                "INSERT INTO audit_scope_index ("
                "chain_kind, chain_identity, sequence, role, ordinal, "
                "segment_kind, segment_id"
                ") VALUES (?, ?, ?, ?, -1, NULL, NULL)",
                coordinates,
            )
            return
        connection.executemany(
            "INSERT INTO audit_scope_index ("
            "chain_kind, chain_identity, sequence, role, ordinal, "
            "segment_kind, segment_id"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (*coordinates, ordinal, segment.kind, segment.identifier)
                for ordinal, segment in enumerate(scope.segments)
            ],
        )


def _bound(
    connection: StoreWriteConnection, draft: AuditDraft, result: StoredResult
) -> AuditDraft:
    """``draft`` with the digest of the rows it names, read back in the
    mutation's own transaction, which also keeps the SHA-256 of each of their
    texts. An event that names a row that does not exist is refused, because
    it could never verify."""
    rows = covered_rows(draft)
    stored = read_rows(connection, rows)
    if len(stored) != len(rows):
        raise CatalogueTransactionError("custody_row_missing")
    keep_text_hashes(connection, rows)
    return replace(
        draft,
        custody_digest=custody_digest(rows, stored, str(draft.mutation_id), result),
    )


def _commit(connection: StoreWriteConnection) -> None:
    connection.commit()


def _validate_result_bytes(value: bytes) -> None:
    if type(value) is not bytes:
        raise CatalogueTransactionError("invalid_result_bytes")
    try:
        document = json.loads(value.decode("utf-8", errors="strict"))
        canonical = json.dumps(
            document,
            allow_nan=False,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise CatalogueTransactionError("invalid_result_bytes") from error
    if canonical != value:
        raise CatalogueTransactionError("invalid_result_bytes")
