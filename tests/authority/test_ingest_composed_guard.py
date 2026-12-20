"""Real custody transactions for the internal preparation/commit seams."""

import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
import test_retrieval as fixture
from support import catalogue_rows
from support.catalogue_fixture import Catalogue
from support.store import catalogue_store

from cairn.administration.commands import CairnAdministration, RevokeCredential
from cairn.authority import mutations
from cairn.authority.credentials import (
    AuthenticatedActor,
    AuthenticationDenied,
    CredentialAuthenticator,
    GrantOperation,
    mint_token,
)
from cairn.authority.custody import CustodyValueError, FactDraft, SourceType
from cairn.authority.gate import Actor, instance_denial_draft, instance_id
from cairn.authority.grants import find_authorising_grant
from cairn.catalogue.audit import ActionKind, Classification
from cairn.catalogue.transactions import (
    CatalogueTransactions,
    Committed,
    FailureCode,
    MutationRejection,
    Rejected,
    Replayed,
    RetryClass,
    StableFailure,
    _GuardedTransaction,
)
from cairn.screening import SecretScreen


def _seed(path: Path, *, catalogue: Catalogue | None = None) -> None:
    fixture._seed_catalogue(path, catalogue=catalogue)
    fixture._insert_principal(path, fixture._AGENT_ID, label="synthetic-agent")
    fixture._insert_credential(path, fixture._AGENT_CREDENTIAL_ID, fixture._AGENT_ID)
    fixture._insert_grant(path, operations=frozenset({GrantOperation.INGEST}))
    fixture._insert_grant(
        path,
        grant_id=fixture._SECOND_GRANT_ID,
        operations=frozenset({GrantOperation.RETRIEVE}),
        expires_at="2026-08-05T10:12:12.123456Z",
    )


def _command() -> mutations.IngestAssertion:
    return mutations.IngestAssertion(
        fixture._SCOPE,
        Classification.INTERNAL,
        SourceType.AGENT_CLAIM,
        (FactDraft("synthetic durable observation", None, None),),
    )


def _inventory(path: Path) -> tuple[int, ...]:
    return tuple(
        len(fixture._rows(path, f"SELECT * FROM {table}"))
        for table in (
            "assertions",
            "facts",
            "evidence_records",
            "evidence_outbox",
            "projection_outbox",
            "idempotency_records",
        )
    )


# The revocation, the test's own statement. Seeded before a test's call it
# is a fixture row; as the competing write of a writer-window race it is
# sent through the catalogue's store, registered for it (Catalogue.extend,
# before the test's first store is built).
_REVOKE = "INSERT INTO grant_revocations VALUES (?, ?, ?, ?)"
_SITE = "tests/authority/test_ingest_composed_guard.py"


def _revocation(grant: UUID) -> tuple[str, ...]:
    return (str(grant), fixture._TS, str(fixture._AGENT_ID), "synthetic_revocation")


def _revoke(path: Path, grant: UUID) -> None:
    with catalogue_rows.write(path) as connection:
        connection.execute(_REVOKE, _revocation(grant))


def _revoking(
    catalogue: Catalogue, path: Path, grant: UUID, fires: list[int]
) -> Callable[[], None]:
    """A writer revoking ``grant`` through the store; each firing appends
    what it cost in admissions of the fixture's stores (one write
    transaction on PostgreSQL, where every admission is counted)."""

    def revoke() -> None:
        before = catalogue.admissions
        with catalogue_store(path).write() as connection:
            connection.execute(_REVOKE, _revocation(grant))
            connection.commit()
        fires.append(catalogue.admissions - before)

    return revoke


def _one_write(catalogue: Catalogue) -> list[int]:
    return [(1)]


def _retrieve_guard(
    now: Callable[[], datetime],
) -> Callable[[_GuardedTransaction], None]:
    def guard(transaction: _GuardedTransaction) -> None:
        grants = mutations._sorted_grants(
            transaction.query, fixture._AGENT_ID, fixture._SCOPE.realm
        )
        grant = find_authorising_grant(
            grants,
            realm_id=fixture._SCOPE.realm,
            segments=fixture._SCOPE.segments,
            operation=GrantOperation.RETRIEVE,
            at=now(),
        )
        if grant is None:
            raise MutationRejection(
                StableFailure(
                    FailureCode.AUTHORISATION_DENIED,
                    "The requested operation is not authorised.",
                    fixture._CORRELATION_ID,
                    RetryClass.NEVER,
                ),
                instance_denial_draft(
                    instance_id(transaction.query),
                    fixture._agent_actor(),
                    "ingest",
                    "session_authorisation_denied",
                    fixture._CORRELATION_ID,
                    action_kind=ActionKind.DATA,
                ),
            )

    return guard


def _authority(
    path: Path,
    clock: Callable[[], datetime],
    before_guard: Callable[[], None] = lambda: None,
) -> mutations.CairnAuthority:
    class BoundaryTransactions(CatalogueTransactions):
        # This is immediately before the real writer gate, after ingest's outer
        # authorisation. All transaction handling and custody remain production code.
        def mutate_idempotent(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            before_guard()
            return super().mutate_idempotent(*args, **kwargs)

    transactions = BoundaryTransactions(
        catalogue_store(path),
        writer_gate=threading.Lock(),
        clock=clock,
        uuid_factory=uuid4,
    )
    return mutations.CairnAuthority(
        catalogue_store(path), transactions, clock, uuid4, True, SecretScreen()
    )


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("change", ["revoke", "expire"])
def test_retrieve_loss_before_writer_guard_denies_without_custody(
    catalogue: Catalogue,
    tmp_path: Path,
    replay: bool,
    change: str,
) -> None:
    catalogue.extend([_REVOKE], _SITE)
    _seed(tmp_path)
    now = [fixture._NOW]

    def clock() -> datetime:
        return now[0]

    key = uuid4()
    if replay:
        first = _authority(tmp_path, clock).ingest(
            fixture._agent_actor(),
            _command(),
            idempotency_key=key,
            correlation_id=fixture._CORRELATION_ID,
            commit_guard=_retrieve_guard(clock),
        )
        assert isinstance(first, Committed)
    before = _inventory(tmp_path)
    fires: list[int] = []
    revoke = _revoking(catalogue, tmp_path, fixture._SECOND_GRANT_ID, fires)

    def change_authority() -> None:
        if change == "revoke":
            revoke()
        else:
            now[0] += timedelta(minutes=2)

    outcome = _authority(tmp_path, clock, change_authority).ingest(
        fixture._agent_actor(),
        _command(),
        idempotency_key=key,
        correlation_id=fixture._CORRELATION_ID,
        commit_guard=_retrieve_guard(clock),
    )
    assert fires == (_one_write(catalogue) if change == "revoke" else [])
    assert isinstance(outcome, Rejected)
    assert outcome.failure.code == FailureCode.AUTHORISATION_DENIED
    assert _inventory(tmp_path) == before
    assert fixture._rows(
        tmp_path, "SELECT reason_code FROM audit_events WHERE outcome = 'deny'"
    ) == [
        ("session_authorisation_denied",),
    ]


def test_valid_guard_allows_fresh_and_replay_with_real_fact_identity(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    service = _authority(tmp_path, lambda: fixture._NOW)
    key = uuid4()
    outcomes = [
        service.ingest(
            fixture._agent_actor(),
            _command(),
            idempotency_key=key,
            correlation_id=fixture._CORRELATION_ID,
            commit_guard=_retrieve_guard(lambda: fixture._NOW),
        )
        for _ in range(2)
    ]
    first, replay = outcomes
    assert isinstance(first, Committed)
    assert isinstance(replay, Replayed)
    assert first.value == replay.value
    assert fixture._rows(tmp_path, "SELECT fact_id FROM facts") == [
        (str(first.value.fact_ids[0]),)
    ]


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("change", ["revoke", "expire"])
def test_hook_cannot_replace_fresh_normal_ingest_authorisation(
    catalogue: Catalogue,
    tmp_path: Path,
    replay: bool,
    change: str,
) -> None:
    catalogue.extend([_REVOKE], _SITE)
    _seed(tmp_path)
    now = [fixture._NOW]
    key = uuid4()
    if replay:
        assert isinstance(
            _authority(tmp_path, lambda: now[0]).ingest(
                fixture._agent_actor(),
                _command(),
                idempotency_key=key,
                correlation_id=fixture._CORRELATION_ID,
            ),
            Committed,
        )
    before = _inventory(tmp_path)
    fires: list[int] = []
    revoke = _revoking(catalogue, tmp_path, fixture._DATA_GRANT_ID, fires)

    def change_authority() -> None:
        if change == "revoke":
            revoke()
        else:
            now[0] += timedelta(days=365)

    def must_not_run(transaction: _GuardedTransaction) -> None:
        pytest.fail("normal ingest authority must precede the extra guard")

    outcome = _authority(tmp_path, lambda: now[0], change_authority).ingest(
        fixture._agent_actor(),
        _command(),
        idempotency_key=key,
        correlation_id=fixture._CORRELATION_ID,
        commit_guard=must_not_run,
    )
    assert fires == (_one_write(catalogue) if change == "revoke" else [])
    assert isinstance(outcome, Rejected)
    assert outcome.failure.code == FailureCode.AUTHORISATION_DENIED
    assert _inventory(tmp_path) == before


# The agent's grant in the other realm, revoked by the race below.
_OTHER_REALM_GRANT_ID = UUID("eeeeeeee-3333-4eee-8eee-eeeeeeeeeeee")
# How long the competing revocation holds the writer gate: well inside the
# store's lock timeout (5 s), so the write waits for it and is not refused.
_HOLD_S = 0.3


def test_another_realms_grant_revocation_neither_denies_a_write_nor_holds_it_past_the_gate(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """A revocation of the agent's *grant* in another realm races its ingest.
    The design's race of slice 4 is a credential's (the test after this
    one); this one holds what the gate alone does for grants.

    What the product guarantees: the ingest's re-authorisation inside its
    own transaction reads the grants of the command's realm only
    (``mutations._revalidate``), so a grant of another realm revoked
    meanwhile, the same principal's included, does not change its outcome;
    and every write of the instance passes the one writer gate.
    write lock, PostgreSQL's gate row), so the write is admitted once the
    revocation's transaction has ended, and is then neither refused nor
    held any longer: there is no lock per realm.

    The race is forced at the boundary just before the write's admission:
    the hook starts the revocation, through the catalogue's store, in a
    thread of its own and returns once that transaction holds the gate;
    the revocation then holds it for ``_HOLD_S`` and commits. What each
    transaction sees is read from inside it: the revocation's sees no fact
    of the write, and the write's guard, run inside its transaction after
    its re-authorisation, reads the revocation, committed."""
    catalogue.extend([_REVOKE, _REVOKED, _FACTS], _SITE)
    _seed(tmp_path)
    fixture._add_realm(tmp_path, fixture._OTHER_REALM)
    fixture._insert_grant(
        tmp_path,
        grant_id=_OTHER_REALM_GRANT_ID,
        realm_id=fixture._OTHER_REALM,
        operations=frozenset({GrantOperation.INGEST}),
    )
    # Built once here, before a second thread asks for it.
    catalogue_store(tmp_path)
    holding = threading.Event()
    # Every observation is kept: a guard or a revocation that ran twice
    # shows as two entries, not as the later one.
    facts_inside_the_revocation: list[object] = []
    revoked_inside_the_write: list[object] = []
    fires: list[int] = []

    def revoke_and_hold() -> None:
        before = catalogue.admissions
        with catalogue_store(tmp_path).write() as connection:
            connection.execute(_REVOKE, _revocation(_OTHER_REALM_GRANT_ID))
            # Counted once this transaction holds the gate, before the
            # write, which waits behind it, can have been admitted.
            fires.append(catalogue.admissions - before)
            (facts,) = connection.execute(_FACTS).fetchall()
            facts_inside_the_revocation.append(facts[0])
            holding.set()
            time.sleep(_HOLD_S)
            connection.commit()

    def written(transaction: _GuardedTransaction) -> None:
        revoked_inside_the_write.append(
            transaction.query(_REVOKED, (str(_OTHER_REALM_GRANT_ID),))
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        racing: list[Future[None]] = []

        def at_the_gate() -> None:
            racing.append(pool.submit(revoke_and_hold))
            assert holding.wait(timeout=10)

        outcome = _authority(tmp_path, lambda: fixture._NOW, at_the_gate).ingest(
            fixture._agent_actor(),
            _command(),
            idempotency_key=uuid4(),
            correlation_id=fixture._CORRELATION_ID,
            commit_guard=written,
        )
        for race in racing:
            race.result(timeout=10)
    assert len(racing) == 1 and fires == _one_write(catalogue)
    assert facts_inside_the_revocation == [0]
    assert revoked_inside_the_write == [((str(_OTHER_REALM_GRANT_ID),),)]
    assert isinstance(outcome, Committed)
    assert fixture._rows(tmp_path, "SELECT fact_id FROM facts") == [
        (str(outcome.value.fact_ids[0]),)
    ]
    assert fixture._rows(tmp_path, "SELECT grant_id FROM grant_revocations") == [
        (str(_OTHER_REALM_GRANT_ID),)
    ]
    assert fixture._rows(
        tmp_path,
        "SELECT chain_identity, action_code, outcome FROM audit_events "
        "WHERE chain_kind = 'realm' ORDER BY sequence",
    ) == [(fixture._REALM, "ingest", "allow")]


# A credential of the agent's with a real token, revoked by an administrator
# of the other realm; the administrator and its root grant there.
_TOKEN_CREDENTIAL_ID = UUID("aaaaaaaa-cccc-4aaa-8aaa-aaaaaaaaaaaa")
_TOKEN = mint_token(_TOKEN_CREDENTIAL_ID, lambda size: bytes(range(size)))
_MANAGER_ID = UUID("cccccccc-1111-4ccc-8ccc-cccccccccccc")
_MANAGER_CREDENTIAL_ID = UUID("cccccccc-2222-4ccc-8ccc-cccccccccccc")
# What each transaction is asked from inside, through the store: the test's
# own statements, registered with the revocation (Catalogue.extend).
_REVOCATIONS = "SELECT count(*) FROM credential_revocations"
_FACTS = "SELECT count(*) FROM facts"
_REVOKED = "SELECT grant_id FROM grant_revocations WHERE grant_id = ?"


class _ObservedTransactions(CatalogueTransactions):
    """The administrator's transactions: ``arrive`` runs at the boundary
    before the writer's admission, ``inside`` first thing inside the
    mutation's own transaction, then the command's own mutation."""

    def __init__(
        self,
        *args: Any,
        arrive: Callable[[], None],
        inside: Callable[[_GuardedTransaction], None],
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._arrive = arrive
        self._inside = inside

    def mutate_idempotent(self, *args: Any, **kwargs: Any) -> Any:
        mutation = kwargs["mutation"]

        def observed(transaction: Any) -> Any:
            self._inside(transaction)
            return mutation(transaction)

        kwargs["mutation"] = observed
        self._arrive()
        return super().mutate_idempotent(*args, **kwargs)


@pytest.mark.parametrize("order", ["revocation_first", "write_first"])
def test_a_credential_revoked_in_another_realm_stops_only_the_next_authentication(
    catalogue: Catalogue,
    tmp_path: Path,
    order: str,
) -> None:
    """An administrator of the other realm revokes the very credential that
    authenticated an ingest in flight here (design, "Ownership and the
    write gate": "a credential revocation racing a use of the same
    credential in another realm").

    What the product does: the credential's revocation is read at
    authentication only (``CredentialAuthenticator.authenticate``, in a
    read transaction of its own, ``authority/credentials.py:154-160``).
    Inside the writer's transaction the ingest re-reads its realm's grants
    (``mutations._revalidate``) and nothing of the credential: no writer
    reads ``credential_revocations`` but ``revoke_credential``'s own
    (``administration/commands.py:648``). The one writer gate serialises
    the two transactions and does nothing more for this race.

    * ``revocation_first``: the revocation commits after the ingest was
      authenticated and before its writer is admitted; the writer's own
      transaction can see the revocation, and the ingest still commits.
      This is a gap of the product, on both backends: a request
      authenticated before a revocation commits writes after it.
    * ``write_first``: the revocation, started inside the writer's
      transaction, is admitted only once the ingest has committed, and its
      own transaction sees the ingest's fact.

    In both orders the next authentication is refused. The revocation is
    the real administration command, which writes through the store; it
    is forced at the ingest's boundary before admission, or inside its
    transaction, and each test counts its firing."""
    catalogue.extend([_REVOKE, _REVOCATIONS, _FACTS], _SITE)
    _seed(tmp_path)
    fixture._add_realm(tmp_path, fixture._OTHER_REALM)
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute(
            "INSERT INTO credentials "
            "(credential_id, principal_id, verifier, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, NULL)",
            (
                str(_TOKEN_CREDENTIAL_ID),
                str(fixture._AGENT_ID),
                _TOKEN.verifier,
                fixture._TS,
            ),
        )
    # A live grant there, so that the agent is a principal of both realms
    # and the other realm's administrator may revoke its credential.
    fixture._insert_grant(
        tmp_path,
        grant_id=_OTHER_REALM_GRANT_ID,
        realm_id=fixture._OTHER_REALM,
        operations=frozenset({GrantOperation.RETRIEVE}),
    )
    fixture._insert_principal(tmp_path, _MANAGER_ID, label="synthetic-manager")
    fixture._insert_credential(tmp_path, _MANAGER_CREDENTIAL_ID, _MANAGER_ID)
    with catalogue_rows.write(tmp_path) as connection:
        # A realm-root grant-manage grant there, delegating the data
        # operations, as an administrator's is.
        connection.execute(
            "INSERT INTO grants (grant_id, principal_id, realm_id, scope_segments, "
            "operations, read_clearance, write_classifications, "
            "delegable_operations, issued_by, expires_at, created_at) "
            "VALUES (?, ?, ?, '[]', '[\"grant-manage\"]', 'restricted', "
            '\'["internal","public","restricted"]\', '
            '\'["ingest","invalidate","promote","retrieve"]\', '
            "NULL, ?, ?)",
            (
                str(uuid4()),
                str(_MANAGER_ID),
                fixture._OTHER_REALM,
                fixture._FUTURE_TS,
                fixture._TS,
            ),
        )
    # Built once here, before a second thread asks for it.
    catalogue_store(tmp_path)
    authenticator = CredentialAuthenticator(
        catalogue_store(tmp_path), lambda: fixture._NOW
    )
    authenticated = authenticator.authenticate(_TOKEN.text)
    assert isinstance(authenticated, AuthenticatedActor)
    actor = Actor(authenticated.principal_id, authenticated.credential_id)

    arrived = threading.Event()
    # Every observation is kept, so a transaction that ran twice shows.
    seen: dict[str, list[object]] = {
        "revocations, inside the write": [],
        "facts, inside the revocation": [],
    }
    fires: list[int] = []

    def revocation_sees(transaction: _GuardedTransaction) -> None:
        seen["facts, inside the revocation"].append(transaction.query(_FACTS)[0][0])

    administration = CairnAdministration(
        catalogue_store(tmp_path),
        _ObservedTransactions(
            catalogue_store(tmp_path),
            writer_gate=threading.Lock(),
            clock=lambda: fixture._NOW,
            uuid_factory=uuid4,
            arrive=arrived.set,
            inside=revocation_sees,
        ),
        clock=lambda: fixture._NOW,
        uuid_factory=uuid4,
        entropy=lambda size: bytes(size),
        screen=SecretScreen(),
    )

    def revoke() -> Any:
        before = catalogue.admissions
        outcome = administration.revoke_credential(
            Actor(_MANAGER_ID, _MANAGER_CREDENTIAL_ID),
            RevokeCredential(
                realm_id=fixture._OTHER_REALM,
                credential_id=_TOKEN_CREDENTIAL_ID,
                reason_code="compromised",
            ),
            idempotency_key=uuid4(),
            correlation_id=fixture._CORRELATION_ID,
        )
        fires.append(catalogue.admissions - before)
        return outcome

    with ThreadPoolExecutor(max_workers=1) as pool:
        revocations: list[Future[Any]] = []

        def at_the_gate() -> None:
            if order == "revocation_first":
                revocations.append(pool.submit(revoke))
                revocations[0].result(timeout=10)

        def inside_the_write(transaction: _GuardedTransaction) -> None:
            seen["revocations, inside the write"].append(
                transaction.query(_REVOCATIONS)[0][0]
            )
            if order == "write_first":
                revocations.append(pool.submit(revoke))
                assert arrived.wait(timeout=10)
                # The revocation is at its own admission now, behind this
                # transaction's gate; hold the gate a moment longer, so that
                # without the gate it would have run meanwhile.
                time.sleep(_HOLD_S)

        written = _authority(tmp_path, lambda: fixture._NOW, at_the_gate).ingest(
            actor,
            _command(),
            idempotency_key=uuid4(),
            correlation_id=fixture._CORRELATION_ID,
            commit_guard=inside_the_write,
        )
        (revocation,) = [race.result(timeout=10) for race in revocations]
    # The administration command fired once: its outer read and its write,
    # one admission each on PostgreSQL, where every admission is counted.
    assert fires == [(2)]
    assert isinstance(revocation, Committed)
    assert isinstance(written, Committed)
    assert seen == (
        {"revocations, inside the write": [1], "facts, inside the revocation": [0]}
        if order == "revocation_first"
        else {"revocations, inside the write": [0], "facts, inside the revocation": [1]}
    )
    assert fixture._rows(tmp_path, "SELECT count(*) FROM facts") == [(1,)]
    assert authenticator.authenticate(_TOKEN.text) == AuthenticationDenied(
        "credential_is_revoked"
    )


@pytest.mark.parametrize(
    "case",
    [
        "empty",
        "batch",
        "observed",
        "metadata",
        "payload",
        "oversize_payload",
        "body",
        "validity",
        "source",
        "trust",
    ],
)
def test_nonwriting_validation_matches_actual_ingest_invalid_payloads(
    catalogue: Catalogue,
    tmp_path: Path,
    case: str,
) -> None:
    _seed(tmp_path)
    command = _command()
    if case == "empty":
        command = replace(command, facts=())
    elif case == "batch":
        command = replace(command, facts=command.facts * 101)
    elif case == "observed":
        command = replace(command, observed_at=datetime(2026, 1, 1))
    elif case == "metadata":
        command = replace(command, metadata="{broken")
    elif case == "payload":
        command = replace(command, evidence_payload=b"")
    elif case == "oversize_payload":
        command = replace(command, evidence_payload=b"x" * 1048577)
    elif case == "body":
        # Model a malformed internal domain value, bypassing its constructor,
        # to prove the full record validation is actually reused here.
        object.__setattr__(command.facts[0], "body", "x" * 65537)
    elif case == "validity":
        object.__setattr__(command.facts[0], "valid_from", fixture._NOW)
        object.__setattr__(command.facts[0], "valid_to", fixture._NOW)
    elif case == "source":
        object.__setattr__(command, "source_type", "invalid")
    else:
        object.__setattr__(command, "requested_trust", "invalid")
    before = _inventory(tmp_path)
    audit_before = fixture._rows(tmp_path, "SELECT event_id FROM audit_events")
    with pytest.raises(CustodyValueError) as failure:
        mutations.validate_ingest_payload(
            fixture._agent_actor(),
            command,
            effective_at=fixture._NOW,
            exact_evidence_enabled=True,
            screen=SecretScreen(),
        )
    assert _inventory(tmp_path) == before
    assert fixture._rows(tmp_path, "SELECT event_id FROM audit_events") == audit_before
    outcome = _authority(tmp_path, lambda: fixture._NOW).ingest(
        fixture._agent_actor(),
        command,
        idempotency_key=uuid4(),
        correlation_id=fixture._CORRELATION_ID,
    )
    assert isinstance(outcome, Rejected)
    assert outcome.failure.code == FailureCode.INVALID_REQUEST
    assert fixture._rows(
        tmp_path, "SELECT reason_code FROM audit_events WHERE outcome = 'deny'"
    ) == [(failure.value.code,)]
    assert _inventory(tmp_path) == before


@pytest.mark.parametrize("field", ["body", "metadata", "evidence"])
def test_nonwriting_screen_matches_custody_denial(
    catalogue: Catalogue, tmp_path: Path, field: str
) -> None:
    _seed(tmp_path)
    material = "MIIEowIBAAKCAQEAx7Rk2Pq9vT4mZc8LwYh1NbXs5Dfa0Ge"
    secret = f"-----BEGIN PRIVATE KEY-----\n{material}\n-----END PRIVATE KEY-----"
    command = _command()
    if field == "body":
        command = replace(command, facts=(FactDraft(secret, None, None),))
    elif field == "metadata":
        command = replace(
            command, metadata=json.dumps({"note": secret}, separators=(",", ":"))
        )
    else:
        command = replace(command, evidence_payload=secret.encode())
    before = _inventory(tmp_path)
    finding = mutations.validate_ingest_payload(
        fixture._agent_actor(),
        command,
        effective_at=fixture._NOW,
        exact_evidence_enabled=True,
        screen=SecretScreen(),
    )
    assert finding is not None
    assert secret not in repr(finding) and material not in repr(finding)
    assert _inventory(tmp_path) == before
    outcome = _authority(tmp_path, lambda: fixture._NOW).ingest(
        fixture._agent_actor(),
        command,
        idempotency_key=uuid4(),
        correlation_id=fixture._CORRELATION_ID,
    )
    assert isinstance(outcome, Rejected)
    assert outcome.failure.code == FailureCode.SECRET_REJECTED
    assert outcome.failure.detail is not None
    assert outcome.failure.detail.rule == finding.rule
    assert outcome.failure.detail.field_path == finding.field_path
    assert _inventory(tmp_path) == before


@pytest.mark.parametrize("times", [(), (None,), (fixture._NOW, None)])
def test_nonwriting_validation_checks_common_time_and_accepts_valid_payload(
    catalogue: Catalogue,
    tmp_path: Path,
    times: tuple[datetime | None, ...],
) -> None:
    _seed(tmp_path)
    command = replace(_command(), observed_at=fixture._NOW)
    before = _inventory(tmp_path)
    assert (
        mutations.validate_ingest_payload(
            fixture._agent_actor(),
            command,
            effective_at=fixture._NOW,
            exact_evidence_enabled=True,
            screen=SecretScreen(),
            observation_times=(fixture._NOW,),
        )
        is None
    )
    with pytest.raises(CustodyValueError, match="invalid_validity"):
        mutations.validate_ingest_payload(
            fixture._agent_actor(),
            command,
            effective_at=fixture._NOW,
            exact_evidence_enabled=True,
            screen=SecretScreen(),
            observation_times=times,
        )
    assert _inventory(tmp_path) == before


def test_common_observation_time_rejects_distinct_zurich_folds(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    zone = ZoneInfo("Europe/Zurich")
    first = datetime(2026, 10, 25, 2, 30, tzinfo=zone, fold=0)
    second = datetime(2026, 10, 25, 2, 30, tzinfo=zone, fold=1)
    assert first == second  # Python's wall-clock equality hides this distinction.
    assert first.astimezone(UTC) == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert second.astimezone(UTC) == datetime(2026, 10, 25, 1, 30, tzinfo=UTC)
    command = replace(_command(), facts=_command().facts * 2, observed_at=first)
    before = _inventory(tmp_path)
    with pytest.raises(CustodyValueError, match="invalid_validity"):
        mutations.validate_ingest_payload(
            fixture._agent_actor(),
            command,
            effective_at=fixture._NOW,
            exact_evidence_enabled=True,
            screen=SecretScreen(),
            observation_times=(first, second),
        )
    assert _inventory(tmp_path) == before


@pytest.mark.parametrize("fold, utc_hour", [(0, 0), (1, 1)])
def test_common_observation_time_accepts_equivalent_instants_across_zones(
    catalogue: Catalogue,
    tmp_path: Path,
    fold: int,
    utc_hour: int,
) -> None:
    _seed(tmp_path)
    local = datetime(2026, 10, 25, 2, 30, tzinfo=ZoneInfo("Europe/Zurich"), fold=fold)
    utc = datetime(2026, 10, 25, utc_hour, 30, tzinfo=UTC)
    west = datetime(
        2026, 10, 24, 20 + utc_hour, 30, tzinfo=timezone(timedelta(hours=-4))
    )
    command = replace(_command(), facts=_command().facts * 3, observed_at=local)
    before = _inventory(tmp_path)
    assert (
        mutations.validate_ingest_payload(
            fixture._agent_actor(),
            command,
            # After the observation: one dated ahead is refused (v2.0.2).
            effective_at=utc + timedelta(days=1),
            exact_evidence_enabled=True,
            screen=SecretScreen(),
            observation_times=(local, utc, west),
        )
        is None
    )
    assert _inventory(tmp_path) == before


@pytest.mark.parametrize(
    "value",
    [
        datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=1))),
        datetime(9999, 12, 31, 23, tzinfo=timezone(timedelta(hours=-1))),
    ],
)
@pytest.mark.parametrize("matching_assertion", [True, False])
def test_common_observation_time_rejects_utc_overflow(
    value: datetime,
    matching_assertion: bool,
) -> None:
    command = replace(
        _command(),
        observed_at=value if matching_assertion else fixture._NOW,
    )
    with pytest.raises(CustodyValueError, match="invalid_validity") as error:
        mutations.validate_ingest_payload(
            fixture._agent_actor(),
            command,
            effective_at=fixture._NOW,
            exact_evidence_enabled=True,
            screen=SecretScreen(),
            observation_times=(value,),
        )
    assert error.value.code == "invalid_validity"


@pytest.mark.parametrize(
    "local, utc",
    [
        (
            datetime(1, 1, 1, 1, tzinfo=timezone(timedelta(hours=1))),
            datetime(1, 1, 1, tzinfo=UTC),
        ),
        (
            datetime(
                9999, 12, 31, 22, 59, 59, 999999, tzinfo=timezone(timedelta(hours=-1))
            ),
            datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC),
        ),
    ],
)
def test_common_observation_time_accepts_representable_utc_boundaries(
    local: datetime,
    utc: datetime,
) -> None:
    command = replace(_command(), facts=_command().facts * 2, observed_at=local)
    assert (
        mutations.validate_ingest_payload(
            fixture._agent_actor(),
            command,
            # Not before the observation: one dated ahead is refused (v2.0.2).
            effective_at=max(fixture._NOW, utc),
            exact_evidence_enabled=True,
            screen=SecretScreen(),
            observation_times=(local, utc),
        )
        is None
    )


class _EqualTimestamp:
    def __eq__(self, other: object) -> bool:
        return True


class _NoOffset(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return None


@pytest.mark.parametrize(
    "value",
    [
        datetime(2026, 10, 25, 2, 30),
        datetime(2026, 10, 25, 2, 30, tzinfo=_NoOffset()),
        "2026-10-25T00:30:00Z",
        42,
        False,
        _EqualTimestamp(),
    ],
)
def test_common_observation_time_rejects_naive_and_invalid_values(
    value: object,
) -> None:
    command = replace(_command(), observed_at=fixture._NOW)
    with pytest.raises(CustodyValueError, match="invalid_validity"):
        mutations.validate_ingest_payload(
            fixture._agent_actor(),
            command,
            effective_at=fixture._NOW,
            exact_evidence_enabled=True,
            screen=SecretScreen(),
            observation_times=(cast(datetime, value),),
        )


def test_common_observation_time_preserves_explicit_none() -> None:
    assert (
        mutations.validate_ingest_payload(
            fixture._agent_actor(),
            _command(),
            effective_at=fixture._NOW,
            exact_evidence_enabled=True,
            screen=SecretScreen(),
            observation_times=(None,),
        )
        is None
    )
    with pytest.raises(CustodyValueError, match="invalid_validity"):
        mutations.validate_ingest_payload(
            fixture._agent_actor(),
            _command(),
            effective_at=fixture._NOW,
            exact_evidence_enabled=True,
            screen=SecretScreen(),
            observation_times=(fixture._NOW,),
        )


def test_guard_denial_rolls_back_work_in_the_real_writer_transaction(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    _revoke(tmp_path, fixture._SECOND_GRANT_ID)
    before = _inventory(tmp_path)

    def guard(transaction: _GuardedTransaction) -> None:
        transaction.execute(
            "INSERT INTO principals (principal_id, kind, label, created_at) VALUES (?, ?, ?, ?)",
            (str(uuid4()), "workload", "provisional", fixture._TS),
        )
        _retrieve_guard(lambda: fixture._NOW)(transaction)

    outcome = _authority(tmp_path, lambda: fixture._NOW).ingest(
        fixture._agent_actor(),
        _command(),
        idempotency_key=uuid4(),
        correlation_id=fixture._CORRELATION_ID,
        commit_guard=guard,
    )
    assert isinstance(outcome, Rejected)
    assert _inventory(tmp_path) == before
    assert fixture._rows(tmp_path, "SELECT label FROM principals") == [
        ("synthetic-agent",)
    ]
