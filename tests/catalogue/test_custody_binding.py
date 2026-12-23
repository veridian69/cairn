"""The custody digest (``cairn.catalogue.custody_binding``): its bytes, the
events every writer binds, and the verifier's comparison of each with the rows
and the stored result it covers."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from support.catalogue_fixture import Catalogue
from support.stored_texts import (
    DAMAGE,
    STORED_TEXTS,
    require_bound,
    write_every_text,
)
from support.tamper import connect as pg_connect
from test_pg_verifier import _grant_at_root
from test_verification import (
    _CUSTODY_AGENT_ID,
    _CUSTODY_CREDENTIAL_ID,
    INSTANCE_ID,
    NOW,
    _copier,
    _seed_custody_catalogue,
    bind_nothing,
)

from cairn.authority.custody import MAX_BATCH_FACTS, FactDraft, SourceType
from cairn.authority.gate import Actor
from cairn.authority.mutations import (
    CairnAuthority,
    Descriptors,
    IngestAssertion,
    InvalidateFacts,
    PromoteFacts,
    Supersede,
)
from cairn.catalogue import (
    custody_binding,
    postgres_store,
    transactions,
    verification,
)
from cairn.catalogue.audit import (
    ActionKind,
    AuditDraft,
    AuditEvent,
    ChainKind,
    Classification,
    Outcome,
    Scope,
    ScopeSegment,
    canonical_audit_bytes,
    commits_custody,
    parse_canonical_audit_bytes,
)
from cairn.catalogue.custody_binding import (
    READ_ROWS,
    StoredResult,
    covered_rows,
    custody_digest,
    read_rows,
)
from cairn.catalogue.transactions import (
    CatalogueTransactionError,
    CatalogueTransactions,
    Committed,
    Rejected,
    Replayed,
)
from cairn.catalogue.verification import (
    StoredText,
    TextHashError,
    UnreadableTextError,
    VerificationError,
    VerificationReport,
    verify_store,
)
from cairn.screening import SecretScreen

# --- The bytes ----------------------------------------------------------------

_ASSERTION = "11111111-1111-4111-8111-111111111111"
_FACTS = (
    "22222222-2222-4222-8222-222222222222",
    "33333333-3333-4333-8333-333333333333",
)
_MUTATION = "44444444-4444-4444-8444-444444444444"
_PRINCIPAL = "55555555-5555-4555-8555-555555555555"
_EVIDENCE = "66666666-6666-4666-8666-666666666666"
_T1 = "2026-08-05T12:00:00.000000Z"
_T2 = "2026-08-06T12:00:00.000000Z"
_SEGMENTS = '[{"id":"zürich","kind":"job"}]'


class _Rows:
    """A connection that answers each table's read with fixed rows, in an
    order the digest must not depend on."""

    def __init__(self, **tables: list[tuple[object, ...]]) -> None:
        self._tables = tables

    def execute(self, sql: str, parameters: tuple[object, ...] = ()) -> Any:
        table = sql.split("FROM ")[1].split()[0]
        rows = [row for row in self._tables[table] if row[0] in parameters]
        return SimpleNamespace(fetchall=lambda: rows)


_GOLDEN_ROWS = _Rows(
    assertions=[
        (
            _ASSERTION,
            "local",
            _SEGMENTS,
            "internal",
            "human",
            _PRINCIPAL,
            None,
            '{"run":"1"}',
            _T1,
        )
    ],
    facts=[
        (
            _FACTS[1],
            "local",
            "[]",
            bytes(range(32)),
            "validated",
            "public",
            None,
            _FACTS[0],
            _PRINCIPAL,
            _EVIDENCE,
            _T1,
            _T2,
            _T2,
        ),
        (
            _FACTS[0],
            "local",
            _SEGMENTS,
            bytes(32),
            "candidate",
            "internal",
            _ASSERTION,
            None,
            None,
            None,
            None,
            None,
            _T1,
        ),
    ],
    fact_invalidations=[(_FACTS[0], _T2, _PRINCIPAL, _FACTS[1], bytes([255]) * 32)],
)


_RESULT = StoredResult("ingest", "cairn.authority.assertion/v1", bytes([1]) * 32)


def _event_draft(action_code: str, facts: tuple[str, ...], *asserted: str) -> Any:
    promotes = action_code == "promote"
    return AuditDraft(
        chain_kind=ChainKind.REALM,
        chain_identity="local",
        principal_id=UUID(_PRINCIPAL),
        credential_verifier_id=None,
        grant_id=None,
        action_kind=ActionKind.DATA,
        action_code=action_code,
        source_scope=None,
        requested_scope=Scope("local", ()),
        target_scope=None,
        affected_assertion_ids=tuple(map(UUID, asserted)),
        affected_fact_ids=tuple(map(UUID, facts)),
        affected_evidence_ids=(),
        affected_grant_ids=(),
        classification_transition=None,
        trust_transition=None,
        evidence_reference=UUID(_EVIDENCE) if promotes else None,
        evidence_digest=bytes(32) if promotes else None,
        outcome=Outcome.ALLOW,
        reason_code="written",
        correlation_id=UUID(_MUTATION),
        idempotency_key=UUID(_MUTATION),
        mutation_id=UUID(_MUTATION),
        command_digest=bytes(32),
        replay_of_mutation_id=None,
        safe_request_fingerprint=None,
    )


def test_each_line_is_the_rows_canonical_json() -> None:
    stored = read_rows(
        _GOLDEN_ROWS,  # type: ignore[arg-type]
        (
            ("assertions", _ASSERTION),
            ("facts", _FACTS[0]),
            ("fact_invalidations", _FACTS[0]),
            ("facts", _PRINCIPAL),
        ),
    )
    lines = {row: custody_binding._line(columns) for row, columns in stored.items()}
    assert lines == {
        ("assertions", _ASSERTION): (
            '{"assertion_id":"11111111-1111-4111-8111-111111111111",'
            '"classification":"internal","metadata":"{\\"run\\":\\"1\\"}",'
            '"observed_at":null,'
            '"principal_id":"55555555-5555-4555-8555-555555555555",'
            '"realm_id":"local","recorded_at":"2026-08-05T12:00:00.000000Z",'
            '"scope_segments":"[{\\"id\\":\\"zürich\\",\\"kind\\":\\"job\\"}]",'
            '"source_type":"human"}\n'
        ).encode(),
        ("facts", _FACTS[0]): (
            '{"assertion_id":"11111111-1111-4111-8111-111111111111",'
            f'"body_sha256":"{"00" * 32}",'
            '"classification":"internal","derived_from":null,"evidence_id":null,'
            '"fact_id":"22222222-2222-4222-8222-222222222222",'
            '"promoted_by":null,"realm_id":"local",'
            '"recorded_at":"2026-08-05T12:00:00.000000Z",'
            '"scope_segments":"[{\\"id\\":\\"zürich\\",\\"kind\\":\\"job\\"}]",'
            '"trust":"candidate","valid_from":null,"valid_to":null}\n'
        ).encode(),
        ("fact_invalidations", _FACTS[0]): (
            '{"fact_id":"22222222-2222-4222-8222-222222222222",'
            '"invalidated_at":"2026-08-06T12:00:00.000000Z",'
            '"principal_id":"55555555-5555-4555-8555-555555555555",'
            f'"reason_sha256":"{"ff" * 32}",'
            '"superseded_by":"33333333-3333-4333-8333-333333333333"}\n'
        ).encode(),
    }


def test_the_results_line_names_its_operation_and_schema() -> None:
    line = (
        '{"mutation_id":"44444444-4444-4444-8444-444444444444","operation":"ingest",'
        f'"result_schema":"cairn.authority.assertion/v1","result_sha256":"{"01" * 32}"}}\n'
    )
    expected = hashlib.sha256(b"cairn.custody/v1\x00" + line.encode()).digest()
    assert custody_digest((), {}, _MUTATION, _RESULT) == expected


def test_a_line_escapes_only_what_the_contract_names() -> None:
    text = '"\\/\b\t\n\f\r\x01\x1f\x7f\u2028é😀'
    line = custody_binding._line({"b": None, "a": text})
    assert (
        line
        == (
            '{"a":"\\"\\\\/\\b\\t\\n\\f\\r\\u0001\\u001f\x7f\u2028é😀","b":null}\n'
        ).encode()
    )


@pytest.mark.parametrize(
    ("draft", "expected"),
    [
        (
            _event_draft("ingest", _FACTS, _ASSERTION),
            "d4121ae6963ddd7a021b9a6d9979f7160f0529c4e924f035c1438ff10436bdf9",
        ),
        (
            _event_draft("promote", _FACTS[1:]),
            "fe6fe1d0c982520fe275b78b72175400c762a4ec2f39b7c0296d4cdbd0aed27e",
        ),
        (
            _event_draft("invalidate", _FACTS[:1]),
            "158e14f8da92d3891b613ed95449255c02351312db896cabf95c2e34853f5989",
        ),
        (
            _event_draft("ingest", ()),
            "6a18e74262e5d12c678469d5c3f2b561660379cdf2871618dc9ac9b0ade7ce4c",
        ),
    ],
    ids=["ingest", "promote", "invalidate", "result-alone"],
)
def test_the_digests_bytes_are_fixed(draft: AuditDraft, expected: str) -> None:
    """A change of these bytes makes every stored version-three event fail."""
    rows = covered_rows(draft)
    stored = read_rows(_GOLDEN_ROWS, rows)  # type: ignore[arg-type]
    found = custody_digest(rows, stored, _MUTATION, _RESULT)
    assert found.hex() == expected


# --- Every writer's events, and every change of what they cover ---------------

_BOTH: tuple[StoredText, ...] = ("refuse", "report")
_EVERY: tuple[StoredText, ...] = ("skip", *_BOTH)
_NAME = "bound"
_ACTOR = Actor(principal_id=_CUSTODY_AGENT_ID, credential_id=_CUSTODY_CREDENTIAL_ID)
_JOB = Scope("local", (ScopeSegment("job", "stored-texts"),))
_SECOND = timedelta(seconds=1)


@pytest.fixture
def facts(catalogue: Catalogue) -> dict[str, str]:
    """A catalogue written by every writer, sessions and proposals included,
    and the facts of ``STORED_TEXTS`` in it."""
    _copier(catalogue, "bound-source", _seed_custody_catalogue)(_NAME)
    store = catalogue.store(_NAME)
    with store.write() as tx:
        _grant_at_root(tx)
        tx.commit()
    written = write_every_text(
        store, _ACTOR, "local", NOW + 9 * _SECOND, step=timedelta(milliseconds=1)
    )
    return {name: str(fact) for name, fact in written.items()}


def _authority(catalogue: Catalogue) -> CairnAuthority:
    readings = count(1)

    def clock() -> datetime:
        return NOW + timedelta(hours=1) + next(readings) * _SECOND

    store = catalogue.store(_NAME)
    writer = CatalogueTransactions(
        store, writer_gate=threading.Lock(), clock=clock, uuid_factory=uuid4
    )
    return CairnAuthority(store, writer, clock, uuid4, True, SecretScreen())


def _ingest(authority: CairnAuthority, *bodies: str, **options: Any) -> Any:
    command = IngestAssertion(
        _JOB,
        Classification.INTERNAL,
        SourceType.AGENT_CLAIM,
        tuple(FactDraft(body, None, None) for body in bodies),
    )
    options = {"idempotency_key": uuid4(), "correlation_id": uuid4()} | options
    return authority.ingest(_ACTOR, command, **options)


@contextmanager
def _raw(catalogue: Catalogue) -> Iterator[psycopg.Connection[Any]]:
    """The bootstrap superuser with triggers and foreign keys off: a repair by
    hand, or damage."""
    with pg_connect(catalogue.database(_NAME).conninfo()) as connection:
        connection.execute("SET session_replication_role = replica")
        connection.execute("SET search_path = cairn")
        yield connection


def _change(catalogue: Catalogue, statement: str, *values: object) -> None:
    with _raw(catalogue) as connection:
        changed = connection.execute(statement.replace("?", "%s"), values)
        assert changed.rowcount > 0, statement


def _damage(catalogue: Catalogue, fact: str, text: str) -> None:
    """A text that an event and a kept hash cover, made unreadable."""
    with _raw(catalogue) as connection:
        require_bound(connection, fact, text)
    _change(catalogue, DAMAGE[text], b"\xff", fact)


def _verified(
    catalogue: Catalogue, stored_text: StoredText = "refuse"
) -> VerificationReport:
    return verify_store(catalogue.store(_NAME), INSTANCE_ID, stored_text=stored_text)


def _code(catalogue: Catalogue, stored_text: StoredText = "refuse") -> str:
    with pytest.raises(VerificationError) as caught:
        _verified(catalogue, stored_text)
    return caught.value.code


def _events(catalogue: Catalogue) -> list[AuditEvent]:
    with _raw(catalogue) as connection:
        rows = connection.execute(
            "SELECT canonical_event FROM audit_events "
            "ORDER BY chain_kind, chain_identity, sequence"
        ).fetchall()
    return [parse_canonical_audit_bytes(row[0]) for row in rows]


def _digest_code(catalogue: Catalogue, events: list[AuditEvent]) -> str | None:
    """What the digests alone say, whatever a more particular check says."""
    with _raw(catalogue) as connection:
        results = {
            mutation_id: StoredResult(*stored)
            for mutation_id, *stored in connection.execute(
                "SELECT mutation_id, operation, result_schema, sha256(result_bytes) "
                "FROM idempotency_records"
            ).fetchall()
        }
    with catalogue.store(_NAME).read() as reading:
        try:
            verification._verify_custody_digests(
                reading, {str(e.event_id): e for e in events}, results
            )
        except VerificationError as error:
            return error.code
    return None


@pytest.mark.postgres
def test_every_writer_binds_its_committed_custody_mutations_and_nothing_else(
    catalogue: Catalogue, facts: dict[str, str]
) -> None:
    authority = _authority(catalogue)
    key = uuid4()
    assert isinstance(_ingest(authority, "once", idempotency_key=key), Committed)
    assert isinstance(_ingest(authority, "once", idempotency_key=key), Replayed)
    assert isinstance(_ingest(authority, "other", idempotency_key=key), Rejected)
    assert isinstance(
        authority.invalidate(
            _ACTOR,
            InvalidateFacts((uuid4(),), "of no fact", None),
            idempotency_key=uuid4(),
            correlation_id=uuid4(),
        ),
        Rejected,
    )
    _verified(catalogue)

    events = _events(catalogue)
    bound = [event.draft for event in events if event.draft.custody_digest is not None]
    assert bound == [event.draft for event in events if commits_custody(event.draft)]
    assert {draft.action_code for draft in bound} == {"ingest", "promote", "invalidate"}
    assert any(draft.parent_mutation_id is not None for draft in bound)
    named = {str(fact) for draft in bound for fact in draft.affected_fact_ids}
    assert set(facts.values()) <= named
    # A replay, a conflict and a denial write no row and stay as they were.
    others = {
        event.draft.reason_code: event.draft.schema
        for event in events
        if event.draft.custody_digest is None
    }
    assert others["idempotent_replay"] == "cairn.audit/v1"
    assert others["idempotency_conflict"] == "cairn.audit/v1"


_OTHER = "99999999-9999-4999-8999-999999999999"
_EARLY = "2026-01-01T00:00:00.000000Z"
_FAR = "2099-01-01T00:00:00.000000Z"
# Legal values that no row here holds, for each column a digest covers.
_OTHERWISE: dict[str, dict[str, object]] = {
    "assertions": {
        "assertion_id": _OTHER,
        "realm_id": "elsewhere",
        "scope_segments": '[{"id":"other","kind":"job"}]',
        "classification": "restricted",
        "source_type": "human",
        "principal_id": _OTHER,
        "observed_at": _EARLY,
        "metadata": '{"changed":true}',
        "recorded_at": _EARLY,
    },
    "facts": {
        "fact_id": _OTHER,
        "realm_id": "elsewhere",
        "scope_segments": '[{"id":"other","kind":"job"}]',
        "body": b"another body",
        "trust": "failed-approach",
        "classification": "restricted",
        "assertion_id": _OTHER,
        "derived_from": _OTHER,
        "promoted_by": _OTHER,
        "evidence_id": _OTHER,
        "valid_from": _EARLY,
        "valid_to": _FAR,
        "recorded_at": _EARLY,
    },
    "fact_invalidations": {
        "fact_id": _OTHER,
        "invalidated_at": _FAR,
        "principal_id": _OTHER,
        "superseded_by": _OTHER,
        "reason": b"another reason",
    },
}
# The provenance CHECK allows these of one kind of fact alone.
_INGESTED = {"assertion_id"}
_PROMOTED = {"derived_from", "promoted_by", "evidence_id"}


@pytest.mark.postgres
@pytest.mark.parametrize("damaged", [False, True], ids=["alone", "beside-damage"])
def test_a_change_of_any_covered_column_of_any_row_differs_from_its_digest(
    catalogue: Catalogue, facts: dict[str, str], damaged: bool
) -> None:
    """Every column of the three tables, on every row every writer wrote: with
    every text readable, and with one text of every write damaged, so that
    each changed row is the damaged text's own or a neighbour."""
    if damaged:
        _ingest(_authority(catalogue), *(f"neighbour {i}" for i in range(3)))
    events = _events(catalogue)
    if damaged:
        for event in events:
            if event.draft.custody_digest is None:
                continue
            table, key = covered_rows(event.draft)[-1]
            _damage(catalogue, key, "body" if table == "facts" else "reason")
    assert _digest_code(catalogue, events) is None
    tried: set[tuple[str, str]] = set()
    with _raw(catalogue) as connection:
        for table, values in _OTHERWISE.items():
            key = "assertion_id" if table == "assertions" else "fact_id"
            described = connection.execute(f"SELECT * FROM {table}")
            assert described.description is not None
            columns = [column.name for column in described.description]
            # A column added to a table must be added to its line too.
            assert columns and set(columns) == values.keys()
            for row in described.fetchall():
                before = dict(zip(columns, row, strict=True))
                for column, value in values.items():
                    if before[column] is None and column in _INGESTED | _PROMOTED:
                        continue
                    connection.execute(
                        f"UPDATE {table} SET {column} = %s WHERE {key} = %s",
                        (value, before[key]),
                    )
                    connection.commit()
                    found = _digest_code(catalogue, events)
                    assert found == "custody_binding_mismatch", (table, column)
                    now = value if column == key else before[key]
                    connection.execute(
                        f"UPDATE {table} SET {column} = %s WHERE {key} = %s",
                        (before[column], now),
                    )
                    connection.commit()
                    tried.add((table, column))
    assert tried == {
        (t, column) for t, values in _OTHERWISE.items() for column in values
    }
    assert _digest_code(catalogue, events) is None


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("statement", "name"),
    [
        ("UPDATE facts SET body = 'edited' WHERE fact_id = ?", "ingested"),
        ("UPDATE facts SET trust = 'validated' WHERE fact_id = ?", "ingested"),
        (
            "UPDATE facts SET valid_to = '2099-01-01T00:00:00.000000Z' "
            "WHERE fact_id = ?",
            "promoted",
        ),
        (
            "UPDATE fact_invalidations SET reason = 'edited' WHERE fact_id = ?",
            "withdrawn",
        ),
        # Un-hides the fact.
        ("DELETE FROM fact_invalidations WHERE fact_id = ?", "withdrawn"),
        (
            "UPDATE assertions SET source_type = 'human' WHERE assertion_id = "
            "(SELECT assertion_id FROM facts WHERE fact_id = ?)",
            "ingested",
        ),
        # The rows of one command moved together: its facts and assertion.
        (
            "WITH moved AS (UPDATE facts SET recorded_at = "
            "'2026-08-05T12:00:00.000001Z' WHERE assertion_id = (SELECT assertion_id "
            "FROM facts WHERE fact_id = ?) RETURNING assertion_id) UPDATE assertions "
            "SET recorded_at = '2026-08-05T12:00:00.000001Z' "
            "WHERE assertion_id IN (SELECT assertion_id FROM moved)",
            "session",
        ),
    ],
    ids=[
        "body",
        "trust",
        "validity",
        "reason",
        "invalidation-deleted",
        "assertion",
        "joint-times",
    ],
)
def test_a_changed_row_that_no_other_check_finds_is_refused(
    catalogue: Catalogue, facts: dict[str, str], statement: str, name: str
) -> None:
    _verified(catalogue)
    _change(catalogue, statement, facts[name])
    # At a start too: every text is readable.
    with pytest.raises(VerificationError) as caught:
        _verified(catalogue)
    assert caught.value.code == "custody_binding_mismatch"
    found = caught.value.event
    assert found in _events(catalogue) and found.draft.custody_digest is not None
    if "invalidations" not in statement:
        assert UUID(facts[name]) in found.draft.affected_fact_ids
    assert _code(catalogue, "skip") == "custody_binding_mismatch"


@pytest.mark.postgres
def test_a_row_its_result_and_the_results_digest_changed_together_are_refused(
    catalogue: Catalogue, facts: dict[str, str]
) -> None:
    fact = facts["withdrawn"]
    with _raw(catalogue) as connection:
        mutation, raw = connection.execute(
            "SELECT mutation_id, result_bytes FROM idempotency_records "
            "WHERE operation = 'invalidate' "
            "AND position(convert_to(%s, 'UTF8') IN result_bytes) > 0",
            (fact,),
        ).fetchall()[0]
        document = json.loads(raw)
        document["result"]["invalidated_at"] = _FAR
        stored = json.dumps(
            document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
        connection.execute(
            "UPDATE idempotency_records SET result_bytes = %s, "
            "result_digest = sha256(%s) WHERE mutation_id = %s",
            (stored, stored, mutation),
        )
        connection.execute(
            "UPDATE fact_invalidations SET invalidated_at = %s WHERE fact_id = %s",
            (_FAR, fact),
        )
    assert _code(catalogue) == "custody_binding_mismatch"


@pytest.mark.postgres
def test_a_result_changed_alone_with_its_digest_is_refused(
    catalogue: Catalogue, facts: dict[str, str]
) -> None:
    """A descriptor and the SHA-256 the stored result records of it, changed
    together with the result's own digest."""
    authority = _authority(catalogue)
    described = _ingest(
        authority, "described", descriptors=(Descriptors(subject="before"),)
    )
    assert isinstance(described, Committed), described
    _verified(catalogue)
    with _raw(catalogue) as connection:
        (old,) = connection.execute(
            "SELECT descriptor FROM fact_descriptors"
        ).fetchall()[0]
        new = old.replace(b"before", b"behind")
        connection.execute("UPDATE fact_descriptors SET descriptor = %s", (new,))
        connection.execute(
            "UPDATE idempotency_records SET result_bytes = convert_to(replace("
            "convert_from(result_bytes, 'UTF8'), encode(sha256(%s), 'hex'), "
            "encode(sha256(%s), 'hex')), 'UTF8') WHERE mutation_id = %s",
            (old, new, str(described.mutation_receipt.mutation_id)),
        )
        connection.execute(
            "UPDATE idempotency_records SET result_digest = sha256(result_bytes)"
        )
    assert _code(catalogue) == "custody_binding_mismatch"


# The operation and result schema each kind of custody mutation stores, by a
# text of ``STORED_TEXTS`` that it wrote.
_KINDS = {
    "ingested": ("ingest", "cairn.authority.assertion/v1"),
    "session": ("ingest", "cairn.authority.assertion/v1"),
    "replacement": ("ingest", "cairn.authority.assertion/v1"),
    "promoted": ("promote", "cairn.authority.promotion/v1"),
    "proposal-publication": (
        "memory-proposal-accept",
        "cairn.authority.promotion/v1",
    ),
    "withdrawn": ("invalidate", "cairn.authority.invalidation/v1"),
    # A correction that the superseding ingest of ``replacement`` recorded.
    "superseded": ("invalidate", "cairn.authority.invalidation/v1"),
}
# Which check names each change. The digests are judged last, and alone they
# find every one.
_REFUSED_OPERATION = {
    "ingested": "custody_binding_mismatch",
    "session": "session_integrity_invalid",
    "replacement": "idempotency_invalid",
    "promoted": "proposal_integrity_invalid",
    "proposal-publication": "foreign_key_failed",
    "withdrawn": "custody_binding_mismatch",
    "superseded": "idempotency_invalid",
}
_REFUSED_SCHEMA = {
    "ingested": "custody_binding_mismatch",
    "session": "session_integrity_invalid",
    "replacement": "idempotency_invalid",
    "promoted": "custody_binding_mismatch",
    "proposal-publication": "proposal_integrity_invalid",
    "withdrawn": "custody_binding_mismatch",
    "superseded": "idempotency_invalid",
}
_REFUSED_WITHOUT = {
    "ingested": "idempotency_invalid",
    "session": "foreign_key_failed",
    "replacement": "idempotency_invalid",
    "promoted": "proposal_integrity_invalid",
    "proposal-publication": "foreign_key_failed",
    "withdrawn": "custody_invalidation_unaccounted",
    "superseded": "idempotency_invalid",
}


def _mutations(catalogue: Catalogue, facts: dict[str, str]) -> dict[str, str]:
    """The mutation of each of ``_KINDS``, whose stored result names it so."""
    written = {
        key: str(event.draft.mutation_id)
        for event in _events(catalogue)
        if event.draft.custody_digest is not None
        for key in covered_rows(event.draft)
    }
    tables = {"body": "facts", "reason": "fact_invalidations"}
    found = {name: written[tables[STORED_TEXTS[name]], facts[name]] for name in _KINDS}
    with _raw(catalogue) as connection:
        for name, mutation in found.items():
            stored = connection.execute(
                "SELECT operation, result_schema FROM idempotency_records "
                "WHERE mutation_id = %s",
                (mutation,),
            ).fetchall()
            assert stored == [_KINDS[name]]
    return found


@pytest.mark.postgres
@pytest.mark.parametrize("damaged", [False, True], ids=["alone", "beside-damage"])
@pytest.mark.parametrize(
    ("column", "index", "value", "expected"),
    [
        ("operation", 0, "another-label", _REFUSED_OPERATION),
        ("result_schema", 1, "cairn.another/v1", _REFUSED_SCHEMA),
    ],
    ids=["operation", "schema"],
)
def test_a_stored_results_changed_operation_or_schema_is_refused(
    catalogue: Catalogue,
    facts: dict[str, str],
    column: str,
    index: int,
    value: str,
    expected: dict[str, str],
    damaged: bool,
) -> None:
    mutations = _mutations(catalogue, facts)
    if damaged:
        for name in mutations:
            _damage(catalogue, facts[name], STORED_TEXTS[name])
    _verified(catalogue, "report")
    events = _events(catalogue)
    change = f"UPDATE idempotency_records SET {column} = ? WHERE mutation_id = ?"
    codes: dict[str, str] = {}
    for name, mutation in mutations.items():
        _change(catalogue, change, value, mutation)
        assert _digest_code(catalogue, events) == "custody_binding_mismatch"
        # At a start, and for ``cairn verify`` with and without its option.
        (codes[name],) = {_code(catalogue, stored_text) for stored_text in _EVERY}
        _change(catalogue, change, _KINDS[name][index], mutation)
    _verified(catalogue, "report")
    assert codes == expected


@pytest.mark.postgres
def test_a_stored_result_that_is_gone_is_refused_whatever_it_was_of(
    catalogue: Catalogue, facts: dict[str, str]
) -> None:
    """The codes the contract names."""
    events = _events(catalogue)
    codes: dict[str, str] = {}
    for name, mutation in _mutations(catalogue, facts).items():
        with _raw(catalogue) as connection:
            (row,) = connection.execute(
                "DELETE FROM idempotency_records WHERE mutation_id = %s RETURNING *",
                (mutation,),
            ).fetchall()
        assert _digest_code(catalogue, events) == "custody_binding_mismatch"
        (codes[name],) = {_code(catalogue, stored_text) for stored_text in _EVERY}
        marks = ", ".join("?" for _ in row)
        _change(catalogue, f"INSERT INTO idempotency_records VALUES ({marks})", *row)
    _verified(catalogue)
    assert codes == _REFUSED_WITHOUT


# --- A text that cannot be read ----------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("name", STORED_TEXTS)
def test_an_unreadable_text_is_its_own_finding_and_stops_no_start(
    catalogue: Catalogue, facts: dict[str, str], name: str
) -> None:
    _damage(catalogue, facts[name], STORED_TEXTS[name])
    assert _verified(catalogue, "skip").unreadable_texts is None
    with pytest.raises(UnreadableTextError) as refused:
        _verified(catalogue)
    accepted = _verified(catalogue, "report").unreadable_texts
    assert accepted == refused.value.unreadable
    assert accepted is not None and accepted.fact_ids == (facts[name],)


@pytest.mark.postgres
def test_an_unreadable_text_excuses_its_own_event_alone(
    catalogue: Catalogue, facts: dict[str, str]
) -> None:
    _damage(catalogue, facts["ingested"], "body")
    _change(catalogue, DAMAGE["body"], b"edited", facts["promoted"])
    for stored_text in ("skip", "report", "refuse"):
        assert _code(catalogue, stored_text) == "custody_binding_mismatch"


@pytest.mark.postgres
def test_an_unreadable_text_excuses_no_missing_row_of_its_event(
    catalogue: Catalogue, facts: dict[str, str]
) -> None:
    """Both reasons were written by one command."""
    events = _events(catalogue)
    _damage(catalogue, facts["superseded"], "reason")
    assert _digest_code(catalogue, events) is None
    _change(
        catalogue,
        "DELETE FROM fact_invalidations WHERE fact_id = ?",
        facts["superseded-second"],
    )
    assert _digest_code(catalogue, events) == "custody_binding_mismatch"


@pytest.mark.postgres
def test_the_scope_index_rebuild_refuses_rows_that_differ_from_their_digest(
    catalogue: Catalogue, facts: dict[str, str]
) -> None:
    """As it refuses every other finding outside the index, and as a start
    does. A text that cannot be read does not stop it."""
    _damage(catalogue, facts["promoted"], "body")
    _change(catalogue, "DELETE FROM audit_scope_index")
    catalogue.rebuild_scope_index(_NAME, INSTANCE_ID)
    _verified(catalogue, "report")

    _change(
        catalogue,
        "UPDATE facts SET trust = 'validated' WHERE fact_id = ?",
        facts["ingested"],
    )
    _change(catalogue, "DELETE FROM audit_scope_index")
    with pytest.raises(VerificationError) as caught:
        catalogue.rebuild_scope_index(_NAME, INSTANCE_ID)
    assert caught.value.code == "custody_binding_mismatch"
    with _raw(catalogue) as connection:
        rows = connection.execute("SELECT 1 FROM audit_scope_index").fetchall()
    assert rows == []


# --- The kept hashes ----------------------------------------------------------

_WRONG = (
    "UPDATE text_hashes SET sha256 = sha256('other') WHERE fact_id = ? AND text = ?"
)
_GONE = "DELETE FROM text_hashes WHERE fact_id = ? AND text = ?"


def _kept(catalogue: Catalogue) -> dict[tuple[str, str], bytes]:
    with _raw(catalogue) as connection:
        rows = connection.execute("SELECT fact_id, text, sha256 FROM text_hashes")
        return {(fact, text): sha256 for fact, text, sha256 in rows.fetchall()}


def _texts(catalogue: Catalogue) -> dict[tuple[str, str], bytes]:
    with _raw(catalogue) as connection:
        rows = connection.execute(
            "SELECT fact_id, 'body', body FROM facts UNION ALL "
            "SELECT fact_id, 'reason', reason FROM fact_invalidations"
        )
        return {
            (fact, text): hashlib.sha256(value).digest()
            for fact, text, value in rows.fetchall()
        }


def _faults(catalogue: Catalogue) -> set[tuple[str, str, str]]:
    """What ``cairn verify`` finds, the same with the flag, while a start
    passes."""
    _verified(catalogue, "skip")
    found = []
    for stored_text in _BOTH:
        with pytest.raises(TextHashError) as caught:
            _verified(catalogue, stored_text)
        assert caught.value.code == "custody_text_hash_invalid"
        found.append(caught.value.faults)
    assert found[0] == found[1]
    return set(found[0])


@pytest.mark.postgres
def test_each_mutation_keeps_exactly_the_hashes_of_the_texts_it_writes(
    catalogue: Catalogue, facts: dict[str, str]
) -> None:
    # Every writer's, sessions, proposals and a superseding ingest included.
    before = _kept(catalogue)
    assert before == _texts(catalogue)
    assert {(facts[name], text) for name, text in STORED_TEXTS.items()} <= set(before)
    authority = _authority(catalogue)

    def added(outcome: Any) -> set[tuple[str, str]]:
        nonlocal before
        kept = _kept(catalogue)
        assert before.items() <= kept.items() and kept == _texts(catalogue)
        new, before = kept.keys() - before.keys(), kept
        return new if isinstance(outcome, Committed) else {("not committed", "")} | new

    def call(method: str, command: Any, **options: Any) -> Any:
        options = {"idempotency_key": uuid4(), "correlation_id": uuid4()} | options
        return getattr(authority, method)(_ACTOR, command, **options)

    key = uuid4()
    one = _ingest(authority, "one", idempotency_key=key)
    (first,) = one.value.fact_ids
    assert added(one) == {(str(first), "body")}
    batch = _ingest(authority, *(f"of many {i}" for i in range(MAX_BATCH_FACTS)))
    assert added(batch) == {(str(fact), "body") for fact in batch.value.fact_ids}
    assert len(batch.value.fact_ids) == MAX_BATCH_FACTS

    evidence = IngestAssertion(
        _JOB,
        Classification.INTERNAL,
        SourceType.AGENT_CLAIM,
        (FactDraft("to promote", None, None),),
        evidence_payload=b"evidence",
    )
    source = call("ingest", evidence)
    assert added(source) == {(str(source.value.fact_ids[0]), "body")}
    promoted = call(
        "promote",
        PromoteFacts(
            source.value.fact_ids, source.value.evidence_id, None, None, "checked"
        ),
    )
    assert added(promoted) == {(str(promoted.value.promotions[0][1]), "body")}

    second, third, replacement = batch.value.fact_ids[:3]
    withdrawn = call("invalidate", InvalidateFacts((second, third), "both", None))
    assert added(withdrawn) == {(str(second), "reason"), (str(third), "reason")}
    # What ``correct`` sends: an invalidation that names the replacement.
    corrected = call("invalidate", InvalidateFacts((first,), "another", replacement))
    assert added(corrected) == {(str(first), "reason")}
    _verified(catalogue)

    # A replay, a conflict and a denial write no row.
    none = {("not committed", "")}
    assert added(_ingest(authority, "one", idempotency_key=key)) == none
    assert added(_ingest(authority, "other", idempotency_key=key)) == none
    assert added(call("invalidate", InvalidateFacts((uuid4(),), "no", None))) == none


@pytest.mark.postgres
def test_a_mutation_that_fails_keeps_no_hash(
    catalogue: Catalogue, facts: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _kept(catalogue)
    seen: list[int] = []

    def failing(self: Any, connection: Any, draft: AuditDraft) -> Any:
        written = [str(fact) for fact in draft.affected_fact_ids]
        seen.append(len(custody_binding.kept_text_hashes(connection, written)))
        raise RuntimeError("after the hashes were written")

    monkeypatch.setattr(CatalogueTransactions, "_append", failing)
    with pytest.raises(RuntimeError, match="after the hashes"):
        _ingest(_authority(catalogue), "never", "committed")
    assert seen == [2]
    assert _kept(catalogue) == before == _texts(catalogue)


@pytest.mark.postgres
@pytest.mark.parametrize("name", ["ingested", "promoted", "superseded"])
@pytest.mark.parametrize("fault", [_GONE, _WRONG], ids=["missing", "wrong"])
def test_a_damaged_text_without_its_right_hash_is_a_mismatch_everywhere(
    catalogue: Catalogue, facts: dict[str, str], name: str, fault: str
) -> None:
    text = STORED_TEXTS[name]
    _damage(catalogue, facts[name], text)
    _verified(catalogue, "skip")
    _change(catalogue, fault, facts[name], text)
    for stored_text in _EVERY:
        assert _code(catalogue, stored_text) == "custody_binding_mismatch"


@pytest.mark.postgres
@pytest.mark.parametrize("name", ["ingested", "promoted", "superseded"])
@pytest.mark.parametrize(
    ("fault", "kind"), [(_GONE, "missing"), (_WRONG, "wrong")], ids=["missing", "wrong"]
)
def test_a_readable_text_without_its_right_hash_is_found_by_verify_alone(
    catalogue: Catalogue, facts: dict[str, str], name: str, fault: str, kind: str
) -> None:
    text = STORED_TEXTS[name]
    _change(catalogue, fault, facts[name], text)
    assert _faults(catalogue) == {(facts[name], text, kind)}
    # Nor does a damaged text beside it hide it, or the flag cover both.
    _damage(catalogue, facts["replacement"], "body")
    assert _faults(catalogue) == {(facts[name], text, kind)}


@pytest.mark.postgres
@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE facts SET trust = 'validated' WHERE fact_id = ?",
        "UPDATE facts SET body = 'edited' WHERE fact_id = ?",
        "UPDATE facts SET body = 'edited' WHERE assertion_id = (SELECT assertion_id "
        "FROM facts WHERE fact_id = ?)",
        "WITH changed AS (SELECT mutation_id, convert_to(replace(convert_from("
        "result_bytes, 'UTF8'), '{\"mutation', '{\"added\":1,\"mutation'), 'UTF8') "
        "AS bytes FROM idempotency_records WHERE operation = 'ingest' "
        "AND position(convert_to(?, 'UTF8') IN result_bytes) > 0) "
        "UPDATE idempotency_records r SET result_bytes = bytes, "
        "result_digest = sha256(bytes) FROM changed c "
        "WHERE c.mutation_id = r.mutation_id",
    ],
    ids=["neighbours-trust", "neighbours-body", "every-body", "stored-result"],
)
def test_a_damaged_text_hides_no_other_change_of_its_write(
    catalogue: Catalogue, facts: dict[str, str], statement: str
) -> None:
    written = _ingest(_authority(catalogue), "to damage", "a neighbour")
    damaged, neighbour = map(str, written.value.fact_ids)
    _damage(catalogue, damaged, "body")
    _verified(catalogue, "skip")
    report = _verified(catalogue, "report").unreadable_texts
    assert report is not None and report.fact_ids == (damaged,)
    _change(catalogue, statement, neighbour)
    for stored_text in _EVERY:
        assert _code(catalogue, stored_text) == "custody_binding_mismatch"


@pytest.mark.postgres
def test_several_damaged_texts_of_one_write_are_each_judged_by_their_hash(
    catalogue: Catalogue, facts: dict[str, str]
) -> None:
    for name in ("superseded", "superseded-second"):
        _damage(catalogue, facts[name], "reason")
    report = _verified(catalogue, "report").unreadable_texts
    assert report is not None and report.reasons == 2
    _verified(catalogue, "skip")
    _change(catalogue, _GONE, facts["superseded-second"], "reason")
    for stored_text in _EVERY:
        assert _code(catalogue, stored_text) == "custody_binding_mismatch"


@pytest.mark.postgres
@pytest.mark.parametrize("superseding", [False, True], ids=["invalidate", "supersede"])
@pytest.mark.parametrize("right", [False, True], ids=["wrong", "right"])
def test_a_hash_that_was_there_first_stops_no_write_and_is_then_judged(
    catalogue: Catalogue, facts: dict[str, str], superseding: bool, right: bool
) -> None:
    """A ``reason`` for a fact that is still valid, and then its invalidation."""
    fact, beside = facts["ingested"], facts["promoted"]
    stray = b"the reason" if right else b"another"
    _change(
        catalogue,
        "INSERT INTO text_hashes VALUES (?, 'reason', sha256(?))",
        fact,
        stray,
    )
    assert _faults(catalogue) == {(fact, "reason", "uncovered")}
    authority = _authority(catalogue)
    targets = (UUID(fact), UUID(beside))
    if superseding:
        written = _ingest(
            authority, "the correction", supersedes=(Supersede(targets, "the reason"),)
        )
    else:
        written = authority.invalidate(
            _ACTOR,
            InvalidateFacts(targets, "the reason", None),
            idempotency_key=uuid4(),
            correlation_id=uuid4(),
        )
    assert isinstance(written, Committed), written
    kept = _kept(catalogue)
    assert kept[fact, "reason"] == hashlib.sha256(stray).digest()
    assert kept[beside, "reason"] == hashlib.sha256(b"the reason").digest()
    if right:
        _verified(catalogue)
    else:
        assert _faults(catalogue) == {(fact, "reason", "wrong")}


@pytest.mark.postgres
def test_the_runbooks_repair_ends_in_a_catalogue_that_verifies(
    catalogue: Catalogue, facts: dict[str, str]
) -> None:
    """As the owner role, which the triggers bind too: each of the three
    faults, and a damaged text whose hash is gone, once its bytes are back."""
    runbook = Path(__file__).resolve().parents[2] / "docs/operations/postgres-store.md"
    (block,) = (
        found
        for found in re.findall(r"```sql\n(.*?)```", runbook.read_text(), re.S)
        if "DISABLE TRIGGER" in found
    )

    def repair(fact: str, text: str, *, insert: bool = True) -> None:
        script = block.replace("<fact_id>", fact)
        if text == "reason":
            script = (
                script.replace("'body'", "'reason'")
                .replace("sha256(body)", "sha256(reason)")
                .replace("cairn.facts", "cairn.fact_invalidations")
            )
        if not insert:
            start, end = script.index("INSERT"), script.index("COMMIT")
            script = script[:start] + script[end:]
        owner = catalogue.database(_NAME).owner.login()
        with psycopg.connect(**owner.keywords(), autocommit=True) as connection:
            for statement in script.split(";"):
                if statement.strip():
                    connection.execute(statement)

    withdrawn, ingested = facts["withdrawn"], facts["ingested"]
    _change(catalogue, _GONE, facts["promoted"], "body")
    _change(catalogue, _WRONG, withdrawn, "reason")
    _change(
        catalogue,
        "INSERT INTO text_hashes VALUES (?, 'reason', sha256('stray'))",
        ingested,
    )
    assert _faults(catalogue) == {
        (facts["promoted"], "body", "missing"),
        (withdrawn, "reason", "wrong"),
        (ingested, "reason", "uncovered"),
    }
    repair(facts["promoted"], "body")
    repair(withdrawn, "reason")
    repair(ingested, "reason", insert=False)
    _verified(catalogue)

    with _raw(catalogue) as raw:
        ((original,),) = raw.execute(
            "SELECT body FROM facts WHERE fact_id = %s", (ingested,)
        ).fetchall()
    _change(catalogue, DAMAGE["body"], b"\xff", ingested)
    _change(catalogue, _GONE, ingested, "body")
    assert _code(catalogue, "skip") == "custody_binding_mismatch"
    _change(catalogue, DAMAGE["body"], original, ingested)
    assert _faults(catalogue) == {(ingested, "body", "missing")}
    repair(ingested, "body")
    _verified(catalogue)


# --- Batches, and rows no event binds -----------------------------------------


def _counting(module: Any, name: str, sizes: list[int]) -> Any:
    real = getattr(module, name)

    def counted(connection: Any, keys: Any) -> Any:
        sizes.append(len(keys))
        return real(connection, keys)

    return counted


@pytest.mark.postgres
def test_full_batches_are_bound_and_read_in_bounded_pages(
    catalogue: Catalogue, facts: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = _authority(catalogue)
    batches = [
        _ingest(authority, *(f"batch {b} fact {i}" for i in range(MAX_BATCH_FACTS)))
        for b in range(3)
    ]
    assert 3 * MAX_BATCH_FACTS > READ_ROWS
    asked: list[int] = []
    real = read_rows

    def reading(connection: Any, rows: Any) -> Any:
        wanted = list(rows)
        asked.append(len(wanted))
        return real(connection, wanted)

    monkeypatch.setattr(verification, "read_rows", reading)
    _verified(catalogue)
    assert len(asked) > 1 and max(asked) <= READ_ROWS

    # Damage in every one of them costs no query of its own for each.
    for batch in batches:
        for fact in batch.value.fact_ids[1:]:
            _change(catalogue, DAMAGE["body"], b"\xff", str(fact))
    sent: list[int] = []
    for name in ("_bodies_valid", "_reasons_valid"):
        monkeypatch.setattr(verification, name, _counting(verification, name, sent))
    monkeypatch.setattr(verification, "_PAGE_ROWS", 7)
    report = _verified(catalogue, "report").unreadable_texts
    assert report is not None and report.bodies == 3 * (MAX_BATCH_FACTS - 1)
    assert 0 < len(sent) <= 2 * len(asked) and max(sent) <= READ_ROWS

    last = str(batches[-1].value.fact_ids[-1])
    _change(catalogue, DAMAGE["body"], b"edited", last)
    assert _code(catalogue) == "custody_binding_mismatch"


@pytest.mark.postgres
def test_a_full_batch_keeps_its_hashes_in_one_exchange_a_table_and_page(
    catalogue: Catalogue, facts: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = _authority(catalogue)
    sent: list[bytes] = []
    real = postgres_store._exchange

    def exchanged(pgconn: Any, text: bytes, *rest: Any, **options: Any) -> Any:
        if b"INSERT INTO text_hashes" in text:
            sent.append(text)
        return real(pgconn, text, *rest, **options)

    monkeypatch.setattr(postgres_store, "_exchange", exchanged)

    def withdraw(targets: Any) -> Any:
        return authority.invalidate(
            _ACTOR,
            InvalidateFacts(tuple(targets), "all of them", None),
            idempotency_key=uuid4(),
            correlation_id=uuid4(),
        )

    batch = _ingest(authority, *(f"fact {i}" for i in range(MAX_BATCH_FACTS)))
    assert isinstance(batch, Committed) and len(sent) == 1
    withdrawn = withdraw(batch.value.fact_ids[:-5])
    assert isinstance(withdrawn, Committed) and len(sent) == 2

    monkeypatch.setattr(custody_binding, "READ_ROWS", 2)
    assert isinstance(withdraw(batch.value.fact_ids[-5:]), Committed)
    assert len(sent) == 2 + 3
    assert _kept(catalogue) == _texts(catalogue)
    _verified(catalogue)


@pytest.mark.postgres
def test_one_read_never_asks_for_more_than_its_rows(
    catalogue: Catalogue, facts: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("cairn.catalogue.custody_binding.READ_ROWS", 2)
    rows = [("facts", fact) for fact in facts.values()]
    with catalogue.store(_NAME).read() as connection:
        sizes: list[int] = []
        real = connection.execute

        def execute(sql: str, parameters: Any = ()) -> Any:
            sizes.append(len(parameters))
            return real(sql, parameters)

        found = read_rows(SimpleNamespace(execute=execute), rows)
    assert found.keys() == set(rows)
    assert max(sizes) == 2


@pytest.mark.postgres
def test_a_catalogue_of_an_older_release_verifies_and_then_must_bind(
    catalogue: Catalogue,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    bind_nothing(monkeypatch)
    facts = request.getfixturevalue("facts")
    assert all(event.draft.custody_digest is None for event in _events(catalogue))
    heads: list[Any] = []
    # As a restore verifies what it loaded.
    verify_store(catalogue.store(_NAME), INSTANCE_ID, check_audit_heads=heads.extend)
    assert heads
    # What no event binds has no hash either, and is not protected: the
    # checkpoint's work.
    assert _kept(catalogue) == {}
    _change(catalogue, DAMAGE["body"], b"edited", facts["ingested"])
    _change(catalogue, DAMAGE["body"], b"\xff", facts["promoted"])
    _verified(catalogue, "report")
    _change(catalogue, DAMAGE["body"], b"edited", facts["promoted"])
    _verified(catalogue)
    # A hash of such a text is a row that Cairn did not write.
    _change(
        catalogue,
        "INSERT INTO text_hashes VALUES (?, 'body', sha256('edited'))",
        facts["ingested"],
    )
    assert _faults(catalogue) == {(facts["ingested"], "body", "uncovered")}
    _change(catalogue, _GONE, facts["ingested"], "body")

    monkeypatch.setattr(transactions, "commits_custody", commits_custody)
    assert isinstance(_ingest(_authority(catalogue), "bound"), Committed)
    _verified(catalogue)

    bind_nothing(monkeypatch)
    assert isinstance(_ingest(_authority(catalogue), "forgotten"), Committed)
    assert _code(catalogue, "skip") == "custody_binding_missing"


def test_a_digest_is_owed_after_the_first_of_its_own_chain() -> None:
    unbound = _event_draft("ingest", ())
    bound = replace(unbound, custody_digest=bytes(32))
    checkpoint = replace(
        bound,
        action_kind=ActionKind.SYSTEM,
        action_code="bind-custody",
        principal_id=None,
        reason_code="custody_bound",
        requested_scope=None,
        target_scope=Scope("local", ()),
        idempotency_key=None,
        mutation_id=None,
        command_digest=None,
    )
    elsewhere = replace(
        unbound, chain_identity="elsewhere", requested_scope=Scope("elsewhere", ())
    )
    replay = replace(unbound, mutation_id=None, replay_of_mutation_id=uuid4())
    denied = replace(unbound, mutation_id=None, outcome=Outcome.DENY)

    def judged(*drafts: AuditDraft) -> None:
        verification._verify_custody_present(
            {
                str(index): AuditEvent(draft, index + 1, uuid4(), NOW, bytes(32))
                for index, draft in enumerate(drafts)
            }
        )

    judged(unbound, bound, bound, replay, denied, elsewhere)
    judged(unbound, checkpoint, bound, elsewhere)
    for first in (bound, checkpoint):
        with pytest.raises(VerificationError) as caught:
            judged(unbound, first, elsewhere, unbound)
        assert caught.value.code == "custody_binding_missing"
        assert caught.value.event is not None
        assert caught.value.event.draft == unbound


@pytest.mark.postgres
def test_a_writer_that_names_a_missing_row_commits_nothing(
    catalogue: Catalogue, facts: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = [canonical_audit_bytes(event) for event in _events(catalogue)]
    monkeypatch.setattr(
        "cairn.authority.mutations._insert_invalidation",
        lambda transaction, record: None,
    )
    with pytest.raises(CatalogueTransactionError) as caught:
        _authority(catalogue).invalidate(
            _ACTOR,
            InvalidateFacts((UUID(facts["ingested"]),), "never written", None),
            idempotency_key=uuid4(),
            correlation_id=uuid4(),
        )
    assert caught.value.code == "custody_row_missing"
    assert [canonical_audit_bytes(event) for event in _events(catalogue)] == before
