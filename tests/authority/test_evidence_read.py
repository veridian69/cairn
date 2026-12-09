"""Exact custody reads do not depend on semantic indexing or fact trust."""

import hashlib
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest
from support import catalogue_rows
from support.catalogue_fixture import Catalogue
from support.store import catalogue_store
from support.store_scopes import Scopes, TrackedStore
from test_retrieval import (
    _CORRELATION_ID,
    _DATA_GRANT_ID,
    _EVIDENCE_PAYLOAD,
    _INSTANCE_ID,
    _NOW,
    _REALM,
    _SCOPE,
    _TASK,
    _UUID_SEEDS,
    _add_realm,
    _agent_actor,
    _authority,
    _ingest_with_evidence,
    _last_realm_event,
    _ScriptedAttic,
    _seed_agent,
    _seed_catalogue,
    _uuid_seq,
)

from cairn.authority.evidence_read import EvidenceReadResult, ReadEvidence
from cairn.authority.mutations import CairnAuthority
from cairn.catalogue.audit import (
    AuditEvent,
    Classification,
    Scope,
    parse_canonical_audit_bytes,
)
from cairn.catalogue.store import CatalogueStore
from cairn.catalogue.transactions import CatalogueTransactions, FailureCode, Rejected
from cairn.evidence.adapter import (
    AtticAdapter,
    FetchedPayload,
    PayloadAbsent,
    PayloadCorrupt,
    PayloadStored,
)
from cairn.evidence.attic import SqliteAttic
from cairn.evidence.delivery import deliver_evidence_outbox
from cairn.evidence.pg_attic import PostgresAttic
from cairn.operations.metrics import Metrics
from cairn.screening import SecretScreen


class Attic(_ScriptedAttic):
    def __init__(self, result: object = FetchedPayload(_EVIDENCE_PAYLOAD)) -> None:
        super().__init__()
        self.result = result
        self.fetched: list[UUID] = []

    def fetch(
        self, evidence_id: UUID
    ) -> FetchedPayload | PayloadAbsent | PayloadCorrupt:
        self.fetched.append(evidence_id)
        if isinstance(self.result, Exception):
            raise self.result
        return cast(FetchedPayload | PayloadAbsent | PayloadCorrupt, self.result)


def real_authority(path: Path, attic: AtticAdapter) -> CairnAuthority:
    authority = _authority(path)
    authority._attic = attic
    return authority


def seed(catalogue: Catalogue, path: Path) -> UUID:
    _seed_catalogue(path, catalogue=catalogue)
    _seed_agent(path)
    return _ingest_with_evidence(path, bodies=("source claim",))[1]


def read(
    path: Path, evidence_id: UUID, attic: Attic, scope: Scope = _SCOPE
) -> EvidenceReadResult | Rejected:
    return _authority(path, attic=attic).read_evidence(
        _agent_actor(), ReadEvidence(scope, evidence_id), correlation_id=_CORRELATION_ID
    )


def test_exact_custody_read_with_no_index_and_pending_outbox(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    evidence_id = seed(catalogue, tmp_path)
    result = read(tmp_path, evidence_id, Attic())
    assert isinstance(result, EvidenceReadResult)
    assert result.payload.encode("utf-8") == _EVIDENCE_PAYLOAD
    assert result.sha256 == hashlib.sha256(_EVIDENCE_PAYLOAD).hexdigest()
    assert result.byte_length == len(_EVIDENCE_PAYLOAD)
    assert result.media_type == "text/plain; charset=utf-8"


def test_inherited_ancestor_read(catalogue: Catalogue, tmp_path: Path) -> None:
    evidence_id = seed(catalogue, tmp_path)
    assert isinstance(
        read(tmp_path, evidence_id, Attic(), Scope(_REALM, _SCOPE.segments + (_TASK,))),
        EvidenceReadResult,
    )


@pytest.mark.parametrize(
    "result,code",
    [
        (PayloadAbsent(), "evidence_pending"),
        (PayloadCorrupt(), "evidence_corrupt"),
        (FetchedPayload(b"wrong"), "evidence_corrupt"),
        (FetchedPayload(cast(bytes, "not bytes")), "evidence_corrupt"),
        (None, "evidence_corrupt"),
        (RuntimeError("private exception"), "dependency_unavailable"),
    ],
)
def test_payload_failures(
    catalogue: Catalogue, tmp_path: Path, result: object, code: str
) -> None:
    evidence_id = seed(catalogue, tmp_path)
    outcome = read(tmp_path, evidence_id, Attic(result))
    assert isinstance(outcome, Rejected)
    assert outcome.failure.code.value == code


def test_unknown_does_not_fetch(catalogue: Catalogue, tmp_path: Path) -> None:
    seed(catalogue, tmp_path)
    attic = Attic()
    outcome = read(tmp_path, UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd"), attic)
    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.NOT_FOUND
    assert not attic.fetched


def edit(
    catalogue: Catalogue, path: Path, sql: str, parameters: tuple[object, ...] = ()
) -> None:
    """Deliberately construct hostile/corrupt catalogue fixtures: an update
    that ``trg_grants_no_update`` or ``trg_evidence_records_no_update``
    refuses, written past the triggers."""
    name = catalogue.name_of(path)
    assert name is not None
    with catalogue.tamper(name, "data") as connection:
        connection.execute(sql, parameters)


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE grants SET expires_at = '2026-08-01T00:00:00.000000Z'",
        "UPDATE grants SET operations = '[\"ingest\"]'",
    ],
)
def test_live_retrieve_grant_required_before_fetch(
    catalogue: Catalogue, tmp_path: Path, change: str
) -> None:
    evidence_id = seed(catalogue, tmp_path)
    edit(catalogue, tmp_path, change)
    attic = Attic()
    outcome = read(tmp_path, evidence_id, attic)
    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.AUTHORISATION_DENIED
    assert not attic.fetched


@pytest.mark.parametrize(
    "change",
    [
        'UPDATE evidence_records SET scope_segments = \'[{"id":"job-2","kind":"job"}]\'',
        'UPDATE evidence_records SET scope_segments = \'[{"id":"job-1","kind":"job"},{"id":"task-1","kind":"task"}]\'',
        "UPDATE grants SET read_clearance = 'public'",
    ],
)
def test_hidden_evidence_is_not_found_without_fetch(
    catalogue: Catalogue, tmp_path: Path, change: str
) -> None:
    evidence_id = seed(catalogue, tmp_path)
    edit(catalogue, tmp_path, change)
    attic = Attic()
    outcome = read(tmp_path, evidence_id, attic)
    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.NOT_FOUND
    assert not attic.fetched


def test_missing_without_outbox_is_unavailable(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    evidence_id = seed(catalogue, tmp_path)
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute("DELETE FROM evidence_outbox")
    result = read(tmp_path, evidence_id, Attic(PayloadAbsent()))
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.DEPENDENCY_UNAVAILABLE


def test_catalogue_length_is_verified(catalogue: Catalogue, tmp_path: Path) -> None:
    evidence_id = seed(catalogue, tmp_path)
    edit(
        catalogue,
        tmp_path,
        "UPDATE evidence_records SET payload_length = payload_length + 1",
    )
    result = read(tmp_path, evidence_id, Attic())
    assert isinstance(result, Rejected)
    assert result.failure.code.value == "evidence_corrupt"


@pytest.mark.parametrize("payload", [b"\xff"])
def test_invalid_text_is_corrupt_even_if_digest_matches(
    catalogue: Catalogue, tmp_path: Path, payload: bytes
) -> None:
    evidence_id = seed(catalogue, tmp_path)
    edit(
        catalogue,
        tmp_path,
        "UPDATE evidence_records SET payload_digest = ?, payload_length = ?",
        (hashlib.sha256(payload).digest(), len(payload)),
    )
    result = read(tmp_path, evidence_id, Attic(FetchedPayload(payload)))
    assert isinstance(result, Rejected)
    assert result.failure.code.value == "evidence_corrupt"


def test_reopened_real_attic_preserves_exact_utf8(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """The backend's Attic stores the copy through ``store()`` and another
    instance of it reads it back: SQLite's file reopened, or a second
    ``PostgresAttic`` on the fixture's store."""
    evidence_id = seed(catalogue, tmp_path)
    store = catalogue_store(tmp_path)
    assert (
        real_attic(catalogue, tmp_path, store).store(evidence_id, _EVIDENCE_PAYLOAD)
        == PayloadStored()
    )
    reader = real_attic(catalogue, tmp_path, store)
    result = real_authority(tmp_path, reader).read_evidence(
        _agent_actor(),
        ReadEvidence(_SCOPE, evidence_id),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, EvidenceReadResult)
    assert result.payload.encode() == _EVIDENCE_PAYLOAD


def test_revoked_grant_refuses_read(catalogue: Catalogue, tmp_path: Path) -> None:
    from test_retrieval import _DATA_GRANT_ID, _TS

    evidence_id = seed(catalogue, tmp_path)
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute(
            "INSERT INTO grant_revocations VALUES (?, ?, NULL, 'test_revocation')",
            (str(_DATA_GRANT_ID), _TS),
        )
    attic = Attic()
    result = read(tmp_path, evidence_id, attic)
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.AUTHORISATION_DENIED
    assert not attic.fetched


def test_disabled_is_checked_after_grant(catalogue: Catalogue, tmp_path: Path) -> None:
    evidence_id = seed(catalogue, tmp_path)
    authority = _authority(tmp_path, attic=Attic())
    authority._exact_evidence_enabled = False
    result = authority.read_evidence(
        _agent_actor(),
        ReadEvidence(_SCOPE, evidence_id),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.INVALID_REQUEST
    edit(catalogue, tmp_path, "UPDATE grants SET operations = '[\"ingest\"]'")
    result = authority.read_evidence(
        _agent_actor(),
        ReadEvidence(_SCOPE, evidence_id),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.AUTHORISATION_DENIED


def test_audit_failure_prevents_disclosure(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cairn.catalogue.transactions import CatalogueTransactions

    evidence_id = seed(catalogue, tmp_path)

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(CatalogueTransactions, "append_audit", fail)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        read(tmp_path, evidence_id, Attic())


def test_audit_contains_identity_without_payload(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    from test_retrieval import _last_realm_event

    evidence_id = seed(catalogue, tmp_path)
    result = read(tmp_path, evidence_id, Attic())
    assert isinstance(result, EvidenceReadResult)
    event = _last_realm_event(tmp_path)
    assert event.draft.action_code == "read-evidence"
    assert event.draft.affected_evidence_ids == (evidence_id,)


@pytest.mark.parametrize(
    "payload", ["café\r\nline\n e\u0301".encode(), b"known\x00payload"]
)
def test_candidate_source_roundtrip(
    catalogue: Catalogue, tmp_path: Path, payload: bytes
) -> None:
    from test_retrieval import _next_key

    from cairn.authority.custody import FactDraft, SourceType
    from cairn.authority.mutations import IngestAssertion
    from cairn.catalogue.transactions import Committed

    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path)
    receipt = _authority(tmp_path).ingest(
        _agent_actor(),
        IngestAssertion(
            scope=_SCOPE,
            classification=Classification.INTERNAL,
            source_type=SourceType.AGENT_CLAIM,
            facts=(
                FactDraft(body="candidate fixture", valid_from=None, valid_to=None),
            ),
            evidence_payload=payload,
        ),
        idempotency_key=_next_key(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(receipt, Committed)
    evidence_id = receipt.value.evidence_id
    assert evidence_id is not None
    store = catalogue_store(tmp_path)
    assert (
        real_attic(catalogue, tmp_path, store).store(evidence_id, payload)
        == PayloadStored()
    )
    reader = real_attic(catalogue, tmp_path, store)
    result = real_authority(tmp_path, reader).read_evidence(
        _agent_actor(),
        ReadEvidence(_SCOPE, evidence_id),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, EvidenceReadResult)
    assert result.payload.encode() == payload
    assert result.sha256 == hashlib.sha256(payload).hexdigest()
    assert result.byte_length == len(payload)


@pytest.mark.parametrize("external", [False, True])
def test_cross_realm_and_external_reference_never_fetch(
    catalogue: Catalogue, tmp_path: Path, external: bool
) -> None:
    evidence_id = seed(catalogue, tmp_path)
    if external:
        edit(
            catalogue,
            tmp_path,
            "UPDATE evidence_records SET assertion_id = NULL, payload_length = NULL, external_uri = 'https://example.invalid/evidence'",
        )
    else:
        _add_realm(tmp_path, "other")
        edit(catalogue, tmp_path, "UPDATE evidence_records SET realm_id = 'other'")
    attic = Attic()
    result = read(tmp_path, evidence_id, attic)
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.NOT_FOUND
    assert not attic.fetched


# --- The read boundary (slice 5, PR 5.2, design note 2, decisions 9 and 10) ---


class Answering(Attic):
    """An Attic whose ``answer`` gives each fetch's result from the call's
    number, from 1; an exception is raised. Records the open reads at each
    fetch when given ``scopes``."""

    def __init__(
        self, answer: Callable[[UUID, int], object], scopes: Scopes | None = None
    ) -> None:
        super().__init__()
        self.answer = answer
        self.scopes = scopes

    def fetch(
        self, evidence_id: UUID
    ) -> FetchedPayload | PayloadAbsent | PayloadCorrupt:
        if self.scopes is not None:
            self.scopes.at_fetch.append(self.scopes.reads)
        self.fetched.append(evidence_id)
        result = self.answer(evidence_id, len(self.fetched))
        if isinstance(result, Exception):
            raise result
        return cast(FetchedPayload | PayloadAbsent | PayloadCorrupt, result)


def answers(*results: object, scopes: Scopes | None = None) -> Answering:
    """Each fetch answered by the next of ``results``, the last repeated."""
    return Answering(lambda _, n: results[min(n, len(results)) - 1], scopes)


def transactions_on(store: CatalogueStore) -> CatalogueTransactions:
    return CatalogueTransactions(
        store,
        writer_gate=threading.Lock(),
        clock=lambda: _NOW,
        uuid_factory=_uuid_seq(next(_UUID_SEEDS)),
    )


def real_attic(catalogue: Catalogue, path: Path, store: CatalogueStore) -> Any:
    """The backend's own Attic: SQLite's file beside the catalogue, or
    ``PostgresAttic`` reading through ``store``."""
    if catalogue.backend == "postgres":
        return PostgresAttic(transactions_on(store))
    return SqliteAttic(path)


def tracked(
    path: Path, scopes: Scopes, attic: AtticAdapter, metrics: Metrics | None = None
) -> CairnAuthority:
    """As ``_authority``, with its reads and its transactions' writes on
    one store counted in ``scopes``."""
    store = cast(CatalogueStore, TrackedStore(catalogue_store(path), scopes))
    seed = next(_UUID_SEEDS)
    return CairnAuthority(
        store,
        CatalogueTransactions(
            store,
            writer_gate=threading.Lock(),
            clock=lambda: _NOW,
            uuid_factory=_uuid_seq(seed + 0x00080000),
        ),
        clock=lambda: _NOW,
        uuid_factory=_uuid_seq(seed),
        exact_evidence_enabled=True,
        screen=SecretScreen(),
        attic=attic,
        metrics=metrics,
    )


def delivering(
    catalogue: Catalogue, path: Path, store: CatalogueStore, scopes: Scopes
) -> Answering:
    """The backend's own Attic, read through ``store``, whose first fetch
    is answered before delivery of the outbox commits and returned after.
    The courier delivers through the fixture's one store for the path,
    under a transaction coordinator of its own and outside the request's
    scope counter."""
    attic = real_attic(catalogue, path, store)
    courier_transactions = transactions_on(catalogue_store(path))
    courier = (
        PostgresAttic(courier_transactions)
        if catalogue.backend == "postgres"
        else SqliteAttic(path)
    )

    def answer(evidence_id: UUID, call: int) -> object:
        result = attic.fetch(evidence_id)
        if call == 1:
            assert isinstance(result, PayloadAbsent)
            report = deliver_evidence_outbox(
                courier_transactions, courier, clock=lambda: _NOW
            )
            assert (report.delivered, report.remaining) == (1, 0)
        return result

    return Answering(answer, scopes)


def instance_events(path: Path) -> list[AuditEvent]:
    return [
        parse_canonical_audit_bytes(cast(bytes, row[0]))
        for row in catalogue_rows.rows(
            path,
            "SELECT canonical_event FROM audit_events "
            "WHERE chain_kind = 'instance' ORDER BY sequence",
        )
    ]


def test_a_delivery_between_the_absent_fetch_and_the_lookup_returns_the_payload(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """The first of note 2's three race changes: with no pending entry left
    after an absent fetch, the Attic is asked once more and has the bytes,
    where one fetch gave ``evidence_unavailable``. Both fetches go to the
    backend's real Attic, and delivery commits between them."""
    evidence_id = seed(catalogue, tmp_path)
    scopes = Scopes()
    store = cast(CatalogueStore, TrackedStore(catalogue_store(tmp_path), scopes))
    attic = delivering(catalogue, tmp_path, store, scopes)
    result = tracked(tmp_path, scopes, attic).read_evidence(
        _agent_actor(),
        ReadEvidence(_SCOPE, evidence_id),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, EvidenceReadResult)
    assert result.payload.encode() == _EVIDENCE_PAYLOAD
    assert attic.fetched == [evidence_id, evidence_id]
    assert not catalogue_rows.rows(tmp_path, "SELECT 1 FROM evidence_outbox")
    event = _last_realm_event(tmp_path)
    assert (event.draft.reason_code, event.draft.grant_id) == (
        "evidence_read_completed",
        _DATA_GRANT_ID,
    )
    # The admitting read, the pending lookup, and on PostgreSQL each fetch's
    # own read, one at a time; no read open at either fetch or the audit.
    assert scopes.at_fetch == [0, 0] and scopes.at_write == [0]
    assert scopes.most == 1
    assert scopes.opened == (4 if catalogue.backend == "postgres" else 2)


@pytest.mark.parametrize(
    ("second", "code", "reason"),
    [
        (
            RuntimeError("private exception"),
            "dependency_unavailable",
            "evidence_fetch_failed",
        ),
        (PayloadCorrupt(), "evidence_corrupt", "evidence_corrupt"),
        (FetchedPayload(b"wrong"), "evidence_corrupt", "evidence_corrupt"),
        (PayloadAbsent(), "dependency_unavailable", "evidence_unavailable"),
    ],
    ids=["fails", "corrupt", "mismatched", "absent"],
)
def test_the_second_fetch_is_checked_as_the_first(
    catalogue: Catalogue, tmp_path: Path, second: object, code: str, reason: str
) -> None:
    """The second race change: after an absent fetch with nothing owed, the
    one more fetch gives its own code under the same checks, and only a
    second absence is ``evidence_unavailable``. The digest-mismatch signal
    is raised once for a corrupt answer, as for a first fetch."""
    evidence_id = seed(catalogue, tmp_path)
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute("DELETE FROM evidence_outbox")
    attic = answers(PayloadAbsent(), second)
    metrics = Metrics()
    authority = _authority(tmp_path, attic=attic, metrics=metrics)
    result = authority.read_evidence(
        _agent_actor(),
        ReadEvidence(_SCOPE, evidence_id),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, Rejected)
    assert result.failure.code.value == code
    assert attic.fetched == [evidence_id, evidence_id]
    event = _last_realm_event(tmp_path)
    assert (event.draft.reason_code, event.draft.grant_id) == (reason, _DATA_GRANT_ID)
    expected = b"1.0" if code == "evidence_corrupt" else b"0.0"
    assert (
        b"cairn_evidence_digest_mismatch_total " + expected + b"\n"
        in metrics.render()[0]
    )


def test_a_pending_entry_after_an_absent_fetch_asks_the_attic_once(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    evidence_id = seed(catalogue, tmp_path)
    attic = answers(PayloadAbsent(), FetchedPayload(_EVIDENCE_PAYLOAD))
    result = read(tmp_path, evidence_id, attic)
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.EVIDENCE_PENDING
    assert attic.fetched == [evidence_id]


def test_a_revocation_after_admission_changes_only_the_next_request(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Admission is fixed at the admitting snapshot: a revocation committed
    while the Attic is read discloses as before, the audit naming the grant
    admitted; the next request is refused before any fetch, on the
    instance chain, since no covering grant is left."""
    from test_retrieval import _TS

    evidence_id = seed(catalogue, tmp_path)

    def revoke_then_answer(_: UUID, call: int) -> object:
        with catalogue_rows.write(tmp_path) as connection:
            connection.execute(
                "INSERT INTO grant_revocations VALUES (?, ?, NULL, 'test_revocation')",
                (str(_DATA_GRANT_ID), _TS),
            )
        return FetchedPayload(_EVIDENCE_PAYLOAD)

    first = Answering(revoke_then_answer)
    admitted = read(tmp_path, evidence_id, first)
    assert isinstance(admitted, EvidenceReadResult)
    assert first.fetched == [evidence_id]
    event = _last_realm_event(tmp_path)
    assert (event.draft.reason_code, event.draft.grant_id) == (
        "evidence_read_completed",
        _DATA_GRANT_ID,
    )
    before = len(instance_events(tmp_path))
    second = Attic()
    denied = read(tmp_path, evidence_id, second)
    assert isinstance(denied, Rejected)
    assert denied.failure.code is FailureCode.AUTHORISATION_DENIED
    assert second.fetched == []
    events = instance_events(tmp_path)
    assert len(events) == before + 1
    draft = events[-1].draft
    assert draft.reason_code == "retrieve_grant_not_held"
    assert draft.chain_identity == str(_INSTANCE_ID)
    assert draft.grant_id is None and draft.action_code == "read-evidence"


@pytest.mark.parametrize(
    ("case", "fetches", "reads", "code"),
    [
        ("no_realm", 0, 1, FailureCode.NOT_FOUND),
        ("no_grant", 0, 1, FailureCode.AUTHORISATION_DENIED),
        ("no_record", 0, 1, FailureCode.NOT_FOUND),
        ("pending", 1, 2, FailureCode.EVIDENCE_PENDING),
        ("unavailable", 2, 2, FailureCode.DEPENDENCY_UNAVAILABLE),
        ("corrupt", 1, 1, FailureCode.EVIDENCE_CORRUPT),
        ("read", 1, 1, None),
    ],
)
def test_no_read_is_open_at_an_attic_call_or_an_audit_append(
    catalogue: Catalogue,
    tmp_path: Path,
    case: str,
    fetches: int,
    reads: int,
    code: FailureCode | None,
) -> None:
    """Every audit append, a denial's or the disclosure's, and every Attic
    call happens with no read open, and the request holds one store scope
    at a time. A refusal before a grant is found keeps the instance chain,
    whose identity the admitting read supplied."""
    evidence_id = seed(catalogue, tmp_path)
    scope, wanted = _SCOPE, evidence_id
    if case == "no_realm":
        scope = Scope("nowhere", _SCOPE.segments)
    elif case == "no_grant":
        edit(catalogue, tmp_path, "UPDATE grants SET operations = '[\"ingest\"]'")
    elif case == "no_record":
        wanted = UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")
    elif case == "unavailable":
        with catalogue_rows.write(tmp_path) as connection:
            connection.execute("DELETE FROM evidence_outbox")
    answer = {
        "pending": PayloadAbsent(),
        "unavailable": PayloadAbsent(),
        "corrupt": PayloadCorrupt(),
    }.get(case, FetchedPayload(_EVIDENCE_PAYLOAD))
    scopes = Scopes()
    attic = answers(answer, scopes=scopes)
    before = len(instance_events(tmp_path))
    result = tracked(tmp_path, scopes, attic).read_evidence(
        _agent_actor(), ReadEvidence(scope, wanted), correlation_id=_CORRELATION_ID
    )
    if code is None:
        assert isinstance(result, EvidenceReadResult)
    else:
        assert isinstance(result, Rejected)
        assert result.failure.code is code
    assert len(attic.fetched) == fetches
    assert scopes.at_fetch == [0] * fetches
    assert scopes.at_write == [0]
    assert scopes.opened == reads and scopes.most == 1
    unchained = case in {"no_realm", "no_grant"}
    events = instance_events(tmp_path)
    assert len(events) == before + unchained
    if unchained:
        assert events[-1].draft.chain_identity == str(_INSTANCE_ID)
        assert events[-1].draft.action_code == "read-evidence"
