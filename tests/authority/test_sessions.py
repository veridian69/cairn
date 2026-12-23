"""Session operations exercise real PostgreSQL custody boundaries, never model calls."""

import hashlib
import importlib
import json
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

import pytest
import test_retrieval as f
from support.catalogue_fixture import Catalogue
from support.store import catalogue_store
from test_ingest_composed_guard import _revoke, _seed

from cairn.authority import mutations, sessions
from cairn.authority.credentials import GrantOperation
from cairn.authority.gate import fetch_from
from cairn.authority.mutations import CairnAuthority, validate_ingest_payload
from cairn.authority.session_codec import future_ingest
from cairn.authority.sessions import CairnSessions
from cairn.catalogue.audit import Classification, Scope
from cairn.catalogue.transactions import (
    CatalogueTransactions,
    Committed,
    Rejected,
    Replayed,
)
from cairn.screening import SecretFinding, SecretScreen


def test_session_authority_exists() -> None:
    assert importlib.util.find_spec("cairn.authority.sessions") is not None, (
        "session authority is not implemented"
    )


def _service(
    path: Path,
    clock: Callable[[], datetime] = lambda: f._NOW,
    boundary: Callable[[], None] = lambda: None,
) -> CairnSessions:
    # Lazy import makes the first red an assertion about the absent feature.
    from cairn.authority.sessions import CairnSessions

    class Transactions(CatalogueTransactions):
        def mutate_idempotent(self, *args: Any, **kwargs: Any) -> Any:
            boundary()
            return super().mutate_idempotent(*args, **kwargs)

    tx = Transactions(
        catalogue_store(path),
        writer_gate=threading.Lock(),
        clock=clock,
        uuid_factory=uuid4,
    )
    screen = SecretScreen()
    authority = CairnAuthority(catalogue_store(path), tx, clock, uuid4, True, screen)
    return CairnSessions(catalogue_store(path), tx, clock, uuid4, screen, authority)


def _call(
    service: CairnSessions, method: str, command: Any, key: UUID | None = None
) -> Any:
    return getattr(service, method)(
        f._agent_actor(),
        command,
        idempotency_key=key or uuid4(),
        correlation_id=f._CORRELATION_ID,
    )


_CHAINS = (
    "SELECT outcome FROM audit_events WHERE chain_kind = '{kind}' ORDER BY sequence"
)

# The competing revocation of a race, the test's own statement, sent
# through the catalogue's store and registered for it (Catalogue.extend,
# before the test's first store is built).
_REVOKE = "INSERT INTO grant_revocations VALUES (?, ?, ?, ?)"
_SITE = "tests/authority/test_sessions.py"


def _revoking(
    catalogue: Catalogue, path: Path, grant: UUID, fires: list[int]
) -> Callable[[], None]:
    """A writer revoking ``grant`` through the store at the boundary; each
    firing appends what it cost in admissions of the fixture's stores (one
    write transaction on PostgreSQL, where every admission is counted)."""

    def revoke() -> None:
        before = catalogue.admissions
        with catalogue_store(path).write() as connection:
            connection.execute(
                _REVOKE, (str(grant), f._TS, str(f._AGENT_ID), "synthetic_revocation")
            )
            connection.commit()
        fires.append(catalogue.admissions - before)

    return revoke


def _one_write(catalogue: Catalogue) -> list[int]:
    return [(1)]


@pytest.fixture
def api() -> ModuleType:
    assert importlib.util.find_spec("cairn.authority.sessions") is not None, (
        "session authority is not implemented"
    )
    return importlib.import_module("cairn.authority.session_types")


def _start(
    path: Path, api: ModuleType, *, catalogue: Catalogue | None = None
) -> tuple[CairnSessions, UUID, UUID, UUID]:
    _seed(path, catalogue=catalogue)
    service = _service(path)
    sid, tid, attempt = uuid4(), uuid4(), uuid4()
    assert isinstance(
        _call(service, "open", api.OpenSession(f._SCOPE, sid, Classification.INTERNAL)),
        Committed,
    )
    assert isinstance(
        _call(service, "begin", api.BeginTurn(f._SCOPE, sid, tid, attempt)), Committed
    )
    return service, sid, tid, attempt


def test_preparation_survives_restart_and_has_no_fact_custody(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    service, sid, tid, attempt = _start(tmp_path, api)
    command = api.PrepareTurn(
        f._SCOPE,
        sid,
        tid,
        attempt,
        "completed response",
        (api.DurableObservation("synthetic durable fact"),),
    )
    key = uuid4()
    prepared = _call(service, "prepare", command, key)
    assert isinstance(prepared, Committed)
    assert prepared.value.state == "prepared"
    assert prepared.value.custody_receipt is None
    assert prepared.value.operational_receipt == prepared.mutation_receipt
    reopened = _service(tmp_path).read(
        f._agent_actor(),
        api.ReadSession(f._SCOPE, sid, tid),
        correlation_id=f._CORRELATION_ID,
    )
    assert not isinstance(reopened, Rejected)
    assert reopened == prepared.value
    assert reopened.response == "completed response"
    assert reopened.observations == command.observations
    assert reopened.turn_count == 1 and reopened.prepared_bytes > 0
    replay = _call(service, "prepare", command, key)
    assert isinstance(replay, Replayed) and replay.value == prepared.value
    for table in ("assertions", "facts", "evidence_records", "projection_outbox"):
        assert f._rows(tmp_path, f"SELECT count(*) FROM {table}") == [(0,)]


def test_begin_replay_and_contender_never_permit_generation(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    service, sid, _, _ = _start(tmp_path, api)
    command = api.BeginTurn(f._SCOPE, sid, uuid4(), uuid4())
    key = uuid4()
    first = _call(service, "begin", command, key)
    replay = _call(service, "begin", command, key)
    assert isinstance(first, Committed) and isinstance(replay, Replayed)
    assert isinstance(_call(service, "begin", command), Rejected)
    assert isinstance(
        _call(service, "begin", replace(command, attempt_id=uuid4())), Rejected
    )
    assert f._rows(tmp_path, "SELECT count(*) FROM memory_session_turns") == [(2,)]


def test_immutable_preparation_and_attempt_fence(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    service, sid, tid, attempt = _start(tmp_path, api)
    command = api.PrepareTurn(f._SCOPE, sid, tid, attempt, "", ())
    assert isinstance(
        _call(service, "prepare", replace(command, attempt_id=uuid4())), Rejected
    )
    key = uuid4()
    accepted = _call(service, "prepare", command, key)
    assert isinstance(accepted, Committed) and accepted.value.state == "prepared"
    assert accepted.value.response == "" and accepted.value.custody_receipt is None
    for retry_key in (key, uuid4()):
        denied = _call(
            service, "prepare", replace(command, response="changed"), retry_key
        )
        assert isinstance(denied, Rejected)
        assert denied.failure.code == "idempotency_conflict"
    assert isinstance(
        _call(service, "abandon", api.AbandonTurn(f._SCOPE, sid, tid, "cancelled")),
        Rejected,
    )


@pytest.mark.parametrize(
    "case",
    [
        "response",
        "body",
        "count",
        "envelope",
        "secret_response",
        "secret_body",
        "times",
        "naive",
        "surrogate",
        "validity",
        "mutable",
    ],
)
def test_preparation_rejects_invalid_or_secret_output_without_storage(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType, case: str
) -> None:
    service, sid, tid, attempt = _start(tmp_path, api)
    response = "ok"
    observations: Any = (api.DurableObservation("safe"),)
    if case == "response":
        response = "é" * 16385
    if case == "body":
        observations = (api.DurableObservation("é" * 2049),)
    if case == "count":
        observations = (api.DurableObservation("safe"),) * 9
    if case == "envelope":
        response, observations = "\x01" * 16000, ()
    if case == "secret_response":
        response = "-----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEAx7Rk2Pq9vT4mZc8LwYh1NbXs5Dfa0Ge"
    if case == "secret_body":
        observations = (
            api.DurableObservation(
                "-----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEAx7Rk2Pq9vT4mZc8LwYh1NbXs5Dfa0Ge"
            ),
        )
    if case == "times":
        observations = (
            api.DurableObservation("one", observed_at=f._NOW),
            api.DurableObservation("two"),
        )
    if case == "naive":
        observations = (
            api.DurableObservation("one", observed_at=datetime(2026, 1, 1)),
        )
    if case == "surrogate":
        response = "\ud800"
    if case == "validity":
        observations = (
            api.DurableObservation(
                "one", valid_from=f._NOW, valid_to=f._NOW - timedelta(days=1)
            ),
        )
    if case == "mutable":
        observations = [{"body": "safe"}]
    result = _call(
        service,
        "prepare",
        api.PrepareTurn(f._SCOPE, sid, tid, attempt, response, observations),
    )
    assert isinstance(result, Rejected)
    assert result.failure.code == (
        "secret_rejected" if case.startswith("secret") else "invalid_request"
    )
    assert f._rows(tmp_path, "SELECT count(*) FROM memory_session_preparations") == [
        (0,)
    ]


def test_abandonment_fences_late_prepare_and_unique_replacement(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    service, sid, tid, attempt = _start(tmp_path, api)
    replacement = api.BeginTurn(f._SCOPE, sid, uuid4(), uuid4(), tid)
    assert isinstance(_call(service, "begin", replacement), Rejected)
    abandoned = _call(
        service, "abandon", api.AbandonTurn(f._SCOPE, sid, tid, "interrupted")
    )
    assert isinstance(abandoned, Committed) and abandoned.value.state == "abandoned"
    assert isinstance(
        _call(
            service, "prepare", api.PrepareTurn(f._SCOPE, sid, tid, attempt, "late", ())
        ),
        Rejected,
    )
    assert isinstance(_call(service, "begin", replacement), Committed)
    assert isinstance(
        _call(
            service, "begin", replace(replacement, turn_id=uuid4(), attempt_id=uuid4())
        ),
        Rejected,
    )
    assert isinstance(
        _call(service, "begin", replace(replacement, attempt_id=attempt)), Rejected
    )


def test_owner_and_exact_scope_denials_are_opaque(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    service, sid, tid, _ = _start(tmp_path, api)
    f._seed_outsider(tmp_path)
    f._insert_grant(tmp_path, grant_id=uuid4(), principal_id=f._OUTSIDER_ID)
    commands = [
        api.ReadSession(f._SCOPE, sid, tid),
        api.ReadSession(f._SCOPE, uuid4()),
        api.ReadSession(Scope(f._REALM, (f._SIBLING_JOB,)), sid),
    ]
    for actor in (f._agent_actor(), f._outsider_actor()):
        for command in commands[1:] if actor == f._agent_actor() else commands:
            result = service.read(actor, command, correlation_id=f._CORRELATION_ID)
            assert (
                isinstance(result, Rejected)
                and result.failure.code == "authorisation_denied"
            )
    denied = service.open(
        f._outsider_actor(),
        api.OpenSession(f._SCOPE, sid, Classification.INTERNAL),
        idempotency_key=uuid4(),
        correlation_id=f._CORRELATION_ID,
    )
    assert (
        isinstance(denied, Rejected) and denied.failure.code == "authorisation_denied"
    )


@pytest.mark.parametrize("grant", [f._DATA_GRANT_ID, f._SECOND_GRANT_ID])
@pytest.mark.parametrize("replay", [False, True])
def test_grants_rechecked_at_writer_boundary_including_replay(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType, grant: UUID, replay: bool
) -> None:
    catalogue.extend([_REVOKE], _SITE)
    service, sid, tid, attempt = _start(tmp_path, api)
    command = api.PrepareTurn(f._SCOPE, sid, tid, attempt, "ready", ())
    key = uuid4()
    if replay:
        assert isinstance(_call(service, "prepare", command, key), Committed)
    fires: list[int] = []
    racing = _service(tmp_path, boundary=_revoking(catalogue, tmp_path, grant, fires))
    result = _call(racing, "prepare", command, key)
    assert fires == _one_write(catalogue)
    assert (
        isinstance(result, Rejected) and result.failure.code == "authorisation_denied"
    )
    assert f._rows(tmp_path, "SELECT count(*) FROM memory_session_preparations") == [
        (int(replay),)
    ]


def test_read_needs_retrieve_only_and_expiry_denies_recovery(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    service, sid, tid, _ = _start(tmp_path, api)
    _revoke(tmp_path, f._DATA_GRANT_ID)
    assert not isinstance(
        service.read(
            f._agent_actor(),
            api.ReadSession(f._SCOPE, sid, tid),
            correlation_id=f._CORRELATION_ID,
        ),
        Rejected,
    )
    expired = _service(tmp_path, lambda: f._NOW + timedelta(minutes=2))
    assert isinstance(
        expired.read(
            f._agent_actor(),
            api.ReadSession(f._SCOPE, sid, tid),
            correlation_id=f._CORRELATION_ID,
        ),
        Rejected,
    )


def test_visit_acknowledgement_is_explicit_and_monotonic(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    service, sid, tid, _ = _start(tmp_path, api)
    visit1 = _call(service, "issue_visit", api.IssueVisit(f._SCOPE, sid))
    visit2 = _call(service, "issue_visit", api.IssueVisit(f._SCOPE, sid))
    assert isinstance(visit1, Committed) and isinstance(visit2, Committed)
    assert visit2.value.visit_watermark > visit1.value.visit_watermark
    assert visit2.value.visit_at >= visit1.value.visit_at
    read = service.read(
        f._agent_actor(),
        api.ReadSession(f._SCOPE, sid, tid),
        correlation_id=f._CORRELATION_ID,
    )
    assert not isinstance(read, Rejected)
    assert read.acknowledged_watermark == 0 and read.acknowledged_at is None
    assert isinstance(
        _call(
            service, "acknowledge_visit", api.AcknowledgeVisit(f._SCOPE, sid, uuid4())
        ),
        Rejected,
    )
    newer = _call(
        service,
        "acknowledge_visit",
        api.AcknowledgeVisit(f._SCOPE, sid, visit2.value.visit_id),
    )
    older = _call(
        service,
        "acknowledge_visit",
        api.AcknowledgeVisit(f._SCOPE, sid, visit1.value.visit_id),
    )
    assert isinstance(newer, Committed) and isinstance(older, Committed)
    assert (
        newer.value.acknowledged_watermark
        == older.value.acknowledged_watermark
        == visit2.value.visit_watermark
    )
    assert older.value.acknowledged_at == visit2.value.visit_at


def test_simultaneous_hosts_cannot_both_begin(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    _, sid, _, _ = _start(tmp_path, api)
    barrier = threading.Barrier(2)
    tid = uuid4()
    waited: list[int] = []

    def wait_at_gate() -> None:
        waited.append(barrier.wait())

    def compete() -> Any:
        return _call(
            _service(tmp_path, boundary=wait_at_gate),
            "begin",
            api.BeginTurn(f._SCOPE, sid, tid, uuid4()),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = pool.submit(compete), pool.submit(compete)
        outcomes = [left.result(timeout=10), right.result(timeout=10)]
    assert sorted(waited) == [0, 1]
    assert sum(isinstance(o, Committed) for o in outcomes) == 1
    assert sum(isinstance(o, Rejected) for o in outcomes) == 1


@pytest.mark.parametrize(
    "contenders",
    [("prepare", "abandon"), ("prepare", "prepare"), ("abandon", "abandon")],
)
def test_racing_preparations_and_abandonments_leave_the_turn_one_outcome(
    catalogue: Catalogue,
    tmp_path: Path,
    api: ModuleType,
    contenders: tuple[str, str],
) -> None:
    """Two writers race to prepare or abandon one turn, each with a key of
    its own (plan slice 4, PR C Step 4; slice 3 plan, "PR C and slice 4").

    What the product guarantees: whichever is admitted first commits; the
    other, whose outer checks passed before either wrote, is refused with
    ``idempotency_conflict`` by its writer's own check inside its
    transaction, which reads the turn's preparation and abandonment under
    the one writer gate, and the turn keeps exactly the winner's row. On
    PostgreSQL the gate row is taken before any statement of the writer,
    at READ COMMITTED, and the insert guards of the two tables stand
    behind that check. Both writers are the service's own, through the
    catalogue's store; the hook is a barrier at the boundary before each
    writer's admission, and both must have met there."""
    _, sid, tid, attempt = _start(tmp_path, api)
    barrier = threading.Barrier(2)
    waited: list[int] = []

    def wait_at_gate() -> None:
        waited.append(barrier.wait(timeout=10))

    commands = {
        "prepare": api.PrepareTurn(f._SCOPE, sid, tid, attempt, "ready", ()),
        "abandon": api.AbandonTurn(f._SCOPE, sid, tid, "interrupted"),
    }

    def compete(method: str) -> Any:
        return _call(
            _service(tmp_path, boundary=wait_at_gate), method, commands[method]
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        racing = [pool.submit(compete, method) for method in contenders]
        outcomes = [race.result(timeout=20) for race in racing]
    assert sorted(waited) == [0, 1]
    winners = [
        m for m, o in zip(contenders, outcomes, strict=True) if isinstance(o, Committed)
    ]
    losers = [o for o in outcomes if isinstance(o, Rejected)]
    assert len(winners) == 1 and len(losers) == 1
    assert losers[0].failure.code == "idempotency_conflict"
    held = tuple(
        f._rows(tmp_path, f"SELECT count(*) FROM {table}")[0][0]
        for table in ("memory_session_preparations", "memory_session_abandonments")
    )
    assert held == ((1, 0) if winners == ["prepare"] else (0, 1))
    state = _service(tmp_path).read(
        f._agent_actor(),
        api.ReadSession(f._SCOPE, sid, tid),
        correlation_id=f._CORRELATION_ID,
    )
    assert not isinstance(state, Rejected)
    assert state.state == ("prepared" if winners == ["prepare"] else "abandoned")


@pytest.mark.parametrize(
    "method", ["open", "begin", "abandon", "issue_visit", "acknowledge_visit"]
)
@pytest.mark.parametrize("replay", [False, True])
def test_every_write_reauthorises_before_fresh_or_replay(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType, method: str, replay: bool
) -> None:
    catalogue.extend([_REVOKE], _SITE)
    service, sid, tid, _ = _start(tmp_path, api)
    visit = _call(service, "issue_visit", api.IssueVisit(f._SCOPE, sid))
    command = {
        "open": api.OpenSession(f._SCOPE, uuid4(), Classification.INTERNAL),
        "begin": api.BeginTurn(f._SCOPE, sid, uuid4(), uuid4()),
        "abandon": api.AbandonTurn(f._SCOPE, sid, tid, "interrupted"),
        "issue_visit": api.IssueVisit(f._SCOPE, sid),
        "acknowledge_visit": api.AcknowledgeVisit(f._SCOPE, sid, visit.value.visit_id),
    }[method]
    key = uuid4()
    if replay:
        assert isinstance(_call(service, method, command, key), Committed)
    before = f._rows(tmp_path, "SELECT count(*) FROM memory_session_operations")
    chains = _CHAINS.format(kind="instance"), _CHAINS.format(kind="realm")
    instance_before, realm_before = (f._rows(tmp_path, sql) for sql in chains)
    fires: list[int] = []
    racing = _service(
        tmp_path,
        boundary=_revoking(catalogue, tmp_path, f._SECOND_GRANT_ID, fires),
    )
    denied = _call(racing, method, command, key)
    assert fires == _one_write(catalogue)
    assert (
        isinstance(denied, Rejected) and denied.failure.code == "authorisation_denied"
    )
    assert f._rows(tmp_path, "SELECT count(*) FROM memory_session_operations") == before
    # The one event the denial appends, and the newest of all: the instance
    # chain gains a deny and the realm chain nothing.
    assert f._rows(tmp_path, chains[0]) == [*instance_before, ("deny",)]
    assert f._rows(tmp_path, chains[1]) == realm_before


def test_expiry_while_waiting_for_writer_denies_preparation(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    _, sid, tid, attempt = _start(tmp_path, api)
    moments = [f._NOW]
    expired: list[datetime] = []

    def expire() -> None:
        moments[0] += timedelta(minutes=2)
        expired.append(moments[0])

    racing = _service(tmp_path, lambda: moments[0], expire)
    denied = _call(
        racing, "prepare", api.PrepareTurn(f._SCOPE, sid, tid, attempt, "ready", ())
    )
    assert expired == [f._NOW + timedelta(minutes=2)]
    assert (
        isinstance(denied, Rejected) and denied.failure.code == "authorisation_denied"
    )
    assert f._rows(tmp_path, "SELECT count(*) FROM memory_session_preparations") == [
        (0,)
    ]


def test_exact_limits_and_common_offset_observation_times(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    from datetime import timezone

    service, sid, tid, attempt = _start(tmp_path, api)
    observations = tuple(
        api.DurableObservation(
            "é" * 2048, observed_at=f._NOW.astimezone(timezone(timedelta(hours=i)))
        )
        for i in range(8)
    )
    prepared = _call(
        service,
        "prepare",
        api.PrepareTurn(f._SCOPE, sid, tid, attempt, "é" * 16384, observations),
    )
    assert isinstance(prepared, Committed)
    assert len(prepared.value.response.encode()) == 32768
    assert len(prepared.value.observations) == 8
    assert 65536 < prepared.value.prepared_bytes <= 73728


def test_secret_abandonment_has_no_raw_audit_or_storage(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    service, sid, tid, _ = _start(tmp_path, api)
    material = "MIIEowIBAAKCAQEAx7Rk2Pq9vT4mZc8LwYh1NbXs5Dfa0Ge"
    secret = f"-----BEGIN RSA PRIVATE KEY----- {material}"
    denied = _call(service, "abandon", api.AbandonTurn(f._SCOPE, sid, tid, secret))
    assert isinstance(denied, Rejected) and denied.failure.code == "secret_rejected"
    assert f._rows(tmp_path, "SELECT count(*) FROM memory_session_abandonments") == [
        (0,)
    ]
    audit = repr(f._rows(tmp_path, "SELECT canonical_event FROM audit_events"))
    assert secret not in audit and material not in audit


def test_instance_binding_is_rechecked_and_unknown_owner_stays_opaque(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    service, sid, tid, _ = _start(tmp_path, api, catalogue=catalogue)
    # Synthetic corruption: the writer gate must not mistake a foreign-instance
    # recovery record for local authority. Normal SQL cannot mutate this row:
    # memory_sessions_no_update refuses it, and the write is made past it.
    name = catalogue.name_of(tmp_path)
    assert name is not None
    with catalogue.tamper(name, "data") as connection:
        connection.execute(
            "UPDATE memory_sessions SET instance_id = ?", (str(uuid4()),)
        )
    denied = service.read(
        f._agent_actor(),
        api.ReadSession(f._SCOPE, sid, tid),
        correlation_id=f._CORRELATION_ID,
    )
    assert (
        isinstance(denied, Rejected) and denied.failure.code == "authorisation_denied"
    )


def test_a_damaged_session_of_another_realm_is_refused_and_audited(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    """The realm is compared before the stored scope is decoded, so the
    refusal of a realm that does not exist keeps its audit event."""
    service, sid, tid, _ = _start(tmp_path, api, catalogue=catalogue)
    name = catalogue.name_of(tmp_path)
    assert name is not None
    with catalogue.tamper(name, "data") as connection:
        connection.execute("UPDATE memory_sessions SET scope_segments = '[1]'")
    denied = service.read(
        f._agent_actor(),
        api.ReadSession(Scope("absent-realm", ()), sid, tid),
        correlation_id=f._CORRELATION_ID,
    )
    assert isinstance(denied, Rejected)
    assert denied.failure.code == "authorisation_denied"
    ((event,),) = f._rows(
        tmp_path,
        "SELECT canonical_event FROM audit_events WHERE chain_kind = 'instance' "
        "ORDER BY sequence DESC LIMIT 1",
    )
    assert isinstance(event, bytes)
    recorded = json.loads(event)
    assert recorded["reason_code"] == "session_authorisation_denied"
    assert recorded["grant_id"] is None


def test_classification_requires_both_clearance_and_write_grant(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    _seed(tmp_path)
    _revoke(tmp_path, f._SECOND_GRANT_ID)
    f._insert_grant(
        tmp_path,
        grant_id=uuid4(),
        operations=frozenset({GrantOperation.RETRIEVE}),
        read_clearance=Classification.PUBLIC,
    )
    service = _service(tmp_path)
    denied = _call(
        service, "open", api.OpenSession(f._SCOPE, uuid4(), Classification.INTERNAL)
    )
    assert (
        isinstance(denied, Rejected) and denied.failure.code == "authorisation_denied"
    )
    assert f._rows(tmp_path, "SELECT count(*) FROM memory_sessions") == [(0,)]


def _prepared(path: Path, api: ModuleType) -> None:
    service, sid, tid, attempt = _start(path, api)
    prepared = _call(
        service, "prepare", api.PrepareTurn(f._SCOPE, sid, tid, attempt, "output", ())
    )
    assert isinstance(prepared, Committed)


def test_operation_records_are_immutable_and_bind_real_audit_receipts(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    """The receipt links, on both backends. The records' immutability
    the catalogue trigger suite checks immutability. The serving role holds
    neither DELETE nor UPDATE on these tables, so the privilege refuses
    first, the triggers are tests/catalogue/test_pg_triggers.py's, and the
    foreign keys are the server's own, never switched off."""
    _prepared(tmp_path, api)
    records = f._rows(
        tmp_path,
        "SELECT o.mutation_id, o.command_digest, i.mutation_id, i.command_digest, i.original_event_id, a.canonical_event FROM memory_session_operations o JOIN idempotency_records i ON i.principal_id=o.principal_id AND i.operation=o.operation AND i.idempotency_key=o.idempotency_key JOIN audit_events a ON a.event_id=i.original_event_id",
    )
    assert len(records) == 3
    for mid, digest, stored_mid, stored_digest, event_id, event in records:
        assert mid == stored_mid and digest == stored_digest
        assert isinstance(event, bytes)
        assert json.loads(event)["mutation_id"] == mid
        assert event_id is not None


def test_visit_replay_and_clock_rollback_never_advance_automatically(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    service, sid, _, _ = _start(tmp_path, api)
    key = uuid4()
    first = _call(service, "issue_visit", api.IssueVisit(f._SCOPE, sid), key)
    replay = _call(service, "issue_visit", api.IssueVisit(f._SCOPE, sid), key)
    assert (
        isinstance(replay, Replayed) and replay.value.visit_id == first.value.visit_id
    )
    backwards = _service(tmp_path, lambda: f._NOW - timedelta(seconds=1))
    second = _call(backwards, "issue_visit", api.IssueVisit(f._SCOPE, sid))
    assert (
        second.value.visit_watermark == 2
        and second.value.visit_at == first.value.visit_at
    )
    assert second.value.acknowledged_at is None


def test_host_generated_stable_uuid5_identities_are_accepted(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    _seed(tmp_path)
    service = _service(tmp_path)
    sid = uuid5(f._INSTANCE_ID, "synthetic-session")
    tid = uuid5(sid, "synthetic-turn")
    attempt = uuid5(tid, "synthetic-attempt")
    assert isinstance(
        _call(service, "open", api.OpenSession(f._SCOPE, sid, Classification.INTERNAL)),
        Committed,
    )
    assert isinstance(
        _call(service, "begin", api.BeginTurn(f._SCOPE, sid, tid, attempt)), Committed
    )


@pytest.mark.parametrize("field", ["observed_at", "valid_from", "valid_to"])
def test_unserialisable_custody_timestamp_is_rejected_before_preparation(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType, field: str
) -> None:
    service, sid, tid, attempt = _start(tmp_path, api)
    observation = api.DurableObservation(
        "synthetic old observation", **{field: datetime(1, 1, 1, tzinfo=UTC)}
    )
    result = _call(
        service,
        "prepare",
        api.PrepareTurn(f._SCOPE, sid, tid, attempt, "ready", (observation,)),
    )
    assert isinstance(result, Rejected) and result.failure.code == "invalid_request"
    assert f._rows(tmp_path, "SELECT count(*) FROM memory_session_preparations") == [
        (0,)
    ]


def test_dst_fold_window_invalid_after_normalisation_rejects_preparation(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    service, sid, tid, attempt = _start(tmp_path, api)
    zone = ZoneInfo("Europe/Zurich")
    command = api.PrepareTurn(
        f._SCOPE,
        sid,
        tid,
        attempt,
        "ready",
        (
            api.DurableObservation(
                "synthetic fold observation",
                valid_from=datetime(2026, 10, 25, 2, 15, tzinfo=zone, fold=1),
                valid_to=datetime(2026, 10, 25, 2, 45, tzinfo=zone, fold=0),
            ),
        ),
    )
    # Existing same-zone comparison accepts the wall-clock ordering. Its
    # semantics stay frozen; preparation must additionally validate stored UTC.
    assert (
        validate_ingest_payload(
            f._agent_actor(),
            future_ingest(command, Classification.INTERNAL),
            effective_at=f._NOW,
            exact_evidence_enabled=True,
            screen=SecretScreen(),
            observation_times=(None,),
        )
        is None
    )
    before = f._rows(tmp_path, "SELECT count(*) FROM idempotency_records")
    result = _call(service, "prepare", command)
    assert isinstance(result, Rejected) and result.failure.code == "invalid_request"
    assert f._rows(tmp_path, "SELECT count(*) FROM memory_session_preparations") == [
        (0,)
    ]
    assert f._rows(tmp_path, "SELECT count(*) FROM idempotency_records") == before
    recovered = _service(tmp_path).read(
        f._agent_actor(),
        api.ReadSession(f._SCOPE, sid, tid),
        correlation_id=f._CORRELATION_ID,
    )
    assert not isinstance(recovered, Rejected)
    assert recovered.state == "started" and recovered.response is None


@pytest.mark.parametrize("representation", ["zurich", "utc"])
def test_valid_dst_fold_window_reopens_as_valid_future_ingest(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType, representation: str
) -> None:
    service, sid, tid, attempt = _start(tmp_path, api)
    expected_from = datetime(2026, 10, 25, 0, 15, tzinfo=UTC)
    expected_to = datetime(2026, 10, 25, 1, 45, tzinfo=UTC)
    zone = ZoneInfo("Europe/Zurich")
    start = datetime(2026, 10, 25, 2, 15, tzinfo=zone, fold=0)
    end = datetime(2026, 10, 25, 2, 45, tzinfo=zone, fold=1)
    if representation == "utc":
        start, end = expected_from, expected_to
    command = api.PrepareTurn(
        f._SCOPE,
        sid,
        tid,
        attempt,
        "ready",
        (api.DurableObservation("synthetic fold observation", start, end),),
    )
    result = _call(service, "prepare", command)
    assert isinstance(result, Committed)
    recovered = _service(tmp_path).read(
        f._agent_actor(),
        api.ReadSession(f._SCOPE, sid, tid),
        correlation_id=f._CORRELATION_ID,
    )
    assert not isinstance(recovered, Rejected)
    assert recovered.state == "prepared" and recovered.custody_receipt is None
    assert recovered.observations[0].valid_from == expected_from
    assert recovered.observations[0].valid_to == expected_to
    recovered_command = replace(
        command,
        response=recovered.response,
        observations=recovered.observations,
    )
    assert (
        validate_ingest_payload(
            f._agent_actor(),
            future_ingest(recovered_command, recovered.classification),
            effective_at=f._NOW,
            exact_evidence_enabled=True,
            screen=SecretScreen(),
            observation_times=tuple(o.observed_at for o in recovered.observations),
        )
        is None
    )
    assert f._rows(tmp_path, "SELECT count(*) FROM facts") == [(0,)]


def test_original_invalid_dst_fold_window_is_not_repaired_by_normalisation(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    service, sid, tid, attempt = _start(tmp_path, api)
    zone = ZoneInfo("Europe/Zurich")
    start = datetime(2026, 10, 25, 2, 45, tzinfo=zone, fold=0)
    end = datetime(2026, 10, 25, 2, 15, tzinfo=zone, fold=1)
    # UTC ordering is valid, but frozen original-value validation rejects the
    # reversed same-zone wall times. Normalisation must not bypass that check.
    assert start.astimezone(UTC) < end.astimezone(UTC)
    result = _call(
        service,
        "prepare",
        api.PrepareTurn(
            f._SCOPE,
            sid,
            tid,
            attempt,
            "ready",
            (api.DurableObservation("synthetic fold observation", start, end),),
        ),
    )
    assert isinstance(result, Rejected) and result.failure.code == "invalid_request"
    assert f._rows(tmp_path, "SELECT count(*) FROM memory_session_preparations") == [
        (0,)
    ]


class NewerScreen(SecretScreen):
    """A later release's screen, which also refuses the word "legacy"."""

    def screen(self, field_path: str, text: str) -> tuple[SecretFinding, ...]:
        if "legacy" in text:
            return (SecretFinding("cairn.secret/v2/synthetic", field_path),)
        return super().screen(field_path, text)


def _tighten(service: CairnSessions) -> CairnSessions:
    service._screen = service._authority._screen = NewerScreen()
    return service


def _stored(path: Path) -> list[Any]:
    return [
        f._rows(path, f"SELECT count(*) FROM {table}")
        for table in (
            "idempotency_records",
            "memory_session_operations",
            "memory_session_turns",
            "memory_session_preparations",
            "memory_session_abandonments",
            "memory_session_visits",
            "memory_session_acknowledgements",
            "facts",
        )
    ]


def _events(path: Path) -> str:
    return repr(f._rows(path, "SELECT canonical_event FROM audit_events"))


def _digest(path: Path, command: Any) -> str:
    """The digest a session operation would keep of ``command``."""
    with catalogue_store(path).read() as connection:
        payload = sessions._canonical_payload(
            fetch_from(connection), f._agent_actor(), command, Classification.INTERNAL
        )
    return hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize("case", ["response", "body", "control", "reason"])
def test_repeat_of_committed_content_outlives_a_stricter_rule(
    catalogue: Catalogue,
    tmp_path: Path,
    api: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    service, sid, tid, attempt = _start(tmp_path, api)
    prepare = api.PrepareTurn(f._SCOPE, sid, tid, attempt, "ready", ())
    method, command, refused, clean, code = {
        "response": (
            "prepare",
            replace(prepare, response="legacy one"),
            replace(prepare, response="legacy two"),
            prepare,
            "secret_rejected",
        ),
        "body": (
            "prepare",
            replace(prepare, observations=(api.DurableObservation("legacy one"),)),
            replace(prepare, observations=(api.DurableObservation("legacy two"),)),
            prepare,
            "secret_rejected",
        ),
        "control": (
            "prepare",
            replace(prepare, observations=(api.DurableObservation("bell\x07 one"),)),
            replace(prepare, observations=(api.DurableObservation("bell\x07 two"),)),
            prepare,
            "invalid_request",
        ),
        "reason": (
            "abandon",
            api.AbandonTurn(f._SCOPE, sid, tid, "legacy one"),
            api.AbandonTurn(f._SCOPE, sid, tid, "legacy two"),
            api.AbandonTurn(f._SCOPE, sid, tid, "interrupted"),
            "secret_rejected",
        ),
    }[case]
    key = uuid4()
    with monkeypatch.context() as older:
        older.setattr(mutations, "_UNREADABLE", re.compile("(?!)"))
        first = _call(service, method, command, key)
    assert isinstance(first, Committed)
    before = _stored(tmp_path)

    newer = _tighten(_service(tmp_path))
    again = _call(newer, method, command, key)
    assert isinstance(again, Replayed)
    assert again.value == first.value
    assert again.mutation_receipt == first.mutation_receipt

    # Content the rules now refuse is refused under any key, the used one
    # included, and its digest is kept nowhere. A clean change conflicts.
    for retry, changed in ((uuid4(), command), (uuid4(), refused), (key, refused)):
        denied = _call(newer, method, changed, retry)
        assert isinstance(denied, Rejected) and denied.failure.code == code
    conflict = _call(newer, method, clean, key)
    assert isinstance(conflict, Rejected)
    assert conflict.failure.code == "idempotency_conflict"
    events = _events(tmp_path)
    assert _digest(tmp_path, command) in events
    assert _digest(tmp_path, refused) not in events
    assert "legacy" not in events

    _revoke(tmp_path, f._SECOND_GRANT_ID)
    for changed in (command, refused, clean):
        denied = _call(newer, method, changed, key)
        assert isinstance(denied, Rejected)
        assert denied.failure.code == "authorisation_denied"
    assert _stored(tmp_path) == before


def test_operations_without_content_repeat_under_a_stricter_rule(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    service, sid, _, _ = _start(tmp_path, api)
    visit = _call(service, "issue_visit", api.IssueVisit(f._SCOPE, sid))
    calls = [
        (method, command, uuid4())
        for method, command in (
            ("open", api.OpenSession(f._SCOPE, uuid4(), Classification.INTERNAL)),
            ("begin", api.BeginTurn(f._SCOPE, sid, uuid4(), uuid4())),
            ("issue_visit", api.IssueVisit(f._SCOPE, sid)),
            (
                "acknowledge_visit",
                api.AcknowledgeVisit(f._SCOPE, sid, visit.value.visit_id),
            ),
        )
    ]
    first = [_call(service, *call) for call in calls]
    assert all(isinstance(outcome, Committed) for outcome in first)
    before = _stored(tmp_path)
    newer = _tighten(_service(tmp_path))
    again = [_call(newer, *call) for call in calls]
    assert all(isinstance(outcome, Replayed) for outcome in again)
    assert [o.value for o in again] == [o.value for o in first]
    assert _stored(tmp_path) == before


def test_repeat_of_a_refused_preparation_is_checked_afresh(
    catalogue: Catalogue, tmp_path: Path, api: ModuleType
) -> None:
    """A refusal reserves nothing, so the rule of the day decides."""
    _, sid, tid, attempt = _start(tmp_path, api)
    command = api.PrepareTurn(f._SCOPE, sid, tid, attempt, "legacy output", ())
    key, newer = uuid4(), _tighten(_service(tmp_path))
    for _ in range(2):
        refused = _call(newer, "prepare", command, key)
        assert isinstance(refused, Rejected)
        assert refused.failure.code == "secret_rejected"
    assert _digest(tmp_path, command) not in _events(tmp_path)
    assert isinstance(_call(_service(tmp_path), "prepare", command, key), Committed)


@pytest.mark.parametrize("case", ["list", "naive"])
def test_repeat_with_another_shape_is_refused_not_replayed(
    catalogue: Catalogue,
    tmp_path: Path,
    api: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Both changed commands have the stored command's canonical bytes."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        service, sid, tid, attempt = _start(tmp_path, api)
        observation = api.DurableObservation("safe", observed_at=f._NOW)
        command = api.PrepareTurn(f._SCOPE, sid, tid, attempt, "ok", (observation,))
        key = uuid4()
        assert isinstance(_call(service, "prepare", command, key), Committed)
        naive = replace(observation, observed_at=f._NOW.replace(tzinfo=None))
        changed = replace(
            command, observations=[observation] if case == "list" else (naive,)
        )
        assert _digest(tmp_path, changed) == _digest(tmp_path, command)
        refused = _call(service, "prepare", changed, key)
        assert isinstance(refused, Rejected)
        assert refused.failure.code == "invalid_request"
    finally:
        monkeypatch.undo()
        time.tzset()
