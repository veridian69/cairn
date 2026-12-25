import hashlib
import itertools
import json
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from support import served, tamper
from support.catalogue_fixture import Catalogue

from cairn.authority.credentials import GrantOperation, PrincipalKind
from cairn.authority.custody import FactDraft, SourceType
from cairn.authority.gate import Actor
from cairn.authority.mutations import (
    CairnAuthority,
    ExternalEvidenceReference,
    IngestAssertion,
    InvalidateFacts,
    PromoteFacts,
)
from cairn.catalogue import transactions, verification
from cairn.catalogue.audit import (
    ActionKind,
    AuditDraft,
    ChainKind,
    Classification,
    Outcome,
    Scope,
    ScopeSegment,
    TrustClass,
    commits_custody,
    parse_canonical_audit_bytes,
)
from cairn.catalogue.custody_binding import (
    StoredResult,
    covered_rows,
    custody_digest,
    keep_text_hashes,
    read_rows,
)
from cairn.catalogue.proposal_verification import PROPOSAL_ACTIONS
from cairn.catalogue.session_verification import SESSION_ACTIONS
from cairn.catalogue.store import CatalogueStore, StoreWriteConnection
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import (
    CatalogueTransactions,
    Committed,
    MutationReceipt,
)
from cairn.catalogue.verification import (
    _CLASSIFICATIONS,
    _GRANT_OPERATIONS,
    SupersessionCheck,
    VerificationError,
    VerificationReport,
    _audited_facts,
    _commits,
    _verify_facts_accounted,
    supersession_check,
)
from cairn.evidence.delivery import deliver_evidence_outbox
from cairn.evidence.pg_attic import PostgresAttic
from cairn.runtime.config import (
    CairnConfig,
)
from cairn.screening import SecretScreen

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)

_MANAGER_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
_MANAGER_CREDENTIAL_ID = UUID("aaaaaaaa-bbbb-4aaa-8aaa-aaaaaaaaaaaa")
_WORKLOAD_ID = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
_WORKLOAD_CREDENTIAL_ID = UUID("cccccccc-dddd-4ccc-8ccc-cccccccccccc")
_MANAGER_GRANT_ID = UUID("eeeeeeee-1111-4eee-8eee-eeeeeeeeeeee")
_DELEGATED_GRANT_ID = UUID("eeeeeeee-2222-4eee-8eee-eeeeeeeeeeee")
_WORKLOAD_GRANT_ID = UUID("eeeeeeee-3333-4eee-8eee-eeeeeeeeeeee")
_NONEXISTENT_ID = UUID("99999999-9999-4999-8999-999999999999")
_TAMPER_ID = UUID("10000000-0000-4000-8000-000000000099")

# Identities the custody fixture mints, pinned here so a tamper statement can
# name a row rather than a subquery. _seed_custody_catalogue asserts each one
# against the real receipt: if the seeding ever drifts, that assertion fails
# loudly rather than leaving every tamper case quietly aimed at nothing.
_ASSERTION_ID = UUID("30001000-0000-4000-8000-000000000000")
_SOURCE_FACT_ID = UUID("30001001-0000-4000-8000-000000000000")
_EXACT_EVIDENCE_ID = UUID("30001002-0000-4000-8000-000000000000")
_EXTERNAL_EVIDENCE_ID = UUID("40001000-0000-4000-8000-000000000000")
_PROMOTED_FACT_ID = UUID("40001001-0000-4000-8000-000000000000")
_OTHER_ASSERTION_ID = UUID("20000000-0000-4000-8000-000000000001")
_OTHER_FACT_ID = UUID("20000000-0000-4000-8000-000000000002")
_SECOND_TAMPER_ID = UUID("10000000-0000-4000-8000-000000000098")
# Has the length and dash positions checked by the catalogue, but UUID()
# cannot parse the other positions as hexadecimal digits.
_MALFORMED_UUID = "--------------4----8----------------"

_CUSTODY_AGENT_ID = UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")
_CUSTODY_CREDENTIAL_ID = UUID("dddddddd-eeee-4ddd-8ddd-dddddddddddd")
_CUSTODY_GRANT_ID = UUID("eeeeeeee-4444-4eee-8eee-eeeeeeeeeeee")
_CUSTODY_SCOPE = Scope(
    realm="local", segments=(ScopeSegment(kind="job", identifier="job-1"),)
)
_EVIDENCE_PAYLOAD = b"the build log"
_EXTERNAL_URI = "https://example.test/evidence/build-log"


_NO_LOOPS = SupersessionCheck("supersession_consistent", 0, 0, ())


def verify_in_fresh_process(catalogue: Catalogue, *, fact_count: int) -> None:
    """Run startup's custody check and the CLI's verifier without producer imports."""
    config = served.configured(catalogue, "c", INSTANCE_ID)
    catalogue.hand_over("c")
    script = """
import importlib.abc
import sys

class BlockProducers(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        forbidden = (
            "cairn.authority", "cairn.client", "cairn.http", "cairn.services",
            "cairn.transports", "cairn.runtime.composition", "fastapi", "httpx",
        )
        if fullname.startswith(forbidden) or "session_codec" in fullname:
            raise AssertionError("forbidden verifier dependency: " + fullname)

sys.meta_path.insert(0, BlockProducers())
from cairn.catalogue.verification import verify_catalogue, verify_store
from cairn.runtime.config import CairnConfig
from cairn.runtime.ownership import open_owner

config = CairnConfig.model_validate_json(sys.stdin.read())
# Startup's custody-only call first, then the CLI's call with Attic search.
owner = open_owner(config)
try:
    custody = verify_store(owner.acquire().store, config.instance_id)
finally:
    owner.release()
assert custody.fact_count == int(sys.argv[1])
report = verify_catalogue(config)
assert report.fact_count == int(sys.argv[1])
assert report.attic_search is not None
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(fact_count)],
        input=config.model_dump_json(by_alias=True),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _values[T](values: list[T]) -> Iterator[T]:
    yield from values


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


# The tests' own statements, which a PostgreSQL store accepts through the
# fixture's extended registry. The seeds' other statements are src's own
# texts and are registered already. The files that share these seeds add
# their own to these.
TEST_SHAPES = ("INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",)
SITE = "tests/catalogue/test_verification.py"

_REALM_INSERT = "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)"
_REALM_HEAD_INSERT = (
    "INSERT INTO audit_heads "
    "(chain_kind, chain_identity, last_sequence, last_hash) "
    "VALUES ('realm', ?, 0, ?)"
)
_PRINCIPAL_INSERT = (
    "INSERT INTO principals (principal_id, kind, label, created_at) VALUES (?, ?, ?, ?)"
)
_CREDENTIAL_INSERT = (
    "INSERT INTO credentials "
    "(credential_id, principal_id, verifier, created_at, expires_at) "
    "VALUES (?, ?, ?, ?, ?)"
)
_GRANT_ROW_INSERT = (
    "INSERT INTO grants (grant_id, principal_id, realm_id, scope_segments, "
    "operations, read_clearance, write_classifications, "
    "delegable_operations, issued_by, expires_at, created_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_CREDENTIAL_REVOCATION_INSERT = (
    "INSERT INTO credential_revocations "
    "(credential_id, revoked_at, revoked_by, reason_code) VALUES (?, ?, ?, ?)"
)
_GRANT_REVOCATION_INSERT = (
    "INSERT INTO grant_revocations "
    "(grant_id, revoked_at, revoked_by, reason_code) VALUES (?, ?, ?, ?)"
)


def seed_realm(tx: StoreWriteConnection, realm: str = "local") -> None:
    """A realm and its empty audit head, through a store connection."""
    tx.execute(_REALM_INSERT, (realm, "2026-08-05T12:00:00.000000Z"))
    tx.execute(_REALM_HEAD_INSERT, (realm, bytes(32)))


def insert_principal(
    tx: StoreWriteConnection, principal_id: UUID, kind: str, label: str, at: str
) -> None:
    tx.execute(_PRINCIPAL_INSERT, (str(principal_id), kind, label, at))


def insert_credential(
    tx: StoreWriteConnection,
    credential_id: UUID,
    principal_id: UUID,
    verifier: bytes,
    created_at: str,
    expires_at: str | None = None,
) -> None:
    tx.execute(
        _CREDENTIAL_INSERT,
        (str(credential_id), str(principal_id), verifier, created_at, expires_at),
    )


def insert_grant(
    tx: StoreWriteConnection,
    grant_id: UUID,
    principal_id: UUID,
    *,
    scope_segments: str,
    operations: str,
    read_clearance: str,
    write_classifications: str,
    created_at: str,
    delegable_operations: str | None = None,
    issued_by: UUID | None = None,
    expires_at: str | None = None,
    realm: str = "local",
) -> None:
    """One grant row, every value bound, through a store connection."""
    tx.execute(
        _GRANT_ROW_INSERT,
        (
            str(grant_id),
            str(principal_id),
            realm,
            scope_segments,
            operations,
            read_clearance,
            write_classifications,
            delegable_operations,
            None if issued_by is None else str(issued_by),
            expires_at,
            created_at,
        ),
    )


def _seed_catalogue(catalogue: Catalogue, name: str) -> None:
    catalogue.create(name, INSTANCE_ID, NOW)
    with catalogue.store(name).write() as tx:
        seed_realm(tx)
        tx.commit()
    ids = _values(
        [
            UUID("33333333-3333-4333-8333-333333333333"),
            UUID("44444444-4444-4444-8444-444444444444"),
            UUID("55555555-5555-4555-8555-555555555555"),
            UUID("88888888-8888-4888-8888-888888888888"),
            UUID("99999999-9999-4999-8999-999999999999"),
        ]
    )
    times = _values([NOW + timedelta(seconds=index) for index in range(1, 5)])
    store = CatalogueTransactions(
        catalogue.store(name),
        writer_gate=threading.Lock(),
        clock=lambda: next(times),
        uuid_factory=lambda: next(ids),
    )
    store.append_audit(_draft("first_check"))
    store.append_audit(_draft("second_check"))
    realm = replace(
        _draft("realm_check"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
        source_scope=Scope(realm="local", segments=()),
        requested_scope=Scope(
            realm="local",
            segments=(ScopeSegment(kind="job", identifier="job/1"),),
        ),
    )
    store.append_audit(realm)
    store.mutate_idempotent(
        _draft("mutation_check"),
        principal_id=UUID("66666666-6666-4666-8666-666666666666"),
        operation="catalogue-check",
        idempotency_key=UUID("77777777-7777-5777-8777-777777777777"),
        command_digest=bytes.fromhex("11" * 32),
        result_schema="cairn.result/test-v1",
        mutation=lambda _transaction: "checked",
        encode=_encode_result,
        decode=_decode_result,
    )


def _segments_json(segments: list[dict[str, str]]) -> str:
    return json.dumps(
        segments, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def _set_json(values: list[str]) -> str:
    return json.dumps(
        sorted(values), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


@dataclass(frozen=True)
class _Read:
    """A parameter read inside the tamper block itself, from the row it
    names, and passed through ``then`` before it is written back."""

    sql: str
    then: Callable[[Any], Any] = lambda value: value


# One statement of a tamper block: portable SQL and its parameters, any of
# which may be a ``_Read``.
type Step = tuple[str, tuple[object, ...]]
# The steps of a case, or each backend's own where the SQL must differ.
type Steps = tuple[Step, ...]


def _row(table: str, baseline: dict[str, object], **changes: object) -> Step:
    """One INSERT differing from a proven-clean baseline in named columns
    only, every value a parameter. Used by the authority and custody tamper
    cases alike, so it sits above both."""
    values = {**baseline, **changes}
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    return (
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
        tuple(values.values()),
    )


def _seed_authority_catalogue(catalogue: Catalogue, name: str) -> None:
    """A realm with a manager (grant-manage + delegable data grant), a
    delegated grant, a workload with a live grant, and one revocation of
    each kind — all mutually consistent. The caller extends the registry
    with ``TEST_SHAPES`` (or its own superset) first."""
    catalogue.create(name, INSTANCE_ID, NOW)
    created = "2026-08-05T12:00:00.000000Z"
    with catalogue.store(name).write() as tx:
        seed_realm(tx)
        insert_principal(tx, _MANAGER_ID, "human", "manager", created)
        insert_principal(tx, _WORKLOAD_ID, "workload", "worker", created)
        insert_credential(
            tx,
            _MANAGER_CREDENTIAL_ID,
            _MANAGER_ID,
            hashlib.sha256(b"manager").digest(),
            created,
        )
        insert_credential(
            tx,
            _WORKLOAD_CREDENTIAL_ID,
            _WORKLOAD_ID,
            hashlib.sha256(b"worker").digest(),
            created,
            "2027-08-05T12:00:00.000000Z",
        )
        insert_grant(
            tx,
            _MANAGER_GRANT_ID,
            _MANAGER_ID,
            scope_segments=_segments_json([]),
            operations=_set_json(["grant-manage"]),
            read_clearance="restricted",
            write_classifications=_set_json(["public", "internal", "restricted"]),
            delegable_operations=_set_json(["retrieve", "audit-read"]),
            created_at=created,
        )
        insert_grant(
            tx,
            _DELEGATED_GRANT_ID,
            _MANAGER_ID,
            scope_segments=_segments_json([{"id": "acme-repo", "kind": "repository"}]),
            operations=_set_json(["retrieve"]),
            read_clearance="internal",
            write_classifications=_set_json(["public"]),
            issued_by=_MANAGER_ID,
            created_at="2026-08-05T12:00:01.000000Z",
        )
        insert_grant(
            tx,
            _WORKLOAD_GRANT_ID,
            _WORKLOAD_ID,
            scope_segments=_segments_json([]),
            operations=_set_json(["retrieve"]),
            read_clearance="public",
            write_classifications=_set_json(["public"]),
            issued_by=_MANAGER_ID,
            expires_at="2027-08-05T12:00:00.000000Z",
            created_at="2026-08-05T12:00:02.000000Z",
        )
        tx.execute(
            _CREDENTIAL_REVOCATION_INSERT,
            (
                str(_WORKLOAD_CREDENTIAL_ID),
                "2026-08-05T12:00:03.000000Z",
                str(_MANAGER_ID),
                "rotated",
            ),
        )
        tx.execute(
            _GRANT_REVOCATION_INSERT,
            (
                str(_DELEGATED_GRANT_ID),
                "2026-08-05T12:00:04.000000Z",
                str(_MANAGER_ID),
                "superseded",
            ),
        )
        tx.commit()


def _uuid_seq(start: int) -> Callable[[], UUID]:
    counter = itertools.count(start)

    def factory() -> UUID:
        return UUID(f"{next(counter):08x}-0000-4000-8000-000000000000")

    return factory


def _custody_authority(
    store: CatalogueStore, seed: int, now: datetime
) -> CairnAuthority:
    """One authority per mutation, each with its own identity sequences.

    Sharing a ``uuid_factory`` across two mutations is not an option: a second
    authority built from the same seed restarts the audit ``event_id``
    sequence where the first began and collides on the very uniqueness
    ``_verify_audit`` checks.
    """
    return CairnAuthority(
        store,
        CatalogueTransactions(
            store,
            writer_gate=threading.Lock(),
            clock=lambda: now,
            uuid_factory=_uuid_seq(seed),
        ),
        clock=lambda: now,
        uuid_factory=_uuid_seq(seed + 0x1000),
        exact_evidence_enabled=True,
        screen=SecretScreen(),
    )


def _seed_custody_catalogue(
    catalogue: Catalogue, name: str, *, payload: bytes | None = _EVIDENCE_PAYLOAD
) -> None:
    """One full custody lifecycle written through ``CairnAuthority``: an
    ingest carrying an exact-evidence payload, a promotion taking inline
    external evidence, and an invalidation of the source superseded by the
    promoted fact.

    Nothing here writes a custody row directly. The intact case is worth
    little if the fixture and the verifier are two readings of the schema
    rather than the writer and the verifier disagreeing where they should.
    """
    catalogue.create(name, INSTANCE_ID, NOW)
    created = "2026-08-05T12:00:00.000000Z"
    with catalogue.store(name).write() as tx:
        seed_realm(tx)
        insert_principal(
            tx, _CUSTODY_AGENT_ID, PrincipalKind.WORKLOAD.value, "agent", created
        )
        insert_credential(
            tx,
            _CUSTODY_CREDENTIAL_ID,
            _CUSTODY_AGENT_ID,
            hashlib.sha256(b"agent").digest(),
            created,
        )
        insert_grant(
            tx,
            _CUSTODY_GRANT_ID,
            _CUSTODY_AGENT_ID,
            scope_segments=_segments_json([{"id": "job-1", "kind": "job"}]),
            operations=_set_json(
                [
                    GrantOperation.INGEST.value,
                    GrantOperation.INVALIDATE.value,
                    GrantOperation.PROMOTE.value,
                    GrantOperation.RETRIEVE.value,
                ]
            ),
            read_clearance="restricted",
            write_classifications=_set_json(
                [classification.value for classification in Classification]
            ),
            expires_at="2027-08-05T12:00:00.000000Z",
            created_at=created,
        )
        tx.commit()

    store = catalogue.store(name)
    actor = Actor(principal_id=_CUSTODY_AGENT_ID, credential_id=_CUSTODY_CREDENTIAL_ID)
    ingested = _custody_authority(store, 0x30000000, NOW).ingest(
        actor,
        IngestAssertion(
            scope=_CUSTODY_SCOPE,
            classification=Classification.INTERNAL,
            source_type=SourceType.AGENT_CLAIM,
            facts=(
                FactDraft(body="the build is green", valid_from=None, valid_to=None),
            ),
            requested_trust=TrustClass.CANDIDATE,
            metadata='{"run":"1"}',
            evidence_payload=payload,
        ),
        idempotency_key=UUID("70000000-0000-4000-8000-000000000001"),
        correlation_id=UUID("88888888-8888-4888-8888-888888888888"),
    )
    assert isinstance(ingested, Committed)
    source_fact_id = ingested.value.fact_ids[0]
    assert (
        ingested.value.assertion_id,
        source_fact_id,
        ingested.value.evidence_id,
    ) == (
        _ASSERTION_ID,
        _SOURCE_FACT_ID,
        _EXACT_EVIDENCE_ID if payload is not None else None,
    )

    promoted = _custody_authority(
        store, 0x40000000, NOW + timedelta(seconds=1)
    ).promote(
        actor,
        PromoteFacts(
            fact_ids=(source_fact_id,),
            evidence=ExternalEvidenceReference(
                external_uri=_EXTERNAL_URI,
                payload_digest=hashlib.sha256(_EVIDENCE_PAYLOAD).digest(),
            ),
            target_scope=None,
            target_classification=None,
            reason="the verifier re-ran the build",
        ),
        idempotency_key=UUID("70000000-0000-4000-8000-000000000002"),
        correlation_id=UUID("88888888-8888-4888-8888-888888888888"),
    )
    assert isinstance(promoted, Committed)
    promoted_fact_id = promoted.value.promotions[0][1]
    assert (promoted_fact_id, promoted.value.evidence_id) == (
        _PROMOTED_FACT_ID,
        _EXTERNAL_EVIDENCE_ID,
    )

    invalidated = _custody_authority(
        store, 0x50000000, NOW + timedelta(seconds=2)
    ).invalidate(
        actor,
        InvalidateFacts(
            fact_ids=(source_fact_id,),
            reason="superseded by the promoted fact",
            superseded_by=promoted_fact_id,
        ),
        idempotency_key=UUID("70000000-0000-4000-8000-000000000003"),
        correlation_id=UUID("88888888-8888-4888-8888-888888888888"),
    )
    assert isinstance(invalidated, Committed)


def _copier(
    catalogue: Catalogue, source: str, seed: Callable[[Catalogue, str], None]
) -> Callable[[str], CairnConfig]:
    """Named clones of a catalogue seeded once for the fixture."""
    catalogue.extend(TEST_SHAPES, SITE)
    seed(catalogue, source)

    def copy(name: str) -> CairnConfig:
        catalogue.copy(source, name)
        return catalogue.config(name, INSTANCE_ID)

    return copy


def _verify(catalogue: Catalogue, config: CairnConfig) -> VerificationReport:
    return catalogue.verify(config.paths.data.name, INSTANCE_ID)


@pytest.fixture
def copied_catalogue(catalogue: Catalogue) -> Callable[[str], CairnConfig]:
    return _copier(catalogue, "source", _seed_catalogue)


@pytest.fixture
def copied_authority_catalogue(catalogue: Catalogue) -> Callable[[str], CairnConfig]:
    return _copier(catalogue, "authority-source", _seed_authority_catalogue)


@pytest.fixture
def copied_custody_catalogue(catalogue: Catalogue) -> Callable[[str], CairnConfig]:
    return _copier(catalogue, "custody-source", _seed_custody_catalogue)


def bind_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """From here on the writer is that of a release before ``cairn.audit/v3``."""
    monkeypatch.setattr(transactions, "commits_custody", lambda draft: False)


def _tamper(
    catalogue: Catalogue,
    config: CairnConfig,
    mode: tamper.Mode,
    steps: Steps,
    *,
    check: tuple[str, str] | None = None,
) -> None:
    """One tamper block on the copy ``config`` names. ``check`` is the
    (table, constraint) an ``unchecked`` block defeats."""
    table, constraint = check if check is not None else (None, None)
    with catalogue.tamper(
        config.paths.data.name, mode, table=table, constraint=constraint
    ) as connection:
        for sql, parameters in steps:
            bound = []
            for value in parameters:
                if isinstance(value, _Read):
                    row = connection.execute(value.sql).fetchone()
                    assert row is not None, value.sql
                    value = value.then(row[0])
                bound.append(value)
            connection.execute(sql, tuple(bound))


def _ordinary_or_unchecked(
    catalogue: Catalogue,
    config: CairnConfig,
    steps: Steps,
    check: tuple[str, str] | None,
) -> None:
    _tamper(
        catalogue,
        config,
        "unchecked" if check is not None else "ordinary",
        steps,
        check=check,
    )


def _assert_code(catalogue: Catalogue, config: CairnConfig, code: str) -> None:
    with pytest.raises(VerificationError) as caught:
        _verify(catalogue, config)
    assert caught.value.code == code


def test_intact_catalogue_verifies_without_repair(catalogue: Catalogue) -> None:
    catalogue.extend(TEST_SHAPES, SITE)
    catalogue.create("c", INSTANCE_ID, NOW)

    assert catalogue.verify("c", INSTANCE_ID) == VerificationReport(
        schema_version=catalogue.schema_version,
        instance_id=INSTANCE_ID,
        realm_count=0,
        event_count=0,
        idempotency_count=0,
        principal_count=0,
        credential_count=0,
        grant_count=0,
        assertion_count=0,
        fact_count=0,
        invalidation_count=0,
        evidence_count=0,
        evidence_outbox_depth=0,
        projection_outbox_depth=0,
        supersession=_NO_LOOPS,
    )


def test_populated_catalogue_reports_verified_inventory(
    catalogue: Catalogue,
    copied_catalogue: Callable[[str], CairnConfig],
) -> None:
    assert _verify(catalogue, copied_catalogue("intact")) == VerificationReport(
        schema_version=catalogue.schema_version,
        instance_id=INSTANCE_ID,
        realm_count=1,
        event_count=4,
        idempotency_count=1,
        principal_count=0,
        credential_count=0,
        grant_count=0,
        assertion_count=0,
        fact_count=0,
        invalidation_count=0,
        evidence_count=0,
        evidence_outbox_depth=0,
        projection_outbox_depth=0,
        supersession=_NO_LOOPS,
    )


_FIRST_EVENT = "WHERE chain_kind = 'instance' AND sequence = 1"
_SECOND_EVENT = "WHERE chain_kind = 'instance' AND sequence = 2"
_REALM_EVENT = "WHERE chain_kind = 'realm' AND sequence = 1"


@pytest.mark.parametrize(
    ("name", "mode", "steps", "code"),
    [
        (
            "event-mutation",
            "data",
            (
                (
                    "UPDATE audit_events SET action_code = 'altered' " + _FIRST_EVENT,
                    (),
                ),
            ),
            "audit_projection_invalid",
        ),
        (
            "event-deletion",
            "data",
            (("DELETE FROM audit_events " + _SECOND_EVENT, ()),),
            "audit_chain_invalid",
        ),
        (
            "event-insertion",
            "ordinary",
            (
                (
                    "INSERT INTO audit_events (chain_kind, chain_identity, "
                    "sequence, event_id, recorded_at, previous_hash, event_hash, "
                    "action_kind, action_code, outcome, reason_code, "
                    "canonical_event) SELECT chain_kind, chain_identity, 99, "
                    "'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', recorded_at, "
                    "previous_hash, event_hash, action_kind, action_code, outcome, "
                    "reason_code, canonical_event FROM audit_events " + _REALM_EVENT,
                    (),
                ),
            ),
            "audit_event_invalid",
        ),
        (
            "sequence-change",
            "data",
            (
                (
                    "UPDATE audit_events SET sequence = 9 " + _SECOND_EVENT,
                    (),
                ),
            ),
            "audit_projection_invalid",
        ),
        (
            "previous-hash-change",
            "data",
            (
                (
                    "UPDATE audit_events SET previous_hash = ? " + _SECOND_EVENT,
                    (bytes(32),),
                ),
            ),
            "audit_projection_invalid",
        ),
        (
            "reordering",
            "data",
            (
                (
                    "UPDATE audit_events SET canonical_event = ? " + _SECOND_EVENT,
                    (
                        _Read(
                            "SELECT canonical_event FROM audit_events " + _FIRST_EVENT
                        ),
                    ),
                ),
            ),
            "audit_event_invalid",
        ),
        (
            "stale-head",
            "ordinary",
            (
                (
                    "UPDATE audit_heads SET last_sequence = 1 "
                    "WHERE chain_kind = 'instance'",
                    (),
                ),
            ),
            "audit_head_invalid",
        ),
        (
            "fabricated-head",
            "ordinary",
            (
                (
                    "UPDATE audit_heads SET last_hash = ? WHERE chain_kind = 'realm'",
                    (bytes([0x22]) * 32,),
                ),
            ),
            "audit_head_invalid",
        ),
        (
            "canonical-byte-change",
            "data",
            (
                (
                    "UPDATE audit_events SET canonical_event = ? " + _REALM_EVENT,
                    (
                        _Read(
                            "SELECT canonical_event FROM audit_events " + _REALM_EVENT,
                            lambda value: bytes(value) + b" ",
                        ),
                    ),
                ),
            ),
            "audit_event_invalid",
        ),
        (
            "scope-index-drift",
            "ordinary",
            (
                (
                    "DELETE FROM audit_scope_index WHERE chain_kind = 'realm' "
                    "AND role = 'source'",
                    (),
                ),
            ),
            "scope_index_invalid",
        ),
        (
            "metadata",
            "data",
            (
                (
                    "UPDATE catalogue_metadata SET instance_id = ?",
                    ("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",),
                ),
            ),
            "instance_mismatch",
        ),
        (
            "migration",
            "data",
            (("UPDATE schema_migrations SET sql_sha256 = ?", (bytes(32),)),),
            "migration_history_invalid",
        ),
        (
            "idempotency-result",
            "data",
            (("UPDATE idempotency_records SET result_bytes = ?", (b"{}",)),),
            "idempotency_invalid",
        ),
        (
            "schema-drift",
            "schema",
            (("DROP INDEX cairn.ix_audit_events_recorded_at", ()),),
            "catalogue_schema_invalid",
        ),
    ],
)
def test_tampering_is_detected_without_repair(
    catalogue: Catalogue,
    copied_catalogue: Callable[[str], CairnConfig],
    name: str,
    mode: tamper.Mode,
    steps: Steps,
    code: str,
) -> None:
    config = copied_catalogue(name)
    _tamper(catalogue, config, mode, steps)

    _assert_code(catalogue, config, code)


@pytest.mark.parametrize(
    ("name", "steps"),
    [
        (
            "same-name-index-drift",
            (
                ("DROP INDEX cairn.ix_audit_events_recorded_at", ()),
                (
                    "CREATE INDEX ix_audit_events_recorded_at "
                    "ON cairn.audit_events (action_code)",
                    (),
                ),
            ),
        ),
        (
            # The trigger keeps its name but never fires.
            "same-name-trigger-drift",
            (
                (
                    "DROP TRIGGER trg_audit_events_no_update ON cairn.audit_events",
                    (),
                ),
                (
                    "CREATE TRIGGER trg_audit_events_no_update "
                    "BEFORE UPDATE ON cairn.audit_events FOR EACH ROW "
                    "WHEN (false) EXECUTE FUNCTION "
                    "cairn.refuse('immutable_audit_event')",
                    (),
                ),
            ),
        ),
    ],
)
def test_same_name_schema_definition_tampering_is_detected(
    catalogue: Catalogue,
    copied_catalogue: Callable[[str], CairnConfig],
    name: str,
    steps: Steps,
) -> None:
    config = copied_catalogue(name)
    _tamper(catalogue, config, "schema", steps)

    _assert_code(catalogue, config, "catalogue_schema_invalid")


def test_event_failures_precede_projection_failures_globally(
    catalogue: Catalogue,
    copied_catalogue: Callable[[str], CairnConfig],
) -> None:
    config = copied_catalogue("verification-order")
    _tamper(
        catalogue,
        config,
        "ordinary",
        (
            (
                "INSERT INTO audit_scope_index "
                "(chain_kind, chain_identity, sequence, role, ordinal) "
                "VALUES ('instance', ?, 1, 'source', -1)",
                (str(INSTANCE_ID),),
            ),
        ),
    )
    _tamper(
        catalogue,
        config,
        "data",
        (
            (
                "UPDATE audit_events SET canonical_event = ? " + _REALM_EVENT,
                (
                    _Read(
                        "SELECT canonical_event FROM audit_events " + _REALM_EVENT,
                        lambda value: bytes(value) + b" ",
                    ),
                ),
            ),
        ),
    )

    _assert_code(catalogue, config, "audit_event_invalid")


# The marker row and newest recorded migration version can change only
# through privileged tampering.
_MARKER_SEVEN = (
    ("data", (("DELETE FROM store_marker", ()),), None),
    (
        "unchecked",
        (("INSERT INTO store_marker (singleton, marker) VALUES (1, ?)", (7,)),),
        ("store_marker", "ck_store_marker_marker"),
    ),
)
_VERSION_FOURTEEN = (
    (
        "data",
        (("UPDATE schema_migrations SET version = ? WHERE version = 4", (14,)),),
        None,
    ),
)


@pytest.mark.parametrize(
    ("name", "blocks", "code"),
    [
        (
            "application_id",
            _MARKER_SEVEN,
            "application_id_mismatch",
        ),
        (
            "user_version",
            _VERSION_FOURTEEN,
            "schema_version_mismatch",
        ),
    ],
)
def test_header_tampering_is_detected(
    catalogue: Catalogue,
    copied_catalogue: Callable[[str], CairnConfig],
    name: str,
    blocks: tuple[tuple[tamper.Mode, tuple[Step, ...], tuple[str, str] | None], ...],
    code: str,
) -> None:
    config = copied_catalogue(name)
    for mode, steps, check in blocks:
        _tamper(catalogue, config, mode, steps, check=check)

    _assert_code(catalogue, config, code)


def test_foreign_key_corruption_is_detected_first(
    catalogue: Catalogue,
    copied_catalogue: Callable[[str], CairnConfig],
) -> None:
    config = copied_catalogue("foreign-key")
    _tamper(
        catalogue,
        config,
        "data",
        (
            (
                "INSERT INTO audit_scope_index "
                "(chain_kind, chain_identity, sequence, role, ordinal) "
                "VALUES ('realm', 'local', 88, 'source', -1)",
                (),
            ),
        ),
    )

    _assert_code(catalogue, config, "foreign_key_failed")


def test_instance_mismatch_is_distinct_and_safe(
    catalogue: Catalogue,
    copied_catalogue: Callable[[str], CairnConfig],
) -> None:
    config = copied_catalogue("instance")
    wrong = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")

    with pytest.raises(VerificationError) as caught:
        catalogue.verify(config.paths.data.name, wrong)
    assert caught.value.code == "instance_mismatch"


def test_scope_index_rebuild_requires_an_intact_authoritative_chain(
    catalogue: Catalogue,
    copied_catalogue: Callable[[str], CairnConfig],
) -> None:
    config = copied_catalogue("rebuild")
    name = config.paths.data.name
    _tamper(
        catalogue,
        config,
        "ordinary",
        (
            (
                "DELETE FROM audit_scope_index "
                "WHERE chain_kind = 'realm' AND role = 'source'",
                (),
            ),
        ),
    )

    _assert_code(catalogue, config, "scope_index_invalid")
    catalogue.rebuild_scope_index(name, INSTANCE_ID)
    assert _verify(catalogue, config).event_count == 4

    _tamper(
        catalogue,
        config,
        "data",
        (
            (
                "UPDATE audit_events SET event_hash = ? WHERE chain_kind = 'realm'",
                (bytes(32),),
            ),
        ),
    )
    _tamper(
        catalogue,
        config,
        "ordinary",
        (("DELETE FROM audit_scope_index WHERE chain_kind = 'realm'", ()),),
    )
    with pytest.raises(VerificationError) as caught:
        catalogue.rebuild_scope_index(name, INSTANCE_ID)
    assert caught.value.code == "audit_projection_invalid"


def test_scope_index_rebuild_repairs_a_deleted_index(
    catalogue: Catalogue,
    copied_catalogue: Callable[[str], CairnConfig],
) -> None:
    """The repair half of the test above, which needs no tampering: an
    index emptied by an ordinary write is reported, rebuilt and verifies.
    The refusal of a damaged chain stays above, for PR E."""
    config = copied_catalogue("rebuild-repair")
    name = config.paths.data.name
    with catalogue.store(name).write() as tx:
        tx.execute("DELETE FROM audit_scope_index")
        tx.commit()

    with pytest.raises(VerificationError) as caught:
        _verify(catalogue, config)
    assert caught.value.code == "scope_index_invalid"
    assert catalogue.rebuild_scope_index(name, INSTANCE_ID).event_count == 4
    assert _verify(catalogue, config).event_count == 4


def test_result_digest_tamper_is_detected_even_for_canonical_json(
    catalogue: Catalogue,
    copied_catalogue: Callable[[str], CairnConfig],
) -> None:
    config = copied_catalogue("result-digest")
    replacement = b'{"mutation_receipt":{},"value":"altered"}'
    _tamper(
        catalogue,
        config,
        "data",
        (
            (
                "UPDATE idempotency_records SET result_bytes = ?, result_digest = ?",
                (replacement, hashlib.sha256(replacement).digest()),
            ),
        ),
    )

    _assert_code(catalogue, config, "idempotency_invalid")


# Stored JSON the parser itself gives up on: RecursionError for the nesting,
# ValueError for an integer past the interpreter's digit limit.
_DEEP = "[" * 100_000 + "]" * 100_000
_HUGE = "1" * 5_000
_UNPARSABLE = [("deep", _DEEP), ("huge", f"[{_HUGE}]")]


@pytest.mark.parametrize(("name", "document"), _UNPARSABLE)
def test_an_unparsable_stored_result_is_the_idempotency_phases_own(
    catalogue: Catalogue,
    copied_catalogue: Callable[[str], CairnConfig],
    name: str,
    document: str,
) -> None:
    config = copied_catalogue(f"result-{name}")
    stored = document.encode()
    _tamper(
        catalogue,
        config,
        "data",
        (
            (
                "UPDATE idempotency_records SET result_bytes = ?, result_digest = ?",
                (stored, hashlib.sha256(stored).digest()),
            ),
        ),
    )

    _assert_code(catalogue, config, "idempotency_invalid")


@pytest.mark.parametrize(("name", "document"), _UNPARSABLE)
def test_an_unparsable_stored_event_is_the_audit_phases_own(
    catalogue: Catalogue,
    copied_catalogue: Callable[[str], CairnConfig],
    name: str,
    document: str,
) -> None:
    config = copied_catalogue(f"event-{name}")
    _tamper(
        catalogue,
        config,
        "data",
        (
            (
                "UPDATE audit_events SET canonical_event = ? " + _REALM_EVENT,
                (document.encode(),),
            ),
        ),
    )

    _assert_code(catalogue, config, "audit_event_invalid")


@pytest.mark.parametrize(("name", "document"), _UNPARSABLE)
@pytest.mark.parametrize(
    ("column", "constraint"),
    [
        ("scope_segments", "ck_grants_scope_segments"),
        ("operations", "ck_grants_operations"),
    ],
)
def test_an_unparsable_stored_grant_is_the_authority_phases_own(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
    name: str,
    document: str,
    column: str,
    constraint: str,
) -> None:
    config = copied_authority_catalogue(f"grant-{column}-{name}")
    _ordinary_or_unchecked(
        catalogue,
        config,
        (_row("grants", _INTACT_GRANT, **{column: document}),),
        # The server's own parser takes the integer.
        ("grants", constraint) if name == "deep" else None,
    )

    _assert_code(catalogue, config, "authority_json_not_canonical")


@pytest.mark.parametrize(("name", "document"), _UNPARSABLE)
@pytest.mark.parametrize(
    ("column", "constraint"),
    [
        ("scope_segments", "ck_assertions_scope_segments"),
        ("metadata", "ck_assertions_metadata"),
    ],
)
def test_an_unparsable_stored_assertion_is_the_custody_phases_own(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    name: str,
    document: str,
    column: str,
    constraint: str,
) -> None:
    config = copied_custody_catalogue(f"assertion-{column}-{name}")
    _ordinary_or_unchecked(
        catalogue,
        config,
        (_row("assertions", _INTACT_ASSERTION, **{column: document}),),
        ("assertions", constraint) if name == "deep" else None,
    )

    _assert_code(catalogue, config, "custody_json_not_canonical")


def test_intact_authority_catalogue_reports_verified_inventory(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
) -> None:
    assert _verify(
        catalogue, copied_authority_catalogue("authority-intact")
    ) == VerificationReport(
        schema_version=catalogue.schema_version,
        instance_id=INSTANCE_ID,
        realm_count=1,
        event_count=0,
        idempotency_count=0,
        principal_count=2,
        credential_count=2,
        grant_count=3,
        assertion_count=0,
        fact_count=0,
        invalidation_count=0,
        evidence_count=0,
        evidence_outbox_depth=0,
        projection_outbox_depth=0,
        supersession=_NO_LOOPS,
    )


# --- authority rows -------------------------------------------------------

_AUTHORITY_LATER = "2026-08-05T12:00:05.000000Z"

_INTACT_CREDENTIAL: dict[str, object] = {
    "credential_id": str(_TAMPER_ID),
    "principal_id": str(_MANAGER_ID),
    "verifier": bytes(32),
    "created_at": _AUTHORITY_LATER,
    "expires_at": None,
}

_INTACT_GRANT: dict[str, object] = {
    "grant_id": str(_TAMPER_ID),
    "principal_id": str(_MANAGER_ID),
    "realm_id": "local",
    "scope_segments": "[]",
    "operations": '["retrieve"]',
    "read_clearance": "public",
    "write_classifications": '["public"]',
    "delegable_operations": None,
    "issued_by": None,
    "expires_at": None,
    "created_at": _AUTHORITY_LATER,
}


def _revocation(table: str, key: str, target: UUID, at: str, reason: str) -> Step:
    return _row(
        table,
        {
            key: str(target),
            "revoked_at": at,
            "revoked_by": str(_MANAGER_ID),
            "reason_code": reason,
        },
    )


@pytest.mark.parametrize("length", [31, 33])
def test_authority_verifier_length_is_detected(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
    length: int,
) -> None:
    config = copied_authority_catalogue(f"verifier-length-{length}")
    _tamper(
        catalogue,
        config,
        "unchecked",
        (_row("credentials", _INTACT_CREDENTIAL, verifier=bytes(length)),),
        check=("credentials", "ck_credentials_verifier"),
    )

    _assert_code(catalogue, config, "authority_verifier_invalid")


@pytest.mark.parametrize(
    ("name", "statement"),
    [
        (
            "orphan-credential-principal",
            _row("credentials", _INTACT_CREDENTIAL, principal_id=str(_NONEXISTENT_ID)),
        ),
        (
            "orphan-grant-principal",
            _row("grants", _INTACT_GRANT, principal_id=str(_NONEXISTENT_ID)),
        ),
        (
            "orphan-grant-realm",
            _row("grants", _INTACT_GRANT, realm_id="nonexistent-realm"),
        ),
        (
            "orphan-credential-revocation",
            _revocation(
                "credential_revocations",
                "credential_id",
                _NONEXISTENT_ID,
                _AUTHORITY_LATER,
                "rotated",
            ),
        ),
        (
            "orphan-grant-revocation",
            _revocation(
                "grant_revocations",
                "grant_id",
                _NONEXISTENT_ID,
                _AUTHORITY_LATER,
                "superseded",
            ),
        ),
    ],
)
def test_authority_orphan_rows_are_caught_by_the_foreign_key_phase(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
    name: str,
    statement: Step,
) -> None:
    config = copied_authority_catalogue(name)
    _tamper(catalogue, config, "data", (statement,))

    _assert_code(catalogue, config, "foreign_key_failed")


@pytest.mark.parametrize(
    ("name", "operations", "delegable_operations", "constraint"),
    [
        (
            "present-without-grant-manage",
            '["retrieve"]',
            '["retrieve"]',
            "ck_grants_delegable_operations_presence",
        ),
        (
            "missing-when-grant-manage-present",
            '["grant-manage"]',
            None,
            "ck_grants_delegable_operations_presence",
        ),
        (
            "contains-grant-manage",
            '["grant-manage"]',
            '["grant-manage"]',
            "ck_grants_delegable_operations_no_grant_manage",
        ),
    ],
)
def test_authority_delegable_operations_inconsistency_is_detected(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
    name: str,
    operations: str,
    delegable_operations: str | None,
    constraint: str,
) -> None:
    config = copied_authority_catalogue(name)
    _tamper(
        catalogue,
        config,
        "unchecked",
        (
            _row(
                "grants",
                _INTACT_GRANT,
                operations=operations,
                delegable_operations=delegable_operations,
            ),
        ),
        check=("grants", constraint),
    )

    _assert_code(catalogue, config, "authority_delegable_inconsistent")


def test_authority_workload_grant_without_expiry_is_detected(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
) -> None:
    config = copied_authority_catalogue("workload-expiry-missing")
    _tamper(
        catalogue,
        config,
        "data",
        (_row("grants", _INTACT_GRANT, principal_id=str(_WORKLOAD_ID)),),
    )

    _assert_code(catalogue, config, "authority_workload_expiry_missing")


@pytest.mark.parametrize(
    ("name", "scope_segments", "operations", "write_classifications"),
    [
        (
            "scope-segments-unsorted-keys",
            '[{"kind":"repository","id":"acme-repo"}]',
            '["retrieve"]',
            '["public"]',
        ),
        (
            "scope-segments-spaced",
            '[{"id": "acme-repo", "kind": "repository"}]',
            '["retrieve"]',
            '["public"]',
        ),
        (
            "scope-segments-duplicate-key",
            '[{"id":"x","id":"y","kind":"repository"}]',
            '["retrieve"]',
            '["public"]',
        ),
        (
            "operations-unsorted",
            "[]",
            '["retrieve","ingest"]',
            '["public"]',
        ),
        (
            "write-classifications-spaced",
            "[]",
            '["retrieve"]',
            '["public", "internal"]',
        ),
    ],
)
def test_authority_non_canonical_json_is_detected(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
    name: str,
    scope_segments: str,
    operations: str,
    write_classifications: str,
) -> None:
    config = copied_authority_catalogue(name)
    _tamper(
        catalogue,
        config,
        "ordinary",
        (
            _row(
                "grants",
                _INTACT_GRANT,
                scope_segments=scope_segments,
                operations=operations,
                write_classifications=write_classifications,
            ),
        ),
    )

    _assert_code(catalogue, config, "authority_json_not_canonical")


def test_authority_delegable_operations_non_canonical_json_is_detected(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
) -> None:
    config = copied_authority_catalogue("delegable-non-canonical")
    _tamper(
        catalogue,
        config,
        "ordinary",
        (
            _row(
                "grants",
                _INTACT_GRANT,
                operations='["grant-manage"]',
                delegable_operations='["retrieve","audit-read"]',
            ),
        ),
    )

    _assert_code(catalogue, config, "authority_json_not_canonical")


def test_authority_invalid_principal_label_is_detected(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
) -> None:
    config = copied_authority_catalogue("invalid-label")
    _tamper(
        catalogue,
        config,
        "unchecked",
        (
            _row(
                "principals",
                {
                    "principal_id": str(_TAMPER_ID),
                    "kind": "human",
                    "label": "Bad_Label",
                    "created_at": _AUTHORITY_LATER,
                },
            ),
        ),
        check=("principals", "ck_principals_label"),
    )

    _assert_code(catalogue, config, "authority_value_invalid")


def test_authority_invalid_timestamp_is_detected(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
) -> None:
    config = copied_authority_catalogue("invalid-timestamp")
    _tamper(
        catalogue,
        config,
        "unchecked",
        (_row("grants", _INTACT_GRANT, created_at="2026-08-05 12:00:05.000000Z"),),
        check=("grants", "ck_grants_created_at"),
    )

    _assert_code(catalogue, config, "authority_value_invalid")


def test_authority_invalid_clearance_is_detected(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
) -> None:
    config = copied_authority_catalogue("invalid-clearance")
    _tamper(
        catalogue,
        config,
        "unchecked",
        (_row("grants", _INTACT_GRANT, read_clearance="top-secret"),),
        check=("grants", "ck_grants_read_clearance"),
    )

    _assert_code(catalogue, config, "authority_value_invalid")


@pytest.mark.parametrize(
    ("name", "statement"),
    [
        (
            "credential-revocation-before-created",
            _revocation(
                "credential_revocations",
                "credential_id",
                _MANAGER_CREDENTIAL_ID,
                "2025-01-01T00:00:00.000000Z",
                "rotated",
            ),
        ),
        (
            "grant-revocation-before-created",
            _revocation(
                "grant_revocations",
                "grant_id",
                _MANAGER_GRANT_ID,
                "2025-01-01T00:00:00.000000Z",
                "superseded",
            ),
        ),
    ],
)
def test_authority_revocation_before_target_created_is_detected(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
    name: str,
    statement: Step,
) -> None:
    config = copied_authority_catalogue(name)
    _tamper(catalogue, config, "ordinary", (statement,))

    _assert_code(catalogue, config, "authority_revocation_inconsistent")


def test_restated_grant_operations_match_the_live_enum() -> None:
    """``_GRANT_OPERATIONS`` is restated rather than imported, so nothing but
    this test stops it drifting from ``GrantOperation``.

    The drift that matters is the *additive* one: a new member would leave
    every freshly issued grant naming an operation this phase does not know,
    so ``cairn verify`` would start refusing healthy catalogues — a false
    positive, which for a verification tool is worse than the false negative
    the membership check was added to close. Tests may import across layers
    freely, so pinning it costs nothing the restatement was protecting.
    """
    assert set(_GRANT_OPERATIONS) == {operation.value for operation in GrantOperation}


def test_restated_classifications_match_the_live_enum() -> None:
    assert set(_CLASSIFICATIONS) == {
        classification.value for classification in Classification
    }


# --- credential rows the schema admits and no command can read ---------------

_MALFORMED_CREDENTIAL_ID = "--------------4----9----------------"

# The principals row the principal_id case needs: credentials.principal_id
# carries a foreign key, so without a real parent the foreign-key phase would
# fail first and mask the check under test. Note that _verify_principals
# deliberately does not validate this row's own identity — see its sibling
# docstring — which is exactly why the credentials phase has to.
_MALFORMED_CREDENTIAL_PRINCIPAL = _row(
    "principals",
    {
        "principal_id": "--------------4----8----------------",
        "kind": "human",
        "label": "adrift",
        "created_at": _AUTHORITY_LATER,
    },
)


@pytest.mark.parametrize(
    ("name", "statements"),
    [
        ("credential", (_row("credentials", _INTACT_CREDENTIAL),)),
        (
            "credential-with-malformed-principal",
            (
                _MALFORMED_CREDENTIAL_PRINCIPAL,
                _row("credentials", _INTACT_CREDENTIAL),
            ),
        ),
    ],
)
def test_authority_credential_baselines_verify_cleanly(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
    name: str,
    statements: tuple[Step, ...],
) -> None:
    config = copied_authority_catalogue(f"credential-baseline-{name}")
    _tamper(catalogue, config, "ordinary", statements)

    _verify(catalogue, config)


@pytest.mark.parametrize(
    ("name", "statements"),
    [
        # ck_credentials_credential_id is the same shape-only GLOB the grant
        # columns carry, so the catalogue can hold a value UUID() refuses.
        (
            "credential-id-unparseable",
            (
                _row(
                    "credentials",
                    _INTACT_CREDENTIAL,
                    credential_id=_MALFORMED_CREDENTIAL_ID,
                ),
            ),
        ),
        # credentials.principal_id carries no CHECK of its own at all. This is
        # the row that makes CredentialAuthenticator.authenticate refuse every
        # request with credential_uuid_malformed.
        (
            "principal-id-unparseable",
            (
                _MALFORMED_CREDENTIAL_PRINCIPAL,
                _row("credentials", _INTACT_CREDENTIAL, principal_id=_MALFORMED_UUID),
            ),
        ),
    ],
)
def test_authority_credential_value_tampering_is_detected(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
    name: str,
    statements: tuple[Step, ...],
) -> None:
    """The same argument as the grant cases below, one table over: an
    operator whose every authenticated request fails with
    ``credential_uuid_malformed`` must not be told the catalogue is clean."""
    config = copied_authority_catalogue(f"credential-{name}")
    _tamper(catalogue, config, "ordinary", statements)

    _assert_code(catalogue, config, "authority_value_invalid")


# --- grant rows the schema admits and no command can read --------------------
#
# Each case below plants one grant row differing from _INTACT_GRANT in exactly
# one column, and every baseline is proven clean by
# test_authority_grant_baselines_verify_cleanly — a case whose row would have
# failed for a second reason proves nothing about the check it names.

# A principal whose identity passes migration 0002's shape-only CHECK and
# still cannot be parsed. The two cases pointing a grant column at it need a
# real principals row, since principal_id and issued_by both carry a foreign
# key — without one the foreign-key phase would fail first and mask the check
# under test. Deliberately 'human': a workload principal holding a grant with
# no expires_at trips authority_workload_expiry_missing instead.
_MALFORMED_GRANT_PRINCIPAL = _row(
    "principals",
    {
        "principal_id": _MALFORMED_UUID,
        "kind": "human",
        "label": "drifted",
        "created_at": _AUTHORITY_LATER,
    },
)

_SEVENTEEN_SEGMENTS = _segments_json(
    [{"id": f"job-{index:02d}", "kind": "job"} for index in range(17)]
)


@pytest.mark.parametrize(
    ("name", "statements"),
    [
        ("grant", (_row("grants", _INTACT_GRANT),)),
        (
            "grant-with-malformed-principal",
            (_MALFORMED_GRANT_PRINCIPAL, _row("grants", _INTACT_GRANT)),
        ),
    ],
)
def test_authority_grant_baselines_verify_cleanly(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
    name: str,
    statements: tuple[Step, ...],
) -> None:
    """The baseline grant row, and the malformed-principal row two cases
    need, must both pass verification untouched — otherwise every case built
    on them would keep failing after its check was deleted."""
    config = copied_authority_catalogue(f"authority-baseline-{name}")
    _tamper(catalogue, config, "ordinary", statements)

    _verify(catalogue, config)


@pytest.mark.parametrize(
    ("name", "statements", "check"),
    [
        # The three UUID columns. ck_grants_grant_id and its siblings bound
        # length and character class without pinning the dashes to the
        # canonical positions, so the catalogue accepts a value that UUID()
        # raises on them — no bypass needed.
        (
            "grant-id-unparseable",
            (_row("grants", _INTACT_GRANT, grant_id=_MALFORMED_UUID),),
            None,
        ),
        (
            "principal-id-unparseable",
            (
                _MALFORMED_GRANT_PRINCIPAL,
                _row("grants", _INTACT_GRANT, principal_id=_MALFORMED_UUID),
            ),
            None,
        ),
        (
            "issued-by-unparseable",
            (
                _MALFORMED_GRANT_PRINCIPAL,
                _row("grants", _INTACT_GRANT, issued_by=_MALFORMED_UUID),
            ),
            None,
        ),
        # The three enum-valued JSON columns. Their CHECKs assert valid JSON
        # and array type and nothing about the elements, so a spelling
        # outside the closed set is a row every constraint admits.
        (
            "operation-outside-the-closed-set",
            (_row("grants", _INTACT_GRANT, operations='["not-a-real-op"]'),),
            None,
        ),
        (
            "write-classification-outside-the-closed-set",
            (_row("grants", _INTACT_GRANT, write_classifications='["top-secret"]'),),
            None,
        ),
        (
            # operations must name grant-manage for a non-null
            # delegable_operations to satisfy the presence CHECK, so this row
            # differs from the baseline in both — but only the delegable
            # spelling is outside the closed set.
            "delegable-operation-outside-the-closed-set",
            (
                _row(
                    "grants",
                    _INTACT_GRANT,
                    operations='["grant-manage"]',
                    delegable_operations='["not-a-real-op"]',
                ),
            ),
            None,
        ),
        # scope_segments. ck_grants_scope_segments pins array shape and
        # length; the elements are unconstrained, so both of these are stored
        # without complaint and refused only when a grant is read.
        (
            "scope-segments-not-objects",
            (_row("grants", _INTACT_GRANT, scope_segments="[1,2,3]"),),
            None,
        ),
        (
            "scope-segment-fields-not-strings",
            (_row("grants", _INTACT_GRANT, scope_segments='[{"id":1,"kind":7}]'),),
            None,
        ),
        # The one case the schema does refuse, kept because the bound is
        # re-derived here rather than trusted: a catalogue restored from a
        # laxer schema carries rows its CHECKs would now reject. Seventeen
        # otherwise well-formed segments, so the length is the sole fault.
        (
            "scope-segments-over-the-bound",
            (_row("grants", _INTACT_GRANT, scope_segments=_SEVENTEEN_SEGMENTS),),
            ("grants", "ck_grants_scope_segments"),
        ),
    ],
)
def test_authority_grant_value_tampering_is_detected(
    catalogue: Catalogue,
    copied_authority_catalogue: Callable[[str], CairnConfig],
    name: str,
    statements: tuple[Step, ...],
    check: tuple[str, str] | None,
) -> None:
    """An operator whose catalogue holds one of these rows sees every
    authorising command fail with ``invalid_request``. Before this, ``cairn
    verify`` told them the catalogue was clean."""
    config = copied_authority_catalogue(name)
    _ordinary_or_unchecked(catalogue, config, statements, check)

    _assert_code(catalogue, config, "authority_value_invalid")


def test_intact_custody_catalogue_reports_verified_inventory(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
) -> None:
    assert _verify(
        catalogue, copied_custody_catalogue("custody-intact")
    ) == VerificationReport(
        schema_version=catalogue.schema_version,
        instance_id=INSTANCE_ID,
        realm_count=1,
        event_count=3,
        idempotency_count=3,
        principal_count=1,
        credential_count=1,
        grant_count=1,
        assertion_count=1,
        fact_count=2,
        invalidation_count=1,
        evidence_count=2,
        evidence_outbox_depth=1,
        projection_outbox_depth=3,
        supersession=_NO_LOOPS,
    )


def _extra_id(index: int) -> UUID:
    return UUID(f"{0x60000000 + index:08x}-0000-4000-8000-000000000000")


def test_every_custody_count_reports_its_own_table(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
) -> None:
    """Six counts, six distinct values, so no pair can be swapped unseen.

    The intact fixture reports 1, 2, 1, 2, 1, 3 — three collisions — which
    leaves a report that read ``fact_count`` from the evidence tally, or any
    other permutation among the equal values, indistinguishable from a correct
    one. Rows are added here until all six differ.
    """
    config = copied_custody_catalogue("custody-distinct-counts")
    extra_evidence = [
        _row(
            "evidence_records",
            _INTACT_EVIDENCE,
            evidence_id=str(_extra_id(index)),
            external_uri=f"https://example.test/evidence/{index}",
        )
        for index in range(2)
    ]
    # Each extra entry for an exact record of its own: two entries for one
    # evidence identity are a duplicate on PostgreSQL (slice 5).
    extra_exact_evidence = [
        _row(
            "evidence_records",
            _INTACT_EXACT_EVIDENCE,
            evidence_id=str(_extra_id(30 + index)),
        )
        for index in range(4)
    ]
    extra_evidence_outbox = [
        _row(
            "evidence_outbox",
            _INTACT_EVIDENCE_OUTBOX,
            work_id=str(_extra_id(10 + index)),
            evidence_id=str(_extra_id(30 + index)),
        )
        for index in range(4)
    ]
    extra_projection_outbox = [
        _row(
            "projection_outbox",
            _INTACT_PROJECTION_OUTBOX,
            work_id=str(_extra_id(20 + index)),
        )
        for index in range(3)
    ]
    _tamper(
        catalogue,
        config,
        "ordinary",
        (
            _row("assertions", _INTACT_ASSERTION),
            _row("facts", _INTACT_FACT, assertion_id=str(_TAMPER_ID)),
            *extra_evidence,
            *extra_exact_evidence,
            *extra_evidence_outbox,
            *extra_projection_outbox,
        ),
    )
    _append_naming_event(
        catalogue,
        config,
        affected_assertion_ids=(_TAMPER_ID,),
    )

    report = _verify(catalogue, config)

    assert (
        report.assertion_count,
        report.fact_count,
        report.invalidation_count,
        report.evidence_count,
        report.evidence_outbox_depth,
        report.projection_outbox_depth,
    ) == (2, 3, 1, 8, 5, 6)


def test_evidence_outbox_depth_drops_after_a_delivery_run(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
) -> None:
    config = copied_custody_catalogue("custody-delivered")
    transactions = CatalogueTransactions(
        catalogue.store(config.paths.data.name),
        writer_gate=threading.Lock(),
        clock=lambda: NOW,
        uuid_factory=lambda: _TAMPER_ID,
    )
    attic = PostgresAttic(transactions)
    report = deliver_evidence_outbox(transactions, attic, clock=lambda: NOW)

    assert (report.delivered, report.failed, report.remaining) == (1, 0, 0)
    verified = _verify(catalogue, config)
    assert verified.evidence_outbox_depth == 0
    # Delivery drains payloads; it must not touch the durable record or the
    # content-free projection queue.
    assert verified.evidence_count == 2
    assert verified.projection_outbox_depth == 3


# --- custody tamper kit ------------------------------------------------------
#
# Every custody tamper case is one baseline row plus exactly one changed
# field. The baselines are themselves verified clean by
# test_custody_tamper_baselines_verify_cleanly below, which is what makes each
# case's single fault the sole reason its verification fails — a check proven
# by a fixture that would have failed anyway proves nothing.

_SEGMENTS = '[{"id":"job-1","kind":"job"}]'
_LATER = "2026-08-05T12:00:05.000000Z"

_INTACT_ASSERTION: dict[str, object] = {
    "assertion_id": str(_TAMPER_ID),
    "realm_id": "local",
    "scope_segments": _SEGMENTS,
    "classification": "internal",
    "source_type": "agent-claim",
    "principal_id": str(_CUSTODY_AGENT_ID),
    "observed_at": None,
    "metadata": None,
    "recorded_at": _LATER,
}

_BOTH_ASSERTIONS = tuple(sorted((_ASSERTION_ID, _TAMPER_ID)))

_INTACT_FACT: dict[str, object] = {
    "fact_id": str(_TAMPER_ID),
    "realm_id": "local",
    "scope_segments": _SEGMENTS,
    "body": tamper.utf8("a stored body"),
    "trust": "candidate",
    "classification": "internal",
    "assertion_id": str(_ASSERTION_ID),
    "derived_from": None,
    "promoted_by": None,
    "evidence_id": None,
    "valid_from": None,
    "valid_to": None,
    "recorded_at": _LATER,
}

_INTACT_PROMOTED_FACT: dict[str, object] = {
    **_INTACT_FACT,
    "trust": "validated",
    "assertion_id": None,
    "derived_from": str(_SOURCE_FACT_ID),
    "promoted_by": str(_CUSTODY_AGENT_ID),
    "evidence_id": str(_EXACT_EVIDENCE_ID),
}

_INTACT_EVIDENCE: dict[str, object] = {
    "evidence_id": str(_TAMPER_ID),
    "realm_id": "local",
    "scope_segments": _SEGMENTS,
    "classification": "internal",
    "payload_digest": bytes(32),
    "assertion_id": None,
    "payload_length": None,
    "external_uri": "https://example.test/evidence/extra",
    "recorded_at": _LATER,
}

_INTACT_EXACT_EVIDENCE: dict[str, object] = {
    **_INTACT_EVIDENCE,
    "assertion_id": str(_ASSERTION_ID),
    "payload_digest": hashlib.sha256(_EVIDENCE_PAYLOAD).digest(),
    "payload_length": len(_EVIDENCE_PAYLOAD),
    "external_uri": None,
}

# An outbox row that agrees with the exact-custody evidence record in every
# way the verifier checks, so a case need only disturb the one field it is
# about.
_INTACT_EVIDENCE_OUTBOX: dict[str, object] = {
    "work_id": str(_TAMPER_ID),
    "kind": "store-payload",
    "evidence_id": str(_EXACT_EVIDENCE_ID),
    "mutation_id": _Read(
        "SELECT mutation_id FROM projection_outbox WHERE kind = 'fact-ingested'"
    ),
    "payload": _EVIDENCE_PAYLOAD,
    "created_at": _LATER,
    "attempts": 0,
}

_INTACT_PROJECTION_OUTBOX: dict[str, object] = {
    "work_id": str(_TAMPER_ID),
    "kind": "fact-ingested",
    "fact_id": str(_SOURCE_FACT_ID),
    "mutation_id": _Read(
        "SELECT mutation_id FROM projection_outbox WHERE kind = 'fact-promoted'"
    ),
    "created_at": _LATER,
    "attempts": 0,
}

_INTACT_INVALIDATION: dict[str, object] = {
    "fact_id": str(_PROMOTED_FACT_ID),
    "invalidated_at": _LATER,
    "principal_id": str(_CUSTODY_AGENT_ID),
    "superseded_by": None,
    "reason": tamper.utf8("no longer believed"),
}

# A principal whose identity passes the identifier's shape CHECK and still
# cannot be parsed — needed by any case pointing a custody column at it,
# since those columns carry a foreign key to a real principals row.
_MALFORMED_PRINCIPAL = _row(
    "principals",
    {
        "principal_id": _MALFORMED_UUID,
        "kind": "workload",
        "label": "drifted",
        "created_at": _LATER,
    },
)


def _add_other_realm(catalogue: Catalogue, config: CairnConfig) -> None:
    """A second realm holding one assertion and one fact, both internally
    consistent — the counterparty every cross-realm reference case needs.

    The ``audit_heads`` row is not optional scenery: ``_verify_heads`` requires
    one chain per realm, and without it that phase would fail first and hide
    whichever custody check the case is actually about.
    """
    _tamper(
        catalogue,
        config,
        "ordinary",
        (
            (
                "INSERT INTO realms (realm_id, created_at) VALUES (?, ?)",
                ("other", _LATER),
            ),
            (
                "INSERT INTO audit_heads "
                "(chain_kind, chain_identity, last_sequence, last_hash) "
                "VALUES ('realm', 'other', 0, ?)",
                (bytes(32),),
            ),
            _row(
                "assertions",
                _INTACT_ASSERTION,
                assertion_id=str(_OTHER_ASSERTION_ID),
                realm_id="other",
            ),
            _row(
                "facts",
                _INTACT_FACT,
                fact_id=str(_OTHER_FACT_ID),
                realm_id="other",
                assertion_id=str(_OTHER_ASSERTION_ID),
            ),
        ),
    )


def _append_naming_event(
    catalogue: Catalogue,
    config: CairnConfig,
    *,
    fixture: str = "ingest",
    **changes: object,
) -> None:
    """The fixture's own audited ``fixture`` event, renamed to the fact
    tamper baseline and changed in the named fields, appended through the
    writer so the hash chain stays intact. A committing ingest gets the
    stored result its writer would have committed with it."""
    with catalogue.tamper(config.paths.data.name, "ordinary") as connection:
        (raw,) = connection.execute(
            "SELECT canonical_event FROM audit_events WHERE action_code = ?",
            (fixture,),
        ).fetchone()
    draft = replace(
        parse_canonical_audit_bytes(raw).draft,
        affected_fact_ids=(_TAMPER_ID,),
        idempotency_key=_extra_id(50),
        mutation_id=_extra_id(51),
        custody_digest=None,
    )
    draft = replace(draft, **changes)  # type: ignore[arg-type]
    stored = json.dumps(
        {
            "mutation_receipt": {
                "command_digest": (draft.command_digest or b"").hex(),
                "mutation_id": str(draft.mutation_id),
            },
            "result": {},
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    store = catalogue.store(config.paths.data.name)
    if commits_custody(draft):
        # Of the rows it names, or, when one is not there, of nothing: such
        # an event is refused for another reason first.
        with store.read() as reading:
            rows = covered_rows(draft)
            held = read_rows(reading, rows)
        digest = bytes(32)
        if len(held) == len(rows):
            result = StoredResult(
                "ingest",
                "cairn.authority.assertion/v1",
                hashlib.sha256(stored).digest(),
            )
            digest = custody_digest(rows, held, str(draft.mutation_id), result)
            with store.write() as writing:
                keep_text_hashes(writing, rows)
                writing.commit()
        draft = replace(draft, custody_digest=digest)
    recorded_at = NOW + timedelta(seconds=10)
    CatalogueTransactions(
        store,
        writer_gate=threading.Lock(),
        clock=lambda: recorded_at,
        uuid_factory=lambda: _extra_id(52),
    ).append_audit(draft)
    if not _commits(draft, "ingest"):
        return
    record = _row(
        "idempotency_records",
        {
            "principal_id": str(draft.principal_id),
            "operation": "ingest",
            "idempotency_key": str(draft.idempotency_key),
            "command_digest": draft.command_digest,
            "result_schema": "cairn.authority.assertion/v1",
            "result_bytes": stored,
            "result_digest": hashlib.sha256(stored).digest(),
            "mutation_id": str(draft.mutation_id),
            "original_event_id": str(_extra_id(52)),
            "created_at": canonical_timestamp(recorded_at),
        },
    )
    _tamper(catalogue, config, "ordinary", (record,))


def test_a_checkpoint_in_a_realm_whose_writes_are_all_bound_is_refused(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
) -> None:
    """The same event verifies as another action without the digest, so the
    checkpoint alone is refused: it covers nothing."""
    changes: dict[str, object] = {
        "affected_fact_ids": (),
        "action_kind": ActionKind.SYSTEM,
        "source_scope": None,
        "requested_scope": None,
        "target_scope": Scope("local", ()),
        "affected_assertion_ids": (),
        "affected_evidence_ids": (),
        "evidence_reference": None,
        "evidence_digest": None,
        "idempotency_key": None,
        "mutation_id": None,
    }
    control = copied_custody_catalogue("custody-checkpoint-control")
    _append_naming_event(
        catalogue, control, fixture="ingest", action_code="note", **changes
    )
    _verify(catalogue, control)

    config = copied_custody_catalogue("custody-checkpoint")
    changes["custody_digest"] = bytes(range(32))
    _append_naming_event(
        catalogue, config, fixture="ingest", action_code="bind-custody", **changes
    )
    with pytest.raises(VerificationError) as caught:
        _verify(catalogue, config)
    assert caught.value.code == "custody_checkpoint_invalid"


@pytest.mark.parametrize(
    ("name", "statements"),
    [
        ("evidence", (_row("evidence_records", _INTACT_EVIDENCE),)),
        # An exact record keeps a copy of its payload (on PostgreSQL its
        # custody is verified, slice 5): here its one outbox entry.
        (
            "exact-evidence",
            (
                _row("evidence_records", _INTACT_EXACT_EVIDENCE),
                _row(
                    "evidence_outbox",
                    _INTACT_EVIDENCE_OUTBOX,
                    work_id=str(_SECOND_TAMPER_ID),
                    evidence_id=str(_TAMPER_ID),
                ),
            ),
        ),
        # In the place of the fixture's own entry: a second entry for one
        # evidence identity is a duplicate on PostgreSQL. The cases built on
        # this row add it beside the fixture's entry, where the outbox
        # phase, which comes first, still reports their one fault.
        (
            "evidence-outbox",
            (
                ("DELETE FROM evidence_outbox", ()),
                _row("evidence_outbox", _INTACT_EVIDENCE_OUTBOX),
            ),
        ),
        (
            "projection-outbox",
            (_row("projection_outbox", _INTACT_PROJECTION_OUTBOX),),
        ),
        # The assertion, fact and invalidation baselines are not here: no
        # audited event names them, so each is refused for that alone, and
        # test_an_assertion_row_is_verified_only_with_a_fact_and_its_own_event,
        # test_a_fact_row_without_its_event_is_refused and
        # test_an_invalidation_row_without_its_event_is_refused prove that
        # is their only fault.
    ],
)
def test_custody_tamper_baselines_verify_cleanly(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    name: str,
    statements: tuple[Step, ...],
) -> None:
    """Each baseline row must pass verification untouched.

    Without this, a case built on a baseline that was already invalid for a
    second reason would keep passing after its check was deleted — which is
    exactly how three authority checks shipped unproven in Task 10.
    """
    config = copied_custody_catalogue(f"custody-baseline-{name}")
    _tamper(catalogue, config, "ordinary", statements)

    _verify(catalogue, config)


def test_other_realm_counterparty_verifies_cleanly(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
) -> None:
    config = copied_custody_catalogue("custody-other-realm")
    _add_other_realm(catalogue, config)
    _append_naming_event(
        catalogue,
        config,
        chain_identity="other",
        requested_scope=Scope(realm="other", segments=()),
        affected_fact_ids=(_OTHER_FACT_ID,),
        affected_assertion_ids=(_OTHER_ASSERTION_ID,),
    )

    assert _verify(catalogue, config).fact_count == 3


_NO_INSTANT = "9999-99-99T99:99:99.999999Z"


@pytest.mark.parametrize(
    ("name", "statements", "check"),
    [
        # Needs no bypass at all: the canonical-UUID CHECK is shape-only, so
        # The catalogue accepts the value, but UUID() raises on it.
        (
            "assertion-identity-unparseable",
            (_row("assertions", _INTACT_ASSERTION, assertion_id=_MALFORMED_UUID),),
            None,
        ),
        (
            "assertion-principal-unparseable",
            (
                _MALFORMED_PRINCIPAL,
                _row("assertions", _INTACT_ASSERTION, principal_id=_MALFORMED_UUID),
            ),
            None,
        ),
        (
            "fact-identity-unparseable",
            (_row("facts", _INTACT_FACT, fact_id=_MALFORMED_UUID),),
            None,
        ),
        (
            "fact-promoted-by-unparseable",
            (
                _MALFORMED_PRINCIPAL,
                _row("facts", _INTACT_PROMOTED_FACT, promoted_by=_MALFORMED_UUID),
            ),
            None,
        ),
        (
            "evidence-identity-unparseable",
            (_row("evidence_records", _INTACT_EVIDENCE, evidence_id=_MALFORMED_UUID),),
            None,
        ),
        (
            "evidence-outbox-work-id-unparseable",
            (
                _row(
                    "evidence_outbox",
                    _INTACT_EVIDENCE_OUTBOX,
                    work_id=_MALFORMED_UUID,
                ),
            ),
            None,
        ),
        (
            "projection-outbox-work-id-unparseable",
            (
                _row(
                    "projection_outbox",
                    _INTACT_PROJECTION_OUTBOX,
                    work_id=_MALFORMED_UUID,
                ),
            ),
            None,
        ),
        (
            "invalidation-principal-unparseable",
            (
                _MALFORMED_PRINCIPAL,
                _row(
                    "fact_invalidations",
                    _INTACT_INVALIDATION,
                    principal_id=_MALFORMED_UUID,
                ),
            ),
            None,
        ),
        # Timestamps: the CHECK pins 27 characters and a separator layout, but
        # its negative class admits a separator where a digit belongs, so a
        # value naming no real instant passes it.
        (
            "assertion-recorded-at-names-no-instant",
            (_row("assertions", _INTACT_ASSERTION, recorded_at=_NO_INSTANT),),
            None,
        ),
        (
            "assertion-observed-at-names-no-instant",
            (
                _row(
                    "assertions",
                    _INTACT_ASSERTION,
                    observed_at="----------T--:--:--.------Z",
                ),
            ),
            None,
        ),
        (
            "fact-valid-from-names-no-instant",
            (_row("facts", _INTACT_FACT, valid_from=_NO_INSTANT),),
            None,
        ),
        (
            "fact-valid-to-names-no-instant",
            (_row("facts", _INTACT_FACT, valid_to=_NO_INSTANT),),
            None,
        ),
        (
            "fact-recorded-at-names-no-instant",
            (_row("facts", _INTACT_FACT, recorded_at=_NO_INSTANT),),
            None,
        ),
        (
            "evidence-recorded-at-names-no-instant",
            (_row("evidence_records", _INTACT_EVIDENCE, recorded_at=_NO_INSTANT),),
            None,
        ),
        (
            "evidence-outbox-created-at-names-no-instant",
            (_row("evidence_outbox", _INTACT_EVIDENCE_OUTBOX, created_at=_NO_INSTANT),),
            None,
        ),
        (
            "projection-outbox-created-at-names-no-instant",
            (
                _row(
                    "projection_outbox",
                    _INTACT_PROJECTION_OUTBOX,
                    created_at=_NO_INSTANT,
                ),
            ),
            None,
        ),
        (
            "evidence-outbox-last-attempt-at-names-no-instant",
            (("UPDATE evidence_outbox SET last_attempt_at = ?", (_NO_INSTANT,)),),
            None,
        ),
        (
            "projection-outbox-last-attempt-at-names-no-instant",
            (("UPDATE projection_outbox SET last_attempt_at = ?", (_NO_INSTANT,)),),
            None,
        ),
        (
            "invalidation-invalidated-at-names-no-instant",
            (
                _row(
                    "fact_invalidations",
                    _INTACT_INVALIDATION,
                    invalidated_at=_NO_INSTANT,
                ),
            ),
            None,
        ),
        # A canonical JSON array is not yet a scope path: these two are
        # perfectly canonical bytes carrying no segment at all, which the
        # reading guards in mutations.py and reconciliation.py already refuse
        # and name this phase as the authority on.
        (
            "scope-segments-not-segment-documents",
            (_row("assertions", _INTACT_ASSERTION, scope_segments="[1,2,3]"),),
            None,
        ),
        (
            "scope-segments-segment-fields-not-strings",
            (
                _row(
                    "assertions",
                    _INTACT_ASSERTION,
                    scope_segments='[{"id":1,"kind":"job"}]',
                ),
            ),
            None,
        ),
        # The exact value reconciliation.py's _stored_segments names as the
        # row "the schema accepts" while deferring the authoritative verdict
        # to this phase. Canonical bytes, so only the element rule can catch
        # it.
        (
            "scope-segments-the-value-reconciliation-defers-on",
            (
                _row(
                    "assertions",
                    _INTACT_ASSERTION,
                    scope_segments='[{"id":1,"kind":7}]',
                ),
            ),
            None,
        ),
        # The key-set clause needs cases of its own. Both of these carry
        # canonical bytes and the right element type, so neither the
        # canonicality check nor ScopeSegment construction would refuse them —
        # only the key set does. The second is also a robustness case: without
        # the clause, reading document["id"] would throw a bare KeyError out
        # of the verifier.
        (
            "scope-segments-segment-with-an-extra-key",
            (
                _row(
                    "assertions",
                    _INTACT_ASSERTION,
                    scope_segments='[{"id":"job-1","kind":"job","note":"x"}]',
                ),
            ),
            None,
        ),
        (
            "scope-segments-segment-missing-its-id",
            (
                _row(
                    "assertions",
                    _INTACT_ASSERTION,
                    scope_segments='[{"kind":"job"}]',
                ),
            ),
            None,
        ),
        # Canonical JSON that is not an array at all, and an array longer than
        # the 16-segment bound. Both CHECKs are total, so both need the
        # bypass — the same policy this file applies to enums and octet
        # bounds, now applied here too.
        # A scalar, deliberately, not an object. An object's keys iterate as
        # strings and are refused by the key-set clause instead, so an object
        # would leave the array check itself unpinned — the first sweep of
        # this round proved exactly that. A number is the value that only the
        # array check can refuse: without it, len() raises TypeError and the
        # verifier degrades to a generic failure.
        (
            "scope-segments-not-an-array",
            (_row("assertions", _INTACT_ASSERTION, scope_segments="5"),),
            ("assertions", "ck_assertions_scope_segments"),
        ),
        (
            "scope-segments-above-the-sixteen-segment-bound",
            (
                _row(
                    "assertions",
                    _INTACT_ASSERTION,
                    scope_segments=json.dumps(
                        [{"id": f"job-{index}", "kind": "job"} for index in range(17)],
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                ),
            ),
            ("assertions", "ck_assertions_scope_segments"),
        ),
        # Octet bounds, not character bounds. Each of these is within the
        # bound when counted in characters and over it when counted in UTF-8
        # octets, which is the only thing that distinguishes
        # length(CAST(col AS BLOB)) from length(col).
        (
            "fact-body-above-bound-in-octets-not-characters",
            (_row("facts", _INTACT_FACT, body=tamper.utf8("あ" * 30000)),),
            ("facts", "ck_facts_body"),
        ),
        (
            "invalidation-reason-above-bound-in-octets-not-characters",
            (
                _row(
                    "fact_invalidations",
                    _INTACT_INVALIDATION,
                    reason=tamper.utf8("あ" * 2000),
                ),
            ),
            ("fact_invalidations", "ck_fact_invalidations_reason"),
        ),
        # Each custody table carrying a scope path needs its own case: the
        # phases call the same guard, but a deletion mutant kills one call
        # site at a time, and the first sweep of this kit proved the facts and
        # evidence call sites unpinned when only the assertions one was
        # covered.
        (
            "fact-scope-segments-not-segment-documents",
            (_row("facts", _INTACT_FACT, scope_segments="[1,2,3]"),),
            None,
        ),
        (
            "evidence-scope-segments-not-segment-documents",
            (_row("evidence_records", _INTACT_EVIDENCE, scope_segments="[1,2,3]"),),
            None,
        ),
        # Enum columns. Each CHECK is a full IN-list and does constrain
        # meaning, so these are reachable only with checks lifted — a
        # catalogue restored from a pre-STRICT schema is the case they cover.
        (
            "assertion-classification-unknown",
            (_row("assertions", _INTACT_ASSERTION, classification="top-secret"),),
            ("assertions", "ck_assertions_classification"),
        ),
        (
            "assertion-source-type-unknown",
            (_row("assertions", _INTACT_ASSERTION, source_type="rumour"),),
            ("assertions", "ck_assertions_source_type"),
        ),
        (
            "fact-trust-unknown",
            (_row("facts", _INTACT_FACT, trust="gospel"),),
            ("facts", "ck_facts_trust"),
        ),
        (
            "fact-classification-unknown",
            (_row("facts", _INTACT_FACT, classification="top-secret"),),
            ("facts", "ck_facts_classification"),
        ),
        (
            "evidence-classification-unknown",
            (_row("evidence_records", _INTACT_EVIDENCE, classification="top-secret"),),
            ("evidence_records", "ck_evidence_records_classification"),
        ),
        (
            "evidence-outbox-kind-unknown",
            (_row("evidence_outbox", _INTACT_EVIDENCE_OUTBOX, kind="delete-payload"),),
            ("evidence_outbox", "ck_evidence_outbox_kind"),
        ),
        (
            "projection-outbox-kind-unknown",
            (
                _row(
                    "projection_outbox",
                    _INTACT_PROJECTION_OUTBOX,
                    kind="fact-forgotten",
                ),
            ),
            ("projection_outbox", "ck_projection_outbox_kind"),
        ),
        # Bounds. Every one is a real octet bound in the schema, so these too
        # need the checks lifted to reach the verifier.
        (
            "evidence-digest-thirty-one-octets",
            (_row("evidence_records", _INTACT_EVIDENCE, payload_digest=bytes(31)),),
            ("evidence_records", "ck_evidence_records_payload_digest"),
        ),
        (
            "evidence-payload-length-below-bound",
            (_row("evidence_records", _INTACT_EXACT_EVIDENCE, payload_length=0),),
            ("evidence_records", "ck_evidence_records_payload_length"),
        ),
        (
            "evidence-payload-length-above-bound",
            (_row("evidence_records", _INTACT_EXACT_EVIDENCE, payload_length=1048577),),
            ("evidence_records", "ck_evidence_records_payload_length"),
        ),
        (
            "evidence-external-uri-below-bound",
            (_row("evidence_records", _INTACT_EVIDENCE, external_uri=""),),
            ("evidence_records", "ck_evidence_records_external_uri"),
        ),
        (
            "evidence-external-uri-above-bound",
            (
                _row(
                    "evidence_records",
                    _INTACT_EVIDENCE,
                    external_uri="https://example.test/" + "a" * 2030,
                ),
            ),
            ("evidence_records", "ck_evidence_records_external_uri"),
        ),
        (
            "fact-body-below-bound",
            (_row("facts", _INTACT_FACT, body=tamper.utf8("")),),
            ("facts", "ck_facts_body"),
        ),
        (
            "invalidation-reason-below-bound",
            (_row("fact_invalidations", _INTACT_INVALIDATION, reason=tamper.utf8("")),),
            ("fact_invalidations", "ck_fact_invalidations_reason"),
        ),
    ],
)
def test_custody_value_tampering_is_detected(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    name: str,
    statements: tuple[Step, ...],
    check: tuple[str, str] | None,
) -> None:
    config = copied_custody_catalogue(f"custody-value-{name}")
    _ordinary_or_unchecked(catalogue, config, statements, check)

    _assert_code(catalogue, config, "custody_value_invalid")


@pytest.mark.parametrize(
    ("name", "statement", "check"),
    [
        (
            "scope-segments-unsorted-keys",
            _row(
                "assertions",
                _INTACT_ASSERTION,
                scope_segments='[{"kind":"job","id":"job-1"}]',
            ),
            None,
        ),
        (
            "scope-segments-spaced",
            _row(
                "assertions",
                _INTACT_ASSERTION,
                scope_segments='[{"id": "job-1", "kind": "job"}]',
            ),
            ("assertions", "ck_assertions_scope_segments"),
        ),
        (
            "metadata-unsorted-keys",
            _row("assertions", _INTACT_ASSERTION, metadata='{"b":1,"a":2}'),
            None,
        ),
        (
            "metadata-spaced",
            _row("assertions", _INTACT_ASSERTION, metadata='{"a": 1}'),
            None,
        ),
    ],
)
def test_custody_non_canonical_json_is_detected(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    name: str,
    statement: Step,
    check: tuple[str, str] | None,
) -> None:
    config = copied_custody_catalogue(f"custody-json-{name}")
    _ordinary_or_unchecked(catalogue, config, (statement,), check)

    _assert_code(catalogue, config, "custody_json_not_canonical")


def test_an_unreadable_body_does_not_stop_a_later_phase(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
) -> None:
    """A fact body of undecodable octets is not an error, and must not stop
    the verifier reaching a fault two phases later.

    This is the property ruling 3 exists for, and it is stronger than
    asserting the right code for a bad row. ``facts.body`` is the right column
    to prove it on: an undecodable octet there is not itself corruption — the
    body is measured, never read — so the run must simply carry on. One octet
    satisfies ``ck_facts_body``, so no bypass is needed.

    Select ``body`` instead of measuring it and the fetch raises inside the
    driver, the phase's own guard turns that into ``custody_value_invalid``
    for the whole table, and the cross-realm reference below is never reached.
    """
    config = copied_custody_catalogue("custody-unreadable-body")
    _add_other_realm(catalogue, config)
    body = _row("facts", _INTACT_FACT, body=b"\xff")
    _tamper(
        catalogue,
        config,
        "ordinary",
        (
            body,
            _row(
                "fact_invalidations",
                _INTACT_INVALIDATION,
                superseded_by=str(_OTHER_FACT_ID),
            ),
        ),
    )

    _assert_code(catalogue, config, "custody_reference_invalid")


@pytest.mark.parametrize(
    ("name", "changes"),
    [
        (
            "both-forms",
            {
                "derived_from": str(_SOURCE_FACT_ID),
                "promoted_by": str(_CUSTODY_AGENT_ID),
                "evidence_id": str(_EXACT_EVIDENCE_ID),
            },
        ),
        ("neither-form", {"assertion_id": None}),
        ("promoted-without-evidence", {**_INTACT_PROMOTED_FACT, "evidence_id": None}),
    ],
)
def test_custody_fact_provenance_form_tampering_is_detected(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    name: str,
    changes: dict[str, object],
) -> None:
    config = copied_custody_catalogue(f"custody-provenance-{name}")
    _tamper(
        catalogue,
        config,
        "unchecked",
        (_row("facts", _INTACT_FACT, **changes),),
        check=("facts", "ck_facts_provenance_form"),
    )

    _assert_code(catalogue, config, "custody_provenance_invalid")


@pytest.mark.parametrize(
    ("name", "changes"),
    [
        (
            "both-forms",
            {
                "assertion_id": str(_ASSERTION_ID),
                "payload_length": len(_EVIDENCE_PAYLOAD),
            },
        ),
        ("neither-form", {"external_uri": None}),
        (
            "exact-without-payload-length",
            {"assertion_id": str(_ASSERTION_ID), "external_uri": None},
        ),
    ],
)
def test_custody_evidence_custody_form_tampering_is_detected(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    name: str,
    changes: dict[str, object],
) -> None:
    config = copied_custody_catalogue(f"custody-form-{name}")
    _tamper(
        catalogue,
        config,
        "unchecked",
        (_row("evidence_records", _INTACT_EVIDENCE, **changes),),
        check=("evidence_records", "ck_evidence_records_custody_form"),
    )

    _assert_code(catalogue, config, "custody_custody_form_invalid")


@pytest.mark.parametrize(
    ("name", "statement", "check"),
    [
        (
            "validity-window-inverted",
            _row(
                "facts",
                _INTACT_FACT,
                valid_from="2026-08-05T13:00:00.000000Z",
                valid_to="2026-08-05T12:00:00.000000Z",
            ),
            ("facts", "ck_facts_validity_order"),
        ),
        (
            "validity-window-empty",
            _row(
                "facts",
                _INTACT_FACT,
                valid_from="2026-08-05T12:00:00.000000Z",
                valid_to="2026-08-05T12:00:00.000000Z",
            ),
            ("facts", "ck_facts_validity_order"),
        ),
        # No CHECK can compare two tables, so this one needs no bypass.
        (
            "invalidated-before-the-fact-was-recorded",
            _row(
                "fact_invalidations",
                _INTACT_INVALIDATION,
                invalidated_at="2026-08-05T12:00:00.000000Z",
            ),
            None,
        ),
    ],
)
def test_custody_temporal_tampering_is_detected(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    name: str,
    statement: Step,
    check: tuple[str, str] | None,
) -> None:
    config = copied_custody_catalogue(f"custody-temporal-{name}")
    _ordinary_or_unchecked(catalogue, config, (statement,), check)

    _assert_code(catalogue, config, "custody_temporal_invalid")


@pytest.mark.parametrize(
    ("name", "statement"),
    [
        (
            "invalidation-superseded-by-another-realm",
            _row(
                "fact_invalidations",
                _INTACT_INVALIDATION,
                superseded_by=str(_OTHER_FACT_ID),
            ),
        ),
        (
            "fact-asserted-in-another-realm",
            _row("facts", _INTACT_FACT, assertion_id=str(_OTHER_ASSERTION_ID)),
        ),
        (
            "fact-derived-from-another-realm",
            _row("facts", _INTACT_PROMOTED_FACT, derived_from=str(_OTHER_FACT_ID)),
        ),
        (
            "fact-evidenced-from-another-realm",
            _row(
                "facts",
                _INTACT_PROMOTED_FACT,
                realm_id="other",
                scope_segments=_SEGMENTS,
                derived_from=str(_OTHER_FACT_ID),
            ),
        ),
        (
            "evidence-asserted-in-another-realm",
            _row(
                "evidence_records",
                _INTACT_EXACT_EVIDENCE,
                assertion_id=str(_OTHER_ASSERTION_ID),
            ),
        ),
    ],
)
def test_custody_cross_realm_references_are_detected(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    name: str,
    statement: Step,
) -> None:
    """Every one of these is foreign-key clean: the row it names exists, and
    only its realm is wrong. No CHECK and no foreign key can express that,
    and scope isolation is the one invariant that cannot afford the gap."""
    config = copied_custody_catalogue(f"custody-reference-{name}")
    _add_other_realm(catalogue, config)
    _tamper(catalogue, config, "ordinary", (statement,))

    _assert_code(catalogue, config, "custody_reference_invalid")


@pytest.mark.parametrize(
    ("name", "statements", "check"),
    [
        (
            "payload-disagreeing-with-its-record",
            (_row("evidence_outbox", _INTACT_EVIDENCE_OUTBOX, payload=b"\x00"),),
            None,
        ),
        # A same-length substitution, which is the whole point of holding a
        # digest: the length clause cannot tell these bytes from the real
        # ones, so only the digest comparison fails this case.
        (
            "payload-of-the-right-length-but-the-wrong-bytes",
            (
                _row(
                    "evidence_outbox",
                    _INTACT_EVIDENCE_OUTBOX,
                    payload=b"THE BUILD LOG",
                ),
            ),
            None,
        ),
        # Digest agrees — the fixture attests the same payload for both
        # records — so the external record's absent payload_length is the sole
        # reason this fails. The queue exists only to carry exact bytes.
        (
            "payload-queued-against-an-external-custody-record",
            (
                _row(
                    "evidence_outbox",
                    _INTACT_EVIDENCE_OUTBOX,
                    evidence_id=str(_EXTERNAL_EVIDENCE_ID),
                ),
            ),
            None,
        ),
        (
            "evidence-mutation-absent-from-the-audit-chain",
            (
                _row(
                    "evidence_outbox",
                    _INTACT_EVIDENCE_OUTBOX,
                    mutation_id=str(_NONEXISTENT_ID),
                ),
            ),
            None,
        ),
        (
            "projection-mutation-absent-from-the-audit-chain",
            (
                _row(
                    "projection_outbox",
                    _INTACT_PROJECTION_OUTBOX,
                    mutation_id=str(_NONEXISTENT_ID),
                ),
            ),
            None,
        ),
        (
            "evidence-attempts-negative",
            (("UPDATE evidence_outbox SET attempts = -1", ()),),
            ("evidence_outbox", "ck_evidence_outbox_attempts"),
        ),
        (
            "projection-attempts-negative",
            (("UPDATE projection_outbox SET attempts = -1", ()),),
            ("projection_outbox", "ck_projection_outbox_attempts"),
        ),
    ],
)
def test_custody_outbox_tampering_is_detected(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    name: str,
    statements: tuple[Step, ...],
    check: tuple[str, str] | None,
) -> None:
    config = copied_custody_catalogue(f"custody-outbox-{name}")
    _ordinary_or_unchecked(catalogue, config, statements, check)

    _assert_code(catalogue, config, "custody_outbox_invalid")


@pytest.mark.parametrize(
    ("name", "statement"),
    [
        (
            "invalidation-for-a-missing-fact",
            _row(
                "fact_invalidations",
                _INTACT_INVALIDATION,
                fact_id=str(_NONEXISTENT_ID),
            ),
        ),
        (
            "invalidation-superseded-by-a-missing-fact",
            _row(
                "fact_invalidations",
                _INTACT_INVALIDATION,
                superseded_by=str(_NONEXISTENT_ID),
            ),
        ),
        (
            "orphan-evidence-outbox-row",
            _row(
                "evidence_outbox",
                _INTACT_EVIDENCE_OUTBOX,
                evidence_id=str(_NONEXISTENT_ID),
            ),
        ),
        (
            "orphan-projection-outbox-row",
            _row(
                "projection_outbox",
                _INTACT_PROJECTION_OUTBOX,
                fact_id=str(_NONEXISTENT_ID),
            ),
        ),
    ],
)
def test_custody_orphan_rows_are_caught_by_the_foreign_key_phase(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    name: str,
    statement: Step,
) -> None:
    """A dangling custody reference is the foreign-key phase's to report, not
    the custody phase's.

    ``_verify_custody`` deliberately holds no duplicate of these: a second
    check of the same thing could not be proven by deleting it, because
    the foreign-key phase would refuse either way. Pinning
    the codes here is what makes that division a decision rather than an
    omission.
    """
    config = copied_custody_catalogue(f"custody-orphan-{name}")
    _tamper(catalogue, config, "data", (statement,))

    _assert_code(catalogue, config, "foreign_key_failed")


# --- facts accounted for by the audit chain -----------------------------------


@pytest.mark.parametrize(
    ("name", "baseline"),
    [("ingested", _INTACT_FACT), ("promoted", _INTACT_PROMOTED_FACT)],
)
def test_a_fact_row_without_its_event_is_refused(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    name: str,
    baseline: dict[str, object],
) -> None:
    """Retrieval serves a fact for its row alone, so a row no audited event
    names would be a memory nobody is recorded as writing.

    Each row is a custody tamper baseline, valid in every other way: the
    accounting is the custody phase's last check, so the tamper cases built
    on them still report their own fault first.
    """
    config = copied_custody_catalogue(f"custody-fact-unaccounted-{name}")
    _tamper(catalogue, config, "ordinary", (_row("facts", baseline),))

    _assert_code(catalogue, config, "custody_fact_unaccounted")


@pytest.mark.parametrize(
    ("fact", "assertions", "code"),
    [
        (True, (_TAMPER_ID,), None),
        # The fact is then the fixture's, of the fixture's assertion.
        (False, (_TAMPER_ID,), "custody_assertion_unaccounted"),
        (False, _BOTH_ASSERTIONS, "custody_assertion_unaccounted"),
        (True, _BOTH_ASSERTIONS, "custody_fact_unaccounted"),
    ],
    ids=["its-own", "no-fact", "no-fact-beside-another", "beside-another"],
)
def test_an_assertion_row_is_verified_only_with_a_fact_and_its_own_event(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    fact: bool,
    assertions: tuple[UUID, ...],
    code: str | None,
) -> None:
    """An ingest writes one assertion and a fact of it at least."""
    config = copied_custody_catalogue("custody-assertion")
    _tamper(catalogue, config, "ordinary", (_row("assertions", _INTACT_ASSERTION),))
    _assert_code(catalogue, config, "custody_assertion_unaccounted")
    if fact:
        row = _row("facts", _INTACT_FACT, assertion_id=str(_TAMPER_ID))
        _tamper(catalogue, config, "ordinary", (row,))
    _append_naming_event(
        catalogue,
        config,
        affected_fact_ids=(_TAMPER_ID if fact else _SOURCE_FACT_ID,),
        affected_assertion_ids=assertions,
    )
    if code is None:
        assert _verify(catalogue, config).assertion_count == 2
    else:
        _assert_code(catalogue, config, code)


def test_a_fact_row_its_ingest_event_names_verifies(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
) -> None:
    """The event the refused cases below each change in one way."""
    config = copied_custody_catalogue("custody-fact-accounted")
    _tamper(catalogue, config, "ordinary", (_row("facts", _INTACT_FACT),))
    _append_naming_event(catalogue, config)

    assert _verify(catalogue, config).fact_count == 3


_INGEST_MUTATION = UUID("30000000-0000-4000-8000-000000000000")


@pytest.mark.parametrize(
    ("name", "changes"),
    [
        # What commit_ambiguous appends when the commit's fate is unknown.
        (
            "commit-ambiguous",
            {
                "outcome": Outcome.ERROR,
                "reason_code": "commit_ambiguous",
                "mutation_id": None,
                "evidence_reference": None,
                "evidence_digest": None,
            },
        ),
        # What a replay appends: it names the original mutation, writes nothing.
        (
            "replay",
            {
                "reason_code": "idempotent_replay",
                "mutation_id": None,
                "replay_of_mutation_id": _INGEST_MUTATION,
            },
        ),
        # No writer appends the rest. Each leaves exactly one condition as
        # the only reason the event does not count.
        (
            "error-claiming-a-mutation",
            {
                "outcome": Outcome.ERROR,
                "reason_code": "commit_ambiguous",
                "evidence_reference": None,
                "evidence_digest": None,
            },
        ),
        ("allow-claiming-no-mutation", {"mutation_id": None}),
        (
            "replay-claiming-a-mutation",
            {
                "reason_code": "idempotent_replay",
                "replay_of_mutation_id": _INGEST_MUTATION,
            },
        ),
        (
            "allowed-on-another-realm",
            {
                "chain_identity": "other",
                "requested_scope": Scope(realm="other", segments=()),
            },
        ),
        (
            "administration",
            {
                "action_kind": ActionKind.ADMINISTRATION,
                "evidence_reference": None,
                "evidence_digest": None,
            },
        ),
        ("another-principal", {"principal_id": _extra_id(53)}),
        (
            "another-action",
            {
                "action_code": "retrieve",
                "evidence_reference": None,
                "evidence_digest": None,
            },
        ),
        ("another-fact", {"affected_fact_ids": (_extra_id(54),)}),
    ],
)
def test_a_fact_row_named_only_by_a_non_committing_event_is_refused(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    name: str,
    changes: dict[str, object],
) -> None:
    """An event accounts for an ingested fact only if it is an allowed,
    committed, non-replay ingest on the fact's own realm chain, by the
    principal its assertion names."""
    config = copied_custody_catalogue(f"custody-fact-event-{name}")
    _add_other_realm(catalogue, config)
    # Without the other realm's own fact, which no event names, the baseline
    # is the only row in question.
    _tamper(
        catalogue,
        config,
        "data",
        (("DELETE FROM facts WHERE fact_id = ?", (str(_OTHER_FACT_ID),)),),
    )
    _append_naming_event(catalogue, config, **changes)  # type: ignore[arg-type]
    _tamper(catalogue, config, "ordinary", (_row("facts", _INTACT_FACT),))

    _assert_code(catalogue, config, "custody_fact_unaccounted")


@pytest.mark.parametrize(
    ("name", "baseline", "action_code"),
    [
        ("ingested-by-promote", _INTACT_FACT, "promote"),
        ("promoted-by-ingest", _INTACT_PROMOTED_FACT, "ingest"),
    ],
)
def test_a_fact_row_named_only_by_the_other_writer_is_refused(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    name: str,
    baseline: dict[str, object],
    action_code: str,
) -> None:
    """The row's provenance says which writer made it, and only that
    writer's event accounts for it: a promotion once named its source facts
    beside the ones it wrote."""
    config = copied_custody_catalogue(f"custody-fact-{name}")
    _append_naming_event(catalogue, config, fixture=action_code)
    _tamper(catalogue, config, "ordinary", (_row("facts", baseline),))

    _assert_code(catalogue, config, "custody_fact_unaccounted")


def test_an_instance_chain_event_accounts_for_no_fact() -> None:
    """Judged alone, because no catalogue can isolate it: an instance chain's
    identity is not a realm's, so the realm check refuses such a row too."""
    draft = SimpleNamespace(
        chain_kind=ChainKind.REALM,
        chain_identity="local",
        action_kind=ActionKind.DATA,
        action_code="ingest",
        outcome=Outcome.ALLOW,
        mutation_id=_INGEST_MUTATION,
        replay_of_mutation_id=None,
        principal_id=_CUSTODY_AGENT_ID,
        affected_fact_ids=(_TAMPER_ID,),
    )

    def accounted() -> object:
        events = {"event": SimpleNamespace(draft=draft)}
        return _audited_facts(events, "ingest")  # type: ignore[arg-type]

    assert accounted() == {str(_TAMPER_ID): {("local", str(_CUSTODY_AGENT_ID))}}
    draft.chain_kind = ChainKind.INSTANCE
    assert accounted() == {}


def test_two_ingests_that_each_name_a_part_account_for_no_fact() -> None:
    """Judged alone, because no writer names a fact in two ingests. One event
    names the fact's principal, the other its assertion."""
    own, foreign = _extra_id(61), _extra_id(62)

    def event(principal: UUID, assertion: UUID) -> SimpleNamespace:
        draft = SimpleNamespace(
            chain_kind=ChainKind.REALM,
            chain_identity="local",
            action_kind=ActionKind.DATA,
            action_code="ingest",
            outcome=Outcome.ALLOW,
            mutation_id=_INGEST_MUTATION,
            replay_of_mutation_id=None,
            principal_id=principal,
            affected_fact_ids=(_TAMPER_ID,),
            affected_assertion_ids=(assertion,),
        )
        return SimpleNamespace(draft=draft)

    events = {
        "own": event(_CUSTODY_AGENT_ID, own),
        "foreign": event(_extra_id(63), foreign),
    }

    def check(assertion: UUID) -> None:
        fact = SimpleNamespace(
            action_code="ingest",
            realm_id="local",
            principal_id=str(_CUSTODY_AGENT_ID),
            assertion_id=str(assertion),
        )
        _verify_facts_accounted({str(_TAMPER_ID): fact}, events)  # type: ignore[arg-type,dict-item]

    check(own)
    with pytest.raises(VerificationError, match="custody_fact_unaccounted"):
        check(foreign)


def test_a_promoted_fact_attributed_to_another_principal_is_refused(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
) -> None:
    """The fixture's own promoted fact, renamed to a promoter its event
    does not name."""
    config = copied_custody_catalogue("custody-fact-other-promoter")
    other = _extra_id(53)
    _tamper(
        catalogue,
        config,
        "data",
        (
            _row(
                "principals",
                {
                    "principal_id": str(other),
                    "kind": "workload",
                    "label": "bystander",
                    "created_at": _LATER,
                },
            ),
            (
                "UPDATE facts SET promoted_by = ? WHERE fact_id = ?",
                (str(other), str(_PROMOTED_FACT_ID)),
            ),
        ),
    )

    _assert_code(catalogue, config, "custody_fact_unaccounted")


# --- invalidations accounted for by the audit chain --------------------------


def test_an_invalidation_row_without_its_event_is_refused(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
) -> None:
    """Retrieval suppresses a fact for its invalidation row alone, so a row
    no audited ``invalidate`` event names would hide the fact unrecorded.

    The row is the custody tamper baseline, valid in every other way: the
    accounting is the last check made of a row, so the tamper cases built
    on it still report their own fault first, and this code is the only
    one left for the baseline itself.
    """
    config = copied_custody_catalogue("custody-invalidation-unaccounted")
    _tamper(
        catalogue,
        config,
        "ordinary",
        (_row("fact_invalidations", _INTACT_INVALIDATION),),
    )

    _assert_code(catalogue, config, "custody_invalidation_unaccounted")


def test_an_invalidation_row_attributed_to_another_principal_is_refused(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
) -> None:
    """The fixture's audited invalidation rewritten to name a principal its
    event does not: the event names the fact, but not this row's writer."""
    config = copied_custody_catalogue("custody-invalidation-other-principal")
    other = UUID("dddddddd-ffff-4ddd-8ddd-dddddddddddd")
    _tamper(
        catalogue,
        config,
        "data",
        (
            _row(
                "principals",
                {
                    "principal_id": str(other),
                    "kind": "workload",
                    "label": "bystander",
                    "created_at": _LATER,
                },
            ),
            (
                "DELETE FROM fact_invalidations WHERE fact_id = ?",
                (str(_SOURCE_FACT_ID),),
            ),
            _row(
                "fact_invalidations",
                _INTACT_INVALIDATION,
                fact_id=str(_SOURCE_FACT_ID),
                principal_id=str(other),
                superseded_by=str(_PROMOTED_FACT_ID),
            ),
        ),
    )

    _assert_code(catalogue, config, "custody_invalidation_unaccounted")


_FIXTURE_MUTATION = UUID("50000000-0000-4000-8000-000000000000")


@pytest.mark.parametrize(
    ("name", "changes"),
    [
        # What commit_ambiguous appends when the commit's fate is unknown: the
        # draft's affected facts are kept, but no mutation is claimed.
        (
            "commit-ambiguous",
            {
                "outcome": Outcome.ERROR,
                "reason_code": "commit_ambiguous",
                "mutation_id": None,
            },
        ),
        # What a replay appends: it names the original mutation, writes nothing.
        (
            "replay",
            {
                "reason_code": "idempotent_replay",
                "mutation_id": None,
                "replay_of_mutation_id": _FIXTURE_MUTATION,
            },
        ),
        # No writer appends these three. Each leaves exactly one of the
        # filters above as the only reason the event does not count.
        (
            "error-claiming-a-mutation",
            {"outcome": Outcome.ERROR, "reason_code": "commit_ambiguous"},
        ),
        ("allow-claiming-no-mutation", {"mutation_id": None}),
        (
            "replay-claiming-a-mutation",
            {
                "reason_code": "idempotent_replay",
                "replay_of_mutation_id": _FIXTURE_MUTATION,
            },
        ),
        (
            "allowed-on-another-realm",
            {
                "chain_identity": "other",
                "requested_scope": Scope(realm="other", segments=()),
            },
        ),
    ],
)
def test_an_invalidation_row_named_only_by_a_non_committing_event_is_refused(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    name: str,
    changes: dict[str, object],
) -> None:
    """An event naming the fact and the row's principal accounts for the
    row only if it is an allowed, committed, non-replay invalidate on the
    fact's own realm chain.

    The event is the fixture's own invalidate, renamed to the promoted fact
    and changed in the named fields, and appended through the writer so the
    hash chain stays intact; the row is the custody tamper baseline.
    """
    config = copied_custody_catalogue(f"custody-invalidation-event-{name}")
    _add_other_realm(catalogue, config)
    with catalogue.tamper(config.paths.data.name, "ordinary") as connection:
        (raw,) = connection.execute(
            "SELECT canonical_event FROM audit_events WHERE action_code = 'invalidate'"
        ).fetchone()
    fixture = parse_canonical_audit_bytes(raw).draft
    assert fixture.mutation_id == _FIXTURE_MUTATION
    draft = replace(
        fixture,
        affected_fact_ids=(_PROMOTED_FACT_ID,),
        idempotency_key=_extra_id(40),
        mutation_id=_extra_id(41),
        custody_digest=None,
    )
    CatalogueTransactions(
        catalogue.store(config.paths.data.name),
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=10),
        uuid_factory=lambda: _extra_id(42),
    ).append_audit(replace(draft, **changes))  # type: ignore[arg-type]
    _tamper(
        catalogue,
        config,
        "ordinary",
        (_row("fact_invalidations", _INTACT_INVALIDATION),),
    )

    _assert_code(catalogue, config, "custody_invalidation_unaccounted")


# --- supersession loops: reported, never a finding (v2.0.2) -------------------


def test_supersession_check_names_self_references_and_rings() -> None:
    a, b, c, d, e, f, g = (str(_extra_id(index)) for index in range(7))
    check = supersession_check(
        {
            a: a,  # superseded by itself
            b: c,  # a ring of two
            c: b,
            d: b,  # leads into the ring, is not of it
            e: None,  # withdrawn outright
            f: e,  # a chain that ends at a withdrawn fact
            g: "live",  # an ordinary supersession
        }
    )
    assert check == SupersessionCheck(
        "supersession_loops", 1, 2, tuple(sorted([a, b, c]))
    )
    assert supersession_check({e: None, f: e, g: "live"}) == _NO_LOOPS
    assert supersession_check({}) == _NO_LOOPS


def test_supersession_check_is_linear_and_bounds_what_it_names() -> None:
    ids = [str(_extra_id(index)) for index in range(3000)]
    ring = dict(zip(ids, [*ids[1:], ids[0]], strict=True))
    check = supersession_check(ring)
    assert (check.self_superseded, check.looped) == (0, 3000)
    assert check.fact_ids == tuple(sorted(ids)[:100])
    chain: dict[str, str | None] = dict(zip(ids, [*ids[1:], None], strict=True))
    assert supersession_check(chain) == _NO_LOOPS


def test_a_stored_self_supersession_is_reported_and_still_verifies(
    catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row written before correct refused it: the instance must start,
    and ``cairn verify`` names the fact.

    The fixture's audited invalidation is rewritten in place, since the
    writer now refuses a self-supersession and a row no event names is
    refused outright. No release that wrote such a row bound it."""
    bind_nothing(monkeypatch)
    source = _copier(catalogue, "unbound-source", _seed_custody_catalogue)
    config = source("self-superseded")
    _tamper(
        catalogue,
        config,
        "data",
        (
            (
                "UPDATE fact_invalidations SET superseded_by = fact_id "
                "WHERE fact_id = ?",
                (str(_SOURCE_FACT_ID),),
            ),
        ),
    )

    report = _verify(catalogue, config)

    assert report.supersession == SupersessionCheck(
        "supersession_loops", 1, 0, (str(_SOURCE_FACT_ID),)
    )


# --- A page at a time -----------------------------------------------------------


def _note(
    action_code: str = "note", action_kind: ActionKind = ActionKind.DATA
) -> AuditDraft:
    """An allowed realm event that names no mutation, as a read's is."""
    return replace(
        _draft("noted"),
        chain_kind=ChainKind.REALM,
        chain_identity="local",
        action_kind=action_kind,
        action_code=action_code,
        requested_scope=_CUSTODY_SCOPE,
    )


def _append(catalogue: Catalogue, config: CairnConfig, *drafts: AuditDraft) -> None:
    writer = CatalogueTransactions(
        catalogue.store(config.paths.data.name),
        writer_gate=threading.Lock(),
        # After every row that a test writes.
        clock=lambda: NOW + timedelta(seconds=30),
        uuid_factory=uuid4,
    )
    for draft in drafts:
        writer.append_audit(draft)


_LOCAL_EVENT = "chain_kind = 'realm' AND chain_identity = 'local' AND sequence = "
# The checks of the audit events in their order, and a damage each one finds.
_AUDIT_DAMAGE: dict[str, tuple[tamper.Mode, tuple[str, ...]]] = {
    "audit_event_invalid": (
        "data",
        (
            "UPDATE audit_events SET canonical_event = "
            "canonical_event || convert_to(' ', 'UTF8') WHERE ",
        ),
    ),
    "audit_projection_invalid": (
        "data",
        ("UPDATE audit_events SET action_code = 'altered' WHERE ",),
    ),
    "scope_index_invalid": ("ordinary", ("DELETE FROM audit_scope_index WHERE ",)),
    # Found at the event after the one that is gone.
    "audit_chain_invalid": (
        "data",
        ("DELETE FROM audit_scope_index WHERE ", "DELETE FROM audit_events WHERE "),
    ),
}


def _damage_audit(
    catalogue: Catalogue, config: CairnConfig, code: str, sequence: int
) -> None:
    mode, statements = _AUDIT_DAMAGE[code]
    steps = tuple((f"{sql}{_LOCAL_EVENT}{sequence}", ()) for sql in statements)
    _tamper(catalogue, config, mode, steps)


@pytest.mark.parametrize("rows", [1, 2, 256])
@pytest.mark.parametrize(
    ("later", "earlier"), list(itertools.combinations(_AUDIT_DAMAGE, 2))
)
def test_an_audit_check_goes_before_the_next_one_across_pages(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
    rows: int,
    later: str,
    earlier: str,
) -> None:
    """Of two damaged events, the one of the check that goes first is the
    finding, though the other stands earlier in the chain."""
    monkeypatch.setattr(verification, "_PAGE_ROWS", rows)
    config = copied_custody_catalogue("audit-order")
    _append(catalogue, config, *(_note() for _ in range(6)))
    _verify(catalogue, config)
    _damage_audit(catalogue, config, earlier, 5)
    _assert_code(catalogue, config, earlier)
    _damage_audit(catalogue, config, later, 8)
    _assert_code(catalogue, config, later)


def test_an_event_identity_seen_on_an_earlier_page_is_refused(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first event's bytes, copied over the last one's."""
    monkeypatch.setattr(verification, "_PAGE_ROWS", 1)
    config = copied_custody_catalogue("audit-identity")
    _append(catalogue, config, *(_note() for _ in range(3)))
    first = _Read(f"SELECT canonical_event FROM audit_events WHERE {_LOCAL_EVENT}4")
    update = f"UPDATE audit_events SET canonical_event = ? WHERE {_LOCAL_EVENT}6"
    _tamper(catalogue, config, "data", ((update, (first,)),))
    _assert_code(catalogue, config, "audit_event_invalid")


def test_the_audit_keeps_no_event_that_no_later_check_uses(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
) -> None:
    config = copied_custody_catalogue("audit-kept")
    _append(catalogue, config, *(_note("memory-recall") for _ in range(5)))
    with catalogue.store(config.paths.data.name).read() as reading:
        audit = verification._verify_audit(reading, verify_scope_index=True)
    assert audit.event_count == 8
    assert [event.draft.action_code for event in audit.events.values()] == [
        "ingest",
        "promote",
        "invalidate",
    ]
    assert audit.heads["realm", "local"][0] == 8


@pytest.mark.parametrize(
    ("action_code", "code"),
    [
        ("derive-descriptors", "custody_reference_invalid"),
        # An ingest is judged only at the key of a session's turn:
        # test_an_ingest_event_that_names_no_mutation_is_judged_at_a_turns_key.
        *(
            (action, "session_integrity_invalid")
            for action in sorted(SESSION_ACTIONS - {"ingest"})
        ),
        *(
            (action, "proposal_integrity_invalid")
            for action in sorted(PROPOSAL_ACTIONS)
        ),
    ],
)
def test_an_event_of_a_judged_action_that_names_no_mutation_still_reaches_its_check(
    catalogue: Catalogue,
    copied_custody_catalogue: Callable[[str], CairnConfig],
    action_code: str,
    code: str,
) -> None:
    config = copied_custody_catalogue("audit-no-mutation")
    # Not data: an allowed data promotion has to name evidence.
    _append(catalogue, config, _note(action_code, ActionKind.ADMINISTRATION))
    _assert_code(catalogue, config, code)
