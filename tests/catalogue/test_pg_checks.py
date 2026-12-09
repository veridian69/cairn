"""Every CHECK of SQLite schema 13 against its PostgreSQL translation (plan
slice 3, Task A3).

``pg_check_cases.json`` maps each SQLite CHECK to one PostgreSQL constraint
and gives its cases, through a shape or directly. A shape is a template of
the SQLite expression: the test matches the expression against it and builds
the cases from the constants it finds there, so a bound or a class is never
typed twice. Before any case runs, the test checks that the cases contain
what the plan requires of them, derived from the expression on its own:
an accepted and a refused value, both sides of every numeric bound, every
enumeration member and a non-member, a value failing each position class
of a pattern, NULL for a nullable column and one case per branch.

Each case runs over the same prerequisite rows on both backends, in two
transactions that are both rolled back: a control row valid in every
column, then the same row with one value changed. A verdict counts only if
the refusal is a CHECK of the right name: 23514 with the mapped constraint
on PostgreSQL, ``SQLITE_CONSTRAINT_CHECK`` naming the constraint or its
expression on SQLite. Two disagreements are recorded, once per constraint
they reach, each with the outcome and the stage it is expected at on each
backend.

SQLite's side is a catalogue of schema 13 built by the packaged migrations
without the runner's own rows (``sqlite_ddl.build_empty_catalogue``), so
the singleton tables can take a row too. Its schema is held to the one the
runner builds. The prerequisite rows satisfy the foreign keys and the
insert guards (Task A4) of both.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import itertools
import json
import random
import re
import shutil
import sqlite3
import string
import zlib
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
import test_pg_baseline as baseline
from psycopg import errors
from support import pg_catalogue, sqlite_ddl
from support.postgres import PostgresDatabase

from cairn.bootstrap.procedures import bootstrap_realm
from cairn.catalogue.migration import migrate_catalogue
from cairn.catalogue.sqlite import CATALOGUE_FILENAME, _open_write_connection

CHECK_CASES = Path(__file__).with_name("pg_check_cases.json")
SCHEMA = pg_catalogue.SCHEMA
ACCEPT = "accept"
REFUSE = "refuse"
Row = dict[str, Any]
Outcome = tuple[str, str]
ACCEPTED: Outcome = ("accepted", "")


def _document() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(CHECK_CASES.read_text(encoding="utf-8"))
    return loaded


DOCUMENT = _document()


def _sqlite() -> sqlite_ddl.Schema:
    return sqlite_ddl.final_schema()


# --- Prerequisite rows -------------------------------------------------------------


def _uuid(n: int) -> str:
    return f"{n:08x}-0000-4000-8000-{n:012x}"


AT = "2026-11-26T12:00:00.000000Z"
DIGEST = bytes(32)
REALM = "default"
INSTANCE = str(sqlite_ddl.INSTANCE_ID)
REFS = {
    "PRINCIPAL": _uuid(1),
    "EVENT": _uuid(2),
    "CUSTODY_EVENT": _uuid(3),
    "ASSERTION": _uuid(4),
    "CUSTODY_ASSERTION": _uuid(5),
    "FACT": _uuid(6),
    "OTHER_FACT": _uuid(7),
    "EVIDENCE": _uuid(8),
    "CREDENTIAL": _uuid(9),
    "GRANT": _uuid(10),
    "DISAGREEMENT": _uuid(11),
    "SESSION": _uuid(12),
    "TURN": _uuid(13),
    "PREPARE_TURN": _uuid(14),
    "ABANDON_TURN": _uuid(15),
    "ABANDONED_TURN": _uuid(16),
    "PROPOSAL": _uuid(17),
    "CLAIM_KEY": _uuid(18),
    "CUSTODY_MUTATION": _uuid(19),
    "INSTANCE": INSTANCE,
}
PRINCIPAL = REFS["PRINCIPAL"]
EVENT = REFS["EVENT"]
SESSION = REFS["SESSION"]
TURN = REFS["TURN"]
CLAIM_KEY = REFS["CLAIM_KEY"]
# Rows of the world, numbered 40 to 99; control rows' own keys from 200.
_KEY = {
    name: _uuid(40 + index)
    for index, name in enumerate(
        [
            "custody_key",
            "claim_mutation",
            "proposal_key",
            "proposal_mutation",
            "operations_key",
            "operations_mutation",
            "claims_key",
            "claims_mutation",
            "terminal_mutation",
            "proposals_key",
            "proposals_mutation",
            "decision_key",
            "decision_mutation",
            "idempotency_key",
            "idempotency_mutation",
            "prepare_mutation",
        ]
    )
}
_NEW = {
    name: _uuid(200 + index)
    for index, name in enumerate(
        [
            "event",
            "chain",
            "principal",
            "credential",
            "grant",
            "assertion",
            "evidence",
            "fact",
            "work",
            "mutation",
            "relationship",
            "session",
            "turn",
            "attempt",
            "visit",
            "proposal",
        ]
    )
}
# One spare session operation per table whose control row needs its own.
SPARE_OPERATIONS = {
    "session-open": _uuid(60),
    "session-begin": _uuid(61),
    "session-prepare": _uuid(62),
    "session-abandon": _uuid(63),
    "session-issue-visit": _uuid(64),
}


def _defaults() -> dict[str, Row]:
    """A control row per table: valid in every column over the world."""
    new, key = _NEW, _KEY
    return {
        "catalogue_metadata": {
            "singleton": 1,
            "format": "cairn.catalogue/v1",
            "instance_id": INSTANCE,
            "created_at": AT,
        },
        "schema_migrations": {
            "version": 1,
            "name": "catalogue_foundation",
            "sql_sha256": DIGEST,
            "applied_at": AT,
        },
        "realms": {"realm_id": "acme", "created_at": AT},
        "audit_heads": {
            "chain_kind": "instance",
            "chain_identity": new["chain"],
            "last_sequence": 0,
            "last_hash": DIGEST,
        },
        "audit_events": {
            "chain_kind": "instance",
            "chain_identity": new["chain"],
            "sequence": 1,
            "event_id": new["event"],
            "recorded_at": AT,
            "previous_hash": DIGEST,
            "event_hash": DIGEST,
            "action_kind": "system",
            "action_code": "test",
            "outcome": "allow",
            "reason_code": "test",
            "canonical_event": b"{}",
        },
        "audit_scope_index": {
            "chain_kind": "instance",
            "chain_identity": INSTANCE,
            "sequence": 1,
            "role": "source",
            "ordinal": -1,
            "segment_kind": None,
            "segment_id": None,
        },
        "principals": {
            "principal_id": new["principal"],
            "kind": "human",
            "label": "other",
            "created_at": AT,
        },
        "credentials": {
            "credential_id": new["credential"],
            "principal_id": PRINCIPAL,
            "verifier": DIGEST,
            "created_at": AT,
            "expires_at": None,
        },
        "grants": {
            "grant_id": new["grant"],
            "principal_id": PRINCIPAL,
            "realm_id": REALM,
            "scope_segments": "[]",
            "operations": '["memory-read"]',
            "read_clearance": "internal",
            "write_classifications": '["internal"]',
            "delegable_operations": None,
            "issued_by": None,
            "expires_at": None,
            "created_at": AT,
        },
        "credential_revocations": {
            "credential_id": REFS["CREDENTIAL"],
            "revoked_at": AT,
            "revoked_by": None,
            "reason_code": "revoked",
        },
        "grant_revocations": {
            "grant_id": REFS["GRANT"],
            "revoked_at": AT,
            "revoked_by": None,
            "reason_code": "revoked",
        },
        "assertions": {
            "assertion_id": new["assertion"],
            "realm_id": REALM,
            "scope_segments": "[]",
            "classification": "internal",
            "source_type": "human",
            "principal_id": PRINCIPAL,
            "observed_at": None,
            "metadata": None,
            "recorded_at": AT,
        },
        "evidence_records": {
            "evidence_id": new["evidence"],
            "realm_id": REALM,
            "scope_segments": "[]",
            "classification": "internal",
            "payload_digest": DIGEST,
            "assertion_id": REFS["ASSERTION"],
            "payload_length": 1,
            "external_uri": None,
            "recorded_at": AT,
        },
        "facts": {
            "fact_id": new["fact"],
            "realm_id": REALM,
            "scope_segments": "[]",
            "body": "a fact",
            "trust": "candidate",
            "classification": "internal",
            "assertion_id": REFS["ASSERTION"],
            "derived_from": None,
            "promoted_by": None,
            "evidence_id": None,
            "valid_from": None,
            "valid_to": None,
            "recorded_at": AT,
        },
        "fact_invalidations": {
            "fact_id": REFS["FACT"],
            "invalidated_at": AT,
            "principal_id": PRINCIPAL,
            "superseded_by": None,
            "reason": "superseded",
        },
        "evidence_outbox": {
            "work_id": new["work"],
            "kind": "store-payload",
            "evidence_id": REFS["EVIDENCE"],
            "mutation_id": new["mutation"],
            "payload": b"x",
            "created_at": AT,
            "attempts": 0,
            "last_attempt_at": None,
            "last_failure_code": None,
        },
        "projection_outbox": {
            "work_id": new["work"],
            "kind": "fact-ingested",
            "fact_id": REFS["FACT"],
            "mutation_id": new["mutation"],
            "created_at": AT,
            "attempts": 0,
            "last_attempt_at": None,
            "last_failure_code": None,
        },
        "idempotency_records": _idempotency_row(
            "memory-ingest", key["idempotency_key"], key["idempotency_mutation"]
        ),
        "memory_disagreements": {
            "relationship_id": new["relationship"],
            "realm_id": REALM,
            "scope_segments": "[]",
            "left_fact_id": REFS["FACT"],
            "right_fact_id": REFS["OTHER_FACT"],
            "classification": "internal",
            "principal_id": PRINCIPAL,
            "reason": "why",
            "recorded_at": AT,
            "mutation_id": new["mutation"],
        },
        "memory_resolutions": {
            "relationship_id": new["relationship"],
            "disagreement_id": REFS["DISAGREEMENT"],
            "evidence_id": REFS["EVIDENCE"],
            "selected_fact_id": None,
            "classification": "internal",
            "principal_id": PRINCIPAL,
            "reason": "why",
            "recorded_at": AT,
            "mutation_id": new["mutation"],
        },
        "memory_session_operations": _operation_row(
            "session-open", key["operations_key"], key["operations_mutation"]
        ),
        "memory_sessions": {
            "session_id": new["session"],
            "instance_id": INSTANCE,
            "principal_id": PRINCIPAL,
            "realm_id": REALM,
            "scope_segments": "[]",
            "classification": "internal",
            "mutation_id": SPARE_OPERATIONS["session-open"],
        },
        "memory_session_turns": {
            "session_id": SESSION,
            "turn_id": new["turn"],
            "attempt_id": new["attempt"],
            "replaces_turn_id": None,
            "mutation_id": SPARE_OPERATIONS["session-begin"],
        },
        "memory_session_preparations": {
            "session_id": SESSION,
            "turn_id": REFS["PREPARE_TURN"],
            "payload": b"{}",
            "payload_digest": DIGEST,
            "mutation_id": SPARE_OPERATIONS["session-prepare"],
        },
        "memory_session_abandonments": {
            "session_id": SESSION,
            "turn_id": REFS["ABANDON_TURN"],
            "reason": "why",
            "mutation_id": SPARE_OPERATIONS["session-abandon"],
        },
        "memory_session_visits": {
            "session_id": SESSION,
            "visit_id": new["visit"],
            "watermark": 1,
            "issued_at": AT,
            "mutation_id": SPARE_OPERATIONS["session-issue-visit"],
        },
        "memory_session_commit_claims": _claim_row(
            key["claims_key"], key["claims_mutation"]
        ),
        "memory_session_terminals": {
            "session_id": SESSION,
            "turn_id": TURN,
            "preparation_mutation_id": key["prepare_mutation"],
            "preparation_digest": DIGEST,
            "state": "skipped",
            "mutation_id": key["terminal_mutation"],
            "principal_id": PRINCIPAL,
            "operation": "session-commit",
            "idempotency_key": CLAIM_KEY,
            "command_digest": DIGEST,
            "recorded_at": AT,
            "result": b"{}",
            "custody_mutation_id": None,
            "custody_event_id": None,
            "custody_assertion_id": None,
        },
        "memory_proposals": _proposal_row(
            new["proposal"], key["proposals_key"], key["proposals_mutation"]
        ),
        "memory_proposal_decisions": {
            "proposal_id": REFS["PROPOSAL"],
            "state": "rejected",
            "principal_id": PRINCIPAL,
            "operation": "memory-proposal-reject",
            "idempotency_key": key["decision_key"],
            "command_digest": DIGEST,
            "mutation_id": key["decision_mutation"],
            "recorded_at": AT,
            "reason": "no",
            "evidence_id": None,
            "promoted_fact_id": None,
            "target_classification": None,
        },
    }


def _idempotency_row(operation: str, key: str, mutation: str) -> Row:
    return {
        "principal_id": PRINCIPAL,
        "operation": operation,
        "idempotency_key": key,
        "command_digest": DIGEST,
        "result_schema": "cairn.test/v1",
        "result_bytes": b"{}",
        "result_digest": DIGEST,
        "mutation_id": mutation,
        "original_event_id": EVENT,
        "created_at": AT,
    }


def _operation_row(operation: str, key: str, mutation: str) -> Row:
    return {
        "mutation_id": mutation,
        "principal_id": PRINCIPAL,
        "operation": operation,
        "idempotency_key": key,
        "command_digest": DIGEST,
        "recorded_at": AT,
    }


def _claim_row(key: str, mutation: str) -> Row:
    return {
        "principal_id": PRINCIPAL,
        "operation": "session-commit-claim",
        "idempotency_key": key,
        "command_digest": DIGEST,
        "session_id": SESSION,
        "turn_id": TURN,
        "preparation_mutation_id": _KEY["prepare_mutation"],
        "preparation_digest": DIGEST,
        "mutation_id": mutation,
    }


def _proposal_row(proposal: str, key: str, mutation: str) -> Row:
    return {
        "proposal_id": proposal,
        "source_fact_id": REFS["FACT"],
        "realm_id": REALM,
        "scope_segments": "[]",
        "target_segments": "[]",
        "classification": "internal",
        "reason": "why",
        "principal_id": PRINCIPAL,
        "operation": "memory-propose",
        "idempotency_key": key,
        "command_digest": DIGEST,
        "mutation_id": mutation,
        "recorded_at": AT,
    }


def _world() -> list[tuple[str, Row]]:
    """The rows every case stands on, valid under SQLite's CHECKs, keys and
    insert guards, in an order that satisfies the immediate keys. Every
    deferred key of a control row has its parent here too."""
    d = _defaults()
    serial = itertools.count(100)
    rows: list[tuple[str, Row]] = [
        ("realms", {"realm_id": REALM, "created_at": AT}),
        (
            "principals",
            d["principals"] | {"principal_id": PRINCIPAL, "label": "tester"},
        ),
    ]
    for sequence, event in enumerate((EVENT, REFS["CUSTODY_EVENT"]), start=1):
        rows.append(
            (
                "audit_events",
                d["audit_events"]
                | {"chain_identity": INSTANCE, "sequence": sequence, "event_id": event},
            )
        )
    for assertion in (REFS["ASSERTION"], REFS["CUSTODY_ASSERTION"]):
        rows.append(("assertions", d["assertions"] | {"assertion_id": assertion}))
    rows.append(
        ("evidence_records", d["evidence_records"] | {"evidence_id": REFS["EVIDENCE"]})
    )
    for fact in (REFS["FACT"], REFS["OTHER_FACT"]):
        rows.append(("facts", d["facts"] | {"fact_id": fact}))
    rows.append(
        ("credentials", d["credentials"] | {"credential_id": REFS["CREDENTIAL"]})
    )
    rows.append(("grants", d["grants"] | {"grant_id": REFS["GRANT"]}))

    def operation(name: str, mutation: str | None = None) -> str:
        key, made = _uuid(next(serial)), mutation or _uuid(next(serial))
        rows.append(("idempotency_records", _idempotency_row(name, key, made)))
        rows.append(("memory_session_operations", _operation_row(name, key, made)))
        return made

    rows.append(
        (
            "memory_sessions",
            d["memory_sessions"]
            | {"session_id": SESSION, "mutation_id": operation("session-open")},
        )
    )
    for turn in ("TURN", "PREPARE_TURN", "ABANDON_TURN", "ABANDONED_TURN"):
        rows.append(
            (
                "memory_session_turns",
                d["memory_session_turns"]
                | {
                    "turn_id": REFS[turn],
                    "attempt_id": _uuid(next(serial)),
                    "mutation_id": operation("session-begin"),
                },
            )
        )
    rows.append(
        (
            "memory_session_preparations",
            d["memory_session_preparations"]
            | {
                "turn_id": TURN,
                "mutation_id": operation("session-prepare", _KEY["prepare_mutation"]),
            },
        )
    )
    rows.append(
        (
            "memory_session_abandonments",
            d["memory_session_abandonments"]
            | {
                "turn_id": REFS["ABANDONED_TURN"],
                "mutation_id": operation("session-abandon"),
            },
        )
    )
    for name, mutation in SPARE_OPERATIONS.items():
        operation(name, mutation)
    key = _KEY
    for operation_name, idempotency_key, mutation in (
        ("session-commit-claim", CLAIM_KEY, key["claim_mutation"]),
        ("memory-propose", key["proposal_key"], key["proposal_mutation"]),
        ("memory-ingest", key["custody_key"], REFS["CUSTODY_MUTATION"]),
        # The deferred keys of the control rows.
        ("session-open", key["operations_key"], key["operations_mutation"]),
        ("session-commit-claim", key["claims_key"], key["claims_mutation"]),
        ("session-commit", CLAIM_KEY, key["terminal_mutation"]),
        ("memory-propose", key["proposals_key"], key["proposals_mutation"]),
        ("memory-proposal-reject", key["decision_key"], key["decision_mutation"]),
    ):
        rows.append(
            (
                "idempotency_records",
                _idempotency_row(operation_name, idempotency_key, mutation),
            )
        )
    rows.append(
        ("memory_session_commit_claims", _claim_row(CLAIM_KEY, key["claim_mutation"]))
    )
    rows.append(
        (
            "memory_disagreements",
            d["memory_disagreements"] | {"relationship_id": REFS["DISAGREEMENT"]},
        )
    )
    rows.append(
        (
            "memory_proposals",
            _proposal_row(
                REFS["PROPOSAL"], key["proposal_key"], key["proposal_mutation"]
            ),
        )
    )
    return rows


# --- Entries, identities and values --------------------------------------------------


def _decode(raw: Any) -> Any:
    """A value as the document writes it: JSON scalars as they are, bytes
    as ``{"hex"}``, a world identifier as ``{"ref"}``, a long string as
    ``{"repeat", "times"}``."""
    if isinstance(raw, dict):
        if set(raw) == {"hex"}:
            return bytes.fromhex(raw["hex"])
        if set(raw) == {"ref"}:
            return REFS[raw["ref"]]
        if set(raw) == {"repeat", "times"}:
            return raw["repeat"] * raw["times"]
        raise AssertionError(f"unknown value form {raw!r}")
    return raw


def _decode_row(raw: dict[str, Any] | None) -> Row:
    return {column: _decode(value) for column, value in (raw or {}).items()}


def _identity(entry: dict[str, Any]) -> tuple[str, str, str]:
    if "name" in entry:
        return (entry["table"], "name", entry["name"])
    return (entry["table"], "expression", entry["expression"])


@dataclass(frozen=True)
class Spec:
    """One SQLite CHECK, its entry and its PostgreSQL name."""

    entry: dict[str, Any] = field(hash=False, compare=False)
    check: sqlite_ddl.Check
    table: sqlite_ddl.Table = field(hash=False, compare=False)

    @property
    def postgres(self) -> str:
        return str(self.entry["postgres"])

    @property
    def expression(self) -> str:
        return self.check.expression

    @property
    def control(self) -> Row:
        return _decode_row(self.entry.get("control"))

    @property
    def null_control(self) -> Row:
        return _decode_row(self.entry.get("null_control", self.entry.get("control")))

    def column_type(self, column: str) -> str:
        return self.table.column(column).declared_type.upper()

    def __str__(self) -> str:
        return f"{self.table.name}.{self.postgres}"


def _spec(entry: dict[str, Any]) -> Spec:
    table = _sqlite().tables[entry["table"]]
    found = [check for check in table.checks if check.identity() == _identity(entry)]
    assert len(found) == 1, f"{_identity(entry)} is not one SQLite CHECK"
    return Spec(entry, found[0], table)


def _entries() -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = DOCUMENT["checks"]
    return entries


def _entry_id(entry: dict[str, Any]) -> str:
    return f"{entry['table']}:{entry['postgres']}"


@functools.cache
def _names() -> dict[tuple[str, tuple[str, str, str]], str]:
    """(table, SQLite identity) to PostgreSQL name."""
    return {
        (entry["table"], _identity(entry)): entry["postgres"] for entry in _entries()
    }


def _declaration_order(table: sqlite_ddl.Table) -> dict[str, int]:
    """PostgreSQL name to the CHECK's position in SQLite's DDL."""
    return {
        _names()[(table.name, check.identity())]: index
        for index, check in enumerate(table.checks)
    }


# --- Shapes ----------------------------------------------------------------------------

TEMPLATES = {
    "fixed_pattern": r"length\((?P<c>\w+)\) = (?P<n>\d+) AND (?P=c) GLOB "
    r"'(?P<p>[^'*]*)' AND (?P=c) NOT GLOB '\*\[\^(?P<k>[^\]']*)\]\*'",
    "label": r"length\((?P<c>\w+)\) BETWEEN (?P<lo>\d+) AND (?P<hi>\d+) AND "
    r"substr\((?P=c), 1, 1\) GLOB '\[(?P<f>[^\]']*)\]'(?: AND substr\((?P=c), "
    r"-1, 1\) GLOB '\[(?P<l>[^\]']*)\]')? AND (?P=c) NOT GLOB "
    r"'\*\[\^(?P<k>[^\]']*)\]\*'",
    "enumeration": r"(?P<c>\w+) (?:IN \((?P<m>'[^']*'(?:, ?'[^']*')*)\)"
    r"|= '(?P<one>[^']*)')",
    "integer_bound": r"(?P<c>\w+) (?:(?P<op>>=|>|=) (?P<n>-?\d+)"
    r"|BETWEEN (?P<lo>-?\d+) AND (?P<hi>-?\d+))",
    "byte_length": r"(?:typeof\((?P<t>\w+)\) = 'blob' AND )?length\((?P<c>\w+)\) "
    r"(?:(?P<op>=|>) (?P<n>\d+)|BETWEEN (?P<lo>\d+) AND (?P<hi>\d+))",
    "text_octets": r"length\(CAST\((?P<c>\w+) AS BLOB\)\) BETWEEN (?P<lo>\d+) "
    r"AND (?P<hi>\d+)",
    "char_length": r"length\((?P<c>\w+)\) = (?P<n>\d+)",
    "json_array": r"json_valid\((?P<c>\w+)\) AND json_type\((?P=c)\) = 'array'"
    r"(?: AND json_array_length\((?P=c)\) <= (?P<n>\d+))?"
    r"(?P<canonical> AND (?P=c) = json\((?P=c)\))?",
    "json_text": r"json_valid\((?P<c>\w+)\) AND length\(CAST\((?P=c) AS BLOB\)\) "
    r"<= (?P<n>\d+)",
    "json_bytes": r"(?:length\((?P<c>\w+)\) BETWEEN (?P<lo>\d+) AND (?P<hi>\d+) "
    r"AND )?json_valid\(CAST\((?P<d>\w+) AS TEXT\)\)",
    "uri": r"length\(CAST\((?P<c>\w+) AS BLOB\)\) BETWEEN (?P<lo>\d+) AND "
    r"(?P<hi>\d+) AND (?P=c) NOT GLOB '\*\[\^(?P<k>[^\]']*)\]\*' AND "
    r"instr\((?P=c), char\(58\)\) > (?P<at>\d+) AND substr\((?P=c), 1, 1\) GLOB "
    r"'\[(?P<f>[^\]']*)\]' AND substr\((?P=c), 1, instr\((?P=c), char\(58\)\) "
    r"- 1\) NOT GLOB '\*\[\^(?P<s>[^\]']*)\]\*'",
    "chain": r"\( (?P<k>\w+) = '(?P<v1>[^']*)' AND (?P<a1>.+) \) OR "
    r"\( (?P=k) = '(?P<v2>[^']*)' AND (?P<a2>.+) \)",
    "rebuild": r"\( (?P<k>\w+) = '(?P<v>[^']*)' AND (?P<c>\w+) IS NULL \) OR "
    r"\( (?P=k) <> '(?P=v)' AND (?P=c) IS NOT NULL AND (?P<a>.+) \)",
}

# Characters outside most classes, ASCII and not, one of them four bytes.
FOREIGN = ("x", "G", "A", " ", "\t", "\n", "é", "\u00a0", "\U0001f600", "_", ".")


@dataclass(frozen=True)
class Case:
    label: str
    control: Row
    change: Row
    # None: the spike's values, held to agreement only.
    expect: str | None
    branch: int | None = None
    # Other constraints the variant also violates, by PostgreSQL name.
    violates: tuple[str, ...] = ()


def _unwrap(expression: str) -> tuple[str | None, str]:
    """``c IS NULL OR inner``, with one pair of enclosing parentheses
    removed from ``inner``: the column and the inner expression."""
    match = re.fullmatch(r"(?P<c>\w+) IS NULL OR (?P<inner>.+)", expression)
    if match is None:
        return None, expression
    inner = match["inner"]
    if inner.startswith("( ") and inner.endswith(" )"):
        tokens = sqlite_ddl.tokenise(inner)
        if sqlite_ddl._closing(tokens, 0) == len(tokens) - 1:
            inner = inner[2:-2]
    return match["c"], inner


def _template(name: str, expression: str) -> re.Match[str]:
    match = re.fullmatch(TEMPLATES[name], expression)
    assert match is not None, f"not of the shape {name}: {expression}"
    return match


def _members(spec: str) -> frozenset[str]:
    """The characters of a GLOB class body: ranges, and '-' first or last
    as itself."""
    members: set[str] = set()
    index = 0
    while index < len(spec):
        if index + 2 < len(spec) and spec[index + 1] == "-":
            members.update(
                chr(code) for code in range(ord(spec[index]), ord(spec[index + 2]) + 1)
            )
            index += 3
        else:
            members.add(spec[index])
            index += 1
    return frozenset(members)


def _positions(pattern: str) -> list[frozenset[str] | None]:
    """A GLOB pattern without '*', one entry per character: None for '?',
    the allowed characters for a literal or a class."""
    positions: list[frozenset[str] | None] = []
    index = 0
    while index < len(pattern):
        character = pattern[index]
        if character == "?":
            positions.append(None)
            index += 1
        elif character == "[":
            close = pattern.index("]", index + 2)
            body = pattern[index + 1 : close]
            assert not body.startswith("^"), pattern
            positions.append(_members(body))
            index = close + 1
        else:
            assert character != "*", pattern
            positions.append(frozenset(character))
            index += 1
    return positions


def _representatives(characters: frozenset[str]) -> list[str]:
    """One digit, one capital and one small letter, and every other
    character."""
    chosen: list[str] = []
    for test in (str.isdigit, str.isupper, str.islower):
        found = sorted(c for c in characters if c.isascii() and test(c))
        if found:
            chosen.append(found[0])
    chosen.extend(sorted(c for c in characters if not (c.isascii() and c.isalnum())))
    return chosen


def _substitute(value: str, index: int, character: str) -> str:
    return value[:index] + character + value[index + 1 :]


def _fixed_pattern_cases(
    column: str, match: re.Match[str], control: Row, branch: int | None
) -> list[Case]:
    size = int(match["n"])
    allowed = _members(match["k"])
    positions = _positions(match["p"])
    assert len(positions) == size, f"{column}: the pattern is not {size} long"
    digit = sorted(c for c in allowed if c.isalnum())[0]
    base = "".join(digit if p is None else sorted(p)[0] for p in positions)
    foreign = [c for c in FOREIGN if c not in allowed]
    cases = [
        Case("base", control, {column: base}, ACCEPT, branch),
        Case("one short", control, {column: base[:-1]}, REFUSE),
        Case("one long", control, {column: base + digit}, REFUSE),
        Case("trailing newline", control, {column: base + "\n"}, REFUSE),
    ]
    for index, allowed_here in enumerate(positions):
        if allowed_here is None:
            cases.append(
                Case(
                    f"position {index} outside the class",
                    control,
                    {column: _substitute(base, index, foreign[0])},
                    REFUSE,
                )
            )
            continue
        for character in sorted(allowed_here - {base[index]}):
            cases.append(
                Case(
                    f"position {index} member {character!r}",
                    control,
                    {column: _substitute(base, index, character)},
                    ACCEPT,
                    branch,
                )
            )
        wrong = sorted(allowed - allowed_here)
        picks = {
            next((c for c in wrong if not c.isalnum()), None),
            next((c for c in wrong if c.isalnum()), None),
        } - {None}
        for character in sorted(c for c in picks if c is not None):
            cases.append(
                Case(
                    f"position {index} fails with {character!r}",
                    control,
                    {column: _substitute(base, index, character)},
                    REFUSE,
                )
            )
    first_any = positions.index(None)
    for character in foreign[1:]:
        cases.append(
            Case(
                f"{character!r} at position {first_any}",
                control,
                {column: _substitute(base, first_any, character)},
                REFUSE,
            )
        )
    for character in sorted(allowed - {base[first_any]}):
        cases.append(
            Case(
                f"class member {character!r} at position {first_any}",
                control,
                {column: _substitute(base, first_any, character)},
                ACCEPT,
                branch,
            )
        )
    separators = sorted(
        {c for p in positions if p is not None and len(p) == 1 for c in p} & allowed
    )
    for separator in separators:
        value = "".join(
            separator if p is None else base[index] for index, p in enumerate(positions)
        )
        cases.append(
            Case(
                f"only {separator!r} where any",
                control,
                {column: value},
                ACCEPT,
                branch,
            )
        )
    return cases


def _label_cases(
    column: str, match: re.Match[str], control: Row, branch: int | None
) -> list[Case]:
    low, high = int(match["lo"]), int(match["hi"])
    first = _members(match["f"])
    last = _members(match["l"]) if match["l"] else None
    allowed = _members(match["k"])
    filler = sorted(first & (last or allowed) & allowed)[0]
    foreign = [c for c in FOREIGN if c not in allowed]
    cases = [Case("base", control, {column: filler * 3}, ACCEPT, branch)]
    for bound in (low, high):
        for size in (bound - 1, bound, bound + 1):
            cases.append(
                Case(
                    f"{size} characters",
                    control,
                    {column: filler * size},
                    ACCEPT if low <= size <= high else REFUSE,
                    branch if low <= size <= high else None,
                )
            )
    for character in _representatives(allowed - first):
        cases.append(
            Case(f"first {character!r}", control, {column: character + filler}, REFUSE)
        )
    if last is not None:
        for character in _representatives(allowed - last):
            cases.append(
                Case(
                    f"last {character!r}", control, {column: filler + character}, REFUSE
                )
            )
            cases.append(
                Case(
                    f"inner {character!r}",
                    control,
                    {column: filler + character + filler},
                    ACCEPT,
                    branch,
                )
            )
    for character in foreign:
        for value in (
            filler + character + filler,
            character + filler,
            filler + character,
        ):
            cases.append(
                Case(f"foreign {character!r}", control, {column: value}, REFUSE)
            )
    for character in _representatives(first & (last or allowed)):
        cases.append(
            Case(f"just {character!r}", control, {column: character}, ACCEPT, branch)
        )
    return cases


def _enumeration_cases(
    spec: Spec, match: re.Match[str], branch: int | None
) -> list[Case]:
    column = match["c"]
    members = (
        [match["one"]]
        if match["one"] is not None
        else re.findall(r"'([^']*)'", match["m"])
    )
    controls = {
        member: _decode_row(row)
        for member, row in spec.entry.get("member_controls", {}).items()
    }
    violates = tuple(spec.entry.get("non_member_violates", ()))
    cases = [
        Case(
            f"member {member!r}",
            controls.get(member, spec.control),
            {column: member},
            ACCEPT,
            branch,
        )
        for member in members
    ]
    first = members[0]
    others = ["", first.upper(), first.capitalize(), first + " ", " " + first]
    others += [first[:-1], first + "\n", first + "\x7f", "other"]
    for value in dict.fromkeys(others):
        if value not in members:
            cases.append(
                Case(
                    f"non-member {value!r}",
                    spec.control,
                    {column: value},
                    REFUSE,
                    None,
                    violates,
                )
            )
    return cases


def _bounds(match: re.Match[str]) -> tuple[list[int], Callable[[int], bool]]:
    if match["op"] is not None:
        limit = int(match["n"])
        test: Callable[[int], bool] = {
            ">": lambda v: v > limit,
            ">=": lambda v: v >= limit,
            "=": lambda v: v == limit,
        }[match["op"]]
        return [limit], test
    low, high = int(match["lo"]), int(match["hi"])
    return [low, high], lambda v: low <= v <= high


def _points(bounds: list[int], floor: int | None = None) -> list[int]:
    points = sorted({p for b in bounds for p in (b - 1, b, b + 1)})
    return [p for p in points if floor is None or p >= floor]


def _integer_cases(
    column: str, match: re.Match[str], control: Row, branch: int | None
) -> list[Case]:
    bounds, test = _bounds(match)
    values = _points(bounds) + [2**63 - 1, -(2**63)]
    return [
        Case(
            f"{value}",
            control,
            {column: value},
            ACCEPT if test(value) else REFUSE,
            branch if test(value) else None,
        )
        for value in dict.fromkeys(values)
    ]


def _byte_length_cases(
    spec: Spec, match: re.Match[str], branch: int | None
) -> list[Case]:
    column = match["c"]
    control = spec.control
    base: bytes = (_defaults()[spec.table.name] | control)[column]
    if spec.entry.get("only_control"):
        return [Case("the control value", control, {column: base}, ACCEPT, branch)]
    keyed = bool(spec.entry.get("keyed"))
    bounds, test = _bounds(match)

    def sized(size: int) -> bytes:
        return (base * (size // len(base) + 1))[:size]

    cases = []
    for size in _points(bounds, floor=0):
        if keyed and test(size) and size != len(base):
            continue
        cases.append(
            Case(
                f"{size} bytes",
                control,
                {column: sized(size)},
                ACCEPT if test(size) else REFUSE,
                branch if test(size) else None,
            )
        )
    if not keyed:
        for bound in bounds:
            if bound > 0 and test(bound):
                cases.append(
                    Case("NUL bytes", control, {column: bytes(bound)}, ACCEPT, branch)
                )
                cases.append(
                    Case(
                        "0xff bytes", control, {column: b"\xff" * bound}, ACCEPT, branch
                    )
                )
    return cases


def _text_octets_cases(
    column: str, match: re.Match[str], control: Row, branch: int | None
) -> list[Case]:
    low, high = int(match["lo"]), int(match["hi"])

    def verdict(value: str) -> str:
        return ACCEPT if low <= len(value.encode()) <= high else REFUSE

    values = ["a" * size for size in _points([low, high], floor=0)]
    values += [
        "é" * (high // 2),
        "é" + "a" * (high - 1),
        "\U0001f600" * (high // 4),
        "\U0001f600" + "a" * (high - 3),
        "é",
        "\x00",
        "a\x00b",
    ]
    return [
        Case(
            f"{len(value.encode())} bytes, {len(value)} characters",
            control,
            {column: value},
            verdict(value),
            branch if verdict(value) == ACCEPT else None,
        )
        for value in values
    ]


def _char_length_cases(spec: Spec, match: re.Match[str]) -> list[Case]:
    column, size = match["c"], int(match["n"])
    control = spec.control
    if spec.entry.get("only_control"):
        value = (_defaults()[spec.table.name] | control)[column]
        return [Case("the control value", control, {column: value}, ACCEPT)]
    values = {
        "a" * (size - 1): REFUSE,
        "a" * size: ACCEPT,
        "a" * (size + 1): REFUSE,
        "é" * size: ACCEPT,
        "\U0001f600" * size: ACCEPT,
        "a" * (size - 1) + "é": ACCEPT,
        "é" * (size - 1): REFUSE,
        "é" * (size + 1): REFUSE,
    }
    if size % 2 == 0:
        values["e\u0301" * (size // 2)] = ACCEPT
    return [
        Case(
            f"{len(value)} characters, {len(value.encode())} bytes",
            control,
            {column: value},
            verdict,
        )
        for value, verdict in values.items()
    ]


def _nested(depth: int) -> str:
    return "[" * depth + "]" * depth


def _nested_objects(depth: int) -> str:
    return "[" + '{"a":' * (depth - 1) + "1" + "}" * (depth - 1) + "]"


# Valid JSON arrays with no whitespace outside strings and at most 16
# elements, so every array CHECK accepts them.
ARRAYS_VALID = [
    "[]",
    '["a"]',
    '[1,true,false,null,{"k":"v"},[]]',
    '["\\u0000"]',
    '["\\ud800"]',
    '["\\udc00"]',
    '["\\ud800\\udc00"]',
    '["é"]',
    '["\x7f"]',
    "[-0]",
    "[1E2]",
    "[1e+2]",
    "[-1.5e-3]",
    "[123456789012345678901234567890]",
    '[{"a":1,"a":2}]',
    '["a b"]',
    '["\\" "]',
    '["\\\\"," "]',
    '["\\/"]',
    '["\\u00E9"]',
    '["[[[["]',
    _nested(1000),
    _nested_objects(1000),
    '["' + "[" * 2000 + '"]',
    '["\\"' + "{" * 1001 + '"]',
]
ARRAYS_INVALID = [
    "{}",
    '{"a":1}',
    "1",
    '"a"',
    "null",
    "true",
    "",
    " ",
    "[",
    "]",
    "[1,]",
    "[01]",
    "['a']",
    '["a\tb"]',
    '["a\nb"]',
    '["a\x01b"]',
    "\ufeff[]",
    "\x0c[]",
    "\u00a0[]",
    "[True]",
    "[NaN]",
    "[Infinity]",
    "[.5]",
    "[1.]",
    "[+1]",
    "[0x1]",
    '["\\x41"]',
    '["\\u12"]',
    "/*c*/[]",
    "[]//c",
    "[1] x",
    "[1][2]",
    _nested(1001),
    _nested_objects(1001),
    _nested(100_000),
]
# Valid arrays with JSON whitespace outside their strings.
ARRAYS_SPACED = [
    " []",
    "[] ",
    "[ ]",
    "[\n]",
    "[1, 2]",
    "[1 ,2]",
    "[\t1]",
    "[\r\n1]",
    '[{"a" : 1}]',
    '["\\\\", " "]',
]


def _json_array_cases(
    column: str, match: re.Match[str], control: Row, branch: int | None
) -> list[Case]:
    bound = int(match["n"]) if match["n"] is not None else None
    canonical = bool(match["canonical"])
    cases = [
        Case("valid", control, {column: value}, ACCEPT, branch)
        for value in ARRAYS_VALID
    ]
    cases += [
        Case("invalid", control, {column: value}, REFUSE) for value in ARRAYS_INVALID
    ]
    cases += [
        Case(
            "spaced",
            control,
            {column: value},
            REFUSE if canonical else ACCEPT,
            None if canonical else branch,
        )
        for value in ARRAYS_SPACED
    ]
    if bound is not None:
        for size in _points([bound], floor=0):
            value = "[" + ",".join(["1"] * size) + "]"
            cases.append(
                Case(
                    f"{size} elements",
                    control,
                    {column: value},
                    ACCEPT if size <= bound else REFUSE,
                    branch if size <= bound else None,
                )
            )
    return cases


DOCUMENTS_VALID = [
    "{}",
    "null",
    "1",
    '"s"',
    "[]",
    '{"a":1,"a":2}',
    " {} ",
    '{"a" : [1, 2]}',
    "\n{}\r\n\t",
    '"\\u0000"',
    '"\\ud800"',
    '"é"',
    _nested(1000),
]
DOCUMENTS_INVALID = [
    "",
    " ",
    "{",
    "nul",
    "{'a':1}",
    '"a\tb"',
    "\ufeff{}",
    "\x0c{}",
    "{} x",
    '{"a":1,}',
    _nested(1001),
    _nested(100_000),
]


def _json_text_cases(
    column: str, match: re.Match[str], control: Row, branch: int | None
) -> list[Case]:
    limit = int(match["n"])
    cases = [
        Case("valid", control, {column: v}, ACCEPT, branch) for v in DOCUMENTS_VALID
    ]
    cases += [Case("invalid", control, {column: v}, REFUSE) for v in DOCUMENTS_INVALID]
    for size in _points([limit], floor=2):
        value = '"' + "a" * (size - 2) + '"'
        verdict = ACCEPT if size <= limit else REFUSE
        cases.append(Case(f"{size} bytes", control, {column: value}, verdict))
    # Bytes, not characters: the first is LIMIT bytes, the second one more
    # in fewer characters.
    cases.append(
        Case(
            "multibyte at the limit",
            control,
            {column: '"' + "é" * ((limit - 2) // 2) + '"'},
            ACCEPT,
        )
    )
    cases.append(
        Case(
            "multibyte over the limit",
            control,
            {column: '"é' + "a" * (limit - 3) + '"'},
            REFUSE,
        )
    )
    return cases


BYTES_VALID = [
    b"{}",
    b"[]",
    b"1",
    b"null",
    b'"\xc3\xa9"',
    b'"\xf0\x9f\x98\x80"',
    b'["\\u0000"]',
    b'["\\ud800"]',
    b" {} ",
    _nested(1000).encode(),
]
BYTES_INVALID = [
    b"",
    b" ",
    b"{",
    b"nope",
    b"\x00",
    b"\x00{}",
    b'["a\x00b"]',
    b"\xef\xbb\xbf{}",
    b"{} x",
    b'"a\tb"',
    _nested(1001).encode(),
    _nested(100_000).encode(),
]


def _json_bytes_cases(column: str, match: re.Match[str], control: Row) -> list[Case]:
    cases = [Case("valid", control, {column: v}, ACCEPT) for v in BYTES_VALID]
    cases += [Case("invalid", control, {column: v}, REFUSE) for v in BYTES_INVALID]
    if match["lo"] is not None:
        low, high = int(match["lo"]), int(match["hi"])
        for size in _points([low, high], floor=0):
            if size <= 2:
                value = b"12"[:size]
            else:
                value = b'"' + b"a" * (size - 2) + b'"'
            verdict = ACCEPT if low <= size <= high else REFUSE
            cases.append(Case(f"{size} bytes", control, {column: value}, verdict))
    return cases


def _uri_cases(spec: Spec, match: re.Match[str], branch: int | None) -> list[Case]:
    column, control = match["c"], spec.control
    low, high, at = int(match["lo"]), int(match["hi"]), int(match["at"])
    # The colon comes after at least ``at`` characters of scheme; the
    # shortest URI, a scheme of ``at`` characters and the colon, must
    # reach the lower bound for the values below to mean what they say.
    assert 1 <= at and low <= at + 1, (low, at)

    def uri(scheme: str, rest: str) -> str:
        """A scheme padded with 'a' to ``at`` characters, a colon, rest."""
        return scheme + "a" * max(0, at - len(scheme)) + ":" + rest

    def sized(octets: int) -> str:
        return uri("x", "a" * (octets - max(at, 1) - 1))

    accept = [
        uri("https", "//example.org/x"),
        uri("a", ""),
        uri("a", "b"),
        uri("A+b.c-d", "x"),
        uri("urn", "isbn:0"),
        uri("a", "b:c"),
        sized(high),
        sized(high - 1),
        uri("x", "!~"),
    ]
    refuse = [
        "a" * (low - 1),
        "a",
        "ab",
        "a" * (at - 1) + ":ab",
        uri("1a", "b"),
        uri("+a", "b"),
        uri("a_b", "c"),
        uri("a/b", "c"),
        uri("a%b", "c"),
        uri("a", "b c"),
        uri("a", "\t"),
        uri("a", "\x7f"),
        uri("a", "é"),
        uri("é", "a"),
        sized(high + 1),
    ]
    cases = [Case(f"{v[:12]!r}", control, {column: v}, ACCEPT, branch) for v in accept]
    cases += [Case(f"{v[:12]!r}", control, {column: v}, REFUSE) for v in refuse]
    return cases


def _nullable(spec: Spec, column: str | None, cases: list[Case]) -> list[Case]:
    if column is None:
        return cases
    return [Case("NULL", spec.null_control, {column: None}, ACCEPT, 1), *cases]


def _shape_cases(spec: Spec) -> list[Case]:
    shape = spec.entry["shape"]
    if shape == "cases":
        return []
    if shape in ("chain", "rebuild"):
        return _composite_cases(spec, shape)
    nullable, inner = _unwrap(spec.expression)
    match = _template(shape, inner)
    column = match["d"] if shape == "json_bytes" else match["c"]
    assert nullable in (None, column), f"{spec}: NULL is tested on another column"
    branch = 2 if nullable is not None else None
    control = spec.control
    if shape == "fixed_pattern":
        cases = _fixed_pattern_cases(column, match, control, branch)
    elif shape == "label":
        cases = _label_cases(column, match, control, branch)
    elif shape == "enumeration":
        cases = _enumeration_cases(spec, match, branch)
    elif shape == "integer_bound":
        cases = _integer_cases(column, match, control, branch)
    elif shape == "byte_length":
        assert spec.column_type(column) == "BLOB", spec
        assert match["t"] in (None, column), spec
        cases = _byte_length_cases(spec, match, branch)
    elif shape == "text_octets":
        cases = _text_octets_cases(column, match, control, branch)
    elif shape == "char_length":
        assert spec.column_type(column) == "TEXT", spec
        cases = _char_length_cases(spec, match)
    elif shape == "json_array":
        cases = _json_array_cases(column, match, control, branch)
    elif shape == "json_text":
        cases = _json_text_cases(column, match, control, branch)
    elif shape == "json_bytes":
        assert match["c"] in (None, column), spec
        cases = _json_bytes_cases(column, match, control)
    elif shape == "uri":
        cases = _uri_cases(spec, match, branch)
    else:
        raise AssertionError(f"{spec}: unknown shape {shape}")
    return _nullable(spec, nullable, cases)


def _composite_cases(spec: Spec, shape: str) -> list[Case]:
    match = _template(shape, spec.expression)
    if shape == "chain":
        # Each branch's control carries its discriminator as the
        # expression names it.
        controls = [
            _decode_row(row) | {match["k"]: match[f"v{number}"]}
            for number, row in enumerate(spec.entry["branch_controls"], 1)
        ]
        uuid = _template("fixed_pattern", match["a1"])
        label = _template("label", match["a2"])
        assert uuid["c"] == label["c"], spec
        return [
            *_fixed_pattern_cases(uuid["c"], uuid, controls[0], 1),
            *_label_cases(label["c"], label, controls[1], 2),
        ]
    uuid = _template("fixed_pattern", match["a"])
    assert uuid["c"] == match["c"], spec
    # The second branch needs a discriminator other than the expression's.
    held = (_defaults()[spec.table.name] | spec.control)[match["k"]]
    assert held != match["v"], f"{spec}: the control is in the first branch"
    return _fixed_pattern_cases(uuid["c"], uuid, spec.control, 2)


def _listed_cases(spec: Spec) -> list[Case]:
    return [
        Case(
            raw.get("note", "listed"),
            _decode_row(raw.get("control")),
            _decode_row(raw["change"]),
            raw["expect"],
            raw.get("branch"),
            tuple(raw.get("violates", ())),
        )
        for raw in spec.entry.get("cases", [])
    ]


def _spike_cases(spec: Spec) -> list[Case]:
    group = spec.entry.get("spike")
    if group is None:
        return []
    _, inner = _unwrap(spec.expression)
    column = _template(spec.entry["shape"], inner)["c"]
    return [
        Case(f"spike {value!r}", spec.control, {column: value}, None)
        for value in DOCUMENT["spike"][group]
    ]


@functools.cache
def _cases_for(identity: tuple[str, str, str]) -> tuple[Case, ...]:
    (entry,) = [e for e in _entries() if _identity(e) == identity]
    spec = _spec(entry)
    return tuple(_shape_cases(spec) + _listed_cases(spec) + _spike_cases(spec))


def _cases(spec: Spec) -> list[Case]:
    return list(_cases_for(spec.check.identity()))


def _rows(spec: Spec, case: Case) -> tuple[Row, Row]:
    control = _defaults()[spec.table.name] | case.control
    return control, control | case.change


# --- What the cases must contain ----------------------------------------------------


@dataclass(frozen=True)
class Requirement:
    key: str
    met: Callable[[Case, Row], bool]


_LITERAL = re.compile(r"'(?:[^']|'')*'")
_MEASURE = (
    r"(?:length\(CAST\((?P<octets>\w+) AS BLOB\)\)|json_array_length\((?P<elements>\w+)\)"
    r"|instr\((?P<colon>\w+), char\(58\)\)|length\((?P<length>\w+)\)"
    r"|(?<![\w(.])(?P<value>\w+))"
)
_BOUND = re.compile(
    _MEASURE + r" ?(?:(?:==|=|!=|<>|<=|>=|<|>) ?(?P<n>-?\d+)\b"
    r"|BETWEEN (?P<lo>-?\d+) AND (?P<hi>-?\d+))"
)
# The measures that cannot be negative.
_NON_NEGATIVE = ("octets", "elements", "colon", "length")


def _measure(kind: str, value: Any) -> int | None:
    if value is None:
        return None
    if kind == "value":
        return value if type(value) is int else None
    if kind == "length":
        return len(value) if isinstance(value, str | bytes) else None
    if kind == "octets":
        if isinstance(value, str):
            return len(value.encode())
        return len(value) if isinstance(value, bytes) else None
    if kind == "colon":
        return value.find(":") + 1 if isinstance(value, str) else None
    if kind == "elements" and isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, RecursionError):
            return None
        return len(parsed) if isinstance(parsed, list) else None
    return None


def _fold(text: str) -> str:
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in text)


def _requirements(spec: Spec) -> tuple[list[Requirement], list[str]]:
    """What the plan requires of this CHECK's cases, from its expression;
    and the points no value can reach, with the reason."""
    columns = {column.name for column in spec.table.columns}
    expression = spec.expression
    blank = _LITERAL.sub("''", expression)
    found = [
        Requirement(ACCEPT, lambda case, row: case.expect == ACCEPT),
        Requirement(REFUSE, lambda case, row: case.expect == REFUSE),
    ]
    unreachable: list[str] = []

    def at(kind: str, column: str, point: int) -> Callable[[Case, Row], bool]:
        return lambda case, row: _measure(kind, row.get(column)) == point

    for match in _BOUND.finditer(blank):
        kind = next(
            k for k in ("octets", "elements", "colon", "length", "value") if match[k]
        )
        column = match[kind]
        if column not in columns:
            continue
        text = match[0].split(" BETWEEN")[0]
        text = re.split(r" ?(?:==|=|!=|<>|<=|>=|<|>) ?-?\d+$", text)[0]
        bounds = (
            [int(match["n"])] if match["n"] else [int(match["lo"]), int(match["hi"])]
        )
        for point in _points(bounds):
            key = f"bound {text} {point}"
            if kind in _NON_NEGATIVE and point < 0:
                unreachable.append(f"{key}: a length or position is never negative")
                continue
            found.append(Requirement(key, at(kind, column, point)))

    def member(column: str, value: str) -> Callable[[Case, Row], bool]:
        return lambda case, row: row.get(column) == value

    def non_member(column: str, values: frozenset[str]) -> Callable[[Case, Row], bool]:
        return lambda case, row: (
            isinstance(row.get(column), str) and row[column] not in values
        )

    enumerations: list[tuple[str, list[str]]] = []
    for match in re.finditer(
        r"(?<![\w)'])(\w+) IN \(((?:'[^']*'\s*,?\s*)+)\)", expression
    ):
        enumerations.append((match[1], re.findall(r"'([^']*)'", match[2])))
    for match in re.finditer(r"(?<![\w)'])(\w+) ?(?:=|!=|<>) ?'([^']*)'", expression):
        enumerations.append((match[1], [match[2]]))
    for column, values in enumerations:
        if column not in columns:
            continue
        for value in values:
            found.append(
                Requirement(f"member {column} {value!r}", member(column, value))
            )
        found.append(
            Requirement(
                f"non-member {column} {sorted(values)}",
                non_member(column, frozenset(values)),
            )
        )

    def position(column: str, pattern: str, index: int) -> Callable[[Case, Row], bool]:
        positions = _positions(pattern)

        def met(case: Case, row: Row) -> bool:
            value = row.get(column)
            if not isinstance(value, str) or len(value) != len(positions):
                return False
            fails = [
                p is not None and value[i] not in p for i, p in enumerate(positions)
            ]
            return fails[index] and sum(fails) == 1

        return met

    def outside(
        column: str, allowed: frozenset[str], where: Callable[[str], str]
    ) -> Callable[[Case, Row], bool]:
        def met(case: Case, row: Row) -> bool:
            value = row.get(column)
            return (
                isinstance(value, str)
                and bool(value)
                and any(c not in allowed for c in where(value))
            )

        return met

    for match in re.finditer(r"(?<![\w)])(\w+) GLOB '([^']*)'", expression):
        column, pattern = match[1], match[2]
        if column in columns and "*" not in pattern:
            for index, allowed_here in enumerate(_positions(pattern)):
                if allowed_here is not None:
                    found.append(
                        Requirement(
                            f"pattern {column} {pattern!r} position {index}",
                            position(column, pattern, index),
                        )
                    )
    for match in re.finditer(r"(\w+) NOT GLOB '\*\[\^([^\]']*)\]\*'", expression):
        if match[1] in columns:
            found.append(
                Requirement(
                    f"class {match[1]} [^{match[2]}]",
                    outside(match[1], _members(match[2]), lambda v: v),
                )
            )
    for match in re.finditer(r"substr\((\w+), 1, 1\) GLOB '\[([^\]']*)\]'", expression):
        found.append(
            Requirement(
                f"first {match[1]} [{match[2]}]",
                outside(match[1], _members(match[2]), lambda v: v[0]),
            )
        )
    for match in re.finditer(
        r"substr\((\w+), -1, 1\) GLOB '\[([^\]']*)\]'", expression
    ):
        found.append(
            Requirement(
                f"last {match[1]} [{match[2]}]",
                outside(match[1], _members(match[2]), lambda v: v[-1]),
            )
        )
    for match in re.finditer(
        r"substr\((\w+), 1, instr\(\1, char\(58\)\) - 1\) NOT GLOB '\*\[\^([^\]']*)\]\*'",
        expression,
    ):
        found.append(
            Requirement(
                f"scheme {match[1]} [^{match[2]}]",
                outside(
                    match[1],
                    _members(match[2]),
                    lambda v: v[: v.find(":")] if v.find(":") > 0 else "",
                ),
            )
        )

    def like(column: str, literal: str, how: str) -> Callable[[Case, Row], bool]:
        def met(case: Case, row: Row) -> bool:
            value = row.get(column)
            if not isinstance(value, str):
                return False
            exact, folded = literal in value, _fold(literal) in _fold(value)
            return {
                "exact": exact,
                "folded": folded and not exact,
                "absent": not folded,
            }[how]

        return met

    for match in re.finditer(r"(\w+) (?:NOT )?LIKE '%([^%']*)%'", expression):
        for how in ("exact", "folded", "absent"):
            found.append(
                Requirement(
                    f"like {match[1]} {match[2]!r} {how}", like(match[1], match[2], how)
                )
            )

    def null(column: str) -> Callable[[Case, Row], bool]:
        return lambda case, row: column in row and row[column] is None

    words = {t.text for t in sqlite_ddl.tokenise(expression) if t.kind == "word"}
    for column in spec.table.columns:
        if column.name in words and not column.not_null:
            found.append(Requirement(f"null {column.name}", null(column.name)))

    for key, (conjuncts, index) in _isolations(expression).items():
        found.append(Requirement(key, _isolates(expression, conjuncts, index)))

    def branch(number: int) -> Callable[[Case, Row], bool]:
        return lambda case, row: case.expect == ACCEPT and case.branch == number

    for number in range(1, len(_branches(expression)[1]) + 1):
        found.append(Requirement(f"branch {number}", branch(number)))
    return found, unreachable


def _isolations(expression: str) -> dict[str, tuple[list[str], int]]:
    """One requirement per conjunct of each top-level disjunct that is a
    conjunction: its key, the disjunct's conjuncts and the conjunct's index."""
    disjuncts = sqlite_ddl.split_top_level(expression, "OR")
    found: dict[str, tuple[list[str], int]] = {}
    for number, disjunct in enumerate(disjuncts, 1):
        conjuncts = sqlite_ddl.split_top_level(disjunct, "AND")
        if len(conjuncts) < 2:
            continue
        where = f"branch {number} " if len(disjuncts) > 1 else ""
        for index, conjunct in enumerate(conjuncts):
            found[f"isolate {where}{conjunct}"] = (conjuncts, index)
    return found


def _truth(expression: str, row: Row) -> Any:
    """As ``_evaluate``, with an error as its own value: json_type() of
    malformed JSON raises rather than returning false."""
    try:
        return _evaluate(expression, row)
    except sqlite3.Error:
        return "error"


def _isolates(
    expression: str, conjuncts: list[str], index: int
) -> Callable[[Case, Row], bool]:
    """A refusing case in which this conjunct is false and every other
    conjunct of its disjunct satisfied as a CHECK is, true or NULL, by
    SQLite's evaluation of each; an evaluation error satisfies nothing."""

    def met(case: Case, row: Row) -> bool:
        if case.expect != REFUSE or _truth(expression, row) != 0:
            return False
        values = [_truth(conjunct, row) for conjunct in conjuncts]
        return values[index] == 0 and all(
            value in (1, None) for i, value in enumerate(values) if i != index
        )

    return met


def _branches(expression: str) -> tuple[str, list[str]]:
    """The top-level structure: ``("or", disjuncts)``, ``("equal", [left,
    right])`` for two booleans compared, or ``("none", [])``."""
    tokens = sqlite_ddl.tokenise(expression)
    parts: list[list[sqlite_ddl.Token]] = [[]]
    equal: list[list[sqlite_ddl.Token]] = [[]]
    depth = 0
    for token in tokens:
        if token.text == "(":
            depth += 1
        elif token.text == ")":
            depth -= 1
        if depth == 0 and token.is_word("OR"):
            parts.append([])
            continue
        if depth == 0 and token.text == "=":
            equal.append([])
        else:
            equal[-1].append(token)
        parts[-1].append(token)
    if len(parts) > 1:
        return "or", [sqlite_ddl.collapse(expression, part) for part in parts]
    if len(equal) == 2 and all(side[0].text == "(" for side in equal):
        return "equal", [sqlite_ddl.collapse(expression, side) for side in equal]
    return "none", []


@functools.cache
def _scratch() -> sqlite3.Connection:
    return sqlite3.connect(":memory:", check_same_thread=False)


def _evaluate(expression: str, row: Row) -> Any:
    """SQLite's value of ``expression`` over ``row``, outside any table."""
    names = list(row)
    select = ", ".join(f'? AS "{name}"' for name in names)
    found = (
        _scratch()
        .execute(
            f"SELECT ({expression}) FROM (SELECT {select})", [row[n] for n in names]
        )
        .fetchone()
    )
    return found[0]


def _json_byte_columns(table: sqlite_ddl.Table) -> set[str]:
    return {
        match[1]
        for check in table.checks
        for match in re.finditer(
            r"json_valid\(CAST\((\w+) AS TEXT\)\)", check.expression
        )
    }


def _verify(spec: Spec, cases: Sequence[Case]) -> list[str]:
    """Problems with the cases themselves, before any runs."""
    problems: list[str] = []
    columns = {column.name for column in spec.table.columns}
    kind, sides = _branches(spec.expression)
    json_bytes = _json_byte_columns(spec.table)
    by_name = {
        _names()[(spec.table.name, check.identity())]: check.expression
        for check in spec.table.checks
    }
    for case in cases:
        control, variant = _rows(spec, case)
        where = f"{case.label} {case.change!r:.80}"
        if len(case.change) != 1:
            problems.append(f"{where}: a variant changes exactly one value")
        if not set(case.control) | set(case.change) <= columns:
            problems.append(f"{where}: unknown column")
        if case.expect not in (ACCEPT, REFUSE, None):
            problems.append(f"{where}: unknown verdict {case.expect!r}")
        for column, value in variant.items():
            utf8 = (spec.table.name, column) in pg_catalogue.UTF8_BYTES_COLUMNS
            if isinstance(value, str) and "\x00" in value and not utf8:
                problems.append(
                    f"{where}: a raw NUL in {column} is a recorded exception"
                )
            if isinstance(value, bytes) and column in json_bytes:
                try:
                    value.decode("utf-8")
                except UnicodeDecodeError:
                    problems.append(
                        f"{where}: invalid UTF-8 in {column} is a recorded exception"
                    )
                accepted = _evaluate("json_valid(CAST(v AS TEXT))", {"v": value})
                if b"\x00" in value and accepted == 1:
                    problems.append(
                        f"{where}: a raw NUL SQLite accepts in {column} is a "
                        "recorded exception"
                    )
        if case.branch is not None:
            if kind == "or":
                held = _evaluate(sides[case.branch - 1], variant) == 1
            elif kind == "equal":
                wanted = 1 if case.branch == 1 else 0
                held = all(_evaluate(side, variant) == wanted for side in sides)
            else:
                held = False
            if not held:
                problems.append(f"{where}: branch {case.branch} does not hold")
        for other in case.violates:
            if other not in by_name or _evaluate(by_name[other], variant) != 0:
                problems.append(f"{where}: does not violate {other}")
        if case.violates and _evaluate(spec.expression, variant) != 0:
            problems.append(f"{where}: does not violate {spec.postgres}")
    return problems


def _missing(spec: Spec, cases: Sequence[Case]) -> tuple[set[str], list[str]]:
    requirements, unreachable = _requirements(spec)
    met = {
        requirement.key
        for requirement in requirements
        for case in cases
        if requirement.met(case, _rows(spec, case)[1])
    }
    return {r.key for r in requirements} - met, unreachable


def _impossible(spec: Spec) -> dict[str, str]:
    return {
        item["requirement"]: item["reason"] for item in spec.entry.get("impossible", [])
    }


def _unisolable(spec: Spec) -> dict[str, str]:
    """Conjuncts no value can make false alone, each with the kind of
    reason, which ``test_an_unisolable_conjunct_is_so_by_its_reason``
    verifies rather than trusts."""
    return {
        item["requirement"]: item["reason"] for item in spec.entry.get("unisolable", [])
    }


def _assert_cases_complete(spec: Spec, cases: Sequence[Case] | None = None) -> None:
    cases = _cases(spec) if cases is None else cases
    problems = _verify(spec, cases)
    missing, _ = _missing(spec, cases)
    impossible = _impossible(spec) | _unisolable(spec)
    assert not problems, f"{spec}:\n" + "\n".join(problems)
    assert missing == set(impossible), (
        f"{spec}: missing {sorted(missing - set(impossible))}, "
        f"recorded as impossible but present {sorted(set(impossible) - missing)}"
    )


# --- Backends -------------------------------------------------------------------------


def _key_name(
    table: str, columns: Sequence[str], parent: str, parent_columns: Sequence[str]
) -> str:
    """A foreign key by what identifies it on both backends."""
    return f"{table}({', '.join(columns)}) -> {parent}({', '.join(parent_columns)})"


SQLITE_KEYS = frozenset(
    _key_name(key.table, key.columns, key.parent, key.parent_columns)
    for key in _sqlite().foreign_keys()
)


def _insert_sql(table: str, row: Row, marker: str, schema: str = "") -> str:
    columns = ", ".join(f'"{c}"' for c in row)
    values = ", ".join([marker] * len(row))
    prefix = f'"{schema}".' if schema else ""
    return f'INSERT INTO {prefix}"{table}" ({columns}) VALUES ({values})'


class SqliteSide:
    def __init__(
        self, connection: sqlite3.Connection, schema: sqlite_ddl.Schema
    ) -> None:
        self.connection = connection
        self.schema = schema

    def refusal(self, table: str, message: str) -> str | None:
        """The PostgreSQL name of the CHECK a refusal message names."""
        prefix = "CHECK constraint failed: "
        if not message.startswith(prefix):
            return None
        text = message[len(prefix) :]
        collapsed = sqlite_ddl.collapse(text, sqlite_ddl.tokenise(text))
        for check in self.schema.tables[table].checks:
            if check.name == text or (
                check.name is None and check.expression == collapsed
            ):
                return _names()[(table, check.identity())]
        return None

    def insert(self, table: str, row: Row) -> Outcome:
        try:
            self.connection.execute(_insert_sql(table, row, "?"), list(row.values()))
        except sqlite3.IntegrityError as error:
            if error.sqlite_errorname == "SQLITE_CONSTRAINT_CHECK":
                name = self.refusal(table, str(error))
                if name is not None:
                    return ("check", name)
            return ("other", f"{error.sqlite_errorname}: {error}")
        except sqlite3.Error as error:
            return ("other", f"{type(error).__name__}: {error}")
        return ACCEPTED

    def unresolved(self) -> list[str]:
        """The foreign keys left unresolved now, as COMMIT would find them,
        each by its child table, key columns and parent (``_key_name``):
        ``foreign_key_check`` names the key by its position in the child's
        ``foreign_key_list``."""
        found = set()
        for table, _, parent, key_id in self.connection.execute(
            "PRAGMA foreign_key_check"
        ).fetchall():
            pairs = sorted(
                (seq, source, target)
                for key, seq, _, source, target, *_ in self.connection.execute(
                    f'PRAGMA foreign_key_list("{table}")'
                )
                if key == key_id
            )
            assert pairs and all(target is not None for *_, target in pairs), table
            found.add(
                _key_name(
                    table,
                    tuple(source for _, source, _ in pairs),
                    parent,
                    tuple(target for *_, target in pairs),
                )
            )
        return sorted(found)

    def attempt(self, table: str, row: Row) -> Outcome:
        """The insert's outcome, and if accepted whether it could commit:
        an accepted row whose deferred keys are unresolved is a failure."""
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            outcome = self.insert(table, row)
            if outcome == ACCEPTED:
                unresolved = self.unresolved()
                if unresolved:
                    return ("uncommittable", "; ".join(unresolved))
            return outcome
        finally:
            self.connection.execute("ROLLBACK")

    def write(self, rows: Sequence[tuple[str, Row]]) -> None:
        self.connection.execute("BEGIN IMMEDIATE")
        for table, row in rows:
            outcome = self.insert(table, row)
            assert outcome == ACCEPTED, (
                f"SQLite refused a prerequisite {table} row: {outcome}"
            )
        self.connection.execute("COMMIT")


class PostgresSide:
    def __init__(self, connection: psycopg.Connection[Any]) -> None:
        self.connection = connection
        self.keys: dict[str, str] | None = None

    @staticmethod
    def bind(table: str, row: Row) -> list[Any]:
        return [
            value.encode()
            if isinstance(value, str)
            and (table, column) in pg_catalogue.UTF8_BYTES_COLUMNS
            else value
            for column, value in row.items()
        ]

    def insert(self, table: str, row: Row) -> Outcome:
        try:
            self.connection.execute(
                _insert_sql(table, row, "%s", SCHEMA), self.bind(table, row)
            )
        except errors.CheckViolation as error:
            if error.sqlstate == "23514" and error.diag.table_name == table:
                return ("check", error.diag.constraint_name or "")
            return ("other", f"{error.sqlstate}: {error}")
        except psycopg.DataError as error:
            if error.sqlstate is None:
                return ("client", type(error).__name__)
            return ("other", f"{error.sqlstate}: {str(error).splitlines()[0]}")
        except psycopg.Error as error:
            return ("other", f"{error.sqlstate}: {str(error).splitlines()[0]}")
        return ACCEPTED

    def key(self, name: str) -> str:
        """The foreign key constraint ``name`` as ``_key_name`` gives it,
        held to its SQLite key by the correspondence of the baseline's
        parity test: child table, key columns, parent and parent columns."""
        if self.keys is None:
            self.keys = {
                held.name: _key_name(
                    table, held.columns, held.parent, held.parent_columns
                )
                for table, pg_table in baseline.read_pg(self.connection).tables.items()
                for held in pg_table.foreign_keys
            }
        assert self.keys[name] in SQLITE_KEYS, name
        return self.keys[name]

    def unresolved(self) -> list[str]:
        """The deferred foreign keys left unresolved now, as COMMIT would
        find them, by ``_key_name``. PostgreSQL stops at the first, so this
        names one at most. Only 23503 counts: any other error at this point
        (a timeout, a failing constraint trigger) is raised."""
        self.connection.execute("SAVEPOINT deferred")
        try:
            self.connection.execute("SET CONSTRAINTS ALL IMMEDIATE")
        except psycopg.Error as error:
            self.connection.execute("ROLLBACK TO SAVEPOINT deferred")
            if error.sqlstate != "23503":
                raise
            return [self.key(error.diag.constraint_name or "")]
        self.connection.execute("RELEASE SAVEPOINT deferred")
        return []

    def attempt(self, table: str, row: Row) -> Outcome:
        """As ``SqliteSide.attempt``; an error other than 23503 at the
        deferred check is the outcome ``deferred_error``, which no case
        expects."""
        try:
            outcome = self.insert(table, row)
            if outcome == ACCEPTED:
                try:
                    unresolved = self.unresolved()
                except psycopg.Error as error:
                    return ("deferred_error", f"{error.sqlstate}: {error}")
                if unresolved:
                    return ("uncommittable", "; ".join(unresolved))
            return outcome
        finally:
            self.connection.rollback()

    def write(self, rows: Sequence[tuple[str, Row]]) -> None:
        for table, row in rows:
            outcome = self.insert(table, row)
            assert outcome == ACCEPTED, (
                f"PostgreSQL refused a prerequisite {table} row: {outcome}"
            )
        self.connection.commit()


@pytest.fixture(scope="session")
def empty_catalogue(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Built once per process; each test works on a copy."""
    return sqlite_ddl.build_empty_catalogue(tmp_path_factory.mktemp("empty"))


@pytest.fixture
def sqlite_side(tmp_path: Path, empty_catalogue: Path) -> Iterator[SqliteSide]:
    shutil.copyfile(empty_catalogue, tmp_path / CATALOGUE_FILENAME)
    with ExitStack() as stack:
        connection = stack.enter_context(_open_write_connection(tmp_path, create=False))
        yield SqliteSide(connection, _sqlite())


@pytest.fixture
def postgres_side(postgres_database: PostgresDatabase) -> Iterator[PostgresSide]:
    with psycopg.connect(postgres_database.conninfo().reveal()) as connection:
        pg_catalogue.without_recorded_baseline(connection)
        yield PostgresSide(connection)


def _parents(spec: Spec, cases: Sequence[Case]) -> list[tuple[str, Row]]:
    """Rows a CHECK's accepted values need beyond the world: an audit event
    for every event identifier an accepted case refers to, and an
    idempotency record for every deferred key a control row or an accepted
    variant leaves unresolved, so that every accepted row could commit."""
    return _event_parents(spec, cases) + _deferred_parents(spec, cases)


def _deferred_parents(spec: Spec, cases: Sequence[Case]) -> list[tuple[str, Row]]:
    keys = [key for key in spec.table.foreign_keys if key.deferred]
    held: dict[str, set[tuple[str, ...]]] = {}
    for table, row in _world():
        for key in keys:
            if key.parent == table:
                held.setdefault(key.parent, set()).add(
                    tuple(row[c] for c in key.parent_columns)
                )
    added: list[tuple[str, Row]] = []
    serial = itertools.count(0xD000)
    for case in cases:
        rows = [_rows(spec, case)[0]]
        if case.expect == ACCEPT:
            rows.append(_rows(spec, case)[1])
        for row in rows:
            for key in keys:
                values = tuple(row[c] for c in key.columns)
                found = held.setdefault(key.parent, set())
                if None in values or values in found:
                    continue
                parent = _deferred_parent(key, values, row, serial)
                if _refused_by_parent(key.parent, parent):
                    continue
                added.append((key.parent, parent))
                for other in keys:
                    if other.parent == key.parent:
                        held[key.parent].add(
                            tuple(parent[c] for c in other.parent_columns)
                        )
    return added


def _deferred_parent(
    key: sqlite_ddl.ForeignKey,
    values: tuple[Any, ...],
    row: Row,
    serial: Iterator[int],
) -> Row:
    assert key.parent == "idempotency_records", key
    base = _idempotency_row(
        str(row.get("operation", "memory-ingest")),
        _uuid(next(serial)),
        _uuid(next(serial)),
    )
    return base | dict(zip(key.parent_columns, values, strict=True))


def _refused_by_parent(parent: str, row: Row) -> list[str]:
    """The parent's CHECKs that refuse ``row``, by SQLite's evaluation."""
    return [
        check.expression
        for check in _sqlite().tables[parent].checks
        if _evaluate(check.expression, row) == 0
    ]


def _unparentable(spec: Spec, row: Row) -> list[str]:
    """Deferred keys of ``row`` whose parent no backend could hold: the
    child's CHECKs accept a key value the parent's CHECKs refuse, so the
    row is accepted at the statement and can never commit, on either."""
    serial = itertools.count(0xE000)
    found = []
    for key in spec.table.foreign_keys:
        values = tuple(row[c] for c in key.columns)
        if not key.deferred or None in values:
            continue
        parent = _deferred_parent(key, values, row, serial)
        if _refused_by_parent(key.parent, parent):
            found.append(
                _key_name(key.table, key.columns, key.parent, key.parent_columns)
            )
    return sorted(found)


def _orphan_failures(
    where: str, case: Case, keys: Sequence[str], lite: Outcome, post: Outcome
) -> list[str]:
    """An accepted variant whose deferred keys ``keys`` no parent can
    resolve: SQLite must name exactly those keys, PostgreSQL the first it
    meets, which must be one of them. ``keys`` comes from the columns of
    the table's deferred keys, and one of them is a column the case varied."""
    failures = []
    varied = {
        column
        for key in _sqlite().foreign_keys()
        if _key_name(key.table, key.columns, key.parent, key.parent_columns) in keys
        for column in key.columns
    }
    if not keys or not varied & set(case.change):
        failures.append(f"{where}: no expected key involves a varied column {keys}")
    if lite != ("uncommittable", "; ".join(keys)):
        failures.append(f"{where}: sqlite {lite}, expected uncommittable {keys}")
    if post[0] != "uncommittable" or post[1] not in keys:
        failures.append(f"{where}: postgres {post}, expected uncommittable {keys}")
    elif post[1] not in lite[1].split("; "):
        failures.append(f"{where}: postgres {post} is not among sqlite's {lite}")
    return failures


def _event_parents(spec: Spec, cases: Sequence[Case]) -> list[tuple[str, Row]]:
    if spec.entry.get("parents") is None:
        return []
    assert spec.entry["parents"] == "audit_events", spec
    values = sorted(
        {
            _rows(spec, case)[1]["original_event_id"]
            for case in cases
            if case.expect == ACCEPT
        }
        - {EVENT}
    )
    template = _defaults()["audit_events"] | {"chain_identity": INSTANCE}
    return [
        ("audit_events", template | {"sequence": 1000 + n, "event_id": value})
        for n, value in enumerate(values)
    ]


# --- The document ---------------------------------------------------------------------


def test_every_sqlite_check_has_exactly_one_entry() -> None:
    identities = [_identity(entry) for entry in _entries()]
    assert sorted(identities) == sorted(
        check.identity() for check in _sqlite().checks()
    )
    names = [(entry["table"], entry["postgres"]) for entry in _entries()]
    assert len(set(names)) == len(names)
    assert all(len(name) <= 63 for _, name in names)


def test_the_control_rows_name_every_column() -> None:
    tables = {spec.table.name for spec in map(_spec, _entries())}
    defaults = _defaults()
    assert set(defaults) == tables
    for table in tables:
        held = _sqlite().tables[table]
        assert list(defaults[table]) == [
            c.name for c in held.columns if c.name not in held.autoincrement
        ], table


def test_the_empty_catalogue_is_schema_13(
    tmp_path: Path, empty_catalogue: Path
) -> None:
    def objects(path: Path) -> list[tuple[str, str, str, str]]:
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        try:
            return connection.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY name"
            ).fetchall()
        finally:
            connection.close()

    built = sqlite_ddl.build_catalogue(tmp_path)
    empty = empty_catalogue
    assert objects(empty) == objects(built)
    connection = sqlite3.connect(f"{empty.as_uri()}?mode=ro", uri=True)
    try:
        for table in _sqlite().tables:
            assert connection.execute(f'SELECT count(*) FROM "{table}"').fetchone() == (
                0,
            )
    finally:
        connection.close()


@pytest.mark.parametrize("entry", _entries(), ids=_entry_id)
def test_the_cases_hold_what_the_plan_requires(entry: dict[str, Any]) -> None:
    _assert_cases_complete(_spec(entry))


def test_the_checker_misses_a_last_character_rule_without_its_cases() -> None:
    """Without the values whose only fault is the last character, the last
    position rule of a realm id has no case: a value also failing the class
    no longer counts for it."""
    (entry,) = [e for e in _entries() if e["postgres"] == "ck_realms_realm_id"]
    spec = _spec(entry)
    last = next(
        key
        for key in _isolations(spec.expression)
        if key.startswith("isolate substr(realm_id, -1, 1)")
    )
    cases = _cases(spec)
    isolating = [
        case
        for case in cases
        if _isolates(spec.expression, *_isolations(spec.expression)[last])(
            case, _rows(spec, case)[1]
        )
    ]
    assert isolating, "no case isolates the last character"
    _assert_cases_complete(spec, cases)
    kept = [case for case in cases if case not in isolating]
    with pytest.raises(AssertionError, match=re.escape(last)):
        _assert_cases_complete(spec, kept)


# The spike's corpus: its value lists as the document holds them. uuid4
# lists 11111111-1111-4111-8111-111111111111 twice, a plain duplicate:
# both entries make the same case for every constraint that uses the list.
SPIKE_SIZES = {"realm": 14, "uuid4": 8, "timestamp": 6, "json_array": 16}
SPIKE_DISTINCT = 43
# These pin the spike's inputs, a fixed historical record: the SHA-256 of
# each group's values as canonical JSON (``_canonical``). The digests are
# held here and not in the document, so that changing a value there, even
# for another of the same count, fails the check.
SPIKE_DIGESTS = {
    "realm": "8454fec88952614aeb181553050a05e466d14f520208e424bcf52be45910e8e3",
    "uuid4": "081154c0261b23f8279c89b923fdb07a71ec71b5e254086f3b18e6fd4203a4b7",
    "timestamp": "0bf5f34e9bb930a8487ff763604cd9a318219a3f80959da9839892ea3268a7c9",
    "json_array": "dfaf9049f08cbb3e81af46e12820b2d2b8daeb5708d6e1e77dd3cf46960eae9e",
}


def _canonical(values: list[Any]) -> bytes:
    return json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode()


def _assert_spike_corpus(document: dict[str, Any] | None = None) -> None:
    """The spike's values are all there, unchanged, and each is a case of at
    least one constraint, which the differential test runs on both
    backends. ``document`` stands in for the loaded one, for the values."""
    spike = (document or DOCUMENT)["spike"]
    assert {group: len(values) for group, values in spike.items()} == SPIKE_SIZES
    assert sum(SPIKE_SIZES.values()) == 44
    distinct = {json.dumps(v) for values in spike.values() for v in values}
    assert len(distinct) == SPIKE_DISTINCT, len(distinct)
    digests = {
        group: hashlib.sha256(_canonical(values)).hexdigest()
        for group, values in spike.items()
    }
    assert digests == SPIKE_DIGESTS, "spike digest changed"
    for group, values in spike.items():
        users = [_spec(e) for e in _entries() if e.get("spike") == group]
        assert users, f"no constraint uses the spike group {group}"
        exercised = {
            json.dumps(value)
            for spec in users
            for case in _cases(spec)
            if case.expect is None
            for value in case.change.values()
        }
        unused = [v for v in values if json.dumps(v) not in exercised]
        assert not unused, f"{group}: {unused}"


def test_the_spike_corpus_is_whole_and_exercised() -> None:
    _assert_spike_corpus()


@pytest.mark.parametrize("group", sorted(SPIKE_SIZES))
def test_an_emptied_spike_group_fails_the_corpus_check(group: str) -> None:
    held = DOCUMENT["spike"][group]
    DOCUMENT["spike"][group] = []
    _cases_for.cache_clear()
    try:
        with pytest.raises(AssertionError):
            _assert_spike_corpus()
    finally:
        DOCUMENT["spike"][group] = held
        _cases_for.cache_clear()
    _assert_spike_corpus()


@pytest.mark.parametrize("group", sorted(SPIKE_SIZES))
def test_a_substituted_spike_value_fails_the_corpus_check(group: str) -> None:
    """One value replaced by a new one: same count, same number of distinct
    values, a different digest."""
    document = copy.deepcopy(DOCUMENT)
    values = document["spike"][group]
    values[-1] = "substituted"
    assert len(values) == SPIKE_SIZES[group]
    with pytest.raises(AssertionError, match="spike digest changed"):
        _assert_spike_corpus(document)
    _assert_spike_corpus()


# --- The differential test ------------------------------------------------------------


def _expected(spec: Spec, case: Case, backend: str) -> Outcome:
    """Accepted, or refused by the CHECK: when the variant violates others
    too, SQLite names the first in its DDL and PostgreSQL the first by name,
    the order in which each evaluates a table's CHECKs."""
    if case.expect == ACCEPT:
        return ACCEPTED
    names = (spec.postgres, *case.violates)
    if backend == "sqlite":
        order = _declaration_order(spec.table)
        return ("check", min(names, key=order.__getitem__))
    return ("check", min(names))


@pytest.mark.parametrize("entry", _entries(), ids=_entry_id)
def test_postgres_accepts_what_sqlite_accepts(
    entry: dict[str, Any], sqlite_side: SqliteSide, postgres_side: PostgresSide
) -> None:
    spec = _spec(entry)
    _assert_cases_complete(spec)
    cases = _cases(spec)
    prerequisites = _world() + _parents(spec, cases)
    sqlite_side.write(prerequisites)
    postgres_side.write(prerequisites)
    table = spec.table.name
    failures = []
    for case in cases:
        control, variant = _rows(spec, case)
        outcomes = {
            "sqlite": (
                sqlite_side.attempt(table, control),
                sqlite_side.attempt(table, variant),
            ),
            "postgres": (
                postgres_side.attempt(table, control),
                postgres_side.attempt(table, variant),
            ),
        }
        where = f"{case.label}: {case.change!r:.120}"
        for backend, (held, _) in outcomes.items():
            if held != ACCEPTED:
                failures.append(f"{where}: {backend} refused the control row: {held}")
        lite, post = outcomes["sqlite"][1], outcomes["postgres"][1]
        if case.expect is None:
            if lite not in (ACCEPTED, ("check", spec.postgres)) or post != lite:
                failures.append(f"{where}: sqlite {lite}, postgres {post}")
            continue
        orphan = case.expect == ACCEPT and _unparentable(spec, variant)
        assert not _unparentable(spec, control), f"{where}: control row"
        if orphan:
            # Accepted by every CHECK, then refused by the deferred key.
            failures += _orphan_failures(where, case, orphan, lite, post)
            continue
        for backend, got in (("sqlite", lite), ("postgres", post)):
            wanted = _expected(spec, case, backend)
            if got != wanted:
                failures.append(f"{where}: {backend} {got}, expected {wanted}")
    assert not failures, f"{spec}: {len(failures)} of {len(cases)} cases\n" + "\n".join(
        failures
    )


def _orphan_cases() -> list[tuple[Spec, Case]]:
    """The variants every CHECK accepts and a deferred key refuses."""
    return [
        (spec, case)
        for spec in map(_spec, _entries())
        for case in _cases(spec)
        if case.expect == ACCEPT and _unparentable(spec, _rows(spec, case)[1])
    ]


def test_twenty_five_variants_are_uncommittable_on_both_backends() -> None:
    assert len(_orphan_cases()) == 25


def _orphan_outcomes(
    spec: Spec, case: Case, sqlite_side: SqliteSide, postgres_side: PostgresSide
) -> tuple[Row, Outcome]:
    cases = _cases(spec)
    prerequisites = _world() + _parents(spec, cases)
    sqlite_side.write(prerequisites)
    postgres_side.write(prerequisites)
    variant = _rows(spec, case)[1]
    return variant, sqlite_side.attempt(spec.table.name, variant)


def test_an_orphan_expecting_the_wrong_key_fails(
    sqlite_side: SqliteSide, postgres_side: PostgresSide
) -> None:
    """The comparison names the key: every other deferred key, put in the
    place of the one the case derives, fails it on both backends."""
    spec, case = _orphan_cases()[0]
    variant, lite = _orphan_outcomes(spec, case, sqlite_side, postgres_side)
    post = postgres_side.attempt(spec.table.name, variant)
    keys = _unparentable(spec, variant)
    assert not _orphan_failures("right", case, keys, lite, post)
    deferred = {
        _key_name(key.table, key.columns, key.parent, key.parent_columns)
        for key in _sqlite().foreign_keys()
        if key.deferred
    }
    wrong = sorted(deferred - set(keys))
    assert wrong
    for key in wrong:
        failures = _orphan_failures("wrong", case, [key], lite, post)
        assert any(": sqlite " in f for f in failures), (key, failures)
        assert any(": postgres " in f for f in failures), (key, failures)


def _failing_deferred_trigger(connection: psycopg.Connection[Any], table: str) -> None:
    """A deferred constraint trigger that raises 57014, as a statement
    timeout would; named to fire before the foreign keys' own triggers."""
    connection.execute(
        f'CREATE FUNCTION "{SCHEMA}".a_probe_fail() RETURNS trigger '
        "LANGUAGE plpgsql AS $$BEGIN RAISE EXCEPTION 'simulated timeout' "
        "USING ERRCODE = 'query_canceled'; END$$"
    )
    connection.execute(
        f'CREATE CONSTRAINT TRIGGER "A_probe" AFTER INSERT ON "{SCHEMA}"."{table}" '
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
        f'EXECUTE FUNCTION "{SCHEMA}".a_probe_fail()'
    )


def test_a_non_23503_error_at_the_deferred_check_fails_the_case(
    sqlite_side: SqliteSide, postgres_side: PostgresSide
) -> None:
    """Any error but 23503 at the deferred check fails the case, whether the
    row was expected to commit or to be uncommittable. Each attempt rolls
    back, and the trigger with it."""
    spec, case = _orphan_cases()[0]
    variant, lite = _orphan_outcomes(spec, case, sqlite_side, postgres_side)
    table = spec.table.name
    _failing_deferred_trigger(postgres_side.connection, table)
    post = postgres_side.attempt(table, variant)
    assert post[0] == "deferred_error" and post[1].startswith("57014"), post
    failures = _orphan_failures(
        "orphan", case, _unparentable(spec, variant), lite, post
    )
    assert failures and all(": postgres " in f for f in failures), failures
    control = _rows(spec, case)[0]
    _failing_deferred_trigger(postgres_side.connection, table)
    post = postgres_side.attempt(table, control)
    assert post[0] == "deferred_error" and post != ACCEPTED, post
    assert postgres_side.attempt(table, control) == ACCEPTED


# --- The three recorded exceptions --------------------------------------------------------


# Known adapter differences: of binding, not of a CHECK, so held apart from
# the three exception classes. The store's bind check in PR C, Task C3 must
# refuse each; until then this test keeps the record from going stale.
def _adapter_differences() -> list[dict[str, Any]]:
    differences: list[dict[str, Any]] = DOCUMENT["known_adapter_differences"]
    return differences


def test_the_known_adapter_differences_are_recorded() -> None:
    """The test below runs once per record, so an emptied list would run
    nothing. This names what must be there."""
    assert [d["name"] for d in _adapter_differences()] == ["untyped_str_to_bytea"]


@pytest.mark.parametrize("difference", _adapter_differences(), ids=lambda d: d["name"])
def test_a_known_adapter_difference_holds_on_both_backends(
    difference: dict[str, Any], sqlite_side: SqliteSide, postgres_side: PostgresSide
) -> None:
    """A Python str bound untyped to a bytea column: SQLite refuses it in its
    STRICT BLOB column; PostgreSQL parses it as a bytea literal and stores
    its bytes. The control row, the same with bytes, is accepted on both."""
    table, column, value = (
        difference["table"],
        difference["column"],
        difference["value"],
    )
    assert difference["name"] == "untyped_str_to_bytea"
    assert isinstance(value, str) and _declared_type(table, column) == "BLOB"
    assert (table, column) not in pg_catalogue.UTF8_BYTES_COLUMNS
    assert sqlite_side.connection.execute(
        "SELECT strict FROM pragma_table_list WHERE name = ?", (table,)
    ).fetchone() == (1,)
    control = _defaults()[table]
    assert isinstance(control[column], bytes)
    variant = control | {column: value}
    prerequisites = _world()
    sqlite_side.write(prerequisites)
    postgres_side.write(prerequisites)
    assert sqlite_side.attempt(table, control) == ACCEPTED
    assert postgres_side.attempt(table, control) == ACCEPTED
    lite = sqlite_side.attempt(table, variant)
    assert lite[0] == "other" and difference["sqlite"] in lite[1], lite
    assert difference["postgres"] == "accepted"
    assert PostgresSide.bind(table, variant)[list(variant).index(column)] == value
    assert postgres_side.attempt(table, variant) == ACCEPTED
    connection = postgres_side.connection
    try:
        (stored,) = connection.execute(
            _insert_sql(table, variant, "%s", SCHEMA) + f' RETURNING "{column}"',
            PostgresSide.bind(table, variant),
        ).fetchone() or (None,)
    finally:
        connection.rollback()
    assert stored == bytes.fromhex(difference["postgres_stored_hex"]) == value.encode()


def _declared_type(table: str, column: str) -> str:
    (held,) = [c for c in _sqlite().tables[table].columns if c.name == column]
    return held.declared_type


def _exceptions() -> list[dict[str, Any]]:
    exceptions: list[dict[str, Any]] = DOCUMENT["exceptions"]
    return exceptions


# Classes whose entries all carry one value; nul_in_text has one per kind
# of text column it reaches.
ONE_VALUE_CLASSES = ("invalid_utf8_in_json_bytes", "raw_nul_in_json_bytes")


def test_there_are_exactly_three_classes_of_recorded_exception() -> None:
    """Each class is one disagreement, recorded once per constraint it
    reaches, every entry with the same outcomes and reason."""
    classes: dict[str, set[str]] = {}
    for e in _exceptions():
        held = [e["on_sqlite"], e["on_postgres"], e["why"]]
        if e["class"] in ONE_VALUE_CLASSES:
            held.append(e["value"])
        classes.setdefault(e["class"], set()).add(json.dumps(held, sort_keys=True))
    assert all(len(found) == 1 for found in classes.values()), classes
    found = {
        name: (
            e["on_sqlite"]["outcome"],
            e["on_postgres"]["outcome"],
            e["on_postgres"]["stage"],
        )
        for e in _exceptions()
        for name in [e["class"]]
    }
    assert found == {
        "invalid_utf8_in_json_bytes": ("accepted", "refused", "check"),
        "raw_nul_in_json_bytes": ("accepted", "refused", "check"),
        "nul_in_text": ("accepted", "refused", "client"),
    }
    constraints = [(e["class"], e["postgres"]) for e in _exceptions()]
    assert len(constraints) == len(set(constraints))
    # Each JSON-as-bytes constraint has its own probe of each bytes class.
    json_bytes = {
        _names()[(table.name, check.identity())]
        for table in _sqlite().tables.values()
        for check in table.checks
        if re.search(r"json_valid\(CAST\(\w+ AS TEXT\)\)", check.expression)
    }
    assert len(json_bytes) == 2, json_bytes
    for name in ONE_VALUE_CLASSES:
        assert {e["postgres"] for e in _exceptions() if e["class"] == name} == (
            json_bytes
        ), name
    # A raw NUL in text, in an identifier and in a JSON document.
    assert {
        (e["table"], e["column"]) for e in _exceptions() if e["class"] == "nul_in_text"
    } == {("principals", "label"), ("assertions", "metadata")}
    for exception in _exceptions():
        assert (
            _names()[(exception["table"], _identity(exception))]
            == exception["postgres"]
        )


@pytest.mark.parametrize(
    "exception", _exceptions(), ids=lambda e: f"{e['class']}-{e['postgres']}"
)
def test_a_recorded_exception_holds_at_its_stage(
    exception: dict[str, Any], sqlite_side: SqliteSide, postgres_side: PostgresSide
) -> None:
    table, column = exception["table"], exception["column"]
    value = _decode(exception["value"])
    control = _defaults()[table] | _decode_row(exception.get("control"))
    variant = control | {column: value}
    world = _world()
    sqlite_side.write(world)
    postgres_side.write(world)
    assert sqlite_side.attempt(table, control) == ACCEPTED
    assert postgres_side.attempt(table, control) == ACCEPTED

    # SQLite: every CHECK passed and the value is stored as bound.
    assert exception["on_sqlite"] == {"outcome": "accepted", "stage": "check"}
    connection = sqlite_side.connection
    connection.execute("BEGIN IMMEDIATE")
    try:
        assert sqlite_side.insert(table, variant) == ACCEPTED
        stored, measured = connection.execute(
            f'SELECT CAST("{column}" AS BLOB), length("{column}") FROM "{table}" '
            "WHERE rowid = last_insert_rowid()"
        ).fetchone()
    finally:
        connection.execute("ROLLBACK")
    assert stored == (value if isinstance(value, bytes) else value.encode())
    if isinstance(value, str):
        # length() stopped at the NUL, as the CHECK's did.
        assert measured == value.index("\x00")

    expected = exception["on_postgres"]
    outcome = postgres_side.attempt(table, variant)
    if expected["stage"] == "check":
        assert expected["sqlstate"] == "23514"
        assert outcome == ("check", exception["postgres"])
    else:
        assert expected == {
            "outcome": "refused",
            "stage": "client",
            "error": "DataError",
            "sqlstate": None,
        }
        assert outcome == ("client", "DataError")


# --- What cannot be reached --------------------------------------------------------------


def _demonstrated() -> list[dict[str, Any]]:
    return [entry for entry in _entries() if "demonstration" in entry]


@pytest.mark.parametrize("entry", _demonstrated(), ids=_entry_id)
def test_an_impossible_refusal_is_refused_earlier_on_both_backends(
    entry: dict[str, Any], sqlite_side: SqliteSide, postgres_side: PostgresSide
) -> None:
    """The values that would show these CHECKs refusing never reach them: an
    insert guard refuses first, on SQLite and on PostgreSQL, where a BEFORE
    trigger also fires before any CHECK (Task A4)."""
    spec = _spec(entry)
    demonstration = entry["demonstration"]
    control = _defaults()[spec.table.name] | spec.control
    variant = control | _decode_row(demonstration["change"])
    world = _world()
    sqlite_side.write(world)
    postgres_side.write(world)
    assert sqlite_side.attempt(spec.table.name, control) == ACCEPTED
    assert postgres_side.attempt(spec.table.name, control) == ACCEPTED
    outcome = sqlite_side.attempt(spec.table.name, variant)
    assert outcome == (
        "other",
        f"SQLITE_CONSTRAINT_TRIGGER: {demonstration['refused_by']}",
    )
    assert postgres_side.attempt(spec.table.name, variant) == (
        "other",
        f"23Q01: {demonstration['refused_by']}",
    )
    assert _evaluate(spec.expression, variant) == 0


# --- Each masked CHECK on its own ----------------------------------------------------------

BACKENDS = ("sqlite", "postgres")


def _attributed(spec: Spec, backend: str) -> int:
    """The refusing cases the whole-row test holds to this CHECK's own name
    on ``backend``."""
    return sum(
        1
        for case in _cases(spec)
        if case.expect == REFUSE
        and _expected(spec, case, backend) == ("check", spec.postgres)
    )


@functools.cache
def _needs_isolation() -> tuple[str, ...]:
    """Entry ids of the CHECKs no whole-row refusal proves: on one backend
    or both every refusing case is named for another CHECK, or a value
    refusing it cannot reach it (``impossible``)."""
    return tuple(
        _entry_id(entry)
        for entry in _entries()
        if "impossible" in entry
        or any(_attributed(_spec(entry), backend) == 0 for backend in BACKENDS)
    )


def _isolated_entries() -> list[dict[str, Any]]:
    wanted = set(_needs_isolation())
    return [entry for entry in _entries() if _entry_id(entry) in wanted]


def _isolated_cases(spec: Spec) -> list[Case]:
    """The cases with a verdict; for a CHECK whose whole row can carry only
    the control value, every case its shape generates."""
    if spec.entry.get("only_control"):
        entry = {k: v for k, v in spec.entry.items() if k != "only_control"}
        cases = _shape_cases(Spec(entry, spec.check, spec.table))
    else:
        cases = _cases(spec)
    return [case for case in cases if case.expect in (ACCEPT, REFUSE)]


ISOLATED = "isolated_check"


def _sqlite_isolated(
    spec: Spec, weaken: bool, predicate: str | None = None
) -> sqlite3.Connection:
    """A table with the CHECK's columns as SQLite declares them and only
    this CHECK, its expression as the live schema holds it (or
    ``predicate``)."""
    columns = ", ".join(f'"{c.name}" {c.declared_type}' for c in spec.table.columns)
    predicate = "true" if weaken else predicate or spec.expression
    connection = sqlite3.connect(":memory:")
    connection.execute(
        f'CREATE TABLE "{ISOLATED}" ({columns}, '
        f'CONSTRAINT "{spec.postgres}" CHECK ({predicate}))'
    )
    return connection


def _sqlite_isolated_insert(connection: sqlite3.Connection, row: Row) -> Outcome:
    try:
        connection.execute(_insert_sql(ISOLATED, row, "?"), list(row.values()))
    except sqlite3.IntegrityError as error:
        prefix = "CHECK constraint failed: "
        if error.sqlite_errorname == "SQLITE_CONSTRAINT_CHECK" and str(
            error
        ).startswith(prefix):
            return ("check", str(error)[len(prefix) :])
        return ("other", f"{error.sqlite_errorname}: {error}")
    except sqlite3.Error as error:
        return ("other", f"{type(error).__name__}: {error}")
    connection.execute(f'DELETE FROM "{ISOLATED}"')
    return ACCEPTED


def _postgres_isolated(
    connection: psycopg.Connection[Any], spec: Spec, weaken: bool
) -> None:
    """A temporary table with the CHECK's columns, their types and
    collations as the live table has them, and only this constraint, its
    definition read back from the live constraint."""
    relation = f'"{SCHEMA}"."{spec.table.name}"'
    columns = connection.execute(
        "SELECT a.attname,"
        " format('%%I %%s', a.attname, format_type(a.atttypid, a.atttypmod))"
        " || CASE WHEN a.attcollation <> 0 THEN format(' COLLATE %%I.%%I',"
        " cn.nspname, co.collname) ELSE '' END"
        " FROM pg_attribute a"
        " LEFT JOIN pg_collation co ON co.oid = a.attcollation"
        " LEFT JOIN pg_namespace cn ON cn.oid = co.collnamespace"
        " WHERE a.attrelid = %s::regclass"
        " AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum",
        (relation,),
    ).fetchall()
    definitions = connection.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
        " WHERE conrelid = %s::regclass"
        " AND conname = %s AND contype = 'c'",
        (relation, spec.postgres),
    ).fetchall()
    assert len(definitions) == 1, f"{spec}: {definitions}"
    assert [name for name, _ in columns] == [c.name for c in spec.table.columns], spec
    definition = "CHECK (true)" if weaken else definitions[0][0]
    body = ", ".join(column for _, column in columns)
    connection.execute(
        f'CREATE TEMPORARY TABLE "{ISOLATED}" ({body}, '
        f'CONSTRAINT "{spec.postgres}" {definition})'
    )
    connection.commit()


def _postgres_isolated_insert(
    connection: psycopg.Connection[Any], table: str, row: Row
) -> Outcome:
    connection.execute("SAVEPOINT isolated")
    try:
        connection.execute(
            _insert_sql(ISOLATED, row, "%s"), PostgresSide.bind(table, row)
        )
    except errors.CheckViolation as error:
        connection.execute("ROLLBACK TO SAVEPOINT isolated")
        if error.diag.table_name == ISOLATED:
            return ("check", error.diag.constraint_name or "")
        return ("other", f"{error.sqlstate}: {error}")
    except psycopg.Error as error:
        connection.execute("ROLLBACK TO SAVEPOINT isolated")
        return ("other", f"{error.sqlstate}: {str(error).splitlines()[0]}")
    connection.execute("ROLLBACK TO SAVEPOINT isolated")
    return ACCEPTED


def _isolated_failures(
    spec: Spec, connection: psycopg.Connection[Any], weaken: str | None = None
) -> list[str]:
    """Each case's value against this CHECK alone on both backends: a
    refusing value refused by this CHECK, an accepting one accepted.
    ``weaken`` names a backend whose copy is built as ``CHECK (true)``."""
    cases = _isolated_cases(spec)
    assert any(case.expect == REFUSE for case in cases), f"{spec}: nothing refuses"
    assert any(case.expect == ACCEPT for case in cases), f"{spec}: nothing accepts"
    lite = _sqlite_isolated(spec, weaken == "sqlite")
    _postgres_isolated(connection, spec, weaken == "postgres")
    failures = []
    try:
        for case in cases:
            variant = _rows(spec, case)[1]
            wanted = ACCEPTED if case.expect == ACCEPT else ("check", spec.postgres)
            for backend, got in (
                ("sqlite", _sqlite_isolated_insert(lite, variant)),
                (
                    "postgres",
                    _postgres_isolated_insert(connection, spec.table.name, variant),
                ),
            ):
                if got != wanted:
                    failures.append(
                        f"{backend} {case.label}: {case.change!r:.80}: {got}, "
                        f"expected {wanted}"
                    )
    finally:
        lite.close()
        connection.rollback()
        connection.execute(f'DROP TABLE "{ISOLATED}"')
        connection.commit()
    return failures


# --- Conjuncts no value can make false alone ---------------------------------------------


def _unisolable_records(*reasons: str) -> list[tuple[dict[str, Any], str, str]]:
    return [
        (entry, item["requirement"], item["reason"])
        for entry in _entries()
        for item in entry.get("unisolable", [])
        if not reasons or item["reason"] in reasons
    ]


def _record_id(record: tuple[dict[str, Any], str, str]) -> str:
    return f"{_entry_id(record[0])}:{record[1]}"


def _words(expression: str) -> set[str]:
    return {t.text for t in sqlite_ddl.tokenise(expression) if t.kind == "word"}


def _conjunct(spec: Spec, key: str) -> tuple[str, list[str]]:
    conjuncts, index = _isolations(spec.expression)[key]
    return conjuncts[index], conjuncts[:index] + conjuncts[index + 1 :]


def test_every_unisolable_reason_is_explained() -> None:
    used = {reason for _, _, reason in _unisolable_records()}
    assert used == set(DOCUMENT["unisolable"]), used


@pytest.mark.parametrize(
    "record",
    _unisolable_records("pattern_fixes_length", "canonical_json"),
    ids=_record_id,
)
def test_an_unisolable_conjunct_is_so_by_its_reason(
    record: tuple[dict[str, Any], str, str],
) -> None:
    entry, key, reason = record
    spec = _spec(entry)
    conjunct, others = _conjunct(spec, key)
    if reason == "pattern_fixes_length":
        length = re.fullmatch(r"length\((\w+)\) = (\d+)", conjunct)
        assert length is not None, conjunct
        column, size = length[1], int(length[2])
        patterns = [
            found[1]
            for other in others
            if (found := re.fullmatch(rf"{column} GLOB '([^']*)'", other))
        ]
        assert len(patterns) == 1, others
        (pattern,) = patterns
        positions = _positions(pattern)
        assert "*" not in pattern and len(positions) == size, pattern
        base = "".join("0" if p is None else sorted(p)[0] for p in positions)
        glob = f"{column} GLOB '{pattern}'"
        assert _evaluate(glob, {column: base}) == 1
        assert _evaluate(conjunct, {column: base}) == 1
        assert _evaluate(glob, {column: base[:-1]}) == 0
        assert _evaluate(glob, {column: base + base[-1]}) == 0
        # A CHECK passes on NULL too: a NULL column makes both NULL, so the
        # length conjunct is not false there either.
        assert _evaluate(conjunct, {column: None}) is None
    else:
        assert reason == "canonical_json", reason
        valid = re.fullmatch(r"json_valid\((\w+)\)", conjunct)
        assert valid is not None, conjunct
        column = valid[1]
        assert f"{column} = json({column})" in others, others
        # NULL leaves json_valid() NULL, not false.
        assert _evaluate(conjunct, {column: None}) is None
        corpus = {
            value
            for other in _entries()
            if other.get("shape") == "json_array"
            for case in _cases(_spec(other))
            for value in case.change.values()
            if isinstance(value, str)
        } | set(DOCUMENT["spike"]["json_array"])
        written = 0
        for value in sorted(corpus):
            canonical = _truth("json(v)", {"v": value})
            if canonical == "error":
                continue
            written += 1
            assert _evaluate("json_valid(v)", {"v": canonical}) == 1, value
            if _evaluate("json_valid(v)", {"v": value}) == 0:
                assert canonical != value, value
        assert written > 20, written


def test_a_null_mutation_id_isolates_its_not_null_conjunct(
    postgres_side: PostgresSide,
) -> None:
    """Once recorded as unisolable (kind ``null_propagates``) by a rule that
    wanted every other conjunct true. A CHECK passes on NULL as on TRUE: with
    a kind other than fact-rebuild, a NULL mutation_id leaves every other
    conjunct of branch 2 NULL, so the CHECK refuses the row by this conjunct
    and accepts it without the conjunct, on both backends."""
    (entry,) = [
        e for e in _entries() if e["postgres"] == "ck_projection_outbox_mutation_id"
    ]
    spec = _spec(entry)
    key = "isolate branch 2 mutation_id IS NOT NULL"
    assert key not in _unisolable(spec)
    (case,) = [
        c
        for c in _cases(spec)
        if c.expect == REFUSE and not c.control and c.change == {"mutation_id": None}
    ]
    row = _rows(spec, case)[1]
    assert row["mutation_id"] is None and row["kind"] != "fact-rebuild"
    assert _isolates(spec.expression, *_isolations(spec.expression)[key])(case, row)
    lite_without = spec.expression.replace("mutation_id IS NOT NULL AND ", "", 1)
    assert lite_without != spec.expression
    for predicate, wanted in (
        (spec.expression, ("check", spec.postgres)),
        (lite_without, ACCEPTED),
    ):
        lite = _sqlite_isolated(spec, weaken=False, predicate=predicate)
        try:
            assert _sqlite_isolated_insert(lite, row) == wanted, predicate
        finally:
            lite.close()
    connection = postgres_side.connection
    _postgres_isolated(connection, spec, weaken=False)
    try:
        assert _postgres_isolated_insert(connection, spec.table.name, row) == (
            "check",
            spec.postgres,
        )
        (definition,) = connection.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
            " WHERE conrelid = %s::regclass AND conname = %s",
            (ISOLATED, spec.postgres),
        ).fetchone() or (None,)
        assert isinstance(definition, str)
        without = definition.replace("(mutation_id IS NOT NULL) AND ", "", 1)
        assert without != definition, definition
        connection.execute(
            f'ALTER TABLE "{ISOLATED}" DROP CONSTRAINT "{spec.postgres}", '
            f'ADD CONSTRAINT "{spec.postgres}" {without}'
        )
        assert _postgres_isolated_insert(connection, spec.table.name, row) == ACCEPTED
    finally:
        connection.rollback()
        connection.execute(f'DROP TABLE "{ISOLATED}"')
        connection.commit()


@pytest.mark.parametrize(
    "record", _unisolable_records("enforced_by_column_type"), ids=_record_id
)
def test_a_blob_type_conjunct_is_the_postgres_column_type(
    record: tuple[dict[str, Any], str, str], postgres_side: PostgresSide
) -> None:
    """SQLite refuses a text value of an accepted length by this CHECK
    alone; on PostgreSQL the column is bytea, so the conjunct is its type."""
    entry, key, _ = record
    spec = _spec(entry)
    conjunct, _ = _conjunct(spec, key)
    typed = re.fullmatch(r"typeof\((\w+)\) = 'blob'", conjunct)
    assert typed is not None, conjunct
    column = typed[1]
    assert spec.column_type(column) == "BLOB", spec
    (declared,) = postgres_side.connection.execute(
        "SELECT format_type(atttypid, atttypmod) FROM pg_attribute"
        " WHERE attrelid = %s::regclass AND attname = %s",
        (f'"{SCHEMA}"."{spec.table.name}"', column),
    ).fetchone() or (None,)
    assert declared == "bytea", declared
    accepted = [
        case
        for case in _cases(spec)
        if case.expect == ACCEPT and isinstance(case.change.get(column), bytes)
    ]
    assert accepted, spec
    size = len(accepted[0].change[column])
    text = Case("text", accepted[0].control, {column: "a" * size}, REFUSE)
    row = _rows(spec, text)[1]
    assert _isolations(spec.expression)[key] and _isolates(
        spec.expression, *_isolations(spec.expression)[key]
    )(text, row), "the text value does not isolate the conjunct"
    lite = _sqlite_isolated(spec, weaken=False)
    try:
        assert _sqlite_isolated_insert(lite, row) == ("check", spec.postgres)
    finally:
        lite.close()


MASKED = {
    "audit_events:ck_audit_events_chain_kind",
    "audit_heads:ck_audit_heads_chain_kind",
    "memory_session_terminals:ck_memory_session_terminals_idempotency_key",
    "memory_session_terminals:ck_memory_session_terminals_command_digest",
    "memory_session_terminals:ck_memory_session_terminals_preparation_digest",
}


def test_the_masked_checks_are_found_from_the_cases() -> None:
    """The set is computed, not listed; it must reach the CHECKs known to be
    masked in the whole row, so the isolated test cannot cover nothing."""
    found = set(_needs_isolation())
    assert found >= MASKED, sorted(MASKED - found)
    impossible = {_entry_id(e) for e in _entries() if "impossible" in e}
    assert impossible <= found and len(impossible) == 3, impossible


@pytest.mark.parametrize("entry", _isolated_entries(), ids=_entry_id)
def test_a_masked_check_holds_on_its_own(
    entry: dict[str, Any], postgres_side: PostgresSide
) -> None:
    spec = _spec(entry)
    failures = _isolated_failures(spec, postgres_side.connection)
    assert not failures, f"{spec}:\n" + "\n".join(failures)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    "entry_id",
    [
        "audit_events:ck_audit_events_chain_kind",
        "memory_session_terminals:ck_memory_session_terminals_command_digest",
    ],
)
def test_the_isolated_check_fails_when_its_predicate_is_true(
    entry_id: str, backend: str, postgres_side: PostgresSide
) -> None:
    assert entry_id in _needs_isolation()
    (entry,) = [e for e in _entries() if _entry_id(e) == entry_id]
    failures = _isolated_failures(_spec(entry), postgres_side.connection, backend)
    assert failures, f"{entry_id}: CHECK (true) on {backend} went unnoticed"
    assert all(failure.startswith(f"{backend} ") for failure in failures), failures


def _topological(schema: sqlite_ddl.Schema) -> list[str]:
    order: list[str] = []

    def visit(table: str) -> None:
        if table in order:
            return
        for key in schema.tables[table].foreign_keys:
            if key.parent != table:
                visit(key.parent)
        order.append(table)

    for table in sorted(schema.tables):
        visit(table)
    return order


def test_the_bootstrap_of_a_normal_realm_is_accepted_on_postgres(
    tmp_path: Path, postgres_database: PostgresDatabase
) -> None:
    """Every row the runner and ``bootstrap_realm`` write on SQLite is
    accepted by PostgreSQL's CHECKs."""
    config = sqlite_ddl.catalogue_config(tmp_path)
    migrate_catalogue(config, lambda: sqlite_ddl.BUILT_AT)
    serial = itertools.count(0x1000)
    bootstrap_realm(
        config,
        realm_id=REALM,
        label="operator",
        clock=lambda: datetime.fromisoformat("2026-11-26T12:00:01+00:00"),
        uuid_factory=lambda: UUID(_uuid(next(serial))),
        entropy=lambda size: bytes(range(size)),
    )
    schema = _sqlite()
    source = sqlite3.connect(
        f"{(tmp_path / CATALOGUE_FILENAME).as_uri()}?mode=ro", uri=True
    )
    try:
        rows = {
            table: [
                dict(zip(names, values, strict=True))
                for values in source.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
                for names in [[c.name for c in schema.tables[table].columns]]
            ]
            for table in _topological(schema)
        }
    finally:
        source.close()
    assert rows["realms"] and rows["grants"] and rows["catalogue_metadata"]
    assert not any(rows[t] for t in rows if schema.tables[t].autoincrement)
    with psycopg.connect(postgres_database.conninfo().reveal()) as connection:
        pg_catalogue.without_recorded_baseline(connection)
        side = PostgresSide(connection)
        side.write([(table, row) for table, held in rows.items() for row in held])
        counts = {
            table: connection.execute(
                f'SELECT count(*) FROM "{SCHEMA}"."{table}"'
            ).fetchone()
            for table in rows
        }
    assert counts == {table: (len(held),) for table, held in rows.items()}


# --- The largest rows -------------------------------------------------------------------

# A JSON array of identifiers at the application's bound, 16 segments of 255
# characters, for a column whose CHECK sets no size of its own.
SEGMENTS, SEGMENT_LENGTH = 16, 255
_LOWER = string.ascii_lowercase
_ALNUM = string.ascii_lowercase + string.digits


def _scramble(value: Any, rng: random.Random) -> Any:
    """``value`` with each run of eight or more of one character replaced by
    random characters of the same kind, so it compresses poorly."""

    def kind(character: str) -> str:
        if character.isdigit():
            return string.digits
        if character.islower():
            return _LOWER
        return _ALNUM if character.isalnum() else ""

    if isinstance(value, bytes):
        text = value.decode("latin-1")
        return _scramble(text, rng).encode("latin-1") if text else value
    if not isinstance(value, str):
        return value

    def replace(match: re.Match[str]) -> str:
        pool = kind(match[0][0])
        if not pool:
            return match[0]
        return "".join(rng.choice(pool) for _ in match[0])

    return re.sub(r"(.)\1{7,}", replace, value)


def _random_bytes(size: int, rng: random.Random) -> bytes:
    return bytes(rng.randrange(256) for _ in range(size))


def _segments(rng: random.Random) -> str:
    return json.dumps(
        [
            rng.choice(_LOWER)
            + "".join(rng.choice(_ALNUM) for _ in range(SEGMENT_LENGTH - 1))
            for _ in range(SEGMENTS)
        ]
    )


def _size(value: Any) -> int:
    if isinstance(value, str):
        return len(value.encode())
    return len(value) if isinstance(value, bytes) else 0


def _weight(value: Any) -> int:
    """A value's size once compressed by zlib: a ranking of candidates by
    how poorly they compress, not the size PostgreSQL stores."""
    if isinstance(value, str):
        value = value.encode()
    return len(zlib.compress(value, 9)) if isinstance(value, bytes) else 0


def _largest_row(table: str) -> Row:
    """The control row with every column not in a foreign key or an insert
    guard's condition set to the
    least compressible value its CHECKs accept, among the accepted values of the cases,
    each made poorly compressible, random bytes of each accepted length, and
    a 16-by-255 segment array: chosen column by column, largest first, so
    that every CHECK of the table holds on the row (SQLite's evaluation)."""
    held = _sqlite().tables[table]
    keyed = {c for key in held.foreign_keys for c in key.columns}
    # And every column an insert guard matches against another table.
    keyed |= {
        column
        for trigger in _sqlite().triggers
        if trigger.table == table and trigger.event == "INSERT"
        for column in re.findall(r"NEW\.(\w+)", trigger.when or "")
    }
    row = dict(_defaults()[table])
    pool: dict[str, list[Any]] = {}
    for spec in (_spec(e) for e in _entries() if e["table"] == table):
        for case in _cases(spec):
            if case.expect == ACCEPT:
                for column, value in _rows(spec, case)[1].items():
                    pool.setdefault(column, []).append(value)
    for column in row:
        if column in keyed:
            continue
        rng = random.Random(f"{table}.{column}")
        found = [v for v in pool.get(column, []) if isinstance(v, (str, bytes))]
        candidates = [_scramble(v, rng) for v in found] + found
        candidates += [
            _random_bytes(len(v), rng) for v in found if isinstance(v, bytes)
        ]
        if isinstance(row[column], str):
            candidates.append(_segments(rng))
        for value in sorted(candidates, key=_weight, reverse=True):
            trial = row | {column: value}
            if _weight(value) > _weight(row[column]) and all(
                _evaluate(check.expression, trial) in (1, None) for check in held.checks
            ):
                row = trial
                break
    return row


# The value PostgreSQL once refused with 54000 in memory_proposals_source,
# when that index keyed on scope_segments as SQLite's does.
REGRESSION_SEGMENTS = _segments(random.Random(0))
# A B-tree (version 4) entry's maximum, from PostgreSQL's 54000 message.
BTREE_ENTRY = 2704


def test_the_largest_segment_array_is_poorly_compressible() -> None:
    """Even zlib at level 9 leaves the array above a B-tree entry's maximum.
    This bounds nothing PostgreSQL stores, which compresses an index entry
    with its own method if at all; the server's refusal of this value under
    SQLite's index is the next test's."""
    value = REGRESSION_SEGMENTS.encode()
    assert len(value) > 4096
    assert len(zlib.compress(value, 9)) > BTREE_ENTRY


def _regression_row() -> Row:
    segments = json.loads(REGRESSION_SEGMENTS)
    assert len(segments) == SEGMENTS
    assert {len(segment) for segment in segments} == {SEGMENT_LENGTH}
    return _defaults()["memory_proposals"] | {"scope_segments": REGRESSION_SEGMENTS}


def _scratch_insert(
    connection: psycopg.Connection[Any], definition: str, row: Row
) -> Outcome:
    """``row`` into a scratch copy of memory_proposals carrying only the
    index ``definition`` (columns or expressions); rolled back."""
    try:
        connection.execute(
            f'CREATE TEMPORARY TABLE scratch (LIKE "{SCHEMA}"."memory_proposals")'
        )
        connection.execute(f"CREATE INDEX scratch_source ON scratch ({definition})")
        connection.execute(
            _insert_sql("scratch", row, "%s"),
            PostgresSide.bind("memory_proposals", row),
        )
    except psycopg.Error as error:
        return ("other", f"{error.sqlstate}: {error.diag.message_primary}")
    finally:
        connection.rollback()
    return ACCEPTED


def test_the_segment_regression_row_is_accepted_on_both_backends(
    sqlite_side: SqliteSide, postgres_side: PostgresSide
) -> None:
    """16 identifiers of 255 poorly compressible characters, accepted and
    committable with the baseline's index on both backends."""
    row = _regression_row()
    prerequisites = _world()
    sqlite_side.write(prerequisites)
    postgres_side.write(prerequisites)
    assert sqlite_side.attempt("memory_proposals", row) == ACCEPTED
    assert postgres_side.attempt("memory_proposals", row) == ACCEPTED


def test_sqlites_index_definition_refuses_the_regression_row_on_postgres(
    postgres_side: PostgresSide,
) -> None:
    """SQLite's memory_proposals_source, a plain B-tree including
    scope_segments, on a scratch copy of the table: 54000 for the regression
    row, which the same copy takes under the baseline's definition."""
    connection = postgres_side.connection
    (index,) = [i for i in _sqlite().indexes() if i.name == "memory_proposals_source"]
    assert "scope_segments" in index.columns and not index.unique
    row = _regression_row()
    outcome = _scratch_insert(connection, ", ".join(index.columns), row)
    assert outcome[0] == "other" and outcome[1].startswith("54000: "), outcome
    assert f"maximum {BTREE_ENTRY} " in outcome[1], outcome
    (definition,) = connection.execute(
        "SELECT pg_get_indexdef(%s::regclass)", (f"{SCHEMA}.memory_proposals_source",)
    ).fetchone() or (None,)
    connection.rollback()
    assert isinstance(definition, str)
    keyed = re.fullmatch(r"CREATE INDEX \w+ ON [\w.]+ USING btree \((.*)\)", definition)
    assert keyed is not None, definition
    assert _scratch_insert(connection, keyed[1], row) == ACCEPTED


@pytest.mark.parametrize("table", sorted(_defaults()))
def test_the_largest_row_is_accepted_and_could_commit_on_both_backends(
    table: str, sqlite_side: SqliteSide, postgres_side: PostgresSide
) -> None:
    """Every index and UNIQUE constraint takes the largest row SQLite does,
    and the row's deferred keys resolve. A finite, greedy search: the row
    PostgreSQL once refused (54000 from memory_proposals_source, now keyed on
    a digest of scope_segments, test_pg_baseline.INDEX_DEPARTURES) is pinned
    by the regression tests above."""
    row = _largest_row(table)
    prerequisites = _world()
    sqlite_side.write(prerequisites)
    postgres_side.write(prerequisites)
    assert sqlite_side.attempt(table, row) == ACCEPTED
    assert postgres_side.attempt(table, row) == ACCEPTED
