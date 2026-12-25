"""Independently stated PostgreSQL catalogue CHECK invariants.

The case document declares rule parameters and positive and negative witnesses.
Every whole-row case inserts a control and a one-value variant, checking the
named CHECK, the earlier trigger or the deferred key at its own stage.
Isolated probes exercise CHECKs that other constraints can mask. Their temporary
tables take the predicate under test from PostgreSQL; all verdicts come from
the case document and its boundary generators.
"""

from __future__ import annotations

import functools
import hashlib
import itertools
import json
import random
import re
import string
import zlib
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from psycopg import errors
from support import pg_catalogue, served
from support.catalogue_fixture import Catalogue
from support.pg_schema_expectations import COLUMNS, FOREIGN_KEYS, ForeignKey
from support.postgres import PostgresDatabase
from support.tamper import connect as pg_connect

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


# --- Prerequisite rows -------------------------------------------------------------


def _uuid(n: int) -> str:
    return f"{n:08x}-0000-4000-8000-{n:012x}"


AT = "2026-11-26T12:00:00.000000Z"
DIGEST = bytes(32)
REALM = "default"
INSTANCE = "11111111-1111-4111-8111-111111111111"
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
        "text_hashes": {"fact_id": REFS["FACT"], "text": "body", "sha256": DIGEST},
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
    """The rows every case stands on, valid under PostgreSQL's CHECKs, keys and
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


@dataclass(frozen=True)
class Spec:
    """One named PostgreSQL CHECK and its independent test declaration."""

    entry: dict[str, Any]

    @property
    def table(self) -> str:
        return str(self.entry["table"])

    @property
    def constraint(self) -> str:
        return str(self.entry["constraint"])

    @property
    def control(self) -> Row:
        return _decode_row(self.entry.get("control"))

    @property
    def null_control(self) -> Row:
        return _decode_row(self.entry.get("null_control", self.entry.get("control")))

    def __str__(self) -> str:
        return f"{self.table}.{self.constraint}"


def _entries() -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = DOCUMENT["checks"]
    return entries


def _entry_id(entry: dict[str, Any]) -> str:
    return f"{entry['table']}:{entry['constraint']}"


# --- Values around the declared boundaries --------------------------------------------

UUID4 = {
    "size": 36,
    "pattern": "????????-????-4???-[89ab]???-????????????",
    "characters": "0-9a-f-",
}
IDEMPOTENCY_UUID = {
    "size": 36,
    "pattern": "????????-????-????-[89ab]???-????????????",
    "characters": "0-9a-f-",
}
TIMESTAMP = {
    "size": 27,
    "pattern": "????-??-??T??:??:??.??????Z",
    "characters": "0-9TZ:.-",
}
FIXED_PATTERNS = {
    "uuid4": UUID4,
    "idempotency_uuid": IDEMPOTENCY_UUID,
    "timestamp": TIMESTAMP,
}

FOREIGN = ("x", "G", "A", " ", "\t", "\n", "é", "\u00a0", "\U0001f600", "_", ".")


@dataclass(frozen=True)
class Case:
    label: str
    control: Row
    change: Row
    expect: str
    branch: int | None = None
    # Other constraints the variant also violates, by PostgreSQL name.
    violates: tuple[str, ...] = ()


def _members(spec: str) -> frozenset[str]:
    """The characters of a character class: ranges, and '-' first or last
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
    """A positional pattern without '*', one entry per character: None for '?',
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
    column: str, rule: dict[str, Any], control: Row, branch: int | None
) -> list[Case]:
    size = int(rule["size"])
    allowed = _members(rule["characters"])
    positions = _positions(rule["pattern"])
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
    column: str, rule: dict[str, Any], control: Row, branch: int | None
) -> list[Case]:
    low, high = int(rule["minimum"]), int(rule["maximum"])
    first = _members(rule["first"])
    last = _members(rule["last"]) if "last" in rule else None
    allowed = _members(rule["characters"])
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
    spec: Spec,
    rule: dict[str, Any],
    branch: int | None,
    *,
    live_predicate: str | None = None,
) -> list[Case]:
    column = rule["column"]
    members: list[str] = rule["members"]
    if live_predicate is not None:
        # PostgreSQL deparses IN as = ANY (ARRAY[...]), or as equality
        # for a singleton. Require the complete predicate to have this
        # shape so a list in an unrelated branch cannot pass the check.
        literal = r"'(?:[^']|'')*'::text"
        if rule.get("nullable"):
            prefix, suffix = rf"{column} IS NULL OR \(", r"\)"
        else:
            prefix = suffix = ""
        match = re.fullmatch(
            rf"{prefix}{column} = (?:ANY \(ARRAY\[({literal}(?:, {literal})*)\]\)|({literal})){suffix}",
            live_predicate,
        )
        assert match is not None, f"{spec}: unexpected enumeration {live_predicate}"
        live = {
            value.replace("''", "'")
            for value in re.findall(r"'((?:[^']|'')*)'::text", match[1] or match[2])
        }
        assert set(members) == live, f"{spec}: declared {members}, live {sorted(live)}"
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


def _bounds(rule: dict[str, Any]) -> tuple[list[int], Callable[[int], bool]]:
    if rule.get("operator") is not None:
        limit = int(rule["size"])
        test: Callable[[int], bool] = {
            ">": lambda v: v > limit,
            ">=": lambda v: v >= limit,
            "=": lambda v: v == limit,
        }[rule["operator"]]
        return [limit], test
    low, high = int(rule["minimum"]), int(rule["maximum"])
    return [low, high], lambda v: low <= v <= high


def _points(bounds: list[int], floor: int | None = None) -> list[int]:
    points = sorted({p for b in bounds for p in (b - 1, b, b + 1)})
    return [p for p in points if floor is None or p >= floor]


def _integer_cases(
    column: str, rule: dict[str, Any], control: Row, branch: int | None
) -> list[Case]:
    bounds, test = _bounds(rule)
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
    spec: Spec, rule: dict[str, Any], branch: int | None
) -> list[Case]:
    column = rule["column"]
    control = spec.control
    base: bytes = (_defaults()[spec.table] | control)[column]
    if spec.entry.get("only_control"):
        return [Case("the control value", control, {column: base}, ACCEPT, branch)]
    keyed = bool(spec.entry.get("keyed"))
    bounds, test = _bounds(rule)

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
    column: str, rule: dict[str, Any], control: Row, branch: int | None
) -> list[Case]:
    low, high = int(rule["minimum"]), int(rule["maximum"])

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


def _char_length_cases(spec: Spec, rule: dict[str, Any]) -> list[Case]:
    column, size = rule["column"], int(rule["size"])
    control = spec.control
    if spec.entry.get("only_control"):
        value = (_defaults()[spec.table] | control)[column]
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
    column: str, rule: dict[str, Any], control: Row, branch: int | None
) -> list[Case]:
    bound = rule.get("size")
    canonical = bool(rule["compact"])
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
    column: str, rule: dict[str, Any], control: Row, branch: int | None
) -> list[Case]:
    limit = int(rule["size"])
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


def _json_bytes_cases(column: str, rule: dict[str, Any], control: Row) -> list[Case]:
    cases = [Case("valid", control, {column: v}, ACCEPT) for v in BYTES_VALID]
    cases += [Case("invalid", control, {column: v}, REFUSE) for v in BYTES_INVALID]
    if "minimum" in rule:
        low, high = int(rule["minimum"]), int(rule["maximum"])
        for size in _points([low, high], floor=0):
            if size <= 2:
                value = b"12"[:size]
            else:
                value = b'"' + b"a" * (size - 2) + b'"'
            verdict = ACCEPT if low <= size <= high else REFUSE
            cases.append(Case(f"{size} bytes", control, {column: value}, verdict))
    return cases


def _uri_cases(spec: Spec, rule: dict[str, Any], branch: int | None) -> list[Case]:
    column, control = rule["column"], spec.control
    low, high, at = (
        int(rule["minimum"]),
        int(rule["maximum"]),
        int(rule["scheme_minimum"]),
    )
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


def _shape_cases(spec: Spec, *, live_predicate: str | None = None) -> list[Case]:
    rule = spec.entry
    shape = rule["shape"]
    if shape == "cases":
        return []
    if shape == "chain":
        instance, realm = rule["branches"]
        instance_control, realm_control = [
            _decode_row(row) | {"chain_kind": branch["kind"]}
            for row, branch in zip(
                rule["branch_controls"], (instance, realm), strict=True
            )
        ]
        return [
            *_fixed_pattern_cases(instance["column"], instance, instance_control, 1),
            *_label_cases(realm["column"], realm, realm_control, 2),
        ]
    column = rule["column"]
    nullable = bool(rule.get("nullable"))
    branch = 2 if nullable else None
    control = spec.control
    if shape in FIXED_PATTERNS:
        cases = _fixed_pattern_cases(column, FIXED_PATTERNS[shape], control, branch)
    elif shape == "rebuild":
        assert (_defaults()[spec.table] | control)["kind"] != "fact-rebuild"
        cases = _fixed_pattern_cases(column, rule, control, 2)
    elif shape == "fixed_pattern":
        cases = _fixed_pattern_cases(column, rule, control, branch)
    elif shape == "label":
        cases = _label_cases(column, rule, control, branch)
    elif shape == "enumeration":
        cases = _enumeration_cases(spec, rule, branch, live_predicate=live_predicate)
    elif shape == "integer_bound":
        cases = _integer_cases(column, rule, control, branch)
    elif shape == "byte_length":
        cases = _byte_length_cases(spec, rule, branch)
    elif shape == "text_octets":
        cases = _text_octets_cases(column, rule, control, branch)
    elif shape == "char_length":
        cases = _char_length_cases(spec, rule)
    elif shape == "json_array":
        cases = _json_array_cases(column, rule, control, branch)
    elif shape == "json_text":
        cases = _json_text_cases(column, rule, control, branch)
    elif shape == "json_bytes":
        cases = _json_bytes_cases(column, rule, control)
    elif shape == "uri":
        cases = _uri_cases(spec, rule, branch)
    else:
        raise AssertionError(f"{spec}: unknown shape {shape}")
    return _nullable(spec, column if nullable else None, cases)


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
    values = DOCUMENT["spike"][group]
    column = spec.entry["column"]
    return [
        Case(f"corpus {value!r}", spec.control, {column: value}, verdict)
        for verdict, samples in (
            (ACCEPT, values[ACCEPT]),
            (REFUSE, values[REFUSE]),
            (
                REFUSE if spec.entry.get("compact") else ACCEPT,
                values.get("whitespace", []),
            ),
        )
        for value in samples
    ]


@functools.cache
def _cases_for(entry_id: str, live_predicate: str | None = None) -> tuple[Case, ...]:
    (entry,) = [entry for entry in _entries() if _entry_id(entry) == entry_id]
    spec = Spec(entry)
    return tuple(
        _shape_cases(spec, live_predicate=live_predicate)
        + _listed_cases(spec)
        + _spike_cases(spec)
    )


def _cases(
    spec: Spec, connection: psycopg.Connection[Any] | None = None
) -> tuple[Case, ...]:
    if connection is not None and spec.entry["shape"] == "enumeration":
        ((predicate,),) = connection.execute(
            "SELECT pg_get_expr(conbin, conrelid, true) FROM pg_constraint"
            " WHERE conrelid = %s::regclass AND conname = %s AND contype = 'c'",
            (f'"{SCHEMA}"."{spec.table}"', spec.constraint),
        ).fetchall()
        return _cases_for(_entry_id(spec.entry), predicate)
    return _cases_for(_entry_id(spec.entry))


def _rows(spec: Spec, case: Case) -> tuple[Row, Row]:
    control = _defaults()[spec.table] | case.control
    return control, control | case.change


def _insert_sql(table: str, row: Row, marker: str, schema: str = "") -> str:
    columns = ", ".join(f'"{c}"' for c in row)
    values = ", ".join([marker] * len(row))
    prefix = f'"{schema}".' if schema else ""
    return f'INSERT INTO {prefix}"{table}" ({columns}) VALUES ({values})'


class PostgresSide:
    def __init__(self, connection: psycopg.Connection[Any]) -> None:
        self.connection = connection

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

    def unresolved(self) -> list[str]:
        """The deferred foreign key a COMMIT would fail, by constraint name.
        PostgreSQL stops at the first unresolved key, so this
        names one at most. Only 23503 counts: any other error at this point
        (a timeout, a failing constraint trigger) is raised."""
        self.connection.execute("SAVEPOINT deferred")
        try:
            self.connection.execute("SET CONSTRAINTS ALL IMMEDIATE")
        except psycopg.Error as error:
            self.connection.execute("ROLLBACK TO SAVEPOINT deferred")
            if error.sqlstate != "23503":
                raise
            return [error.diag.constraint_name or ""]
        self.connection.execute("RELEASE SAVEPOINT deferred")
        return []

    def attempt(self, table: str, row: Row) -> Outcome:
        """Attempt the insert and deferred checks, then roll back."""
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


@pytest.fixture
def postgres_side(postgres_database: PostgresDatabase) -> Iterator[PostgresSide]:
    with pg_connect(postgres_database.conninfo()) as connection:
        pg_catalogue.without_recorded_baseline(connection)
        yield PostgresSide(connection)


def _parents(spec: Spec, cases: Sequence[Case]) -> list[tuple[str, Row]]:
    """Rows a CHECK's accepted values need beyond the world: an audit event
    for every event identifier an accepted case refers to, and an
    idempotency record for every deferred key a control row or an accepted
    variant leaves unresolved, so that every accepted row could commit."""
    return _event_parents(spec, cases) + _deferred_parents(spec, cases)


def _deferred_parents(spec: Spec, cases: Sequence[Case]) -> list[tuple[str, Row]]:
    keys = [key for key in FOREIGN_KEYS if key.table == spec.table and key.deferred]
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
                if not _valid_idempotency_parent(parent):
                    continue
                added.append((key.parent, parent))
                for other in keys:
                    if other.parent == key.parent:
                        held[key.parent].add(
                            tuple(parent[c] for c in other.parent_columns)
                        )
    return added


def _deferred_parent(
    key: ForeignKey,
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


def _valid_idempotency_parent(row: Row) -> bool:
    """Rules for the candidate parent columns varied by the child cases."""
    return (
        re.fullmatch(
            r"[0-9a-f-]{8}-[0-9a-f-]{4}-4[0-9a-f-]{3}-[89ab][0-9a-f-]{3}-[0-9a-f-]{12}",
            row["principal_id"],
        )
        is not None
        and re.fullmatch(
            r"[0-9a-f-]{8}-[0-9a-f-]{4}-[0-9a-f-]{4}-[89ab][0-9a-f-]{3}-[0-9a-f-]{12}",
            row["idempotency_key"],
        )
        is not None
        and re.fullmatch(
            r"[0-9a-f-]{8}-[0-9a-f-]{4}-4[0-9a-f-]{3}-[89ab][0-9a-f-]{3}-[0-9a-f-]{12}",
            row["mutation_id"],
        )
        is not None
        and re.fullmatch(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", row["operation"])
        is not None
    )


def _unparentable(spec: Spec, row: Row) -> list[ForeignKey]:
    """Deferred keys whose candidate parents violate the idempotency rules."""
    serial = itertools.count(0xE000)
    found = []
    for key in FOREIGN_KEYS:
        if key.table != spec.table or not key.deferred:
            continue
        values = tuple(row[c] for c in key.columns)
        if None in values:
            continue
        parent = _deferred_parent(key, values, row, serial)
        if not _valid_idempotency_parent(parent):
            found.append(key)
    return found


def _matches_deferred(case: Case, keys: Sequence[ForeignKey], outcome: Outcome) -> bool:
    involved = {column for key in keys for column in key.columns}
    expected = {key.name for key in keys}
    return bool(involved.intersection(case.change)) and (
        outcome[0] == "uncommittable" and outcome[1] in expected
    )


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


def test_every_baseline_check_is_accounted_for(postgres_side: PostgresSide) -> None:
    # The other schema suites exercise these storage-specific CHECKs.
    elsewhere = {
        ("store_marker", "ck_store_marker_singleton"),
        ("store_marker", "ck_store_marker_marker"),
        ("instance_gate", "ck_instance_gate_singleton"),
        ("instance_gate", "ck_instance_gate_epoch"),
        ("store_activation", "ck_store_activation_singleton"),
        ("store_activation", "ck_store_activation_run_id"),
        ("store_activation", "ck_store_activation_archive"),
        ("store_activation", "ck_store_activation_created_at"),
        ("attic_payloads", "ck_attic_payloads_payload"),
        ("attic_payloads", "ck_attic_payloads_digest"),
    }
    cases = [(entry["table"], entry["constraint"]) for entry in _entries()]
    assert len(set(cases)) == len(cases)
    assert set(cases).isdisjoint(elsewhere)
    live = postgres_side.connection.execute(
        "SELECT c.relname, k.conname FROM pg_constraint k"
        " JOIN pg_class c ON c.oid = k.conrelid"
        " JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE n.nspname = %s AND k.contype = 'c'",
        (SCHEMA,),
    ).fetchall()
    assert set(live) == set(cases) | elsewhere


def test_the_control_rows_name_every_non_identity_column() -> None:
    tables = {entry["table"] for entry in _entries()}
    defaults = _defaults()
    assert set(defaults) == tables
    for table in tables:
        assert list(defaults[table]) == [
            column.name for column in COLUMNS[table] if not column.identity
        ], table


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def test_the_listed_check_cases_are_whole() -> None:
    # The generators cover single-field rules. Keep the hand-written witnesses
    # for compound and cross-field rules accounted for separately: each
    # constraint's distinct witnesses, in canonical form and sorted, so that
    # replacing one by another of the same number is caught.
    assert {
        entry["constraint"]: _digest(
            "\n".join(sorted({_canonical(case) for case in entry["cases"]}))
        )
        for entry in _entries()
        if entry.get("cases")
    } == {
        "ck_audit_events_chain_identity": "d8b0f1bd7af9394eebb449c8bcc19828f69ae827fdc631f5529ab1e4c36bbd14",
        "ck_audit_heads_chain_identity": "c5bbb48b9e2e8b4a088cd600c673ccd5b4c7e23bef89cf9130916c05c6cc79de",
        "ck_audit_scope_index_ordinal": "c98e0fc75814adb3a0f109324b8e4891be8e3bd50e790d075941ef9e4fb513a5",
        "ck_audit_scope_index_root_or_segment": "f9db4b63cf10eda31099aa7b7d4665dc096a7fdcd829f34ac50e503e8bc520a0",
        "ck_audit_scope_index_segment_id": "b37e155c9c1b145b3ff3a35674f7023dbb8236ca0e33c06cf8c4822ba2b172f1",
        "ck_evidence_outbox_attempts": "8a197eb11c47f2bbecd65a5ce40abce41343cd9da642f5458b89f789d3367d7b",
        "ck_evidence_records_custody_form": "835d5ace4f0ddcba5d5aad9200d83b44992db0168cb5e8d5bab190ad9eb08c8c",
        "ck_facts_provenance_form": "36abfd8954a463b60443261f4451ce19ea470cddca8299ff1cc49485dd6524ea",
        "ck_facts_validity_order": "6bb2015cda709a57b5480e46dc118cbb2f55caceefc9c2ae2bcf3134e5e03990",
        "ck_grants_delegable_operations_presence": "17c9224ed1d5b59dea63c1c68dc2db9449001c325b4835b3ad477964df70c23d",
        "ck_grants_delegable_operations_no_grant_manage": "59485c2a74479dc363df15da8a9771a88455d6780949f4879dd303f814bee96d",
        "ck_memory_disagreements_distinct_facts": "24b7f2077db83d04f978c2e58881744e670b827898a03f5abb8c48bcd313f71f",
        "ck_memory_proposal_decisions_state_form": "bc903d16fce0b55b4636efaf35f2c8315e5eac193579361b780a2bf0189b3613",
        "ck_memory_session_terminals_state_form": "1d36459dd917a4a3c2085154b478fd8c488bca7814522772ef5812d2f777ff25",
        "ck_memory_session_turns_replaces_turn_id": "5149bc97afdd68ba5ba39eaad080f817f946cfce8c522db6a38c578fe707bf2d",
        "ck_projection_outbox_mutation_id": "ccaa63fdeaf949652e3684f36f4242e6d06cf867d872232b310f6ab638127789",
    }


def test_the_spike_corpus_is_whole_and_exercised() -> None:
    # Pin the historical samples with their PostgreSQL verdict groupings. A
    # group's samples are pinned as a set: their order in the file is free.
    digests = {
        group: _digest(
            _canonical({verdict: sorted(values) for verdict, values in samples.items()})
        )
        for group, samples in DOCUMENT["spike"].items()
    }
    assert digests == {
        "realm": "fa3716ff10b8432ad8413430e49a4b476c44adb3e2944a4dd42b08e48e8689d0",
        "uuid4": "847b65aed075f006f00b08f58eff6b144f1230991b799b8a77941cccdd47d22d",
        "timestamp": "3df0f60d21360a98fd8463196b03beab5c731a7bce734ae4d9a4cd8d7ac4fa16",
        "json_array": "3a99913e2a1ea8779d2abe80615144b2c56793a82fe14e062b3b35da3bdbf384",
    }
    for group, samples in DOCUMENT["spike"].items():
        exercised = {
            case.change[entry["column"]]
            for entry in _entries()
            if entry.get("spike") == group
            for case in _cases(Spec(entry))
            if case.label.startswith("corpus ")
        }
        assert exercised == set(itertools.chain.from_iterable(samples.values())), group


def _expected(spec: Spec, case: Case) -> Outcome:
    if case.expect == ACCEPT:
        return ACCEPTED
    assert case.expect == REFUSE
    # PostgreSQL evaluates a relation's CHECK constraints in name order.
    return (
        ("check", min(spec.constraint, *case.violates))
        if case.violates
        else ("check", spec.constraint)
    )


@pytest.mark.parametrize("entry", _entries(), ids=_entry_id)
def test_postgres_enforces_each_declared_check(
    entry: dict[str, Any], postgres_side: PostgresSide
) -> None:
    spec = Spec(entry)
    cases = _cases(spec, postgres_side.connection)
    assert any(case.expect == ACCEPT for case in cases), spec
    assert any(case.expect == REFUSE for case in cases) or "demonstration" in entry, (
        spec
    )
    postgres_side.write(_world() + _parents(spec, cases))
    failures = []
    for case in cases:
        control, variant = _rows(spec, case)
        where = f"{case.label}: {case.change!r:.120}"
        assert len(case.change) == 1 and set(case.change) <= control.keys(), where
        held = postgres_side.attempt(spec.table, control)
        if held != ACCEPTED:
            failures.append(f"{where}: refused the control row: {held}")
        outcome = postgres_side.attempt(spec.table, variant)
        orphan = _unparentable(spec, variant) if case.expect == ACCEPT else []
        if orphan:
            if not _matches_deferred(case, orphan, outcome):
                failures.append(
                    f"{where}: {outcome}, expected deferred key from {orphan}"
                )
        else:
            wanted = _expected(spec, case)
            if outcome != wanted:
                failures.append(f"{where}: {outcome}, expected {wanted}")
    assert not failures, f"{spec}: {len(failures)} of {len(cases)} cases\n" + "\n".join(
        failures
    )


def test_an_added_enumeration_member_must_be_declared(
    postgres_side: PostgresSide,
) -> None:
    (entry,) = [
        entry for entry in _entries() if entry["constraint"] == "ck_principals_kind"
    ]
    connection = postgres_side.connection
    connection.execute(
        f'ALTER TABLE "{SCHEMA}".principals DROP CONSTRAINT ck_principals_kind, '
        "ADD CONSTRAINT ck_principals_kind CHECK (kind IN ('human', 'workload', 'extra'))"
    )

    with pytest.raises(AssertionError, match="declared .* live .*extra"):
        _cases(Spec(entry), connection)


def _orphan_cases() -> list[tuple[Spec, Case]]:
    return [
        (spec, case)
        for spec in map(Spec, _entries())
        for case in _cases(spec)
        if case.expect == ACCEPT and _unparentable(spec, _rows(spec, case)[1])
    ]


def test_twenty_five_variants_reach_the_deferred_keys() -> None:
    assert len(_orphan_cases()) == 25


def test_an_orphan_expecting_the_wrong_key_fails(postgres_side: PostgresSide) -> None:
    spec, case = _orphan_cases()[0]
    postgres_side.write(_world() + _parents(spec, _cases(spec)))
    variant = _rows(spec, case)[1]
    outcome = postgres_side.attempt(spec.table, variant)
    keys = _unparentable(spec, variant)
    assert _matches_deferred(case, keys, outcome)
    wrong_keys = [key for key in FOREIGN_KEYS if key.deferred and key not in keys]
    assert wrong_keys and all(
        not _matches_deferred(case, [key], outcome) for key in wrong_keys
    )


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
    postgres_side: PostgresSide,
) -> None:
    spec, case = _orphan_cases()[0]
    postgres_side.write(_world() + _parents(spec, _cases(spec)))
    control, variant = _rows(spec, case)
    _failing_deferred_trigger(postgres_side.connection, spec.table)
    outcome = postgres_side.attempt(spec.table, variant)
    assert outcome[0] == "deferred_error" and outcome[1].startswith("57014"), outcome
    assert not _matches_deferred(case, _unparentable(spec, variant), outcome)
    _failing_deferred_trigger(postgres_side.connection, spec.table)
    outcome = postgres_side.attempt(spec.table, control)
    assert outcome[0] == "deferred_error" and outcome[1].startswith("57014"), outcome
    assert postgres_side.attempt(spec.table, control) == ACCEPTED


def test_psycopg_untyped_string_is_stored_as_bytea(postgres_side: PostgresSide) -> None:
    table = "idempotency_records"
    column = "command_digest"
    value = "a" * 32
    control = _defaults()[table]
    variant = control | {column: value}
    postgres_side.write(_world())
    assert postgres_side.attempt(table, control) == ACCEPTED
    connection = postgres_side.connection
    try:
        (stored,) = connection.execute(
            _insert_sql(table, variant, "%s", SCHEMA) + f' RETURNING "{column}"',
            PostgresSide.bind(table, variant),
        ).fetchone() or (None,)
    finally:
        connection.rollback()
    assert stored == value.encode()


@pytest.mark.parametrize(
    "probe", DOCUMENT["probes"], ids=lambda e: f"{e['kind']}-{e['constraint']}"
)
def test_postgres_refuses_malformed_text_and_json_at_the_declared_stage(
    probe: dict[str, Any], postgres_side: PostgresSide
) -> None:
    table, column = probe["table"], probe["column"]
    control = _defaults()[table]
    variant = control | {column: _decode(probe["value"])}
    postgres_side.write(_world())
    assert postgres_side.attempt(table, control) == ACCEPTED
    expected = (
        ("check", probe["constraint"])
        if probe["stage"] == "check"
        else ("client", "DataError")
    )
    assert postgres_side.attempt(table, variant) == expected


@pytest.mark.parametrize(
    "entry", [e for e in _entries() if "demonstration" in e], ids=_entry_id
)
def test_insert_guards_can_refuse_before_a_check(
    entry: dict[str, Any], postgres_side: PostgresSide
) -> None:
    spec = Spec(entry)
    demo = entry["demonstration"]
    control = _defaults()[spec.table] | spec.control
    variant = control | _decode_row(demo["change"])
    postgres_side.write(_world())
    assert postgres_side.attempt(spec.table, control) == ACCEPTED
    assert postgres_side.attempt(spec.table, variant) == (
        "other",
        f"23Q01: {demo['refused_by']}",
    )


def _needs_isolation(entry: dict[str, Any]) -> bool:
    spec = Spec(entry)
    return "demonstration" in entry or not any(
        _expected(spec, case) == ("check", spec.constraint) for case in _cases(spec)
    )


def _isolated_cases(spec: Spec) -> Sequence[Case]:
    if spec.entry.get("only_control"):
        entry = {
            key: value for key, value in spec.entry.items() if key != "only_control"
        }
        return _shape_cases(Spec(entry))
    return _cases(spec)


ISOLATED = "isolated_check"


def _postgres_isolated(
    connection: psycopg.Connection[Any], spec: Spec, weaken: bool
) -> None:
    """A temporary table with the CHECK's columns, their types and
    collations as the live table has them, and only this constraint, its
    definition read back from the live constraint."""
    relation = f'"{SCHEMA}"."{spec.table}"'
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
        (relation, spec.constraint),
    ).fetchall()
    assert len(definitions) == 1, f"{spec}: {definitions}"
    assert [name for name, _ in columns] == [c.name for c in COLUMNS[spec.table]], spec
    definition = "CHECK (true)" if weaken else definitions[0][0]
    body = ", ".join(column for _, column in columns)
    connection.execute(
        f'CREATE TEMPORARY TABLE "{ISOLATED}" ({body}, '
        f'CONSTRAINT "{spec.constraint}" {definition})'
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
    spec: Spec, connection: psycopg.Connection[Any], *, weaken: bool = False
) -> list[str]:
    cases = _isolated_cases(spec)
    assert {case.expect for case in cases} == {ACCEPT, REFUSE}, spec
    _postgres_isolated(connection, spec, weaken)
    failures = []
    try:
        for case in cases:
            variant = _rows(spec, case)[1]
            wanted = ACCEPTED if case.expect == ACCEPT else ("check", spec.constraint)
            outcome = _postgres_isolated_insert(connection, spec.table, variant)
            if outcome != wanted:
                failures.append(
                    f"{case.label}: {case.change!r:.80}: {outcome}, expected {wanted}"
                )
    finally:
        connection.rollback()
        connection.execute(f'DROP TABLE "{ISOLATED}"')
        connection.commit()
    return failures


def test_realm_last_character_check_cannot_be_weakened(
    postgres_side: PostgresSide,
) -> None:
    (entry,) = [e for e in _entries() if e["constraint"] == "ck_realms_realm_id"]
    spec = Spec(entry)
    connection = postgres_side.connection
    _postgres_isolated(connection, spec, weaken=False)
    control = _defaults()["realms"] | {"realm_id": "a-b"}
    terminal_hyphen = control | {"realm_id": "ab-"}
    assert _postgres_isolated_insert(connection, "realms", control) == ACCEPTED
    assert _postgres_isolated_insert(connection, "realms", terminal_hyphen) == (
        "check",
        spec.constraint,
    )
    (definition,) = connection.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
        " WHERE conrelid = %s::regclass AND conname = %s",
        (ISOLATED, spec.constraint),
    ).fetchone() or (None,)
    assert isinstance(definition, str)
    weakened, count = re.subn(
        r"""\(\s*"?right"?\(realm_id, 1\) ~ '\^\[a-z0-9\]\$'::text\s*\)""",
        "true",
        definition,
    )
    assert count == 1, definition
    connection.execute(
        f'ALTER TABLE "{ISOLATED}" DROP CONSTRAINT "{spec.constraint}", '
        f'ADD CONSTRAINT "{spec.constraint}" {weakened}'
    )
    assert _postgres_isolated_insert(connection, "realms", terminal_hyphen) == ACCEPTED
    assert connection.execute(f'SELECT count(*) FROM "{ISOLATED}"').fetchone() == (0,)


def test_a_null_mutation_id_isolates_its_not_null_conjunct(
    postgres_side: PostgresSide,
) -> None:
    """The non-rebuild branch must explicitly refuse NULL mutation IDs."""
    (entry,) = [
        e for e in _entries() if e["constraint"] == "ck_projection_outbox_mutation_id"
    ]
    spec = Spec(entry)
    (case,) = [
        case
        for case in _cases(spec)
        if case.expect == REFUSE
        and not case.control
        and case.change == {"mutation_id": None}
    ]
    row = _rows(spec, case)[1]
    assert row["mutation_id"] is None and row["kind"] != "fact-rebuild"
    connection = postgres_side.connection
    _postgres_isolated(connection, spec, weaken=False)
    try:
        assert _postgres_isolated_insert(connection, spec.table, row) == (
            "check",
            spec.constraint,
        )
        (definition,) = connection.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
            " WHERE conrelid = %s::regclass AND conname = %s",
            (ISOLATED, spec.constraint),
        ).fetchone() or (None,)
        assert isinstance(definition, str)
        without = definition.replace("(mutation_id IS NOT NULL) AND ", "", 1)
        assert without != definition, definition
        connection.execute(
            f'ALTER TABLE "{ISOLATED}" DROP CONSTRAINT "{spec.constraint}", '
            f'ADD CONSTRAINT "{spec.constraint}" {without}'
        )
        assert _postgres_isolated_insert(connection, spec.table, row) == ACCEPTED
    finally:
        connection.rollback()
        connection.execute(f'DROP TABLE "{ISOLATED}"')
        connection.commit()


def test_the_masked_checks_are_found_from_the_cases() -> None:
    assert {_entry_id(entry) for entry in _entries() if _needs_isolation(entry)} == {
        "audit_events:ck_audit_events_chain_kind",
        "audit_heads:ck_audit_heads_chain_kind",
        "memory_session_terminals:ck_memory_session_terminals_idempotency_key",
        "memory_session_terminals:ck_memory_session_terminals_command_digest",
        "memory_session_terminals:ck_memory_session_terminals_preparation_digest",
    }


@pytest.mark.parametrize(
    "entry", [e for e in _entries() if _needs_isolation(e)], ids=_entry_id
)
def test_a_masked_check_holds_on_its_own(
    entry: dict[str, Any], postgres_side: PostgresSide
) -> None:
    spec = Spec(entry)
    failures = _isolated_failures(spec, postgres_side.connection)
    assert not failures, f"{spec}:\n" + "\n".join(failures)


@pytest.mark.parametrize(
    "entry_id",
    [
        "audit_events:ck_audit_events_chain_kind",
        "memory_session_terminals:ck_memory_session_terminals_command_digest",
    ],
)
def test_the_isolated_check_fails_when_its_predicate_is_true(
    entry_id: str, postgres_side: PostgresSide
) -> None:
    (entry,) = [e for e in _entries() if _entry_id(e) == entry_id]
    assert _needs_isolation(entry)
    assert _isolated_failures(Spec(entry), postgres_side.connection, weaken=True)


def _topological() -> list[str]:
    tables = _defaults()
    order: list[str] = []

    def visit(table: str) -> None:
        if table in order:
            return
        for key in FOREIGN_KEYS:
            if key.table == table and key.parent != table and key.parent in tables:
                visit(key.parent)
        order.append(table)

    for table in sorted(tables):
        visit(table)
    return order


@pytest.mark.postgres
def test_normal_realm_bootstrap_satisfies_postgres_constraints(
    catalogue: Catalogue,
) -> None:
    instance_id = UUID(INSTANCE)
    now = datetime.fromisoformat("2026-11-26T12:00:01+00:00")
    serial = itertools.count(0x1000)
    catalogue.create("bootstrap", instance_id, now)
    served.bootstrap(
        catalogue,
        "bootstrap",
        instance_id,
        realm_id=REALM,
        label="operator",
        clock=lambda: now,
        uuid_factory=lambda: UUID(_uuid(next(serial))),
        entropy=bytes,
    )
    report = catalogue.verify("bootstrap", instance_id)
    assert report.realm_count == 1
    assert report.principal_count == 1
    assert report.credential_count == 1
    assert report.grant_count == 3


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


def _segments(rng: random.Random, *, compact: bool = False) -> str:
    return json.dumps(
        [
            rng.choice(_LOWER)
            + "".join(rng.choice(_ALNUM) for _ in range(SEGMENT_LENGTH - 1))
            for _ in range(SEGMENTS)
        ],
        separators=(",", ":") if compact else None,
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


# Keep guard inputs and the grant's coupled nullable delegation field fixed.
WIDE_ROW_FIXED_COLUMNS = {
    "grants": {"principal_id", "expires_at", "delegable_operations"},
    "memory_session_abandonments": {"session_id", "turn_id"},
    "memory_session_preparations": {"session_id", "turn_id"},
    "memory_session_turns": {"session_id", "replaces_turn_id"},
    "memory_session_terminals": {
        "principal_id",
        "idempotency_key",
        "command_digest",
        "session_id",
        "turn_id",
        "preparation_mutation_id",
        "preparation_digest",
    },
}


def _large_row(table: str) -> Row:
    """Combine large accepted values from the independent boundary cases."""
    fixed = {c for key in FOREIGN_KEYS if key.table == table for c in key.columns}
    fixed |= WIDE_ROW_FIXED_COLUMNS.get(table, set())
    row = dict(_defaults()[table])
    pool: dict[str, list[Any]] = {}
    for spec in (Spec(e) for e in _entries() if e["table"] == table):
        shape = spec.entry["shape"]
        column = spec.entry.get("column")
        if column is None or column in fixed:
            continue
        rng = random.Random(f"{table}.{column}")
        if column.endswith("_segments") and shape == "json_array":
            assert spec.entry.get("size", SEGMENTS) >= SEGMENTS
            pool.setdefault(column, []).append(
                _segments(rng, compact=bool(spec.entry.get("compact")))
            )
            continue
        for case in _cases(spec):
            if case.expect != ACCEPT or any(
                row[k] != v for k, v in case.control.items()
            ):
                continue
            value = case.change.get(column)
            if not isinstance(value, (str, bytes)) or _size(value) < 64:
                continue
            if shape == "byte_length":
                value = _random_bytes(len(value), rng)
            else:
                value = _scramble(value, rng)
            pool.setdefault(column, []).append(value)
    return row | {
        column: max(values, key=lambda value: (_size(value), _weight(value)))
        for column, values in pool.items()
    }


# The index regression payload exceeds a raw B-tree entry. The deployed
# index can store it because its indexed scope component is a digest.
REGRESSION_SEGMENTS = _segments(random.Random(0))
# A B-tree (version 4) entry's maximum, from PostgreSQL's 54000 message.
BTREE_ENTRY = 2704


def test_the_largest_segment_array_is_poorly_compressible() -> None:
    """The deliberately poorly compressible value exercises the B-tree limit."""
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


def test_the_segment_regression_row_can_commit(postgres_side: PostgresSide) -> None:
    postgres_side.write(_world())
    assert postgres_side.attempt("memory_proposals", _regression_row()) == ACCEPTED


def test_indexing_raw_segments_would_refuse_the_regression_row(
    postgres_side: PostgresSide,
) -> None:
    connection = postgres_side.connection
    row = _regression_row()
    outcome = _scratch_insert(connection, "scope_segments", row)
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
def test_a_large_check_valid_row_can_commit(
    table: str, postgres_side: PostgresSide
) -> None:
    row = _large_row(table)
    if table == "assertions":
        assert _size(row["metadata"]) == 65_536
        assert len(json.loads(row["scope_segments"])) == SEGMENTS
    postgres_side.write(_world())
    assert postgres_side.attempt(table, row) == ACCEPTED
