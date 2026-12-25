"""Reads of a table a page at a time, by key, that miss no row of it."""

from collections.abc import Callable, Iterator
from typing import Any

from cairn.catalogue.store import StoreConnection, StoreError


class RowsUnread(StoreError):
    """The pages gave another number of rows than the table holds."""


# For each table, columns that are never null and that no one index holds
# together. An index can answer a bare ``count(*)``. It cannot answer a count
# with a condition on these: the server has to read the table itself, so that a
# damaged index cannot hide a row from the count too. The condition is true of
# every row, and not ``IS NOT NULL``, which the planner drops for such a column.
COUNTED = {
    "assertions": ("classification",),
    "attic_payloads": ("payload",),
    "audit_events": ("canonical_event",),
    "evidence_outbox": ("payload",),
    "evidence_records": ("payload_digest",),
    "fact_derived_descriptors": ("descriptor",),
    "fact_descriptors": ("descriptor",),
    "fact_invalidations": ("reason",),
    "facts": ("body",),
    "idempotency_records": ("result_bytes",),
    "memory_disagreements": ("reason",),
    "memory_proposal_decisions": ("command_digest",),
    "memory_proposals": ("reason",),
    "memory_resolutions": ("reason",),
    "memory_session_abandonments": ("reason",),
    "memory_session_acknowledgements": ("session_id", "mutation_id"),
    "memory_session_commit_claims": ("command_digest",),
    "memory_session_operations": ("command_digest",),
    "memory_session_preparations": ("payload",),
    "memory_session_terminals": ("result",),
    "memory_session_turns": ("turn_id", "mutation_id"),
    "memory_session_visits": ("issued_at",),
    "memory_sessions": ("scope_segments",),
    "projection_outbox": ("work_id", "kind"),
    "text_hashes": ("sha256",),
}


def row_count(connection: StoreConnection, table: str) -> int:
    every = " AND ".join(
        f"CAST(octet_length({name}) AS bigint) >= 0" for name in COUNTED[table]
    )
    rows = connection.execute(f"SELECT count(*) FROM {table} WHERE {every}")
    return int(rows.fetchall()[0][0])


def uncounted_pages[Key](
    read_page: Callable[[Key | None], list[Any]], key: Callable[[Any], Key]
) -> Iterator[list[Any]]:
    """The pages of ``read_page``, each of the rows after the ``key`` of the
    last one, the first after None. A page begins after a key, not after a
    row, so a second row at the last key of a page, which a unique index that
    does not hold lets in, is on no page: the caller has to compare what it
    read with a count, in the same snapshot."""
    after: Key | None = None
    while page := read_page(after):
        after = key(page[-1])
        yield page


def keyed_pages[Key](
    read_page: Callable[[Key | None], list[Any]],
    key: Callable[[Any], Key],
    count: Callable[[], int],
) -> Iterator[list[Any]]:
    """``uncounted_pages``, and ``RowsUnread`` once they are read if ``count``
    gives another number of rows."""
    read = 0
    for page in uncounted_pages(read_page, key):
        read += len(page)
        yield page
    if read != count():
        raise RowsUnread("store_rows_unread")
