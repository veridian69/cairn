"""Independent verification of real session history, including crash boundaries."""

import hashlib
import json
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4, uuid5

import pytest
import test_verification as f
from support import tamper
from support.catalogue_fixture import Catalogue

from cairn.authority import session_types as api
from cairn.authority.custody import FactDraft, SourceType
from cairn.authority.gate import Actor
from cairn.authority.mutations import CairnAuthority, IngestAssertion
from cairn.authority.session_codec import encode
from cairn.authority.sessions import CairnSessions
from cairn.catalogue import session_verification
from cairn.catalogue.audit import (
    ActionKind,
    Classification,
    Scope,
    ScopeSegment,
    parse_canonical_audit_bytes,
)
from cairn.catalogue.session_verification import (
    SessionVerificationError,
    verify_sessions,
)
from cairn.catalogue.store import CatalogueStore, StoreConnection, StoreError
from cairn.catalogue.transactions import (
    CatalogueTransactions,
    Committed,
    MutationReceipt,
    Rejected,
)
from cairn.catalogue.verification import VerificationError
from cairn.screening import SecretScreen

# The tests' own statements, which a PostgreSQL store accepts through the
# fixture's extended registry, besides the shared seeds' (``f.TEST_SHAPES``).
TEST_SHAPES = (*f.TEST_SHAPES, "SELECT canonical_event FROM audit_events")
SITE = "tests/catalogue/test_session_verification.py"
SCOPE = Scope("local", ())
ACTOR = Actor(f._MANAGER_ID, f._MANAGER_CREDENTIAL_ID)


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def _service(store: CatalogueStore) -> CairnSessions:
    tx = CatalogueTransactions(
        store,
        writer_gate=threading.Lock(),
        clock=lambda: f.NOW,
        uuid_factory=uuid4,
    )
    screen = SecretScreen()
    authority = CairnAuthority(store, tx, lambda: f.NOW, uuid4, True, screen)
    return CairnSessions(store, tx, lambda: f.NOW, uuid4, screen, authority)


def _call(service: CairnSessions, method: str, command: Any) -> Any:
    result = getattr(service, method)(
        ACTOR, command, idempotency_key=uuid4(), correlation_id=uuid4()
    )
    assert isinstance(result, Committed), result
    return result


def _seed(
    catalogue: Catalogue, *, empty: bool = False
) -> tuple[CairnSessions, UUID, UUID]:
    """The authority catalogue ``c`` with one more grant for the manager,
    and a prepared turn, through a store on either backend."""
    catalogue.extend(TEST_SHAPES, SITE)
    f._seed_authority_catalogue(catalogue, "c")
    with catalogue.store("c").write() as tx:
        f.insert_grant(
            tx,
            uuid4(),
            f._MANAGER_ID,
            scope_segments="[]",
            operations='["ingest","retrieve"]',
            read_clearance="restricted",
            write_classifications='["internal"]',
            created_at="2026-08-05T12:00:00.000000Z",
        )
        tx.commit()
    service = _service(catalogue.store("c"))
    sid, tid, attempt = uuid4(), uuid4(), uuid4()
    _call(service, "open", api.OpenSession(SCOPE, sid, Classification.INTERNAL))
    _call(service, "begin", api.BeginTurn(SCOPE, sid, tid, attempt))
    _call(
        service,
        "prepare",
        api.PrepareTurn(
            SCOPE,
            sid,
            tid,
            attempt,
            "A completed response",
            ()
            if empty
            else (
                api.DurableObservation("First observation"),
                api.DurableObservation("Second observation"),
            ),
        ),
    )
    return service, sid, tid


# An edit of a ``data`` block: a statement with its parameters, or a
# function of the block's connection for a read, a computation and a write.
Edit = tuple[str, tuple[Any, ...]] | Callable[[tamper.TamperConnection], None]


def _apply(c: tamper.TamperConnection, edit: Edit) -> None:
    if callable(edit):
        edit(c)
    else:
        c.execute(*edit)


def _wrong_observation(c: tamper.TamperConnection) -> None:
    for mid, payload in c.execute(
        "SELECT mutation_id,payload FROM memory_session_preparations"
    ).fetchall():
        c.execute(
            "UPDATE memory_session_preparations SET payload=? WHERE mutation_id=?",
            (
                bytes(payload).replace(b"First observation", b"Wrong observation"),
                mid,
            ),
        )


def _impossible_observation_date(c: tamper.TamperConnection) -> None:
    ((payload,),) = c.execute(
        "SELECT payload FROM memory_session_preparations"
    ).fetchall()
    altered = payload.replace(
        b'"observed_at":null', b'"observed_at":"2026-02-30T12:00:00.000000Z"', 1
    )
    c.execute("UPDATE memory_session_preparations SET payload=?", (altered,))


def _contradicting_abandonment(c: tamper.TamperConnection) -> None:
    for sid, tid, mid in c.execute(
        "SELECT session_id,turn_id,mutation_id FROM memory_session_preparations"
    ).fetchall():
        c.execute(
            "INSERT INTO memory_session_abandonments "
            "(session_id,turn_id,reason,mutation_id) VALUES (?,?,?,?)",
            (sid, tid, tamper.utf8("contradiction"), mid),
        )


def _refused(catalogue: Catalogue) -> None:
    """The catalogue is refused for its sessions. The code is pinned: on
    PostgreSQL any ``VerificationError`` would also pass a run that could
    not reach the catalogue at all (``catalogue_unavailable``)."""
    with pytest.raises(VerificationError) as caught:
        catalogue.verify("c", f.INSTANCE_ID)
    assert caught.value.code == "session_integrity_invalid"


@pytest.mark.parametrize(
    "edit",
    [
        ("UPDATE memory_sessions SET classification='public'", ()),
        (
            "UPDATE memory_sessions SET principal_id='cccccccc-cccc-4ccc-8ccc-cccccccccccc'",
            (),
        ),
        (
            'UPDATE memory_sessions SET scope_segments=\'[{"id":"different","kind":"job"}]\'',
            (),
        ),
        (
            "UPDATE memory_sessions SET instance_id='99999999-9999-4999-8999-999999999999'",
            (),
        ),
        (
            "UPDATE memory_session_turns SET attempt_id='99999999-9999-4999-8999-999999999999'",
            (),
        ),
        ("UPDATE memory_session_preparations SET payload_digest=?", (bytes(32),)),
        _wrong_observation,
        (
            "UPDATE memory_session_operations SET command_digest=? WHERE operation='session-begin'",
            (bytes(32),),
        ),
        _contradicting_abandonment,
        (
            "UPDATE memory_session_operations "
            "SET recorded_at='2026-02-30T12:00:00.000000Z'",
            (),
        ),
        _impossible_observation_date,
    ],
)
def test_rejects_session_context_and_preparation_corruption(
    catalogue: Catalogue, edit: Edit
) -> None:
    _seed(catalogue)
    catalogue.verify("c", f.INSTANCE_ID)
    with catalogue.tamper("c", "data") as c:
        _apply(c, edit)
    _refused(catalogue)


@pytest.mark.parametrize(
    "document",
    ["[" * 100_000 + "]" * 100_000, "[" + "1" * 5_000 + "]"],
    ids=["deep", "huge"],
)
def test_an_unparsable_session_scope_is_the_session_phases_own(
    catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch, document: str
) -> None:
    """Stored JSON the parser itself gives up on, with RecursionError and
    with ValueError. The value is put in the row as it is read: no one
    tamper mode defeats both the column's CHECK and its trigger."""
    _seed(catalogue)
    real = session_verification.table_rows

    def rows(connection: StoreConnection, table: str) -> list[dict[str, Any]]:
        found = real(connection, table)
        if table == "memory_sessions":
            for row in found:
                row["scope_segments"] = document
        return found

    monkeypatch.setattr(session_verification, "table_rows", rows)
    _refused(catalogue)


@pytest.mark.parametrize(
    "edit",
    [
        ("DELETE FROM memory_session_commit_claims", ()),
        ("UPDATE memory_session_commit_claims SET command_digest=?", (bytes(32),)),
        ("UPDATE memory_session_terminals SET command_digest=?", (bytes(32),)),
        (
            "UPDATE idempotency_records SET result_schema='unrecognised/v1' WHERE operation='ingest'",
            (),
        ),
        (
            "UPDATE memory_session_terminals SET custody_event_id=(SELECT original_event_id FROM idempotency_records WHERE operation='session-open')",
            (),
        ),
        ("UPDATE facts SET body=?", (tamper.utf8("altered observation"),)),
        ("UPDATE facts SET trust='validated'", ()),
        ("UPDATE assertions SET source_type='human'", ()),
        (
            "UPDATE memory_session_terminals "
            "SET recorded_at='2026-02-30T12:00:00.000000Z'",
            (),
        ),
    ],
)
def test_rejects_claim_and_actual_custody_corruption(
    catalogue: Catalogue, edit: Edit
) -> None:
    service, sid, tid = _seed(catalogue)
    _call(service, "commit", api.CommitTurn(SCOPE, sid, tid))
    catalogue.verify("c", f.INSTANCE_ID)
    with catalogue.tamper("c", "data") as c:
        _apply(c, edit)
    _refused(catalogue)


@pytest.mark.parametrize(
    "field,value",
    [
        ("state", "started"),
        ("turn_count", 200),
        ("prepared_bytes", 0),
        ("acknowledged_watermark", 90),
        ("response", "fabricated response"),
        ("custody_idempotency_key", "99999999-9999-4999-8999-999999999999"),
        (
            "custody_result",
            {
                "assertion_id": "99999999-9999-4999-8999-999999999999",
                "fact_ids": [],
                "evidence_id": None,
            },
        ),
    ],
)
def test_rejects_rehashed_terminal_snapshot(
    catalogue: Catalogue, field: str, value: Any
) -> None:
    service, sid, tid = _seed(catalogue)
    _call(service, "commit", api.CommitTurn(SCOPE, sid, tid))
    with catalogue.tamper("c", "data") as c:
        mid, raw = c.execute(
            "SELECT mutation_id,result FROM memory_session_terminals"
        ).fetchone()
        document = json.loads(bytes(raw))
        document["snapshot"][field] = value
        changed = _canonical(document)
        c.execute("UPDATE memory_session_terminals SET result=?", (changed,))
        c.execute(
            "UPDATE idempotency_records SET result_bytes=?,result_digest=? WHERE mutation_id=?",
            (changed, hashlib.sha256(changed).digest(), mid),
        )
    _refused(catalogue)


@pytest.mark.parametrize(
    "phase", ["prepared", "claim", "custody", "committed", "skipped"]
)
def test_recoverable_phases_verify_and_recover(
    catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    service, sid, tid = _seed(catalogue, empty=phase == "skipped")
    if phase in ("committed", "skipped"):
        _call(service, "commit", api.CommitTurn(SCOPE, sid, tid))
    elif phase in ("claim", "custody"):
        ingest = service._authority.ingest

        def crash(*args: Any, **kwargs: Any) -> Any:
            if phase == "custody":
                ingest(*args, **kwargs)
            raise RuntimeError("simulated process loss")

        with monkeypatch.context() as patch:
            patch.setattr(service._authority, "ingest", crash)
            with pytest.raises(RuntimeError, match="simulated process loss"):
                _call(service, "commit", api.CommitTurn(SCOPE, sid, tid))
    catalogue.verify("c", f.INSTANCE_ID)
    if phase in ("prepared", "claim", "custody"):
        result = _call(
            _service(catalogue.store("c")), "commit", api.CommitTurn(SCOPE, sid, tid)
        )
        assert result.value.state == "committed"
    assert catalogue.verify("c", f.INSTANCE_ID).fact_count == (
        0 if phase == "skipped" else 2
    )


def test_historical_results_survive_later_turns_and_visits(
    catalogue: Catalogue,
) -> None:
    service, sid, tid = _seed(catalogue)
    _call(service, "commit", api.CommitTurn(SCOPE, sid, tid))
    _call(service, "begin", api.BeginTurn(SCOPE, sid, uuid4(), uuid4()))
    visits = [
        _call(service, "issue_visit", api.IssueVisit(SCOPE, sid)).value
        for _ in range(2)
    ]
    for visit in reversed(visits):
        _call(
            service,
            "acknowledge_visit",
            api.AcknowledgeVisit(SCOPE, sid, visit.visit_id),
        )
    catalogue.verify("c", f.INSTANCE_ID)


def test_open_ended_validity_with_only_end_is_valid(catalogue: Catalogue) -> None:
    service, sid, _ = _seed(catalogue)
    tid, attempt = uuid4(), uuid4()
    _call(service, "begin", api.BeginTurn(SCOPE, sid, tid, attempt))
    _call(
        service,
        "prepare",
        api.PrepareTurn(
            SCOPE,
            sid,
            tid,
            attempt,
            "Response",
            (
                api.DurableObservation(
                    "Observation with an end", valid_to=f.NOW + timedelta(days=1)
                ),
            ),
        ),
    )
    _call(service, "commit", api.CommitTurn(SCOPE, sid, tid))
    catalogue.verify("c", f.INSTANCE_ID)


def test_session_operation_replays_remain_valid(catalogue: Catalogue) -> None:
    service, sid, tid = _seed(catalogue)
    key = uuid4()
    for _ in range(2):
        service.commit(
            ACTOR,
            api.CommitTurn(SCOPE, sid, tid),
            idempotency_key=key,
            correlation_id=uuid4(),
        )
    catalogue.verify("c", f.INSTANCE_ID)


def test_historical_terminal_without_any_claim_history_is_valid(
    catalogue: Catalogue,
) -> None:
    service, sid, tid = _seed(catalogue)
    snapshot = service.read(
        ACTOR, api.ReadSession(SCOPE, sid, tid), correlation_id=uuid4()
    )
    assert isinstance(snapshot, api.SessionSnapshot)
    # Build a pre-claim terminal using normal ingest and an audited
    # transaction. No claim event or row is produced in this history.
    stable = uuid5(UUID("4e14ee38-0e14-5069-8d36-502c18b1c324"), f"{sid}:{tid}")
    custody = service._authority.ingest(
        ACTOR,
        IngestAssertion(
            SCOPE,
            Classification.INTERNAL,
            SourceType.AGENT_CLAIM,
            tuple(
                FactDraft(o.body, o.valid_from, o.valid_to)
                for o in snapshot.observations
            ),
        ),
        idempotency_key=stable,
        correlation_id=uuid4(),
    )
    assert isinstance(custody, Committed)
    with catalogue.tamper("c") as c:
        mutation_id, payload_digest = c.execute(
            "SELECT mutation_id,payload_digest FROM memory_session_preparations"
        ).fetchone()
        preparation = (mutation_id, bytes(payload_digest))
        draft = parse_canonical_audit_bytes(
            bytes(
                c.execute(
                    "SELECT canonical_event FROM audit_events WHERE action_code='session-prepare'"
                ).fetchone()[0]
            )
        ).draft
    digest = hashlib.sha256(
        _canonical(
            {
                "schema": "cairn.session.commit/v1",
                "operation": "session-commit",
                "command": {
                    "scope": {"realm": "local", "segments": []},
                    "session_id": str(sid),
                    "turn_id": str(tid),
                },
                "principal_id": str(ACTOR.principal_id),
                "preparation_mutation_id": preparation[0],
                "preparation_digest": preparation[1].hex(),
            }
        )
    ).digest()
    key = uuid4()
    row: list[tuple[Any, ...]] = []

    def mutation(tx: Any) -> Any:
        receipt = MutationReceipt(tx.mutation_id, digest)
        result = replace(
            snapshot,
            state="committed",
            operational_receipt=receipt,
            custody_receipt=custody.mutation_receipt,
            custody_result=custody.value,
            custody_audit_receipt=custody.audit_receipt,
            custody_idempotency_key=stable,
        )
        row.append(
            (
                str(sid),
                str(tid),
                preparation[0],
                preparation[1],
                "committed",
                str(tx.mutation_id),
                str(ACTOR.principal_id),
                "session-commit",
                str(key),
                digest,
                "2026-08-05T12:00:00.000000Z",
                encode(result, receipt),
                str(custody.mutation_receipt.mutation_id),
                str(custody.audit_receipt.event_id),
                str(custody.value.assertion_id),
            )
        )
        return result

    from cairn.authority.session_codec import decode

    # The audited transaction writes the event and the idempotency record;
    # the terminal row, which no claim admits, follows in a data block. Each
    # row is what one transaction holding both would have written, and the
    # verifier reads only what is stored.
    terminal = service._transactions.mutate_idempotent(
        replace(draft, action_code="session-commit"),
        principal_id=ACTOR.principal_id,
        operation="session-commit",
        idempotency_key=key,
        command_digest=digest,
        result_schema="cairn.session.snapshot/v1",
        mutation=mutation,
        encode=encode,
        decode=decode,
    )
    assert isinstance(terminal, Committed)
    with catalogue.tamper("c", "data") as c:
        c.execute(
            "INSERT INTO memory_session_terminals (session_id,turn_id,"
            "preparation_mutation_id,preparation_digest,state,mutation_id,"
            "principal_id,operation,idempotency_key,command_digest,recorded_at,"
            "result,custody_mutation_id,custody_event_id,custody_assertion_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            row[0],
        )
    catalogue.verify("c", f.INSTANCE_ID)


def test_deleted_claim_and_idempotency_cannot_masquerade_as_legacy(
    catalogue: Catalogue,
) -> None:
    service, sid, tid = _seed(catalogue)
    _call(service, "commit", api.CommitTurn(SCOPE, sid, tid))
    with catalogue.tamper("c", "data") as c:
        c.execute("DELETE FROM memory_session_commit_claims")
        c.execute(
            "DELETE FROM idempotency_records WHERE operation='session-commit-claim'"
        )
    with pytest.raises(VerificationError, match="session_integrity_invalid"):
        catalogue.verify("c", f.INSTANCE_ID)


def test_verifier_runs_without_loading_producer_or_transport(
    catalogue: Catalogue,
) -> None:
    service, sid, tid = _seed(catalogue)
    _call(service, "commit", api.CommitTurn(SCOPE, sid, tid))
    f.verify_in_fresh_process(catalogue, fact_count=2)


@pytest.mark.parametrize(
    "field,value",
    [
        ("response", "é" * 16385),
        (
            "observations",
            [
                {
                    "body": "é" * 2049,
                    "valid_from": None,
                    "valid_to": None,
                    "observed_at": None,
                }
            ],
        ),
        (
            "observations",
            [
                {
                    "body": "Observation",
                    "valid_from": None,
                    "valid_to": None,
                    "observed_at": None,
                }
            ]
            * 9,
        ),
        (
            "observations",
            [
                {
                    "body": "Observation",
                    "valid_from": "2026-08-06T00:00:00.000000Z",
                    "valid_to": "2026-08-05T00:00:00.000000Z",
                    "observed_at": None,
                }
            ],
        ),
        (
            "observations",
            [
                {
                    "body": "One",
                    "valid_from": None,
                    "valid_to": None,
                    "observed_at": "2026-08-05T00:00:00.000000Z",
                },
                {
                    "body": "Two",
                    "valid_from": None,
                    "valid_to": None,
                    "observed_at": None,
                },
            ],
        ),
    ],
)
def test_independent_limits_even_when_producer_accepts_bad_output(
    catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch, field: str, value: Any
) -> None:
    service, sid, _ = _seed(catalogue)
    tid, attempt = uuid4(), uuid4()
    _call(service, "begin", api.BeginTurn(SCOPE, sid, tid, attempt))
    original = service._payload

    def faulty_encoder(*args: Any, **kwargs: Any) -> bytes:
        document = json.loads(original(*args, **kwargs))
        document["command"][field] = value
        return _canonical(document)

    monkeypatch.setattr(service, "_payload", faulty_encoder)
    _call(
        service,
        "prepare",
        api.PrepareTurn(
            SCOPE,
            sid,
            tid,
            attempt,
            "Response",
            (api.DurableObservation("Observation"),),
        ),
    )
    # All operation digests, results and audit hashes are real and consistent.
    # The offline verifier must still reject a faulty producer's output.
    with pytest.raises(VerificationError, match="session_integrity_invalid"):
        catalogue.verify("c", f.INSTANCE_ID)


def test_abandon_replacement_and_late_claim_are_valid(catalogue: Catalogue) -> None:
    service, sid, tid = _seed(catalogue)
    abandoned = uuid4()
    _call(service, "begin", api.BeginTurn(SCOPE, sid, abandoned, uuid4()))
    _call(
        service,
        "abandon",
        api.AbandonTurn(SCOPE, sid, abandoned, "Interrupted before preparation"),
    )
    _call(service, "begin", api.BeginTurn(SCOPE, sid, uuid4(), uuid4(), abandoned))
    _call(service, "commit", api.CommitTurn(SCOPE, sid, tid))
    # A second caller can claim after terminal but cannot create another one.
    service.commit(
        ACTOR,
        api.CommitTurn(SCOPE, sid, tid),
        idempotency_key=uuid4(),
        correlation_id=uuid4(),
    )
    catalogue.verify("c", f.INSTANCE_ID)
    with catalogue.tamper("c", "data") as c:
        c.execute(
            "UPDATE memory_session_turns SET replaces_turn_id=? WHERE replaces_turn_id IS NOT NULL",
            (str(tid),),
        )
    with pytest.raises(VerificationError, match="session_integrity_invalid"):
        catalogue.verify("c", f.INSTANCE_ID)


def test_visit_dates_can_roll_back_with_consistent_audited_results(
    catalogue: Catalogue,
) -> None:
    service, sid, _ = _seed(catalogue)
    _call(service, "issue_visit", api.IssueVisit(SCOPE, sid))
    second = _call(service, "issue_visit", api.IssueVisit(SCOPE, sid)).value
    _call(
        service, "acknowledge_visit", api.AcknowledgeVisit(SCOPE, sid, second.visit_id)
    )
    earlier = "2026-08-04T12:00:00.000000Z"
    with catalogue.tamper("c", "data") as c:
        c.execute(
            "UPDATE memory_session_visits SET issued_at=? WHERE watermark=2", (earlier,)
        )
        for mid, raw in c.execute(
            "SELECT mutation_id,result_bytes FROM idempotency_records WHERE operation IN ('session-issue-visit','session-acknowledge-visit')"
        ).fetchall():
            document = json.loads(bytes(raw))
            if document["snapshot"]["visit_watermark"] == 2:
                document["snapshot"]["visit_at"] = earlier
            if document["snapshot"]["acknowledged_watermark"] == 2:
                document["snapshot"]["acknowledged_at"] = earlier
            data = _canonical(document)
            c.execute(
                "UPDATE idempotency_records SET result_bytes=?,result_digest=? WHERE mutation_id=?",
                (data, hashlib.sha256(data).digest(), mid),
            )
    catalogue.verify("c", f.INSTANCE_ID)


@pytest.mark.parametrize(
    "field,value",
    [
        ("action_code", "session-open"),
        ("principal_id", f._WORKLOAD_ID),
        ("command_digest", bytes(32)),
        ("replay_of_mutation_id", UUID("99999999-9999-4999-8999-999999999999")),
    ],
)
def test_session_replay_audit_must_bind_original_operation(
    catalogue: Catalogue, field: str, value: Any
) -> None:
    service, sid, tid = _seed(catalogue)
    key = uuid4()
    for _ in range(2):
        service.commit(
            ACTOR,
            api.CommitTurn(SCOPE, sid, tid),
            idempotency_key=key,
            correlation_id=uuid4(),
        )
    with catalogue.store("c").read() as c:
        events = {
            str(e.event_id): e
            for (raw,) in c.execute("SELECT canonical_event FROM audit_events")
            for e in (parse_canonical_audit_bytes(raw),)
        }
        event = next(
            e
            for e in events.values()
            if e.draft.action_code == "session-commit"
            and e.draft.replay_of_mutation_id is not None
        )
        events[str(event.event_id)] = replace(
            event, draft=replace(event.draft, **{field: value})
        )
        with pytest.raises(SessionVerificationError):
            verify_sessions(c, f.INSTANCE_ID, events)


def test_scope_encoding_must_not_drop_unknown_members(catalogue: Catalogue) -> None:
    service, _, _ = _seed(catalogue)
    sid = uuid4()
    _call(
        service,
        "open",
        api.OpenSession(
            Scope("local", (ScopeSegment("job", "job-1"),)),
            sid,
            Classification.INTERNAL,
        ),
    )
    with catalogue.tamper("c", "data") as c:
        c.execute(
            "UPDATE memory_sessions SET scope_segments=? WHERE session_id=?",
            ('[{"extra":"silently ignored","id":"job-1","kind":"job"}]', str(sid)),
        )
    with pytest.raises(VerificationError, match="session_integrity_invalid"):
        catalogue.verify("c", f.INSTANCE_ID)


@pytest.mark.parametrize("action", ["session-prepare", "ingest"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("source_scope", SCOPE),
        ("target_scope", SCOPE),
        ("action_kind", ActionKind.ADMINISTRATION),
    ],
)
def test_audit_action_and_scope_roles_match_the_actual_operation(
    catalogue: Catalogue,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    field: str,
    value: Any,
) -> None:
    service, sid, tid = _seed(catalogue)
    ingest = service._authority.ingest

    def crash(*args: Any, **kwargs: Any) -> Any:
        ingest(*args, **kwargs)
        raise RuntimeError("custody gap")

    monkeypatch.setattr(service._authority, "ingest", crash)
    with pytest.raises(RuntimeError, match="custody gap"):
        _call(service, "commit", api.CommitTurn(SCOPE, sid, tid))
    with catalogue.store("c").read() as c:
        events = {
            str(e.event_id): e
            for (raw,) in c.execute("SELECT canonical_event FROM audit_events")
            for e in (parse_canonical_audit_bytes(raw),)
        }
        event = next(e for e in events.values() if e.draft.action_code == action)
        # An administration event carries no custody digest.
        changes = {"custody_digest": None, field: value}
        events[str(event.event_id)] = replace(
            event, draft=replace(event.draft, **changes)
        )
        with pytest.raises(SessionVerificationError):
            verify_sessions(c, f.INSTANCE_ID, events)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE memory_session_visits SET watermark=watermark+3",
        "UPDATE memory_session_visits SET issued_at='2026-08-04T12:00:00.000000Z'",
        "DELETE FROM memory_session_acknowledgements",
        "UPDATE memory_session_visits SET issued_at='2026-02-30T12:00:00.000000Z'",
    ],
)
def test_rejects_visit_audit_and_ordinal_corruption(
    catalogue: Catalogue, sql: str
) -> None:
    service, sid, _ = _seed(catalogue)
    visit = _call(service, "issue_visit", api.IssueVisit(SCOPE, sid)).value
    _call(
        service, "acknowledge_visit", api.AcknowledgeVisit(SCOPE, sid, visit.visit_id)
    )
    with catalogue.tamper("c", "data") as c:
        c.execute(sql)
    _refused(catalogue)


def _custody_gap(
    catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch
) -> tuple[UUID, UUID]:
    service, sid, tid = _seed(catalogue)
    ingest = service._authority.ingest

    def crash(*args: Any, **kwargs: Any) -> Any:
        result = ingest(*args, **kwargs)
        assert isinstance(result, Committed)
        raise RuntimeError("lost custody acknowledgement")

    with monkeypatch.context() as patch:
        patch.setattr(service._authority, "ingest", crash)
        with pytest.raises(RuntimeError, match="lost custody acknowledgement"):
            _call(service, "commit", api.CommitTurn(SCOPE, sid, tid))
    return sid, tid


@pytest.mark.parametrize(
    ("damage", "code"),
    [
        (
            "DELETE FROM idempotency_records WHERE operation='ingest'",
            "idempotency_invalid",
        ),
        (
            "UPDATE idempotency_records SET operation='other-operation' WHERE operation='ingest'",
            "session_integrity_invalid",
        ),
    ],
)
def test_audited_custody_gap_cannot_lose_its_ingest_record(
    catalogue: Catalogue,
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
    code: str,
) -> None:
    sid, tid = _custody_gap(catalogue, monkeypatch)
    assert catalogue.verify("c", f.INSTANCE_ID).fact_count == 2
    with catalogue.tamper("c", "data") as c:
        c.execute(damage)
    with pytest.raises(VerificationError, match=code):
        # Recovery verifies first. If verification accepts the damaged
        # history, the recovery call would create two more facts.
        catalogue.verify("c", f.INSTANCE_ID)
        _call(_service(catalogue.store("c")), "commit", api.CommitTurn(SCOPE, sid, tid))
    with catalogue.tamper("c") as c:
        assert c.execute("SELECT count(*) FROM facts").fetchone() == (2,)


@pytest.mark.parametrize("empty", [False, True])
def test_existing_different_ingest_key_is_a_valid_runtime_conflict(
    catalogue: Catalogue, empty: bool
) -> None:
    service, sid, tid = _seed(catalogue, empty=empty)
    stable = uuid5(UUID("4e14ee38-0e14-5069-8d36-502c18b1c324"), f"{sid}:{tid}")
    existing = service._authority.ingest(
        ACTOR,
        IngestAssertion(
            SCOPE,
            Classification.INTERNAL,
            SourceType.AGENT_CLAIM,
            (FactDraft("A different existing command", None, None),),
        ),
        idempotency_key=stable,
        correlation_id=uuid4(),
    )
    assert isinstance(existing, Committed)
    result = service.commit(
        ACTOR,
        api.CommitTurn(SCOPE, sid, tid),
        idempotency_key=uuid4(),
        correlation_id=uuid4(),
    )
    if empty:
        assert isinstance(result, Committed) and result.value.state == "skipped"
    else:
        assert (
            isinstance(result, Rejected)
            and result.failure.code.value == "idempotency_conflict"
        )
    assert catalogue.verify("c", f.INSTANCE_ID).fact_count == 1
    recovered = _service(catalogue.store("c")).commit(
        ACTOR,
        api.CommitTurn(SCOPE, sid, tid),
        idempotency_key=uuid4(),
        correlation_id=uuid4(),
    )
    assert isinstance(recovered, Rejected)
    assert catalogue.verify("c", f.INSTANCE_ID).fact_count == 1


def test_matching_ingest_before_preparation_can_be_replayed(
    catalogue: Catalogue,
) -> None:
    service, sid, _ = _seed(catalogue)
    tid, attempt = uuid4(), uuid4()
    _call(service, "begin", api.BeginTurn(SCOPE, sid, tid, attempt))
    stable = uuid5(UUID("4e14ee38-0e14-5069-8d36-502c18b1c324"), f"{sid}:{tid}")
    existing = service._authority.ingest(
        ACTOR,
        IngestAssertion(
            SCOPE,
            Classification.INTERNAL,
            SourceType.AGENT_CLAIM,
            (FactDraft("Existing matching observation", None, None),),
        ),
        idempotency_key=stable,
        correlation_id=uuid4(),
    )
    assert isinstance(existing, Committed)
    _call(
        service,
        "prepare",
        api.PrepareTurn(
            SCOPE,
            sid,
            tid,
            attempt,
            "Response",
            (api.DurableObservation("Existing matching observation"),),
        ),
    )
    assert catalogue.verify("c", f.INSTANCE_ID).fact_count == 1
    result = _call(service, "commit", api.CommitTurn(SCOPE, sid, tid))
    assert result.value.custody_receipt == existing.mutation_receipt
    assert catalogue.verify("c", f.INSTANCE_ID).fact_count == 1


@pytest.mark.parametrize(
    ("damage", "code"),
    [
        (
            "DELETE FROM idempotency_records WHERE operation='ingest'",
            "idempotency_invalid",
        ),
        (
            "UPDATE idempotency_records SET operation='other-operation' WHERE operation='ingest'",
            "session_integrity_invalid",
        ),
    ],
)
def test_duplicate_custody_after_bypassed_verification_stays_invalid(
    catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch, damage: str, code: str
) -> None:
    sid, tid = _custody_gap(catalogue, monkeypatch)
    with catalogue.tamper("c", "data") as c:
        c.execute(damage)
    # Bypass the verification gate to check that a later verifier can
    # still detect the damage after recovery wrote duplicate custody.
    _call(_service(catalogue.store("c")), "commit", api.CommitTurn(SCOPE, sid, tid))
    with catalogue.tamper("c") as c:
        assert c.execute("SELECT count(*) FROM facts").fetchone() == (4,)
    with pytest.raises(VerificationError, match=code):
        catalogue.verify("c", f.INSTANCE_ID)


def test_a_damaged_abandonment_is_judged_by_the_reason_in_its_result(
    catalogue: Catalogue,
) -> None:
    """And it is told to the session's owner alone."""
    service, sid, _ = _seed(catalogue)
    turn = uuid4()
    _call(service, "begin", api.BeginTurn(SCOPE, sid, turn, uuid4()))
    _call(service, "abandon", api.AbandonTurn(SCOPE, sid, turn, "Interrupted"))
    read = api.ReadSession(SCOPE, sid, turn)
    other, correlation = Actor(uuid4(), ACTOR.credential_id), uuid4()

    def refused() -> object:
        result = service.read(other, read, correlation_id=correlation)
        assert isinstance(result, Rejected)
        return result.failure

    intact = refused()
    with catalogue.tamper("c", "data") as c:
        c.execute("UPDATE memory_session_abandonments SET reason=?", (b"\xff",))
    assert refused() == intact
    with pytest.raises(StoreError, match="^store_value_unreadable$"):
        service.read(ACTOR, read, correlation_id=uuid4())
    with pytest.raises(VerificationError, match="stored_text_unreadable"):
        catalogue.verify("c", f.INSTANCE_ID)
    with catalogue.tamper("c", "data") as c:
        mid, raw = c.execute(
            "SELECT mutation_id, result_bytes FROM idempotency_records "
            "WHERE operation='session-abandon'"
        ).fetchone()
        document = json.loads(raw)
        document["snapshot"]["abandonment_reason"] = "Another reason"
        changed = _canonical(document)
        c.execute(
            "UPDATE idempotency_records SET result_bytes=?, result_digest=? "
            "WHERE mutation_id=?",
            (changed, hashlib.sha256(changed).digest(), mid),
        )
    _refused(catalogue)
