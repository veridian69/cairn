"""The custody digest: what ties a committed mutation's hashed audit event to
the rows it wrote. The writer puts it into the event and the verifier
recomputes it, both from the statements and lines here.

SHA-256 over the domain ``cairn.custody/v1``, a zero byte and one line per
row: its assertions, then its facts or, for an ``invalidate``, its
invalidations, each by identity, then its stored result with the operation and
the schema that name it. A line is the canonical JSON of the row's columns and
a line feed. A fact's body and an invalidation's reason stand there as the
SHA-256 PostgreSQL takes of the stored octets, so no text leaves the database
for this, and one that is not valid UTF-8 has a digest too.

A realm's checkpoint, the one ``bind-custody`` event, covers the custody
mutations of the realm that no event binds, all of them earlier than it. Its
digest has the same lines, each row once: every assertion, then every fact,
then every invalidation, each by identity, then the stored results by
mutation. A row or a result that was gone when the checkpoint was written has
no line, so its return changes the digest, as every other change does.

The writer also keeps each such SHA-256 in ``cairn.text_hashes``. It stands in
for the text once that is damaged, so that the digest still judges every other
column and row of the mutation.
"""

import hashlib
import json
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import Any, NamedTuple, cast

from cairn.catalogue.audit import AuditDraft
from cairn.catalogue.store import StoreConnection, StoreWriteConnection

_DOMAIN = b"cairn.custody/v1\x00"
# How many rows one statement reads or keeps the hashes of. A batch of
# ``MAX_BATCH_FACTS`` fits.
READ_ROWS = 256

_ASSERTION_COLUMNS = (
    "assertion_id",
    "realm_id",
    "scope_segments",
    "classification",
    "source_type",
    "principal_id",
    "observed_at",
    "metadata",
    "recorded_at",
)
_FACT_COLUMNS = (
    "fact_id",
    "realm_id",
    "scope_segments",
    "body_sha256",
    "trust",
    "classification",
    "assertion_id",
    "derived_from",
    "promoted_by",
    "evidence_id",
    "valid_from",
    "valid_to",
    "recorded_at",
)
_INVALIDATION_COLUMNS = (
    "fact_id",
    "invalidated_at",
    "principal_id",
    "superseded_by",
    "reason_sha256",
)

# A custody row: its table and its identity.
type RowKey = tuple[str, str]
# Its columns as its line holds them.
type Row = Mapping[str, object]
# A stored text as ``cairn.text_hashes`` names it: its fact, and ``body`` or
# ``reason``.
type TextKey = tuple[str, str]
# The text of each table that has one, and the column of its SHA-256 above.
_TEXTS = {
    "facts": ("body", "body_sha256"),
    "fact_invalidations": ("reason", "reason_sha256"),
}


class StoredResult(NamedTuple):
    """What a digest covers of a mutation's ``idempotency_records`` row. Its
    event holds the row's other columns."""

    operation: str
    result_schema: str
    sha256: bytes


class Covered(NamedTuple):
    """What a realm's checkpoint covers, in the digest's order."""

    rows: tuple[RowKey, ...]
    mutations: tuple[str, ...]


def covered_rows(draft: AuditDraft) -> tuple[RowKey, ...]:
    """The rows a committed custody mutation wrote, from the identities its
    event names, in the digest's order."""
    named = "fact_invalidations" if draft.action_code == "invalidate" else "facts"
    return (
        *(
            ("assertions", key)
            for key in sorted(map(str, draft.affected_assertion_ids))
        ),
        *((named, key) for key in sorted(map(str, draft.affected_fact_ids))),
    )


def covered_by_checkpoint(drafts: Iterable[AuditDraft]) -> Covered:
    """What these committed custody mutations wrote. A row that two of them
    name, as the first promotions named their sources, counts once."""
    named: dict[str, set[str]] = {table: set() for table in _READS}
    mutations: list[str] = []
    for draft in drafts:
        for table, key in covered_rows(draft):
            named[table].add(key)
        mutations.append(str(draft.mutation_id))
    return Covered(
        tuple((table, key) for table, keys in named.items() for key in sorted(keys)),
        tuple(sorted(mutations)),
    )


def read_rows(connection: StoreConnection, rows: Iterable[RowKey]) -> dict[RowKey, Row]:
    """The rows that exist."""
    wanted: dict[str, list[str]] = {}
    for table, key in dict.fromkeys(rows):
        wanted.setdefault(table, []).append(key)
    found: dict[RowKey, Row] = {}
    for table, keys in wanted.items():
        read, columns = _READS[table]
        for start in range(0, len(keys), READ_ROWS):
            for row in read(connection, keys[start : start + READ_ROWS]):
                found[table, row[0]] = {
                    column: value.hex() if type(value) is bytes else value
                    for column, value in zip(columns, row, strict=True)
                }
    return found


def read_results(
    connection: StoreConnection, mutation_ids: Sequence[str]
) -> dict[str, StoredResult]:
    """The stored results that exist, by mutation, of at most ``READ_ROWS``
    mutations."""
    placeholders = ", ".join("?" for _ in mutation_ids)
    return {
        mutation_id: StoredResult(operation, result_schema, sha256)
        for mutation_id, operation, result_schema, sha256 in connection.execute(
            "SELECT mutation_id, operation, result_schema, "
            "cairn.octets(sha256(result_bytes)) "
            f"FROM idempotency_records WHERE mutation_id IN ({placeholders})",
            tuple(mutation_ids),
        ).fetchall()
    }


def text_hashes(
    rows: Iterable[RowKey], stored: Mapping[RowKey, Row]
) -> dict[TextKey, bytes]:
    """The SHA-256 of each text of ``rows``, as ``stored`` holds it."""
    return {
        (key, _TEXTS[table][0]): bytes.fromhex(
            cast(str, stored[table, key][_TEXTS[table][1]])
        )
        for table, key in rows
        if table in _TEXTS
    }


def with_text_hashes(
    stored: Mapping[RowKey, Row], hashes: Mapping[TextKey, bytes]
) -> dict[RowKey, Row]:
    """``stored`` with the SHA-256 of each text in ``hashes`` replaced."""
    replaced = dict(stored)
    for (table, key), row in stored.items():
        if table not in _TEXTS:
            continue
        text, column = _TEXTS[table]
        if (key, text) in hashes:
            replaced[table, key] = {**row, column: hashes[key, text].hex()}
    return replaced


def keep_text_hashes(connection: StoreWriteConnection, rows: Iterable[RowKey]) -> None:
    """Keep the SHA-256 of each text of ``rows`` in ``cairn.text_hashes``, one
    statement per table and ``READ_ROWS`` rows. A row that is there already
    stays as it is, so that a stray one stops no write: verification judges
    it."""
    wanted: dict[str, list[str]] = {}
    for table, key in rows:
        if table in _KEEPS:
            wanted.setdefault(table, []).append(key)
    for table, keys in wanted.items():
        for start in range(0, len(keys), READ_ROWS):
            _KEEPS[table](connection, keys[start : start + READ_ROWS])


def kept_text_hashes(
    connection: StoreConnection, fact_ids: Sequence[str]
) -> dict[TextKey, bytes]:
    """What ``cairn.text_hashes`` holds of these facts."""
    kept: dict[TextKey, bytes] = {}
    for start in range(0, len(fact_ids), READ_ROWS):
        keys = fact_ids[start : start + READ_ROWS]
        placeholders = ", ".join("?" for _ in keys)
        for fact_id, text, sha256 in connection.execute(
            "SELECT fact_id, text, sha256 "
            f"FROM text_hashes WHERE fact_id IN ({placeholders})",
            tuple(keys),
        ).fetchall():
            kept[fact_id, text] = sha256
    return kept


def custody_digest(
    rows: Sequence[RowKey],
    stored: Mapping[RowKey, Row],
    mutation_id: str,
    result: StoredResult,
) -> bytes:
    """The digest over ``rows``, each of which is in ``stored``, and the
    stored result of ``mutation_id``."""
    return _digest((stored[row] for row in rows), ((mutation_id, result),))


def checkpoint_digest(
    connection: StoreConnection,
    covered: Covered,
    results: Callable[[Sequence[str]], Mapping[str, StoredResult]],
    judged: Callable[[dict[RowKey, Row]], Mapping[RowKey, Row]] = lambda page: page,
) -> bytes:
    """The digest over what exists of ``covered``, of which it holds
    ``READ_ROWS`` rows at a time. ``results`` gives the stored results of a
    page of mutations; ``judged`` may replace what was read of a page of
    rows."""

    def rows() -> Iterator[Row]:
        for start in range(0, len(covered.rows), READ_ROWS):
            page = covered.rows[start : start + READ_ROWS]
            stored = judged(read_rows(connection, page))
            yield from (stored[row] for row in page if row in stored)

    def stored_results() -> Iterator[tuple[str, StoredResult]]:
        for start in range(0, len(covered.mutations), READ_ROWS):
            page = covered.mutations[start : start + READ_ROWS]
            found = results(page)
            yield from ((key, found[key]) for key in page if key in found)

    return _digest(rows(), stored_results())


def _digest(rows: Iterable[Row], results: Iterable[tuple[str, StoredResult]]) -> bytes:
    """The one definition of a custody digest's bytes."""
    digest = hashlib.sha256(_DOMAIN)
    for row in rows:
        digest.update(_line(row))
    for mutation_id, result in results:
        digest.update(
            _line(
                {
                    "mutation_id": mutation_id,
                    "operation": result.operation,
                    "result_schema": result.result_schema,
                    "result_sha256": result.sha256.hex(),
                }
            )
        )
    return digest.digest()


def _line(document: Mapping[str, object]) -> bytes:
    return (
        json.dumps(
            document,
            allow_nan=False,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )


def _assertions(connection: StoreConnection, keys: Sequence[str]) -> list[Any]:
    placeholders = ", ".join("?" for _ in keys)
    return connection.execute(
        "SELECT assertion_id, realm_id, scope_segments, classification, "
        "source_type, principal_id, observed_at, metadata, recorded_at "
        f"FROM assertions WHERE assertion_id IN ({placeholders})",
        tuple(keys),
    ).fetchall()


def _facts(connection: StoreConnection, keys: Sequence[str]) -> list[Any]:
    placeholders = ", ".join("?" for _ in keys)
    return connection.execute(
        "SELECT fact_id, realm_id, scope_segments, cairn.octets(sha256(body)), "
        "trust, classification, assertion_id, derived_from, promoted_by, "
        "evidence_id, valid_from, valid_to, recorded_at "
        f"FROM facts WHERE fact_id IN ({placeholders})",
        tuple(keys),
    ).fetchall()


def _invalidations(connection: StoreConnection, keys: Sequence[str]) -> list[Any]:
    placeholders = ", ".join("?" for _ in keys)
    return connection.execute(
        "SELECT fact_id, invalidated_at, principal_id, superseded_by, "
        "cairn.octets(sha256(reason)) "
        f"FROM fact_invalidations WHERE fact_id IN ({placeholders})",
        tuple(keys),
    ).fetchall()


def _keep_bodies(connection: StoreWriteConnection, keys: Sequence[str]) -> None:
    placeholders = ", ".join("?" for _ in keys)
    connection.execute(
        "INSERT INTO text_hashes (fact_id, text, sha256) "
        "SELECT f.fact_id, 'body'::text, sha256(f.body) FROM facts AS f "
        f"WHERE f.fact_id IN ({placeholders}) "
        "AND NOT EXISTS (SELECT 1 FROM text_hashes AS k "
        "WHERE k.fact_id = f.fact_id AND k.text = 'body')",
        tuple(keys),
    )


def _keep_reasons(connection: StoreWriteConnection, keys: Sequence[str]) -> None:
    placeholders = ", ".join("?" for _ in keys)
    connection.execute(
        "INSERT INTO text_hashes (fact_id, text, sha256) "
        "SELECT i.fact_id, 'reason'::text, sha256(i.reason) FROM fact_invalidations AS i "
        f"WHERE i.fact_id IN ({placeholders}) "
        "AND NOT EXISTS (SELECT 1 FROM text_hashes AS k "
        "WHERE k.fact_id = i.fact_id AND k.text = 'reason')",
        tuple(keys),
    )


_KEEPS = {"facts": _keep_bodies, "fact_invalidations": _keep_reasons}
# In the digest's order.
_READS = {
    "assertions": (_assertions, _ASSERTION_COLUMNS),
    "facts": (_facts, _FACT_COLUMNS),
    "fact_invalidations": (_invalidations, _INVALIDATION_COLUMNS),
}
