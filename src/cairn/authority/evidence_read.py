"""Authorised immutable source custody, independent of fact search or trust."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from cairn.authority.credentials import CLEARANCE_ORDER
from cairn.authority.gate import (
    AUTHORISATION_DENIED_MESSAGE,
    INVALID_REQUEST_MESSAGE,
    NOT_FOUND_MESSAGE,
    SECRET_REJECTED_MESSAGE,
    Actor,
    fetch_from,
    instance_denial_draft,
    instance_id,
    realm_draft,
    realm_exists,
)
from cairn.authority.grants import is_scope_prefix
from cairn.authority.mutations import (
    _scope_shape_failure,
    _sorted_grants,
    _stored_scope,
)
from cairn.authority.retrieval import _covering_retrieve_grants
from cairn.catalogue.audit import ActionKind, Classification, Outcome, Scope
from cairn.catalogue.store import CatalogueStore
from cairn.catalogue.transactions import (
    CatalogueTransactions,
    FailureCode,
    FailureDetail,
    Rejected,
    RetryClass,
    StableFailure,
)
from cairn.evidence.adapter import (
    AtticAdapter,
    FetchedPayload,
    PayloadAbsent,
    PayloadCorrupt,
)
from cairn.operations.metrics import Metrics
from cairn.runtime.logging import LogEvent, SafeLogger


@dataclass(frozen=True, slots=True)
class ReadEvidence:
    scope: Scope
    evidence_id: UUID


@dataclass(frozen=True, slots=True)
class EvidenceReadResult:
    evidence_id: UUID
    payload: str
    sha256: str
    byte_length: int
    media_type: str = "text/plain; charset=utf-8"


@dataclass(frozen=True, slots=True)
class _Verified:
    text: str
    digest_hex: str
    length: int
    grant_id: UUID


# Audit reason, public code and, for a secret refusal only, its detail.
type AdmitRefusal = tuple[str, FailureCode, FailureDetail | None]


@dataclass(frozen=True, slots=True)
class _Refused:
    """A refusal, decided with or without a read open and audited with none.
    Exactly one of ``grant_id`` and ``instance`` is set: the audit chain is
    the realm's under ``grant_id``, or, for a refusal decided before a
    covering grant was found, the instance's, whose identity was read in
    the admitting snapshot."""

    reason: str
    code: FailureCode
    retry: RetryClass
    grant_id: UUID | None
    instance: str | None
    detail: FailureDetail | None = None


@dataclass(frozen=True, slots=True)
class _Admitted:
    """What an admission carries out of its read: the grant the audit names
    and the immutable record's length and digest, which every fetched byte
    is checked against."""

    grant_id: UUID
    payload_length: int
    payload_digest: bytes

    def refused(
        self,
        reason: str,
        code: FailureCode,
        retry: RetryClass = RetryClass.NEVER,
    ) -> _Refused:
        return _Refused(reason, code, retry, self.grant_id, None)


_MESSAGES = {
    FailureCode.INVALID_REQUEST: INVALID_REQUEST_MESSAGE,
    FailureCode.NOT_FOUND: NOT_FOUND_MESSAGE,
    FailureCode.AUTHORISATION_DENIED: AUTHORISATION_DENIED_MESSAGE,
    FailureCode.EVIDENCE_PENDING: "Evidence delivery is pending.",
    FailureCode.EVIDENCE_CORRUPT: "Evidence integrity check failed.",
    FailureCode.DEPENDENCY_UNAVAILABLE: "Dependency unavailable.",
    FailureCode.SECRET_REJECTED: SECRET_REJECTED_MESSAGE,
}


def _admit_read(
    store: CatalogueStore,
    actor: Actor,
    scope: Scope,
    evidence_id: UUID,
    *,
    clock: Callable[[], datetime],
    enabled: bool,
    admit: Callable[[], AdmitRefusal | None] | None,
    hide_realm: bool,
) -> _Refused | _Admitted:
    """Every catalogue decision of an evidence read, in one read: scope
    shape, realm, covering grants, evidence identity, the caller's
    ``admit``, ``enabled``, then the record, its scope, clearance and
    assertion. Admission is fixed at this snapshot. Only the decision and
    the values it names leave the read; it writes nothing and calls no
    Attic."""
    with store.read() as connection:
        fetch = fetch_from(connection)

        def unchained(
            reason: str, code: FailureCode = FailureCode.INVALID_REQUEST
        ) -> _Refused:
            return _Refused(reason, code, RetryClass.NEVER, None, instance_id(fetch))

        shape_failure = _scope_shape_failure(scope)
        if shape_failure is not None:
            return unchained(shape_failure)
        exists = realm_exists(fetch, scope.realm)
        # Read for a realm that does not exist too, so that both refusals
        # send the same statements.
        grants = _sorted_grants(fetch, actor.principal_id, scope.realm)
        if not exists:
            # I-105: on the memory surface a realm that does not exist answers
            # as one the caller holds no grant in, so realm names cannot be
            # enumerated. The audit reason still says which it was. The frozen
            # /v1 read keeps not_found.
            return unchained(
                "realm_not_found",
                FailureCode.AUTHORISATION_DENIED
                if hide_realm
                else FailureCode.NOT_FOUND,
            )
        covering = _covering_retrieve_grants(grants, scope, clock())
        if not covering:
            return unchained(
                "retrieve_grant_not_held", FailureCode.AUTHORISATION_DENIED
            )
        grant_id = covering[0].grant_id

        def refused(
            reason: str,
            code: FailureCode = FailureCode.INVALID_REQUEST,
            detail: FailureDetail | None = None,
        ) -> _Refused:
            return _Refused(reason, code, RetryClass.NEVER, grant_id, None, detail)

        if type(evidence_id) is not UUID or evidence_id.version != 4:
            return refused("invalid_evidence_id")
        if admit is not None:
            decided = admit()
            if decided is not None:
                return refused(*decided)
        if not enabled:
            return refused("evidence_disabled")
        row = connection.execute(
            "SELECT realm_id, scope_segments, classification, payload_digest, "
            "payload_length, assertion_id FROM evidence_records WHERE evidence_id = ?",
            (str(evidence_id),),
        ).fetchone()
        if row is None:
            return refused("evidence_not_found", FailureCode.NOT_FOUND)
        realm, segments, classification, digest, length, assertion_id = row
        try:
            record_scope = _stored_scope(realm, segments)
            clearance = CLEARANCE_ORDER[Classification(classification)]
        except (TypeError, ValueError):
            return refused("evidence_not_found", FailureCode.NOT_FOUND)
        ceiling = max(CLEARANCE_ORDER[g.read_clearance] for g in covering)
        if (
            record_scope.realm != scope.realm
            or not is_scope_prefix(record_scope.segments, scope.segments)
            or clearance > ceiling
            or assertion_id is None
        ):
            return refused("evidence_not_found", FailureCode.NOT_FOUND)
        return _Admitted(grant_id, length, digest)


def _fetch_checked(
    attic: AtticAdapter, evidence_id: UUID, admitted: _Admitted
) -> str | PayloadAbsent | _Refused:
    """One Attic fetch, with no read open, and the checks every attempt
    makes: any exception is a failed fetch; a corrupt or unexpected result,
    bytes whose length or SHA-256 differ from the admitted record's, and
    invalid UTF-8 are corrupt; an absence is returned for the caller to
    decide. Otherwise the decoded text."""
    try:
        result = attic.fetch(evidence_id)
    except Exception:
        return admitted.refused(
            "evidence_fetch_failed",
            FailureCode.DEPENDENCY_UNAVAILABLE,
            RetryClass.AFTER_DELAY,
        )
    if isinstance(result, PayloadAbsent):
        return result
    corrupt = admitted.refused("evidence_corrupt", FailureCode.EVIDENCE_CORRUPT)
    if isinstance(result, PayloadCorrupt) or not isinstance(result, FetchedPayload):
        return corrupt
    payload = result.payload
    if (
        type(payload) is not bytes
        or len(payload) != admitted.payload_length
        or hashlib.sha256(payload).digest() != admitted.payload_digest
    ):
        return corrupt
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return corrupt


def _read_verified(
    store: CatalogueStore,
    transactions: CatalogueTransactions,
    actor: Actor,
    scope: Scope,
    evidence_id: UUID,
    *,
    action_code: str,
    correlation_id: UUID,
    clock: Callable[[], datetime],
    enabled: bool,
    attic: AtticAdapter | None,
    metrics: Metrics | None = None,
    logger: SafeLogger | None = None,
    admit: Callable[[], AdmitRefusal | None] | None = None,
    hide_realm: bool = False,
) -> _Verified | Rejected:
    """Catalogue-first verified fetch shared by evidence readers.

    The catalogue decides in one read (``_admit_read``), closed before any
    Attic call or audit write, so that a request holds at most one store
    connection at a time. ``admit`` runs in that read after the grant and
    evidence-ID checks and before the ``enabled`` check and the catalogue
    row. After an absent fetch, a pending outbox entry seen in a fresh read
    is ``evidence_pending``; with none, the Attic is asked once more, and a
    second absence is ``evidence_unavailable``.
    """

    def reject(refusal: _Refused) -> Rejected:
        if refusal.code is FailureCode.EVIDENCE_CORRUPT:
            if metrics is not None:
                metrics.observe_evidence_digest_mismatch()
            if logger is not None:
                logger.emit(
                    LogEvent.EVIDENCE_DIGEST_MISMATCH,
                    evidence_id=evidence_id,
                    transport=None,
                )
        draft = (
            instance_denial_draft(
                refusal.instance,
                actor,
                action_code,
                refusal.reason,
                correlation_id,
                action_kind=ActionKind.DATA,
            )
            if refusal.instance is not None
            else realm_draft(
                realm_id=scope.realm,
                actor=actor,
                grant_id=refusal.grant_id,
                action_kind=ActionKind.DATA,
                action_code=action_code,
                requested_scope=scope,
                outcome=Outcome.DENY,
                reason_code=refusal.reason,
                correlation_id=correlation_id,
            )
        )
        return transactions.reject(
            draft,
            StableFailure(
                code=refusal.code,
                safe_message=_MESSAGES[refusal.code],
                correlation_id=correlation_id,
                retry=refusal.retry,
                detail=refusal.detail,
            ),
        )

    admitted = _admit_read(
        store,
        actor,
        scope,
        evidence_id,
        clock=clock,
        enabled=enabled,
        admit=admit,
        hide_realm=hide_realm,
    )
    if isinstance(admitted, _Refused):
        return reject(admitted)
    if attic is None:
        return reject(
            admitted.refused(
                "evidence_unavailable",
                FailureCode.DEPENDENCY_UNAVAILABLE,
                RetryClass.AFTER_DELAY,
            )
        )
    fetched = _fetch_checked(attic, evidence_id, admitted)
    if isinstance(fetched, PayloadAbsent):
        # A fresh read, not the admitting snapshot: whether delivery is
        # still owed is asked after the Attic answered.
        with store.read() as after_fetch:
            pending = after_fetch.execute(
                "SELECT 1 FROM evidence_outbox WHERE evidence_id = ? LIMIT 1",
                (str(evidence_id),),
            ).fetchone()
        if pending:
            return reject(
                admitted.refused(
                    "evidence_pending",
                    FailureCode.EVIDENCE_PENDING,
                    RetryClass.AFTER_DELAY,
                )
            )
        # No entry owed: delivery may have finished after the first fetch.
        fetched = _fetch_checked(attic, evidence_id, admitted)
        if isinstance(fetched, PayloadAbsent):
            return reject(
                admitted.refused(
                    "evidence_unavailable",
                    FailureCode.DEPENDENCY_UNAVAILABLE,
                    RetryClass.AFTER_DELAY,
                )
            )
    if isinstance(fetched, _Refused):
        return reject(fetched)
    return _Verified(
        fetched,
        admitted.payload_digest.hex(),
        admitted.payload_length,
        admitted.grant_id,
    )


def read_evidence(
    store: CatalogueStore,
    transactions: CatalogueTransactions,
    actor: Actor,
    command: ReadEvidence,
    *,
    correlation_id: UUID,
    clock: Callable[[], datetime],
    enabled: bool,
    attic: AtticAdapter | None,
    metrics: Metrics | None = None,
    logger: SafeLogger | None = None,
) -> EvidenceReadResult | Rejected:
    """Resolve catalogue authority before consulting the untrusted byte store.

    Actor authentication belongs to the transport, as for retrieve. Grants are
    read afresh on every call. Source evidence is not a validated fact: trust
    and fact invalidation do not erase the source needed to inspect a claim.
    """
    verified = _read_verified(
        store,
        transactions,
        actor,
        command.scope,
        command.evidence_id,
        action_code="read-evidence",
        correlation_id=correlation_id,
        clock=clock,
        enabled=enabled,
        attic=attic,
        metrics=metrics,
        logger=logger,
    )
    if isinstance(verified, Rejected):
        return verified
    transactions.append_audit(
        realm_draft(
            realm_id=command.scope.realm,
            actor=actor,
            grant_id=verified.grant_id,
            action_kind=ActionKind.DATA,
            action_code="read-evidence",
            requested_scope=command.scope,
            outcome=Outcome.ALLOW,
            reason_code="evidence_read_completed",
            correlation_id=correlation_id,
            affected_evidence_ids=(command.evidence_id,),
        )
    )
    return EvidenceReadResult(
        command.evidence_id, verified.text, verified.digest_hex, verified.length
    )
