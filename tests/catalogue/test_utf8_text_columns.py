"""Which catalogue TEXT columns a raw U+0000 can reach through public writes.

PostgreSQL ``text`` cannot hold U+0000, so every catalogue column that can
receive one today must be stored as bytes there and bound as ``Utf8Text``
(ruling D8). This file is the evidence for that list, both ways:

* ``test_nul_reaches_column`` stores a value carrying raw U+0000 through the
  lowest public authority entry point that admits it, and reads it back from
  SQLite byte for byte. Each id names one column (and the path, where a
  column has more than one).
* ``test_nul_reaches_column_over_transport`` repeats facts.body and the two
  relationship reasons over the real REST and MCP memory transports, so
  "the authority admits it" is not mistaken for "a caller can send it".
* ``test_nul_is_refused`` shows, for every other column that takes caller
  text directly, where the NUL is stopped and with which code.

The schema is not a second line of defence: SQLite's ``length()`` and
``GLOB`` stop at the first NUL, so the identifier CHECKs pass a value with a
NUL suffix (``test_sqlite_identifier_checks_stop_at_nul``). Python
validation is the only thing keeping U+0000 out of those columns.

Every test that asks for ``catalogue`` runs on both backends unless it is
marked: seeding goes through a store connection, with the same rows the
authority and administration tests' raw-SQL fixtures write, and the services
are built here over ``catalogue.store``. On PostgreSQL the read-back of the
seven columns is ``cairn.octets(...)`` and the store's own decoding.
"""

import hashlib
import sqlite3
import sys
import threading
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import anyio
import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

_TESTS = Path(__file__).resolve().parents[1]
for _helpers in ("authority", "administration", "runtime", "transports/memory"):
    if str(_TESTS / _helpers) not in sys.path:
        sys.path.append(str(_TESTS / _helpers))

import test_bootstrap_cli as boot  # noqa: E402
import test_commands as adm  # noqa: E402
import test_retrieval as f  # noqa: E402
import test_verification as v  # noqa: E402
from memory_support import SCOPE, Api  # noqa: E402
from support import catalogue_rows, served  # noqa: E402
from support.catalogue_fixture import Catalogue  # noqa: E402

from cairn.administration.commands import (  # noqa: E402
    CairnAdministration,
    CreatePrincipal,
    RevokeCredential,
    RevokeGrant,
)
from cairn.authority import session_types as sessions  # noqa: E402
from cairn.authority.credentials import (  # noqa: E402
    DATA_OPERATIONS,
    GrantOperation,
    PrincipalKind,
    mint_token,
)
from cairn.authority.custody import FactDraft, SourceType  # noqa: E402
from cairn.authority.memory import CairnMemory, Disagree, Resolve  # noqa: E402
from cairn.authority.mutations import (  # noqa: E402
    AssertionIngested,
    CairnAuthority,
    ExternalEvidenceReference,
    IngestAssertion,
    InvalidateFacts,
    PromoteFacts,
)
from cairn.authority.proposal_types import (  # noqa: E402
    ProposeMemory,
    RejectProposal,
)
from cairn.authority.proposals import CairnProposals  # noqa: E402
from cairn.authority.sessions import CairnSessions  # noqa: E402
from cairn.bootstrap.procedures import BootstrapError  # noqa: E402
from cairn.catalogue.audit import (  # noqa: E402
    AuditValueError,
    Classification,
    Scope,
    ScopeSegment,
    TrustClass,
)
from cairn.catalogue.sqlite import CATALOGUE_FILENAME  # noqa: E402
from cairn.catalogue.store import CatalogueStore, StoreError  # noqa: E402
from cairn.catalogue.transactions import (  # noqa: E402
    CatalogueTransactions,
    Committed,
    FailureCode,
    MutationOutcome,
    Rejected,
)
from cairn.runtime.composition import build_application  # noqa: E402
from cairn.screening import SecretScreen  # noqa: E402

# Synthetic. NUL at the start, in the middle and at the end, so a store that
# truncates at the first NUL, or trims either end, cannot pass the read-back.
NUL_TEXT = "\x00synthetic\x00nul value\x00"


# The tests' own statements, which a PostgreSQL store accepts through the
# fixture's extended registry, besides the shared seeds' (``v.TEST_SHAPES``).
# Each read-back is registered in its SQLite form; ``octets()`` gives the
# same text on SQLite and ``cairn.octets(...)`` on PostgreSQL.
_READ_BACK = (
    ("facts", "body", " WHERE fact_id = ?"),
    ("facts", "body", ""),
    ("fact_invalidations", "reason", ""),
    ("memory_disagreements", "reason", ""),
    ("memory_resolutions", "reason", ""),
    ("memory_proposals", "reason", ""),
    ("memory_proposal_decisions", "reason", ""),
    ("memory_session_abandonments", "reason", ""),
)
TEST_SHAPES = (
    *v.TEST_SHAPES,
    *(
        text
        for table, column, where in _READ_BACK
        for text in (
            f"SELECT CAST({column} AS BLOB) FROM {table}{where}",
            f"SELECT {column} FROM {table}{where}",
        )
    ),
    "SELECT CAST(metadata AS BLOB) FROM assertions",
    "SELECT reason_code FROM audit_events WHERE outcome = 'deny'",
    "SELECT count(*) FROM evidence_records",
    "SELECT count(*) FROM assertions",
)
SITE = "tests/catalogue/test_utf8_text_columns.py"


# --- services, built on the test store --------------------------------------


def _transactions(store: CatalogueStore) -> CatalogueTransactions:
    return CatalogueTransactions(
        store,
        writer_gate=threading.Lock(),
        clock=lambda: f._NOW,
        uuid_factory=uuid4,
    )


def _authority(store: CatalogueStore) -> CairnAuthority:
    return CairnAuthority(
        store,
        _transactions(store),
        lambda: f._NOW,
        uuid4,
        True,
        SecretScreen(),
    )


def _memory(store: CatalogueStore) -> CairnMemory:
    return CairnMemory(
        store,
        _transactions(store),
        lambda: f._NOW,
        uuid4,
        SecretScreen(),
    )


def _proposals(store: CatalogueStore) -> CairnProposals:
    return CairnProposals(
        store,
        _transactions(store),
        lambda: f._NOW,
        SecretScreen(),
        _authority(store),
    )


def _sessions(store: CatalogueStore) -> CairnSessions:
    return CairnSessions(
        store,
        _transactions(store),
        lambda: f._NOW,
        uuid4,
        SecretScreen(),
        _authority(store),
    )


def _administration(store: CatalogueStore) -> CairnAdministration:
    return CairnAdministration(
        store,
        _transactions(store),
        lambda: adm._NOW,
        uuid4,
        adm._fixed_entropy(),
        SecretScreen(),
    )


# --- seeding, through a store ------------------------------------------------


def _create(catalogue: Catalogue) -> CatalogueStore:
    """The catalogue ``c`` with the realm ``acme``, and its store."""
    catalogue.extend(TEST_SHAPES, SITE)
    catalogue.create("c", f._INSTANCE_ID, f._NOW)
    store = catalogue.store("c")
    with store.write() as tx:
        v.seed_realm(tx, f._REALM)
        tx.commit()
    return store


def _grant(
    tx: Any,
    grant_id: UUID,
    principal_id: UUID,
    operations: frozenset[GrantOperation],
    *,
    segments: tuple[ScopeSegment, ...] = (f._JOB,),
    expires_at: str | None = f._FUTURE_TS,
    delegable: frozenset[GrantOperation] | None = None,
) -> None:
    v.insert_grant(
        tx,
        grant_id,
        principal_id,
        scope_segments=v._segments_json(
            [{"id": s.identifier, "kind": s.kind} for s in segments]
        ),
        operations=v._set_json([op.value for op in operations]),
        read_clearance=Classification.RESTRICTED.value,
        write_classifications=v._set_json([c.value for c in Classification]),
        delegable_operations=None
        if delegable is None
        else v._set_json([op.value for op in delegable]),
        expires_at=expires_at,
        created_at=f._TS,
        realm=f._REALM,
    )


def _agent(tx: Any, label: str) -> None:
    v.insert_principal(tx, f._AGENT_ID, PrincipalKind.WORKLOAD.value, label, f._TS)
    v.insert_credential(tx, f._AGENT_CREDENTIAL_ID, f._AGENT_ID, bytes(32), f._TS)


def _seed_agent(catalogue: Catalogue) -> CatalogueStore:
    """``test_retrieval``'s catalogue and agent: one live grant carrying all
    four data operations at ``job-1``."""
    store = _create(catalogue)
    with store.write() as tx:
        _agent(tx, "agent")
        _grant(tx, f._DATA_GRANT_ID, f._AGENT_ID, f._DATA_OPERATIONS)
        tx.commit()
    return store


def _seed_ingest_only(catalogue: Catalogue) -> CatalogueStore:
    """``test_ingest_composed_guard``'s: an ingest grant, and a retrieve
    grant that expires a minute after the clock."""
    store = _create(catalogue)
    with store.write() as tx:
        _agent(tx, "synthetic-agent")
        _grant(tx, f._DATA_GRANT_ID, f._AGENT_ID, frozenset({GrantOperation.INGEST}))
        _grant(
            tx,
            f._SECOND_GRANT_ID,
            f._AGENT_ID,
            frozenset({GrantOperation.RETRIEVE}),
            expires_at="2026-08-05T10:12:12.123456Z",
        )
        tx.commit()
    return store


def _seed_manager(catalogue: Catalogue) -> CatalogueStore:
    """``test_commands``'s manager: a live realm-root grant-manage grant."""
    store = _create(catalogue)
    with store.write() as tx:
        v.insert_principal(
            tx, adm._MANAGER_ID, PrincipalKind.HUMAN.value, "manager", f._TS
        )
        v.insert_credential(
            tx,
            adm._MANAGER_CREDENTIAL_ID,
            adm._MANAGER_ID,
            hashlib.sha256(b"fixture-secret").digest(),
            f._TS,
        )
        _grant(
            tx,
            adm._MANAGER_GRANT_ID,
            adm._MANAGER_ID,
            frozenset({GrantOperation.GRANT_MANAGE}),
            segments=(),
            expires_at=None,
            delegable=frozenset(DATA_OPERATIONS | {GrantOperation.AUDIT_READ}),
        )
        tx.commit()
    return store


# --- reading back ------------------------------------------------------------


def _stored_text(path: Path, sql: str) -> list[str]:
    connection = sqlite3.connect(path / CATALOGUE_FILENAME)
    try:
        return [str(row[0]) for row in connection.execute(sql).fetchall()]
    finally:
        connection.close()


def _assert_stored(
    store: CatalogueStore,
    table: str,
    column: str,
    where: str = "",
    parameters: tuple[object, ...] = (),
) -> None:
    """The column's UTF-8 octets, and its text, read through the store."""
    with store.read() as connection:
        octets = [
            bytes(row[0])
            for row in connection.execute(
                f"SELECT {connection.octets(column)} FROM {table}{where}", parameters
            ).fetchall()
        ]
        text = [
            str(row[0])
            for row in connection.execute(
                f"SELECT {column} FROM {table}{where}", parameters
            ).fetchall()
        ]
    assert octets == [NUL_TEXT.encode("utf-8")], (table, column, octets)
    assert text == [NUL_TEXT]


def _rows(store: CatalogueStore, sql: str) -> list[tuple[object, ...]]:
    with store.read() as connection:
        return [tuple(row) for row in connection.execute(sql).fetchall()]


# --- Table A: the columns a raw U+0000 reaches ------------------------------


def _ingest(
    store: CatalogueStore, *bodies: str, evidence: bool = False
) -> AssertionIngested:
    outcome = _authority(store).ingest(
        f._agent_actor(),
        IngestAssertion(
            f._SCOPE,
            Classification.INTERNAL,
            SourceType.AGENT_CLAIM,
            tuple(FactDraft(body, None, None) for body in bodies),
            requested_trust=TrustClass.VALIDATED if evidence else TrustClass.CANDIDATE,
            evidence_payload=b"synthetic evidence" if evidence else None,
        ),
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )
    assert isinstance(outcome, Committed), outcome
    return outcome.value


def _ingested(store: CatalogueStore, body: str) -> UUID:
    (fact_id,) = _ingest(store, body).fact_ids
    return fact_id


def _facts_body_by_ingest(catalogue: Catalogue) -> None:
    store = _seed_agent(catalogue)
    fact_id = _ingested(store, NUL_TEXT)
    _assert_stored(store, "facts", "body", " WHERE fact_id = ?", (str(fact_id),))


def _facts_body_by_promotion(catalogue: Catalogue) -> None:
    # The promoted fact copies the stored source body, through the same
    # _insert_fact bind; the source itself arrived through ingest.
    store = _seed_agent(catalogue)
    source = _ingested(store, NUL_TEXT)
    evidence = _ingest(store, "synthetic evidence fact", evidence=True).evidence_id
    assert evidence is not None
    outcome = _authority(store).promote(
        f._agent_actor(),
        PromoteFacts((source,), evidence, None, None, "synthetic promotion"),
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )
    assert isinstance(outcome, Committed), outcome
    ((_, promoted),) = outcome.value.promotions
    _assert_stored(store, "facts", "body", " WHERE fact_id = ?", (str(promoted),))


def _open_turn(
    catalogue: Catalogue,
) -> tuple[CatalogueStore, CairnSessions, UUID, UUID, UUID]:
    store = _seed_ingest_only(catalogue)
    service = _sessions(store)
    sid, tid, attempt = uuid4(), uuid4(), uuid4()
    opened = service.open(
        f._agent_actor(),
        sessions.OpenSession(f._SCOPE, sid, Classification.INTERNAL),
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )
    assert isinstance(opened, Committed), opened
    begun = service.begin(
        f._agent_actor(),
        sessions.BeginTurn(f._SCOPE, sid, tid, attempt),
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )
    assert isinstance(begun, Committed), begun
    return store, service, sid, tid, attempt


def _facts_body_by_session_commit(catalogue: Catalogue) -> None:
    # The observation travels inside the preparation payload (BLOB, canonical
    # JSON, so escaped there) and is decoded back to raw U+0000 for ingest.
    store, service, sid, tid, attempt = _open_turn(catalogue)
    prepared = service.prepare(
        f._agent_actor(),
        sessions.PrepareTurn(
            f._SCOPE,
            sid,
            tid,
            attempt,
            "synthetic response",
            (sessions.DurableObservation(NUL_TEXT),),
        ),
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )
    assert isinstance(prepared, Committed), prepared
    committed = service.commit(
        f._agent_actor(),
        sessions.CommitTurn(f._SCOPE, sid, tid),
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )
    assert isinstance(committed, Committed), committed
    _assert_stored(store, "facts", "body")


def _memory_session_abandonments_reason(catalogue: Catalogue) -> None:
    store, service, sid, tid, _ = _open_turn(catalogue)
    outcome = service.abandon(
        f._agent_actor(),
        sessions.AbandonTurn(f._SCOPE, sid, tid, NUL_TEXT),
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )
    assert isinstance(outcome, Committed), outcome
    _assert_stored(store, "memory_session_abandonments", "reason")


def _fact_invalidations_reason(catalogue: Catalogue) -> None:
    store = _seed_agent(catalogue)
    fact_id = _ingested(store, "synthetic fact")
    outcome = _authority(store).invalidate(
        f._agent_actor(),
        InvalidateFacts((fact_id,), NUL_TEXT, None),
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )
    assert isinstance(outcome, Committed), outcome
    _assert_stored(store, "fact_invalidations", "reason")


def _disagree(
    catalogue: Catalogue, reason: str
) -> tuple[CatalogueStore, UUID, UUID, UUID]:
    store = _seed_agent(catalogue)
    both = _ingest(store, "synthetic left", "synthetic right", evidence=True)
    left, right = both.fact_ids
    assert both.evidence_id is not None
    outcome = _memory(store).disagree(
        f._agent_actor(),
        Disagree(f._SCOPE, left, right, Classification.INTERNAL, reason),
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )
    assert isinstance(outcome, Committed), outcome
    return store, outcome.value.relationship_id, both.evidence_id, left


def _memory_disagreements_reason(catalogue: Catalogue) -> None:
    store, *_ = _disagree(catalogue, NUL_TEXT)
    _assert_stored(store, "memory_disagreements", "reason")


def _memory_resolutions_reason(catalogue: Catalogue) -> None:
    store, relationship, evidence, left = _disagree(catalogue, "synthetic disagreement")
    outcome = _memory(store).resolve(
        f._agent_actor(),
        Resolve(f._SCOPE, relationship, evidence, left, NUL_TEXT),
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )
    assert isinstance(outcome, Committed), outcome
    _assert_stored(store, "memory_resolutions", "reason")


def _seed_proposal(
    catalogue: Catalogue, reason: str
) -> tuple[CatalogueStore, CairnProposals, ProposeMemory]:
    # A candidate source fact at a child scope, proposed for its parent. The
    # proposal tests seed the source fact as raw rows; here it arrives through
    # ingest, by the agent of Table A, whose grant carries all four data
    # operations at that scope; a second grant at the realm root lets the
    # same agent decide the proposal, as the promoter does there.
    store = _seed_agent(catalogue)
    with store.write() as tx:
        _grant(
            tx,
            f._SECOND_GRANT_ID,
            f._AGENT_ID,
            frozenset({GrantOperation.PROMOTE, GrantOperation.RETRIEVE}),
            segments=(),
        )
        tx.commit()
    source = _ingested(store, "synthetic proposal source")
    service = _proposals(store)
    command = ProposeMemory(
        f._SCOPE,
        uuid4(),
        source,
        Scope(f._REALM, ()),
        reason,
    )
    outcome = service.propose(
        f._agent_actor(),
        command,
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )
    assert isinstance(outcome, Committed), outcome
    return store, service, command


def _memory_proposals_reason(catalogue: Catalogue) -> None:
    store, _, _ = _seed_proposal(catalogue, NUL_TEXT)
    _assert_stored(store, "memory_proposals", "reason")


def _memory_proposal_decisions_reason(catalogue: Catalogue) -> None:
    store, service, proposed = _seed_proposal(catalogue, "synthetic proposal")
    outcome = service.reject(
        f._agent_actor(),
        RejectProposal(proposed.scope, proposed.proposal_id, NUL_TEXT),
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )
    assert isinstance(outcome, Committed), outcome
    _assert_stored(store, "memory_proposal_decisions", "reason")


@pytest.mark.parametrize(
    "write",
    [
        pytest.param(_facts_body_by_ingest, id="facts.body-ingest"),
        pytest.param(_facts_body_by_promotion, id="facts.body-promote"),
        pytest.param(_facts_body_by_session_commit, id="facts.body-session-commit"),
        pytest.param(_fact_invalidations_reason, id="fact_invalidations.reason"),
        pytest.param(_memory_disagreements_reason, id="memory_disagreements.reason"),
        pytest.param(_memory_resolutions_reason, id="memory_resolutions.reason"),
        pytest.param(_memory_proposals_reason, id="memory_proposals.reason"),
        pytest.param(
            _memory_proposal_decisions_reason, id="memory_proposal_decisions.reason"
        ),
        pytest.param(
            _memory_session_abandonments_reason,
            id="memory_session_abandonments.reason",
        ),
    ],
)
def test_nul_reaches_column(
    catalogue: Catalogue, write: Callable[[Catalogue], None]
) -> None:
    write(catalogue)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_nul_reaches_column_over_transport(
    catalogue: Catalogue, transport: str
) -> None:
    """The remembered fact carries an evidence payload, which the
    resolution then cites, so the server is composed with the Attic: on the
    fixture's catalogue (``support.served``), SQLite's file beside it or,
    with ``store:``, PostgresAttic in its database. The calls are the
    test's (``served.driving``); on PostgreSQL nothing is opened under the
    data path meanwhile (``served.nothing_opened_under``). httpx sends U+0000 as the JSON escape
    \\u0000, the only way JSON can carry it; the transport decodes it to a
    raw NUL and nothing refuses it."""
    store = _create(catalogue)
    credential_id = uuid4()
    minted = mint_token(credential_id, lambda count: bytes(range(count)))
    with store.write() as tx:
        v.insert_principal(
            tx, f._AGENT_ID, PrincipalKind.WORKLOAD.value, "agent", f._TS
        )
        v.insert_credential(tx, credential_id, f._AGENT_ID, minted.verifier, f._TS)
        _grant(tx, f._DATA_GRANT_ID, f._AGENT_ID, f._DATA_OPERATIONS, segments=())
        tx.commit()
    config = served.configured(catalogue, "c", f._INSTANCE_ID, attic=True)
    application, handle = served.composed(
        catalogue, "c", lambda: build_application(config, clock=lambda: f._NOW)
    )
    await anyio.to_thread.run_sync(catalogue.hand_over, "c")
    guarded = (
        served.nothing_opened_under(config.paths.data)
        if catalogue.backend == "postgres"
        else nullcontext()
    )
    try:
        with guarded:
            async with (
                LifespanManager(application),
                AsyncClient(
                    transport=ASGITransport(app=application),
                    base_url="http://127.0.0.1",
                ) as http,
            ):
                with served.driving(handle):
                    left_id, disagreement_id = await _disagree_and_resolve(
                        Api(http, minted.text, transport)
                    )
    finally:
        await anyio.to_thread.run_sync(catalogue.hand_over, "c")
    assert handle is None or handle.driven > 0
    store = catalogue.store("c")
    _assert_stored(store, "facts", "body", " WHERE fact_id = ?", (left_id,))
    _assert_stored(store, "memory_disagreements", "reason")
    _assert_stored(store, "memory_resolutions", "reason")
    assert disagreement_id


async def _disagree_and_resolve(api: Api) -> tuple[str, str]:
    """Remember, disagree and resolve, each carrying ``NUL_TEXT``; the left
    fact's and the disagreement's identities."""
    left = await api.remember(NUL_TEXT, evidence_payload="synthetic evidence")
    assert left["outcome"] == "committed", left
    right = await api.remember("synthetic right")
    assert right["outcome"] == "committed", right
    left_id = left["result"]["fact_ids"][0]
    disagreement = await api.call(
        "disagree",
        {
            "scope": SCOPE,
            "left_fact_id": left_id,
            "right_fact_id": right["result"]["fact_ids"][0],
            "classification": "internal",
            "reason": NUL_TEXT,
        },
        key=str(uuid4()),
    )
    assert disagreement["outcome"] == "committed", disagreement
    relationship = disagreement["result"]["relationship_id"]
    resolved = await api.call(
        "resolve",
        {
            "scope": SCOPE,
            "disagreement_id": relationship,
            "evidence_id": left["result"]["evidence_id"],
            "selected_fact_id": left_id,
            "reason": NUL_TEXT,
        },
        key=str(uuid4()),
    )
    assert resolved["outcome"] == "committed", resolved
    return str(left_id), str(relationship)


# --- Table B: caller-text columns it cannot reach ---------------------------


def _audit_reason(store: CatalogueStore) -> str:
    """The reason code of the one denial the refusal audited."""
    rows = _rows(store, "SELECT reason_code FROM audit_events WHERE outcome = 'deny'")
    assert len(rows) == 1, rows
    return str(rows[0][0])


def _scope_realm(catalogue: Catalogue) -> object:
    # Every realm_id column and audit chain_identity: each command carries a
    # Scope, and the transports build one before calling the authority.
    with pytest.raises(AuditValueError) as refused:
        Scope("acme\x00", ())
    return refused.value.code


def _scope_segment_kind(catalogue: Catalogue) -> object:
    with pytest.raises(AuditValueError) as refused:
        ScopeSegment(kind="job\x00", identifier="job-1")
    return refused.value.code


def _scope_segment_id(catalogue: Catalogue) -> object:
    with pytest.raises(AuditValueError) as refused:
        ScopeSegment(kind="job", identifier="job-1\x00")
    return refused.value.code


def _bootstrap(catalogue: Catalogue, realm_id: str, label: str) -> None:
    # Through support.served, which runs the procedure on the fixture's
    # catalogue by its configuration: a store: block on PostgreSQL.
    catalogue.create("boot", boot.INSTANCE_ID, boot.NOW)
    try:
        served.bootstrap(
            catalogue,
            "boot",
            boot.INSTANCE_ID,
            realm_id=realm_id,
            label=label,
            clock=lambda: boot.NOW,
            uuid_factory=boot._uuid_seq(0x10000000),
            entropy=boot._fixed_entropy(),
        )
    finally:
        assert catalogue_rows.rows(
            catalogue.path("boot"), "SELECT count(*) FROM realms"
        ) == [(0,)]


def _bootstrap_realm_id(catalogue: Catalogue) -> object:
    # bootstrap_realm does not validate realm_id itself. On SQLite the
    # genesis audit draft's Scope does, after the realms INSERT, and the
    # rollback undoes it. PostgreSQL cannot hold U+0000 in text at all: the
    # INSERT itself is refused by the database (22021), before the draft is
    # built, so what is proved there is the database's refusal.
    if catalogue.backend == "postgres":
        with pytest.raises(StoreError) as unstorable:
            _bootstrap(catalogue, "acme\x00", "operator")
        return str(unstorable.value)
    with pytest.raises(AuditValueError) as refused:
        _bootstrap(catalogue, "acme\x00", "operator")
    return refused.value.code


def _bootstrap_label(catalogue: Catalogue) -> object:
    with pytest.raises(BootstrapError) as refused:
        _bootstrap(catalogue, "acme", "operator\x00")
    return refused.value.code


def _admin(
    catalogue: Catalogue,
    call: Callable[[CairnAdministration], MutationOutcome[object]],
) -> object:
    store = _seed_manager(catalogue)
    outcome = call(_administration(store))
    assert isinstance(outcome, Rejected), outcome
    assert outcome.failure.code is FailureCode.INVALID_REQUEST
    return _audit_reason(store)


def _admin_realm_id(catalogue: Catalogue) -> object:
    return _admin(
        catalogue,
        lambda a: a.create_principal(
            adm._manager_actor(),
            CreatePrincipal("acme\x00", PrincipalKind.HUMAN, "operator"),
            idempotency_key=uuid4(),
            correlation_id=f._CORRELATION_ID,
        ),
    )


def _admin_label(catalogue: Catalogue) -> object:
    return _admin(
        catalogue,
        lambda a: a.create_principal(
            adm._manager_actor(),
            CreatePrincipal("acme", PrincipalKind.HUMAN, "operator\x00"),
            idempotency_key=uuid4(),
            correlation_id=f._CORRELATION_ID,
        ),
    )


def _credential_reason_code(catalogue: Catalogue) -> object:
    return _admin(
        catalogue,
        lambda a: a.revoke_credential(
            adm._manager_actor(),
            RevokeCredential("acme", adm._MANAGER_CREDENTIAL_ID, "compromised\x00"),
            idempotency_key=uuid4(),
            correlation_id=f._CORRELATION_ID,
        ),
    )


def _grant_reason_code(catalogue: Catalogue) -> object:
    return _admin(
        catalogue,
        lambda a: a.revoke_grant(
            adm._manager_actor(),
            RevokeGrant("acme", adm._MANAGER_GRANT_ID, "superseded\x00"),
            idempotency_key=uuid4(),
            correlation_id=f._CORRELATION_ID,
        ),
    )


def _external_uri(catalogue: Catalogue) -> object:
    store = _seed_agent(catalogue)
    source = _ingested(store, "synthetic fact")
    outcome = _authority(store).promote(
        f._agent_actor(),
        PromoteFacts(
            (source,),
            ExternalEvidenceReference("https://example.test/a\x00b", bytes(32)),
            None,
            None,
            "synthetic promotion",
        ),
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )
    assert isinstance(outcome, Rejected), outcome
    assert outcome.failure.code is FailureCode.INVALID_REQUEST
    assert _rows(store, "SELECT count(*) FROM evidence_records") == [(0,)]
    return _audit_reason(store)


def _ingest_metadata(
    store: CatalogueStore, metadata: str
) -> MutationOutcome[AssertionIngested]:
    return _authority(store).ingest(
        f._agent_actor(),
        IngestAssertion(
            f._SCOPE,
            Classification.INTERNAL,
            SourceType.AGENT_CLAIM,
            (FactDraft("synthetic fact", None, None),),
            metadata=metadata,
        ),
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )


def _assertion_metadata(catalogue: Catalogue) -> object:
    store = _seed_ingest_only(catalogue)
    outcome = _ingest_metadata(store, '{"note":"a\x00b"}')
    assert isinstance(outcome, Rejected), outcome
    assert outcome.failure.code is FailureCode.INVALID_REQUEST
    assert _rows(store, "SELECT count(*) FROM assertions") == [(0,)]
    return _audit_reason(store)


@pytest.mark.parametrize(
    ("refuse", "code"),
    [
        pytest.param(_scope_realm, "invalid_realm", id="realm_id-scope"),
        pytest.param(_admin_realm_id, "invalid_realm_id", id="realm_id-admin"),
        pytest.param(
            _scope_segment_kind,
            "invalid_scope_segment_kind",
            id="audit_scope_index.segment_kind",
        ),
        pytest.param(
            _scope_segment_id,
            "invalid_scope_segment_id",
            id="audit_scope_index.segment_id",
        ),
        pytest.param(_admin_label, "invalid_label", id="principals.label-admin"),
        pytest.param(
            _credential_reason_code,
            "invalid_reason_code",
            id="credential_revocations.reason_code",
        ),
        pytest.param(
            _grant_reason_code,
            "invalid_reason_code",
            id="grant_revocations.reason_code",
        ),
        pytest.param(_external_uri, "invalid_uri", id="evidence_records.external_uri"),
        pytest.param(_assertion_metadata, "invalid_metadata", id="assertions.metadata"),
    ],
)
def test_nul_is_refused(
    catalogue: Catalogue, refuse: Callable[[Catalogue], object], code: str
) -> None:
    assert refuse(catalogue) == code


@pytest.mark.parametrize(
    ("refuse", "code"),
    [
        pytest.param(
            _bootstrap_realm_id,
            {"sqlite": "invalid_realm", "postgres": "22021 store_statement_failed"},
            id="realms.realm_id-boot",
        ),
        pytest.param(
            _bootstrap_label,
            {"sqlite": "invalid_label", "postgres": "invalid_label"},
            id="principals.label-boot",
        ),
    ],
)
def test_nul_is_refused_by_bootstrap(
    catalogue: Catalogue,
    refuse: Callable[[Catalogue], object],
    code: dict[str, str],
) -> None:
    assert refuse(catalogue) == code[catalogue.backend]


def test_escaped_nul_in_metadata_is_stored_as_the_escape(
    catalogue: Catalogue,
) -> None:
    # Canonical JSON keeps U+0000 as the six characters \u0000: the column
    # class "canonical JSON" is what keeps a raw NUL out of assertions.metadata.
    escaped = '{"note":"a\\u0000b"}'
    store = _seed_ingest_only(catalogue)
    assert isinstance(_ingest_metadata(store, escaped), Committed)
    with store.read() as connection:
        stored = [
            bytes(row[0])
            for row in connection.execute(
                f"SELECT {connection.octets('metadata')} FROM assertions"
            ).fetchall()
        ]
    assert stored == [escaped.encode("utf-8")]


@pytest.mark.sqlite_only
def test_sqlite_identifier_checks_stop_at_nul(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    # SQLite's own length() and GLOB: a test of the engine. The catalogue
    # fixture is asked for only so that the marker keeps the SQLite case.
    # Not a public path: evidence that the schema is no backstop. length()
    # and GLOB read up to the first NUL, so ck_principals_label passes a
    # label whose visible prefix is lawful and whose tail is not.
    f._seed_catalogue(tmp_path)
    smuggled = "agent\x00NOT A LABEL"
    f._insert_principal(tmp_path, uuid4(), label=smuggled)
    assert _stored_text(tmp_path, "SELECT label FROM principals") == [smuggled]
