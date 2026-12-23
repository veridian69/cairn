"""Authenticated, exact-scope grant snapshots; never a mutation preflight.

No realm discovery or grant administration capability is added. An authenticated
principal with no applicable grants receives an empty permission snapshot,
including for an unknown realm. Future operations still authorise independently.
"""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from cairn.authority.credentials import CLEARANCE_ORDER, GrantOperation, PrincipalKind
from cairn.authority.gate import (
    Actor,
    credential_principal,
    credential_revoked,
    fetch_from,
    instance_denial_draft,
    instance_id,
    principal_kind,
    realm_draft,
    realm_exists,
)
from cairn.authority.grants import find_authorising_grant
from cairn.authority.mutations import _scope_shape_failure, _sorted_grants
from cairn.authority.retrieval import _covering_retrieve_grants
from cairn.catalogue.audit import (
    ActionKind,
    AuditValueError,
    Classification,
    Outcome,
    Scope,
)
from cairn.catalogue.store import CatalogueStore
from cairn.catalogue.timestamps import parse_timestamp
from cairn.catalogue.transactions import (
    CatalogueTransactions,
    FailureCode,
    MutationRejection,
    Rejected,
    RetryClass,
    StableFailure,
)
from cairn.projection.adapter import EmbeddingDriftState


@dataclass(frozen=True, slots=True)
class Diagnose:
    scope: Scope
    classification: Classification
    include_embedding_drift: bool = False


@dataclass(frozen=True, slots=True)
class Permissions:
    """Grant checks only, at the requested exact scope and classification.

    Retrieve is the memory read clearance; ingest/promote use the same first
    authorising grant as writes. Invalidate has no classification check by policy.
    Promote describes target authority; source/evidence checks remain outstanding.
    """

    retrieve: bool
    ingest: bool
    promote: bool
    invalidate: bool


@dataclass(frozen=True, slots=True)
class DiagnosticSnapshot:
    instance_id: UUID
    principal_id: UUID
    principal_kind: PrincipalKind
    scope: Scope
    classification: Classification
    permissions: Permissions
    evaluated_at: datetime
    # The instance's semantic index, not the scope: ``None`` unless asked for.
    embedding_drift: EmbeddingDriftState | None = None


class CairnDiagnostics:
    def __init__(
        self,
        store: CatalogueStore,
        transactions: CatalogueTransactions,
        clock: Callable[[], datetime],
        *,
        embedding_drift: Callable[[], EmbeddingDriftState] | None = None,
    ) -> None:
        """``embedding_drift`` is the index's own in-memory state
        (``PostgresIndex.drift_state``); ``None`` where there is no such
        index."""
        self._store = store
        self._transactions = transactions
        self._clock = clock
        self._embedding_drift = embedding_drift or (
            lambda: EmbeddingDriftState("no_check")
        )

    def diagnose(
        self, actor: Actor, command: Diagnose, *, correlation_id: UUID
    ) -> DiagnosticSnapshot | Rejected:
        # A denial is raised out of the read, which has closed before it is
        # appended: one store connection at a time.
        try:
            with self._store.read() as connection:
                fetch = fetch_from(connection)
                now = self._clock()
                identity = instance_id(fetch)

                def refuse(code: FailureCode) -> MutationRejection:
                    return MutationRejection(
                        StableFailure(
                            code,
                            "The diagnostic request could not be completed.",
                            correlation_id,
                            RetryClass.NEVER,
                        ),
                        instance_denial_draft(
                            identity,
                            actor,
                            "memory-diagnose",
                            code.value,
                            correlation_id,
                            action_kind=ActionKind.DATA,
                        ),
                    )

                if (
                    _scope_shape_failure(command.scope) is not None
                    or type(command.classification) is not Classification
                ):
                    raise refuse(FailureCode.INVALID_REQUEST)
                kind = principal_kind(fetch, actor.principal_id)
                # The transport verified the secret. Recheck identity/expiry/revocation
                # at the snapshot instant without accepting a caller's identity claim.
                expiry = fetch(
                    "SELECT expires_at FROM credentials WHERE credential_id = ?",
                    (str(actor.credential_id),),
                )
                if (
                    kind is None
                    or credential_principal(fetch, actor.credential_id)
                    != actor.principal_id
                    or credential_revoked(fetch, actor.credential_id)
                    or not expiry
                    or (
                        isinstance(expiry[0][0], str)
                        and now >= parse_timestamp(expiry[0][0])
                    )
                ):
                    raise refuse(FailureCode.AUTHENTICATION_FAILED)
                try:
                    grants = _sorted_grants(
                        fetch, actor.principal_id, command.scope.realm
                    )
                except AuditValueError:
                    raise refuse(FailureCode.AUTHORISATION_DENIED) from None

                def permitted(operation: GrantOperation) -> bool:
                    grant = find_authorising_grant(
                        grants,
                        realm_id=command.scope.realm,
                        segments=command.scope.segments,
                        operation=operation,
                        at=now,
                    )
                    return grant is not None and (
                        operation is GrantOperation.INVALIDATE
                        or command.classification in grant.write_classifications
                    )

                permissions = Permissions(
                    retrieve=any(
                        CLEARANCE_ORDER[g.read_clearance]
                        >= CLEARANCE_ORDER[command.classification]
                        for g in _covering_retrieve_grants(grants, command.scope, now)
                    ),
                    ingest=permitted(GrantOperation.INGEST),
                    promote=permitted(GrantOperation.PROMOTE),
                    invalidate=permitted(GrantOperation.INVALIDATE),
                )
                if realm_exists(fetch, command.scope.realm):
                    draft = realm_draft(
                        realm_id=command.scope.realm,
                        actor=actor,
                        grant_id=None,
                        action_kind=ActionKind.DATA,
                        action_code="memory-diagnose",
                        requested_scope=command.scope,
                        outcome=Outcome.ALLOW,
                        reason_code="memory_diagnostics_completed",
                        correlation_id=correlation_id,
                    )
                else:
                    fingerprint = hashlib.sha256(
                        json.dumps(
                            [
                                command.scope.realm,
                                [
                                    (s.kind, s.identifier)
                                    for s in command.scope.segments
                                ],
                                command.classification.value,
                            ],
                            separators=(",", ":"),
                        ).encode()
                    ).digest()
                    draft = replace(
                        instance_denial_draft(
                            identity,
                            actor,
                            "memory-diagnose",
                            "memory_diagnostics_completed",
                            correlation_id,
                            action_kind=ActionKind.DATA,
                            safe_request_fingerprint=fingerprint,
                        ),
                        outcome=Outcome.ALLOW,
                    )
                result = DiagnosticSnapshot(
                    UUID(identity),
                    actor.principal_id,
                    kind,
                    command.scope,
                    command.classification,
                    permissions,
                    now,
                    self._embedding_drift()
                    if command.include_embedding_drift
                    else None,
                )
        except MutationRejection as refused:
            return self._transactions.reject(refused.denial_draft, refused.failure)
        self._transactions.append_audit(draft)
        return result
