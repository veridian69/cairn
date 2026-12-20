"""P-45: rebuilding the retrieval index from the catalogue.

The index is derived state. The catalogue is authoritative, and every
projected fact can be recomputed from it, so losing the index — wiped
index tables, a restarted in-memory instance, an operator turning the
feature on after running without it — is a recoverable condition rather than data
loss. This module is that recovery, and it is the reason P-39's disabled
posture can decline to queue outbox rows at all.

CLI-only, by the I-39/I-63 precedent for procedures that must not be
network-reachable: it clears the whole index and re-projects everything,
which is exactly the shape of operation that should require a shell on the
host rather than a bearer token.

It takes the instance lease for the duration, so it cannot run against a
catalogue a serving instance owns. That is not only about write safety —
a rebuild racing a delivery loop would have the two disagreeing about
what the index should contain, and the loop would win for some facts and
lose for others, leaving a state neither produced.

Invalidated facts are projected too, with their invalidation state. I-81
point-in-time recall must still find them for an ``as_of`` before their
invalidation, so an index rebuilt without them would answer historical
queries differently from one built incrementally — the same divergence
P-38 forbids the deliverer from creating.
"""

from collections.abc import Callable
from typing import cast
from uuid import UUID

from cairn.catalogue.store import CatalogueStore
from cairn.catalogue.transactions import CatalogueTransactions, CompoundTransaction
from cairn.projection.adapter import IndexAdapter


def stage_rebuild(
    store: CatalogueStore,
    transactions: CatalogueTransactions,
    index: IndexAdapter,
    *,
    uuid_factory: Callable[[], UUID],
) -> tuple[int, int]:
    """Queue all facts and clear the index. The serving delivery worker
    embeds the facts again. Return the rows superseded and queued."""
    staged = _enqueue_rebuild_work(store, transactions, uuid_factory)
    index.clear(None)
    return staged


def _enqueue_rebuild_work(
    store: CatalogueStore,
    transactions: CatalogueTransactions,
    uuid_factory: Callable[[], UUID],
) -> tuple[int, int]:
    """One ``fact-rebuild`` row per catalogue fact, replacing whatever the
    outbox held, in a single transaction. Returns the rows replaced and the
    rows written.

    Each rebuild row subsumes its fact's earlier work. Its timestamp
    preserves the original recording order while the worker drains the queue.
    """
    with store.read() as connection:
        facts = connection.execute(
            "SELECT fact_id, recorded_at FROM facts ORDER BY recorded_at, fact_id"
        ).fetchall()

    def work(transaction: CompoundTransaction) -> int:
        rows = transaction.query("SELECT COUNT(*) FROM projection_outbox", ())
        transaction.execute("DELETE FROM projection_outbox", ())
        for fact_id, recorded_at in facts:
            transaction.execute(
                "INSERT INTO projection_outbox "
                "(work_id, kind, fact_id, mutation_id, created_at, attempts) "
                "VALUES (?, 'fact-rebuild', ?, NULL, ?, 0)",
                (str(uuid_factory()), fact_id, recorded_at),
            )
        return cast(int, rows[0][0])

    return transactions.execute_compound(work), len(facts)
