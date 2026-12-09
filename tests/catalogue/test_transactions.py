import hashlib
import itertools
import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from support.catalogue_fixture import Catalogue

from cairn.catalogue import sqlite_store
from cairn.catalogue.audit import (
    ActionKind,
    AuditDraft,
    AuditEvent,
    AuditValueError,
    ChainKind,
    Outcome,
    Scope,
    ScopeRole,
    ScopeSegment,
    parse_canonical_audit_bytes,
)
from cairn.catalogue.sqlite import CATALOGUE_FILENAME
from cairn.catalogue.store import (
    CatalogueStore,
    StoreCommitUnknown,
    StoreError,
    StoreWriteConnection,
)
from cairn.catalogue.transactions import (
    AuditReceipt,
    CatalogueContention,
    CatalogueTransactionError,
    CatalogueTransactions,
    CommitAmbiguity,
    Committed,
    CompoundTransaction,
    FailureCode,
    MutationReceipt,
    MutationRejection,
    Rejected,
    Replayed,
    RetryClass,
    StableFailure,
    _MutationTransaction,
)
from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)


# The tests' own statements, which a PostgreSQL store accepts through the
# fixture's extended registry.
TEST_SHAPES = (
    "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
    "SELECT sequence, previous_hash, event_hash, canonical_event FROM audit_events ORDER BY sequence",
    "SELECT last_sequence, last_hash FROM audit_heads WHERE chain_kind = 'instance' AND chain_identity = ?",
    "SELECT sequence, role, ordinal, segment_kind, segment_id FROM audit_scope_index ORDER BY sequence, role, ordinal",
    "UPDATE audit_heads SET last_sequence = ? WHERE chain_kind = 'instance' AND chain_identity = ?",
    "SELECT count(*) FROM audit_events",
    "SELECT last_sequence FROM audit_heads WHERE chain_kind = 'instance'",
    "SELECT count(*) FROM idempotency_records",
    "SELECT count(*) FROM realms WHERE realm_id = 'created'",
    "SELECT count(*) FROM realms WHERE realm_id = 'residue'",
    "SELECT count(*) FROM realms",
    "SELECT chain_kind, chain_identity, last_sequence FROM audit_heads",
    "SELECT command_digest, mutation_id FROM idempotency_records",
    "SELECT 1",
    "SELECT realm_id FROM realms WHERE realm_id = ?",
    "SELECT outcome, reason_code FROM audit_events",
    "SELECT last_sequence FROM audit_heads WHERE chain_kind = 'realm' AND chain_identity = 'local'",
    "SELECT sequence FROM audit_events WHERE chain_kind = 'instance' ORDER BY sequence",
    "SELECT outcome, reason_code, canonical_event FROM audit_events ORDER BY chain_kind, sequence",
)


def _config(data_path: Path) -> CairnConfig:
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=INSTANCE_ID,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=data_path, credentials=data_path / "credentials"),
    )


def _draft(reason_code: str) -> AuditDraft:
    return AuditDraft(
        chain_kind=ChainKind.INSTANCE,
        chain_identity=str(INSTANCE_ID),
        principal_id=None,
        credential_verifier_id=None,
        grant_id=None,
        action_kind=ActionKind.SYSTEM,
        action_code="catalogue-check",
        source_scope=None,
        requested_scope=None,
        target_scope=None,
        outcome=Outcome.ALLOW,
        reason_code=reason_code,
        affected_assertion_ids=(),
        affected_fact_ids=(),
        affected_evidence_ids=(),
        affected_grant_ids=(),
        classification_transition=None,
        trust_transition=None,
        evidence_reference=None,
        evidence_digest=None,
        correlation_id=UUID("22222222-2222-4222-8222-222222222222"),
        idempotency_key=None,
        mutation_id=None,
        command_digest=None,
        replay_of_mutation_id=None,
        safe_request_fingerprint=None,
    )


def _values[T](values: list[T]) -> Iterator[T]:
    yield from values


def _create(catalogue: Catalogue, name: str = "c") -> None:
    catalogue.extend(TEST_SHAPES, "tests/catalogue/test_transactions.py")
    catalogue.create(name, INSTANCE_ID, NOW)


_EXAMPLES = itertools.count()


@contextmanager
def _example(catalogue: Catalogue) -> Iterator[str]:
    """A fresh catalogue for one hypothesis example, released after it."""
    name = f"example-{next(_EXAMPLES)}"
    _create(catalogue, name)
    try:
        yield name
    finally:
        catalogue.release(name)


def _add_realm_head(catalogue: Catalogue, realm: str, name: str = "c") -> None:
    with catalogue.store(name).write() as connection:
        connection.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
            (realm, "2026-08-05T12:00:00.000000Z"),
        )
        connection.execute(
            "INSERT INTO audit_heads "
            "(chain_kind, chain_identity, last_sequence, last_hash) "
            "VALUES ('realm', ?, 0, ?)",
            (realm, bytes(32)),
        )
        connection.commit()


def _encode_result(value: str, receipt: MutationReceipt) -> bytes:
    return json.dumps(
        {
            "mutation_receipt": {
                "command_digest": receipt.command_digest.hex(),
                "mutation_id": str(receipt.mutation_id),
            },
            "value": value,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def _decode_result(value: bytes) -> tuple[str, MutationReceipt]:
    document = json.loads(value)
    return (
        document["value"],
        MutationReceipt(
            mutation_id=UUID(document["mutation_receipt"]["mutation_id"]),
            command_digest=bytes.fromhex(
                document["mutation_receipt"]["command_digest"]
            ),
        ),
    )


def _mutate(
    store: CatalogueTransactions,
    draft: AuditDraft,
    mutation: Callable[[_MutationTransaction], str],
    *,
    command_digest: bytes = bytes.fromhex("11" * 32),
) -> Committed[str] | Replayed[str] | Rejected:
    return store.mutate_idempotent(
        draft,
        principal_id=UUID("66666666-6666-4666-8666-666666666666"),
        operation="realm-bootstrap",
        idempotency_key=UUID("77777777-7777-4777-8777-777777777777"),
        command_digest=command_digest,
        result_schema="cairn.result/test-v1",
        mutation=mutation,
        encode=_encode_result,
        decode=_decode_result,
    )


def test_append_advances_instance_chain_with_canonical_events(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    times = _values([NOW + timedelta(seconds=1), NOW + timedelta(seconds=2)])
    event_ids = _values(
        [
            UUID("33333333-3333-4333-8333-333333333333"),
            UUID("44444444-4444-4444-8444-444444444444"),
        ]
    )
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: next(times),
        uuid_factory=lambda: next(event_ids),
    )

    first = store.append_audit(_draft("first_check"))
    second = store.append_audit(_draft("second_check"))

    assert first.sequence == 1
    assert second.sequence == 2
    with catalogue.store("c").read() as connection:
        rows = connection.execute(
            "SELECT sequence, previous_hash, event_hash, canonical_event "
            "FROM audit_events ORDER BY sequence"
        ).fetchall()
        assert rows[0][1] == bytes(32)
        assert rows[1][1] == rows[0][2]
        assert parse_canonical_audit_bytes(rows[0][3]).sequence == 1
        assert parse_canonical_audit_bytes(rows[1][3]).sequence == 2
        assert connection.execute(
            "SELECT last_sequence, last_hash FROM audit_heads "
            "WHERE chain_kind = 'instance' AND chain_identity = ?",
            (str(INSTANCE_ID),),
        ).fetchone() == (2, rows[1][2])


def test_realm_chains_advance_independently(catalogue: Catalogue) -> None:
    _create(catalogue)
    _add_realm_head(catalogue, "alpha")
    _add_realm_head(catalogue, "beta")
    event_ids = _values(
        [
            UUID("33333333-3333-4333-8333-333333333333"),
            UUID("44444444-4444-4444-8444-444444444444"),
            UUID("55555555-5555-4555-8555-555555555555"),
        ]
    )
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: next(event_ids),
    )
    alpha = replace(
        _draft("alpha_check"),
        chain_kind=ChainKind.REALM,
        chain_identity="alpha",
    )
    beta = replace(
        _draft("beta_check"),
        chain_kind=ChainKind.REALM,
        chain_identity="beta",
    )

    assert store.append_audit(alpha).sequence == 1
    assert store.append_audit(beta).sequence == 1
    assert store.append_audit(alpha).sequence == 2


def test_concurrent_appends_are_serialised_by_supplied_writer_gate(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    ids = _values(
        [UUID(f"{index:08x}-0000-4000-8000-000000000000") for index in range(1, 9)]
    )
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: next(ids),
    )

    with ThreadPoolExecutor(max_workers=8) as executor:
        receipts = list(
            executor.map(
                store.append_audit,
                [_draft(f"check_{index}") for index in range(1, 9)],
            )
        )

    assert sorted(receipt.sequence for receipt in receipts) == list(range(1, 9))


def test_scope_projection_distinguishes_absent_root_and_segments(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    event_ids = _values(
        [
            UUID("33333333-3333-4333-8333-333333333333"),
            UUID("44444444-4444-4444-8444-444444444444"),
        ]
    )
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: next(event_ids),
    )
    realm_draft = replace(
        _draft("scope_check"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
        source_scope=Scope(realm="local", segments=()),
        requested_scope=Scope(
            realm="local",
            segments=(ScopeSegment(kind="job", identifier="job/1"),),
        ),
    )

    store.append_audit(realm_draft)
    store.append_audit(replace(realm_draft, source_scope=None, requested_scope=None))

    with catalogue.store("c").read() as connection:
        assert connection.execute(
            "SELECT sequence, role, ordinal, segment_kind, segment_id "
            "FROM audit_scope_index ORDER BY sequence, role, ordinal"
        ).fetchall() == [
            (1, "requested", 0, "job", "job/1"),
            (1, "source", -1, None, None),
        ]


def test_stale_head_compare_and_set_rolls_back_event(
    catalogue: Catalogue,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _create(catalogue)
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: UUID("33333333-3333-4333-8333-333333333333"),
    )
    original = store._insert_scope
    sabotaged = False

    def sabotage(
        connection: StoreWriteConnection,
        event: AuditEvent,
        role: ScopeRole,
        scope: Scope | None,
    ) -> None:
        nonlocal sabotaged
        original(connection, event, role, scope)
        if not sabotaged:
            sabotaged = True
            connection.execute(
                "UPDATE audit_heads SET last_sequence = ? "
                "WHERE chain_kind = 'instance' AND chain_identity = ?",
                (99, str(INSTANCE_ID)),
            )

    monkeypatch.setattr(store, "_insert_scope", sabotage)

    with pytest.raises(CatalogueTransactionError) as caught:
        store.append_audit(_draft("stale_head"))

    assert caught.value.code == "stale_audit_head"
    with catalogue.store("c").read() as connection:
        assert connection.execute("SELECT count(*) FROM audit_events").fetchone() == (
            0,
        )
        assert connection.execute(
            "SELECT last_sequence FROM audit_heads WHERE chain_kind = 'instance'"
        ).fetchone() == (0,)


def test_idempotent_mutation_commits_and_replays_exact_result(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    ids = _values(
        [
            UUID("33333333-3333-4333-8333-333333333333"),
            UUID("44444444-4444-4444-8444-444444444444"),
            UUID("55555555-5555-4555-8555-555555555555"),
        ]
    )
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: next(ids),
    )
    calls = 0

    def mutation(transaction: _MutationTransaction) -> str:
        nonlocal calls
        calls += 1
        transaction.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
            ("created", "2026-08-05T12:00:01.000000Z"),
        )
        return "created"

    draft = replace(
        _draft("realm_created"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
        action_kind=ActionKind.ADMINISTRATION,
        action_code="realm-bootstrap",
    )
    committed = _mutate(store, draft, mutation)
    restarted = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=2),
        uuid_factory=lambda: next(ids),
    )
    replayed = _mutate(restarted, draft, mutation)

    assert isinstance(committed, Committed)
    assert isinstance(replayed, Replayed)
    assert committed.value == replayed.value == "created"
    assert committed.mutation_receipt == replayed.mutation_receipt
    assert committed.audit_receipt.sequence == 1
    assert replayed.audit_receipt.sequence == 2
    assert calls == 1
    with catalogue.store("c").read() as connection:
        assert connection.execute(
            "SELECT count(*) FROM idempotency_records"
        ).fetchone() == (1,)
        assert connection.execute(
            "SELECT count(*) FROM realms WHERE realm_id = 'created'"
        ).fetchone() == (1,)


def test_changed_command_is_audited_idempotency_conflict(catalogue: Catalogue) -> None:
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    ids = _values(
        [
            UUID("33333333-3333-4333-8333-333333333333"),
            UUID("44444444-4444-4444-8444-444444444444"),
            UUID("55555555-5555-4555-8555-555555555555"),
        ]
    )
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: next(ids),
    )
    draft = replace(
        _draft("realm_created"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
    )
    principal_id = UUID("66666666-6666-4666-8666-666666666666")
    key = UUID("77777777-7777-4777-8777-777777777777")

    store.mutate_idempotent(
        draft,
        principal_id=principal_id,
        operation="realm-bootstrap",
        idempotency_key=key,
        command_digest=bytes.fromhex("11" * 32),
        result_schema="cairn.result/test-v1",
        mutation=lambda _transaction: "created",
        encode=_encode_result,
        decode=_decode_result,
    )
    conflict = store.mutate_idempotent(
        draft,
        principal_id=principal_id,
        operation="realm-bootstrap",
        idempotency_key=key,
        command_digest=bytes.fromhex("22" * 32),
        result_schema="cairn.result/test-v1",
        mutation=lambda _transaction: "must-not-run",
        encode=_encode_result,
        decode=_decode_result,
    )

    assert isinstance(conflict, Rejected)
    assert conflict.failure.code is FailureCode.IDEMPOTENCY_CONFLICT
    assert conflict.audit_receipt.sequence == 2


def test_mutation_failure_rolls_back_domain_audit_and_idempotency(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: UUID("33333333-3333-4333-8333-333333333333"),
    )
    draft = replace(
        _draft("realm_created"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
    )

    def fail(transaction: _MutationTransaction) -> str:
        transaction.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
            ("residue", "2026-08-05T12:00:01.000000Z"),
        )
        raise RuntimeError("injected failure")

    with pytest.raises(RuntimeError):
        store.mutate_idempotent(
            draft,
            principal_id=UUID("66666666-6666-4666-8666-666666666666"),
            operation="realm-bootstrap",
            idempotency_key=UUID("77777777-7777-4777-8777-777777777777"),
            command_digest=bytes.fromhex("11" * 32),
            result_schema="cairn.result/test-v1",
            mutation=fail,
            encode=_encode_result,
            decode=_decode_result,
        )

    with catalogue.store("c").read() as connection:
        assert connection.execute(
            "SELECT count(*) FROM realms WHERE realm_id = 'residue'"
        ).fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM audit_events").fetchone() == (
            0,
        )
        assert connection.execute(
            "SELECT count(*) FROM idempotency_records"
        ).fetchone() == (0,)


def test_audit_only_rejection_is_durable(catalogue: Catalogue) -> None:
    _create(catalogue)
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: UUID("33333333-3333-4333-8333-333333333333"),
    )
    failure = StableFailure(
        code=FailureCode.AUTHORISATION_DENIED,
        safe_message="The operation is not authorised.",
        correlation_id=UUID("22222222-2222-4222-8222-222222222222"),
        retry=RetryClass.NEVER,
    )

    rejected = store.reject(
        replace(
            _draft("authorisation_denied"),
            outcome=Outcome.DENY,
        ),
        failure,
    )

    assert rejected == Rejected(failure=failure, audit_receipt=rejected.audit_receipt)
    assert rejected.audit_receipt.sequence == 1


def test_replay_detects_corrupt_stored_result_after_restart(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    ids = _values(
        [
            UUID("33333333-3333-4333-8333-333333333333"),
            UUID("44444444-4444-4444-8444-444444444444"),
        ]
    )
    draft = replace(
        _draft("realm_created"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
    )
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: next(ids),
    )

    def mutation(_transaction: _MutationTransaction) -> str:
        return "created"

    _mutate(store, draft, mutation)
    with catalogue.tamper("c", "data") as connection:
        connection.execute(
            "UPDATE idempotency_records SET result_digest = ?",
            (bytes(32),),
        )
    restarted = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=2),
        uuid_factory=lambda: next(ids),
    )

    with pytest.raises(CatalogueTransactionError) as caught:
        _mutate(restarted, draft, mutation)

    assert caught.value.code == "idempotency_record_corrupt"


@pytest.mark.sqlite_only
def test_audit_event_guard_rejects_update_and_delete(catalogue: Catalogue) -> None:
    _create(catalogue)
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: UUID("33333333-3333-4333-8333-333333333333"),
    )
    store.append_audit(_draft("guard_check"))
    with closing(
        sqlite3.connect(catalogue.path("c") / CATALOGUE_FILENAME)
    ) as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE audit_events SET reason_code = 'changed'")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("DELETE FROM audit_events")


def test_matching_idempotency_state_resolves_ambiguous_commit(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    ids = _values(
        [
            UUID("33333333-3333-4333-8333-333333333333"),
            UUID("44444444-4444-4444-8444-444444444444"),
        ]
    )

    def commit_then_lose_acknowledgement(connection: StoreWriteConnection) -> None:
        connection.commit()
        raise CommitAmbiguity

    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: next(ids),
        commit=commit_then_lose_acknowledgement,
    )
    draft = replace(
        _draft("realm_created"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
    )

    outcome = _mutate(store, draft, lambda _transaction: "created")

    assert isinstance(outcome, Committed)
    with catalogue.store("c").read() as connection:
        assert connection.execute(
            "SELECT count(*) FROM idempotency_records"
        ).fetchone() == (1,)


def test_absent_idempotency_state_records_error_after_ambiguous_commit(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    ids = _values(
        [
            UUID("33333333-3333-4333-8333-333333333333"),
            UUID("44444444-4444-4444-8444-444444444444"),
            UUID("55555555-5555-4555-8555-555555555555"),
        ]
    )

    def lose_before_commit(connection: StoreWriteConnection) -> None:
        connection.rollback()
        raise CommitAmbiguity

    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: next(ids),
        commit=lose_before_commit,
    )
    draft = replace(
        _draft("realm_created"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
    )

    with pytest.raises(CatalogueTransactionError) as caught:
        _mutate(store, draft, lambda _transaction: "created")

    assert caught.value.code == "commit_outcome_unknown"
    with catalogue.store("c").read() as connection:
        assert connection.execute(
            "SELECT count(*) FROM idempotency_records"
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT outcome, reason_code FROM audit_events"
        ).fetchall() == [("error", "commit_ambiguous")]


# --- Every commit path with its acknowledgement lost (slice 4, PR B, Step 1) ---


class _LosingConnection:
    """A write connection whose commit, when its store is armed, is lost
    the way a PostgreSQL store's is when the connection drops at COMMIT:
    the store raises ``StoreCommitUnknown``, the commit having taken effect
    (``after``) or not (``before``)."""

    def __init__(self, inner: Any, store: "_Losing") -> None:
        self._inner = inner
        self._store = store

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def commit(self) -> None:
        lost, self._store.lost = self._store.lost, None
        if lost != "before":
            self._inner.commit()
        else:
            self._inner.rollback()
        if lost is not None:
            if self._store.on_lost is not None:
                self._store.on_lost()
            raise StoreCommitUnknown("store_commit_unknown")


class _Losing:
    """The catalogue's store, losing the next commit made through it once
    ``lost`` is set; every connection it hands out is the store's own."""

    def __init__(self, inner: CatalogueStore) -> None:
        self._inner = inner
        self.dialect = inner.dialect
        self.lost: str | None = None
        # Runs once the commit is lost, before the store says so.
        self.on_lost: Callable[[], None] | None = None

    def describe(self) -> Any:
        return self._inner.describe()

    def read(self) -> Any:
        return self._inner.read()

    @contextmanager
    def write(self) -> Iterator[Any]:
        with self._inner.write() as connection:
            yield _LosingConnection(connection, self)

    @contextmanager
    def resolve(self) -> Iterator[Any]:
        with self._inner.resolve() as connection:
            yield _LosingConnection(connection, self)


_DENIED = StableFailure(
    code=FailureCode.AUTHORISATION_DENIED,
    safe_message="The operation is not authorised.",
    correlation_id=UUID("22222222-2222-4222-8222-222222222222"),
    retry=RetryClass.NEVER,
)
_PRINCIPAL = UUID("66666666-6666-4666-8666-666666666666")
_KEY = UUID("77777777-7777-4777-8777-777777777777")

# What reaches the caller of each path when its commit is lost, after the
# commit took effect and before, and the audit events then stored, as
# (outcome, reason), by chain and sequence. The audit-only paths (the
# denial after a rejected mutation, ``reject`` and ``append_audit``) resolve
# nothing, having no idempotency row to prove a commit by: their caller is
# told the outcome is unknown, and the event is there or it is not. No path
# lets the store's own StoreCommitUnknown through ("raw") for a lost commit.
LOST_COMMITS: dict[tuple[str, str], tuple[str, list[tuple[str, str]]]] = {
    ("fresh", "after"): ("committed", [("allow", "realm_created")]),
    ("fresh", "before"): ("commit_outcome_unknown", [("error", "commit_ambiguous")]),
    ("replay", "after"): (
        "commit_outcome_unknown",
        [
            ("allow", "realm_created"),
            ("allow", "idempotent_replay"),
            ("error", "commit_ambiguous"),
        ],
    ),
    ("replay", "before"): (
        "commit_outcome_unknown",
        [("allow", "realm_created"), ("error", "commit_ambiguous")],
    ),
    ("conflict", "after"): (
        "commit_outcome_unknown",
        [
            ("allow", "realm_created"),
            ("deny", "idempotency_conflict"),
            ("error", "commit_ambiguous"),
        ],
    ),
    ("conflict", "before"): (
        "commit_outcome_unknown",
        [("allow", "realm_created"), ("error", "commit_ambiguous")],
    ),
    ("denial", "after"): ("commit_outcome_unknown", [("deny", "authorisation_denied")]),
    ("denial", "before"): ("commit_outcome_unknown", []),
    ("reject", "after"): ("commit_outcome_unknown", [("deny", "authorisation_denied")]),
    ("reject", "before"): ("commit_outcome_unknown", []),
    ("audit", "after"): ("commit_outcome_unknown", [("allow", "audit_check")]),
    ("audit", "before"): ("commit_outcome_unknown", []),
    ("compound", "after"): ("commit_outcome_unknown", [("allow", "first_event")]),
    ("compound", "before"): ("commit_outcome_unknown", []),
}


def _realm_draft() -> AuditDraft:
    return replace(
        _draft("realm_created"), chain_kind=ChainKind.REALM, chain_identity="local"
    )


def lost_commit(
    path: str, transactions: CatalogueTransactions, arm: Callable[[], None]
) -> object:
    """Runs one commit path on a catalogue with the realm ``local``, its
    commit lost by ``arm``, called just before the path runs, and gives
    what reached the caller: the outcome, ``commit_outcome_unknown`` or
    the store's own exception. A replay and a conflict follow a mutation
    committed first under the same key."""
    draft = _realm_draft()
    if path in ("replay", "conflict"):
        assert isinstance(_mutate(transactions, draft, lambda _t: "created"), Committed)
    denial = replace(draft, outcome=Outcome.DENY, reason_code="authorisation_denied")

    def deny(_transaction: _MutationTransaction) -> str:
        raise MutationRejection(_DENIED, denial)

    def compound(transaction: CompoundTransaction) -> None:
        transaction.append(_draft("first_event"))

    arm()
    try:
        if path in ("fresh", "replay"):
            return _mutate(transactions, draft, lambda _t: "created")
        if path == "conflict":
            return _mutate(
                transactions,
                draft,
                lambda _t: "must-not-run",
                command_digest=bytes.fromhex("22" * 32),
            )
        if path == "denial":
            return _mutate(transactions, draft, deny)
        if path == "reject":
            return transactions.reject(
                replace(
                    _draft("authorisation_denied"),
                    outcome=Outcome.DENY,
                ),
                _DENIED,
            )
        if path == "audit":
            return transactions.append_audit(_draft("audit_check"))
        assert path == "compound"
        return transactions.execute_compound(compound)
    except (CatalogueTransactionError, StoreCommitUnknown) as error:
        return error


def signal(reached: object) -> str:
    """The signal the caller got, named as ``LOST_COMMITS`` names it."""
    if isinstance(reached, Committed):
        return "committed"
    if isinstance(reached, CatalogueTransactionError):
        return reached.code
    if type(reached) is StoreCommitUnknown:
        return "raw"
    return repr(reached)


def stored_events(store: CatalogueStore) -> list[tuple[str, str, bytes]]:
    with store.read() as connection:
        return [
            (outcome, reason, bytes(canonical))
            for outcome, reason, canonical in connection.execute(
                "SELECT outcome, reason_code, canonical_event FROM audit_events "
                "ORDER BY chain_kind, sequence"
            ).fetchall()
        ]


def ambiguous_draft(path: str) -> AuditDraft:
    """The ERROR event the transaction layer appends for an unresolved
    idempotent mutation: the caller's draft, today's fields."""
    return replace(
        _realm_draft(),
        principal_id=_PRINCIPAL,
        outcome=Outcome.ERROR,
        reason_code="commit_ambiguous",
        idempotency_key=_KEY,
        mutation_id=None,
        command_digest=bytes.fromhex(("22" if path == "conflict" else "11") * 32),
        replay_of_mutation_id=None,
        evidence_reference=None,
        evidence_digest=None,
    )


def check_lost_commit(
    path: str, lost: str, reached: object, events: list[tuple[str, str, bytes]]
) -> None:
    """What reached the caller and the audit events stored are what
    ``LOST_COMMITS`` records, and an ERROR event carries today's fields."""
    expected_signal, expected_events = LOST_COMMITS[path, lost]
    assert signal(reached) == expected_signal
    assert [(outcome, reason) for outcome, reason, _ in events] == expected_events
    for outcome, _, canonical in events:
        if outcome == "error":
            assert parse_canonical_audit_bytes(canonical).draft == ambiguous_draft(path)


@pytest.mark.parametrize("lost", ["after", "before"])
@pytest.mark.parametrize(
    "path",
    ["fresh", "replay", "conflict", "denial", "reject", "audit", "compound"],
)
def test_each_commit_path_gives_its_signal_when_the_commit_is_lost(
    catalogue: Catalogue, path: str, lost: str
) -> None:
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    store = _Losing(catalogue.store("c"))
    transactions = CatalogueTransactions(
        store,
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=_uuid_sequence(),
    )

    def arm() -> None:
        store.lost = lost

    reached = lost_commit(path, transactions, arm)

    assert store.lost is None, "the commit was not lost"
    check_lost_commit(path, lost, reached, stored_events(catalogue.store("c")))


def _losing(catalogue: Catalogue) -> tuple[_Losing, CatalogueTransactions]:
    """A catalogue with the realm ``local``, and transactions on a store
    that loses a commit when armed."""
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    store = _Losing(catalogue.store("c"))
    return store, CatalogueTransactions(
        store,
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=_uuid_sequence(),
    )


def _reached(attempt: Callable[[], object]) -> object:
    try:
        return attempt()
    except CatalogueTransactionError as error:
        return error


_CHANGED: dict[str, object] = {
    "command_digest": bytes.fromhex("33" * 32),
    "mutation_id": "99999999-9999-4999-8999-999999999999",
    "original_event_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
}


@pytest.mark.parametrize("field", ["none", *_CHANGED])
def test_a_lost_commit_is_proved_only_by_its_row_exactly_as_written(
    catalogue: Catalogue, field: str
) -> None:
    """The commit took effect, and before the resolution reads its row one
    field of it is changed: a row that merely exists, or that matches in
    two fields of the three, proves nothing."""
    store, transactions = _losing(catalogue)

    def change() -> None:
        if field == "none":
            return
        with catalogue.tamper("c", "data") as connection:
            connection.execute(
                f"UPDATE idempotency_records SET {field} = ?", (_CHANGED[field],)
            )

    store.lost, store.on_lost = "after", change

    reached = _reached(lambda: _mutate(transactions, _realm_draft(), lambda _t: "c"))

    reasons = [(o, r) for o, r, _ in stored_events(catalogue.store("c"))]
    if field == "none":
        assert isinstance(reached, Committed)
        assert reasons == [("allow", "realm_created")]
    else:
        assert signal(reached) == "commit_outcome_unknown"
        assert reasons == [("allow", "realm_created"), ("error", "commit_ambiguous")]


def test_the_ambiguity_event_clears_the_evidence_fields_of_the_callers_draft(
    catalogue: Catalogue,
) -> None:
    store, transactions = _losing(catalogue)
    draft = replace(
        _realm_draft(),
        action_kind=ActionKind.DATA,
        action_code="ingest",
        evidence_reference=UUID("88888888-8888-4888-8888-888888888888"),
        evidence_digest=bytes(range(32)),
    )
    store.lost = "before"

    reached = _reached(lambda: _mutate(transactions, draft, lambda _t: "created"))

    assert signal(reached) == "commit_outcome_unknown"
    ((outcome, _, canonical),) = stored_events(catalogue.store("c"))
    assert outcome == "error"
    recorded = parse_canonical_audit_bytes(canonical).draft
    assert recorded.evidence_reference is None and recorded.evidence_digest is None
    assert recorded == replace(
        ambiguous_draft("fresh"), action_kind=ActionKind.DATA, action_code="ingest"
    )


@pytest.mark.parametrize("where", ["reauthorise", "mutation"])
def test_an_unknown_commit_raised_before_the_commit_is_not_resolved(
    catalogue: Catalogue, where: str
) -> None:
    """Only the commit's own loss is resolved: one a callback raises is
    handled as any failure, rolled back and raised as it is."""
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    transactions = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=_uuid_sequence(),
    )

    def lose(_transaction: Any) -> Any:
        raise StoreCommitUnknown("store_commit_unknown")

    with pytest.raises(StoreCommitUnknown) as caught:
        transactions.mutate_idempotent(
            _realm_draft(),
            principal_id=_PRINCIPAL,
            operation="realm-bootstrap",
            idempotency_key=_KEY,
            command_digest=bytes.fromhex("11" * 32),
            result_schema="cairn.result/test-v1",
            mutation=lose if where == "mutation" else (lambda _t: "created"),
            encode=_encode_result,
            decode=_decode_result,
            reauthorise=lose if where == "reauthorise" else None,
        )

    assert type(caught.value) is StoreCommitUnknown
    assert stored_events(catalogue.store("c")) == []


class _LosingStatement(_LosingConnection):
    """A write connection whose INSERT of an audit event raises
    ``StoreCommitUnknown``: an unknown commit that is not the commit's."""

    def execute(self, sql: str, *rest: Any) -> Any:
        if sql.startswith("INSERT INTO audit_events"):
            raise StoreCommitUnknown("store_commit_unknown")
        return self._inner.execute(sql, *rest)


class _LosingStatements(_Losing):
    @contextmanager
    def write(self) -> Iterator[Any]:
        with self._inner.write() as connection:
            yield _LosingStatement(connection, self)


@pytest.mark.parametrize("path", ["denial", "reject", "audit"])
def test_an_unknown_commit_raised_by_an_audit_only_append_is_not_its_commits(
    catalogue: Catalogue, path: str
) -> None:
    """The audit-only paths report ``commit_outcome_unknown`` for the loss
    of their own commit alone: the same exception from the statement
    before it is raised as it is, and no event is stored."""
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    transactions = CatalogueTransactions(
        _LosingStatements(catalogue.store("c")),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=_uuid_sequence(),
    )

    reached = lost_commit(path, transactions, lambda: None)

    assert signal(reached) == "raw"
    assert stored_events(catalogue.store("c")) == []


def test_a_resolution_is_one_transaction(catalogue: Catalogue) -> None:
    _create(catalogue)
    with catalogue.store("c").resolve() as connection:
        assert connection.owned
        with pytest.raises(StoreError, match="a resolution is one transaction"):
            connection.begin()


@pytest.mark.sqlite_only
def test_a_catalogue_the_resolution_cannot_open_leaves_the_outcome_unknown(
    catalogue: Catalogue,
) -> None:
    """The catalogue file goes between the lost commit and the
    resolution: the store's failure to open it is the seam's, and the
    caller is told the outcome is unknown, not the opener's error."""
    store, transactions = _losing(catalogue)
    path = catalogue.path("c") / CATALOGUE_FILENAME
    away = path.with_name("away.sqlite3")

    def take_away() -> None:
        path.rename(away)

    store.lost, store.on_lost = "before", take_away
    try:
        reached = _reached(
            lambda: _mutate(transactions, _realm_draft(), lambda _t: "created")
        )
    finally:
        away.rename(path)

    assert signal(reached) == "commit_outcome_unknown"
    assert stored_events(catalogue.store("c")) == []


@pytest.mark.sqlite_only
def test_a_driver_error_ending_the_resolution_leaves_the_outcome_unknown(
    catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The resolution's append fails (its chain's head has gone), and the
    rollback that ends its transaction then fails in the driver: the
    caller is told the outcome is unknown, not the driver's error."""
    store, transactions = _losing(catalogue)
    real = sqlite_store._Guard.store_control
    armed: list[bool] = []

    @contextmanager
    def failing(self: Any) -> Iterator[None]:
        # Once armed, the first transaction control issued while a
        # transaction is open: the rollback ending the resolution's.
        ending = bool(armed) and self._raw.in_transaction
        with real(self):
            yield
        if ending:
            armed.clear()
            raise sqlite3.OperationalError("disk I/O error")

    def lose_the_head() -> None:
        with catalogue.tamper("c", "data") as connection:
            connection.execute("DELETE FROM audit_heads WHERE chain_kind = 'realm'")
        armed.append(True)

    monkeypatch.setattr(sqlite_store._Guard, "store_control", failing)
    store.lost, store.on_lost = "before", lose_the_head

    reached = _reached(lambda: _mutate(transactions, _realm_draft(), lambda _t: "c"))

    assert signal(reached) == "commit_outcome_unknown"
    assert not armed, "the rollback ending the resolution did not fail"


_HOSTILE_REALM = "'; DROP TABLE audit_events; --‮EVIL"


def _catalogue_bytes(data_path: Path) -> bytes:
    return b"".join(
        path.read_bytes()
        for path in sorted(data_path.iterdir())
        if path.is_file() and path.name.startswith(CATALOGUE_FILENAME)
    )


@pytest.mark.sqlite_only
def test_unbindable_request_records_only_a_fingerprint_in_the_instance_chain(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    fingerprint = hashlib.sha256(_HOSTILE_REALM.encode()).digest()
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: UUID("33333333-3333-4333-8333-333333333333"),
    )
    draft = replace(
        _draft("unknown_realm"),
        outcome=Outcome.DENY,
        safe_request_fingerprint=fingerprint,
    )

    receipt = store.append_audit(draft)

    assert receipt.chain_kind is ChainKind.INSTANCE
    assert receipt.chain_identity == str(INSTANCE_ID)
    connection = sqlite3.connect(catalogue.path("c") / CATALOGUE_FILENAME)
    canonical = connection.execute(
        "SELECT canonical_event FROM audit_events"
    ).fetchone()[0]
    stored = parse_canonical_audit_bytes(canonical)
    assert stored.draft.safe_request_fingerprint == fingerprint
    assert stored.draft.source_scope is None
    assert stored.draft.requested_scope is None
    assert stored.draft.target_scope is None
    assert connection.execute("SELECT count(*) FROM realms").fetchone() == (0,)
    assert connection.execute(
        "SELECT count(*) FROM audit_heads WHERE chain_kind = 'realm'"
    ).fetchone() == (0,)
    assert connection.execute("SELECT count(*) FROM audit_scope_index").fetchone() == (
        0,
    )
    connection.close()
    assert _HOSTILE_REALM.encode() not in _catalogue_bytes(catalogue.path("c"))


def test_hostile_realm_text_cannot_enter_instance_identity_or_scope() -> None:
    with pytest.raises(AuditValueError) as identity_error:
        replace(_draft("unknown_realm"), chain_identity=_HOSTILE_REALM)

    assert identity_error.value.code == "invalid_uuid"

    with pytest.raises(AuditValueError) as realm_error:
        Scope(realm=_HOSTILE_REALM, segments=())

    assert realm_error.value.code == "invalid_realm"

    with pytest.raises(AuditValueError) as scope_error:
        replace(
            _draft("unknown_realm"),
            requested_scope=Scope(realm="local", segments=()),
        )

    assert scope_error.value.code == "instance_scope_forbidden"


def test_unknown_realm_append_fails_closed_without_creating_authority_state(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: UUID("33333333-3333-4333-8333-333333333333"),
    )
    draft = replace(
        _draft("unknown_realm"),
        chain_kind=ChainKind.REALM,
        chain_identity="ghost",
        outcome=Outcome.DENY,
    )

    with pytest.raises(CatalogueTransactionError) as caught:
        store.append_audit(draft)

    assert caught.value.code == "audit_chain_unavailable"
    with catalogue.store("c").read() as connection:
        assert connection.execute("SELECT count(*) FROM realms").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM audit_events").fetchone() == (
            0,
        )
        assert connection.execute(
            "SELECT chain_kind, chain_identity, last_sequence FROM audit_heads"
        ).fetchall() == [("instance", str(INSTANCE_ID), 0)]


def _uuid_sequence() -> Callable[[], UUID]:
    counter = itertools.count(1)
    return lambda: UUID(f"{next(counter):08x}-0000-4000-8000-000000000000")


def _encode_text_result(value: str, receipt: MutationReceipt) -> bytes:
    return json.dumps(
        {
            "mutation_receipt": {
                "command_digest": receipt.command_digest.hex(),
                "mutation_id": str(receipt.mutation_id),
            },
            "value": value,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


_OPERATIONS = st.from_regex(r"[a-z][a-z0-9-]{0,20}[a-z0-9]", fullmatch=True)
_RESULT_TEXT = st.text(st.characters(exclude_categories=["Cs"]), max_size=40)


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    principal_id=st.uuids(version=4),
    operation=_OPERATIONS,
    idempotency_key=st.uuids(version=4),
    command_digest=st.binary(min_size=32, max_size=32),
    value=_RESULT_TEXT,
)
def test_replay_returns_the_exact_committed_result_for_any_command(
    catalogue: Catalogue,
    principal_id: UUID,
    operation: str,
    idempotency_key: UUID,
    command_digest: bytes,
    value: str,
) -> None:
    with _example(catalogue) as name:
        store = CatalogueTransactions(
            catalogue.store(name),
            writer_gate=threading.Lock(),
            clock=lambda: NOW + timedelta(seconds=1),
            uuid_factory=_uuid_sequence(),
        )

        def attempt(
            reason_code: str,
            digest: bytes,
        ) -> Committed[str] | Replayed[str] | Rejected:
            return store.mutate_idempotent(
                _draft(reason_code),
                principal_id=principal_id,
                operation=operation,
                idempotency_key=idempotency_key,
                command_digest=digest,
                result_schema="cairn.result/test-v1",
                mutation=lambda _transaction: value,
                encode=_encode_text_result,
                decode=_decode_result,
            )

        committed = attempt("first_write", command_digest)
        replayed = attempt("replayed_write", command_digest)

        assert isinstance(committed, Committed)
        assert isinstance(replayed, Replayed)
        assert committed.value == value
        assert replayed.value == value
        assert replayed.mutation_receipt == committed.mutation_receipt
        with catalogue.store(name).read() as connection:
            assert connection.execute(
                "SELECT count(*) FROM idempotency_records"
            ).fetchone() == (1,)


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    principal_id=st.uuids(version=4),
    operation=_OPERATIONS,
    idempotency_key=st.uuids(version=4),
    first_digest=st.binary(min_size=32, max_size=32),
    second_digest=st.binary(min_size=32, max_size=32),
)
def test_reused_idempotency_key_with_another_command_always_conflicts(
    catalogue: Catalogue,
    principal_id: UUID,
    operation: str,
    idempotency_key: UUID,
    first_digest: bytes,
    second_digest: bytes,
) -> None:
    assume(first_digest != second_digest)
    with _example(catalogue) as name:
        store = CatalogueTransactions(
            catalogue.store(name),
            writer_gate=threading.Lock(),
            clock=lambda: NOW + timedelta(seconds=1),
            uuid_factory=_uuid_sequence(),
        )

        def attempt(
            reason_code: str,
            digest: bytes,
        ) -> Committed[str] | Replayed[str] | Rejected:
            return store.mutate_idempotent(
                _draft(reason_code),
                principal_id=principal_id,
                operation=operation,
                idempotency_key=idempotency_key,
                command_digest=digest,
                result_schema="cairn.result/test-v1",
                mutation=lambda _transaction: "stored",
                encode=_encode_text_result,
                decode=_decode_result,
            )

        committed = attempt("first_write", first_digest)
        rejected = attempt("conflicting_write", second_digest)

        assert isinstance(committed, Committed)
        assert isinstance(rejected, Rejected)
        assert rejected.failure.code is FailureCode.IDEMPOTENCY_CONFLICT
        assert rejected.failure.retry is RetryClass.NEVER
        with catalogue.store(name).read() as connection:
            assert connection.execute(
                "SELECT command_digest, mutation_id FROM idempotency_records"
            ).fetchall() == [
                (first_digest, str(committed.mutation_receipt.mutation_id))
            ]


def test_mutation_transaction_query_sees_uncommitted_writes_and_expires(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: UUID("33333333-3333-4333-8333-333333333333"),
    )
    draft = replace(
        _draft("realm_created"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
    )
    captured: list[tuple[tuple[object, ...], ...]] = []
    holder: list[_MutationTransaction] = []

    def mutation(transaction: _MutationTransaction) -> str:
        holder.append(transaction)
        transaction.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
            ("created", "2026-08-05T12:00:01.000000Z"),
        )
        captured.append(
            transaction.query(
                "SELECT realm_id FROM realms WHERE realm_id = ?",
                ("created",),
            )
        )
        return "created"

    _mutate(store, draft, mutation)

    assert captured == [(("created",),)]
    with pytest.raises(CatalogueTransactionError) as caught:
        holder[0].query("SELECT 1")
    assert caught.value.code == "transaction_expired"


def test_mutation_rejection_rolls_back_and_records_durable_denial(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    calls = 0
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=_uuid_sequence(),
    )
    draft = replace(
        _draft("realm_created"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
    )
    failure = StableFailure(
        code=FailureCode.AUTHORISATION_DENIED,
        safe_message="The operation is not authorised.",
        correlation_id=UUID("22222222-2222-4222-8222-222222222222"),
        retry=RetryClass.NEVER,
    )
    denial_draft = replace(
        draft,
        outcome=Outcome.DENY,
        reason_code="authorisation_denied",
    )

    def reject(transaction: _MutationTransaction) -> str:
        nonlocal calls
        calls += 1
        transaction.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
            ("residue", "2026-08-05T12:00:01.000000Z"),
        )
        raise MutationRejection(failure, denial_draft)

    outcome = _mutate(store, draft, reject)

    assert isinstance(outcome, Rejected)
    assert outcome.failure == failure
    assert outcome.audit_receipt.sequence == 1
    with catalogue.store("c").read() as connection:
        assert connection.execute(
            "SELECT count(*) FROM realms WHERE realm_id = 'residue'"
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT count(*) FROM idempotency_records"
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT outcome, reason_code FROM audit_events"
        ).fetchall() == [("deny", "authorisation_denied")]
        assert calls == 1

    retried = _mutate(store, draft, reject)

    assert isinstance(retried, Rejected)
    assert calls == 2, "a retried attempt with the same key must re-evaluate"
    # A read transaction holds its snapshot on both backends, so the second
    # look is a second transaction.
    with catalogue.store("c").read() as connection:
        assert connection.execute("SELECT count(*) FROM audit_events").fetchone() == (
            2,
        )
        assert connection.execute(
            "SELECT count(*) FROM idempotency_records"
        ).fetchone() == (0,)


def test_execute_compound_commits_two_chained_events_and_domain_rows(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    ids = _values(
        [
            UUID("33333333-3333-4333-8333-333333333333"),
            UUID("44444444-4444-4444-8444-444444444444"),
        ]
    )
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: next(ids),
    )
    first_draft = replace(
        _draft("first_event"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
    )
    second_draft = replace(
        _draft("second_event"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
    )

    def work(transaction: CompoundTransaction) -> tuple[AuditReceipt, AuditReceipt]:
        first = transaction.append(first_draft)
        transaction.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
            ("created", "2026-08-05T12:00:01.000000Z"),
        )
        assert transaction.query(
            "SELECT realm_id FROM realms WHERE realm_id = ?", ("created",)
        ) == (("created",),)
        second = transaction.append(second_draft)
        return first, second

    first, second = store.execute_compound(work)

    assert first.sequence == 1
    assert second.sequence == 2
    with catalogue.store("c").read() as connection:
        assert connection.execute("SELECT count(*) FROM audit_events").fetchone() == (
            2,
        )
        assert connection.execute(
            "SELECT count(*) FROM realms WHERE realm_id = 'created'"
        ).fetchone() == (1,)
        assert connection.execute(
            "SELECT last_sequence FROM audit_heads WHERE chain_kind = 'realm' "
            "AND chain_identity = 'local'"
        ).fetchone() == (2,)


def test_execute_compound_failure_after_first_append_rolls_back_everything(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: UUID("33333333-3333-4333-8333-333333333333"),
    )
    first_draft = replace(
        _draft("first_event"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
    )

    def work(transaction: CompoundTransaction) -> None:
        transaction.append(first_draft)
        transaction.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
            ("residue", "2026-08-05T12:00:01.000000Z"),
        )
        raise RuntimeError("injected failure")

    with pytest.raises(RuntimeError):
        store.execute_compound(work)

    with catalogue.store("c").read() as connection:
        assert connection.execute("SELECT count(*) FROM audit_events").fetchone() == (
            0,
        )
        assert connection.execute(
            "SELECT count(*) FROM realms WHERE realm_id = 'residue'"
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT last_sequence FROM audit_heads WHERE chain_kind = 'realm' "
            "AND chain_identity = 'local'"
        ).fetchone() == (0,)


def test_execute_compound_transaction_expires_after_work_returns(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: UUID("33333333-3333-4333-8333-333333333333"),
    )
    holder: list[CompoundTransaction] = []

    def work(transaction: CompoundTransaction) -> None:
        holder.append(transaction)

    store.execute_compound(work)

    with pytest.raises(CatalogueTransactionError) as caught:
        holder[0].query("SELECT 1")
    assert caught.value.code == "transaction_expired"


def test_execute_compound_ambiguous_commit_fails_closed(catalogue: Catalogue) -> None:
    _create(catalogue)

    def lose_after_commit(connection: StoreWriteConnection) -> None:
        connection.commit()
        raise CommitAmbiguity

    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: UUID("33333333-3333-4333-8333-333333333333"),
        commit=lose_after_commit,
    )

    def work(transaction: CompoundTransaction) -> None:
        transaction.append(_draft("first_event"))

    with pytest.raises(CatalogueTransactionError) as caught:
        store.execute_compound(work)

    assert caught.value.code == "commit_outcome_unknown"


def _captured_busy_error(data_path: Path) -> sqlite3.OperationalError:
    """A genuine ``SQLITE_BUSY``, contended out of SQLite itself.

    A Python-constructed ``OperationalError`` carries no
    ``sqlite_errorcode`` at all, so nothing synthetic can exercise the
    primary-result-code test the mapping makes.
    """
    holder = sqlite3.connect(
        data_path / CATALOGUE_FILENAME,
        timeout=0,
        isolation_level=None,
    )
    contender = sqlite3.connect(
        data_path / CATALOGUE_FILENAME,
        timeout=0,
        isolation_level=None,
    )
    try:
        holder.execute("BEGIN IMMEDIATE")
        try:
            contender.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            return error
        raise AssertionError("the contended BEGIN IMMEDIATE did not report busy")
    finally:
        holder.close()
        contender.close()


@pytest.mark.sqlite_only
def test_a_busy_commit_or_statement_is_typed_contention(catalogue: Catalogue) -> None:
    """I-49 promises the busy timeout becomes a typed retryable failure,
    not that ``BEGIN IMMEDIATE`` does. A checkpointer or a second process
    can make a statement, the commit or the rollback time out; mapped
    only at the ``BEGIN``, those surfaced raw and the REST middleware
    rendered them as the 500 the decision exists to eliminate."""
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    busy = _captured_busy_error(catalogue.path("c"))

    def busy_commit(connection: StoreWriteConnection) -> None:
        raise busy

    committing = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: UUID("33333333-3333-4333-8333-333333333333"),
        commit=busy_commit,
    )
    realm_draft = replace(
        _draft("realm_created"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
    )

    with pytest.raises(CatalogueContention):
        _mutate(committing, realm_draft, lambda _transaction: "created")

    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: UUID("44444444-4444-4444-8444-444444444444"),
    )

    def busy_statement(transaction: CompoundTransaction) -> None:
        raise busy

    with pytest.raises(CatalogueContention):
        store.execute_compound(busy_statement)


@pytest.mark.sqlite_only
def test_a_non_contention_operational_error_stays_raw(catalogue: Catalogue) -> None:
    """The other half of the mapping: only the busy and locked primary
    codes are contention. Anything else is a defect, and labelling it
    retryable would mislead every caller."""
    _create(catalogue)
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW,
        uuid_factory=lambda: UUID("33333333-3333-4333-8333-333333333333"),
    )

    def malformed(transaction: CompoundTransaction) -> None:
        transaction.execute("SELECT * FROM a_table_that_does_not_exist")

    with pytest.raises(sqlite3.OperationalError):
        store.execute_compound(malformed)


def test_writer_gate_serialises_compound_and_idempotent_mutations(
    catalogue: Catalogue,
) -> None:
    _create(catalogue)
    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=_uuid_sequence(),
    )

    def run_compound(index: int) -> None:
        def work(transaction: CompoundTransaction) -> None:
            transaction.append(_draft(f"compound_first_{index}"))
            transaction.append(_draft(f"compound_second_{index}"))

        store.execute_compound(work)

    def run_idempotent(index: int) -> None:
        store.mutate_idempotent(
            _draft(f"idempotent_{index}"),
            principal_id=UUID("66666666-6666-4666-8666-666666666666"),
            operation="parallel-op",
            idempotency_key=UUID(f"{index:08x}-0000-4999-8000-000000000000"),
            command_digest=bytes.fromhex("11" * 32),
            result_schema="cairn.result/test-v1",
            mutation=lambda _transaction: "created",
            encode=_encode_result,
            decode=_decode_result,
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(run_compound, index) for index in range(4)]
        futures += [executor.submit(run_idempotent, index) for index in range(4)]
        for future in futures:
            future.result()

    with catalogue.store("c").read() as connection:
        sequences = [
            row[0]
            for row in connection.execute(
                "SELECT sequence FROM audit_events WHERE chain_kind = 'instance' "
                "ORDER BY sequence"
            ).fetchall()
        ]
        assert sequences == list(range(1, 13))


def test_execute_compound_maps_the_seams_unknown_commit(catalogue: Catalogue) -> None:
    """A store that cannot say whether a commit took effect raises the
    seam's own exception. The transaction layer answers it exactly as it
    answers the injected ambiguity above."""
    _create(catalogue)

    def lose_after_commit(connection: StoreWriteConnection) -> None:
        connection.commit()
        raise StoreCommitUnknown

    store = CatalogueTransactions(
        catalogue.store("c"),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=lambda: UUID("33333333-3333-4333-8333-333333333333"),
        commit=lose_after_commit,
    )

    def work(transaction: CompoundTransaction) -> None:
        transaction.append(_draft("first_event"))

    with pytest.raises(CatalogueTransactionError) as caught:
        store.execute_compound(work)

    assert caught.value.code == "commit_outcome_unknown"
    assert CommitAmbiguity is StoreCommitUnknown


@pytest.mark.sqlite_only
def test_contention_while_recording_an_ambiguous_commit_stays_contention(
    catalogue: Catalogue,
) -> None:
    """Lost acknowledgement, no matching receipt, and another process holds
    the write lock past the busy timeout while the error event is being
    appended. The caller is told to retry after a delay, as before the
    seam: a retry with the same key replays or performs the mutation."""
    _create(catalogue)
    _add_realm_head(catalogue, "local")
    blocker = sqlite3.connect(
        catalogue.path("c") / CATALOGUE_FILENAME, timeout=5.0, isolation_level=None
    )
    try:

        def lose_and_be_blocked(connection: StoreWriteConnection) -> None:
            connection.rollback()
            blocker.execute("BEGIN IMMEDIATE")
            raise CommitAmbiguity

        identities = iter(
            UUID(f"{i:08x}-0000-4000-8000-000000000000") for i in range(1, 50)
        )
        transactions = CatalogueTransactions(
            catalogue.store("c"),
            writer_gate=threading.Lock(),
            clock=lambda: NOW + timedelta(seconds=1),
            uuid_factory=lambda: next(identities),
            commit=lose_and_be_blocked,
        )
        draft = replace(
            _draft("realm_created"), chain_kind=ChainKind.REALM, chain_identity="local"
        )
        with pytest.raises(CatalogueContention):
            _mutate(transactions, draft, lambda _transaction: "created")
    finally:
        blocker.rollback()
        blocker.close()
    with catalogue.store("c").read() as reader:
        assert reader.execute(
            "SELECT count(*) FROM audit_events WHERE chain_kind = 'realm'"
        ).fetchone() == (0,)
