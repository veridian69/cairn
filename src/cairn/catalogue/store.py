"""The catalogue seam: what the rest of Cairn may ask of its store.

Callers hold a ``CatalogueStore``. The store owns connection admission and
translates driver failures into store errors.
"""

from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol

# What a verification connection gives for a fact body, a reason or another
# text kept as octets that is not valid UTF-8. Any other connection refuses
# the read.
UNDECODABLE_TEXT: Final = object()

# Strict UTF-8 as ``bytes.decode`` judges it, over two hexadecimal digits an
# octet. PostgreSQL's own ``convert_from`` would refuse U+0000, which a body
# may hold, and its error would end the verification's transaction.
UTF8_HEX: Final = (
    "^([0-7].|(c[2-9a-f]|d.)[89ab].|e0[ab].[89ab].|(e[1-9a-c]|e[ef])[89ab].[89ab]."
    "|ed[89].[89ab].|f0[9ab].([89ab].){2}|f[1-3]([89ab].){3}|f48.([89ab].){2})*$"
)


class StoreError(Exception):
    """The store could not run a statement, open or read.

    The general failure: an unreadable or damaged store, a missing
    object, a value the driver could not return. Callers that must not
    fail on a storage problem, and the verifier, catch this. Contention,
    an unknown commit and fencing are not this; they have their own types
    because callers answer them differently.
    """


class StoreConstraintViolation(StoreError):
    """A constraint the schema enforces refused the statement.

    ``name`` is the store's own description of the constraint. It is for
    diagnosis and for tests; callers branch on the exception type.
    """

    name: str


class StoreImmutableViolation(StoreConstraintViolation):
    """An append-only or identity-frozen row was about to change.

    ``code`` is the closed ``immutable_*`` code the schema raises.
    """

    code: str


class StoreUnavailable(StoreError):
    """The store could not be reached: the connection was lost, none
    could be had, or the server is shutting down.

    Never raised for a COMMIT, whose loss is ``StoreCommitUnknown``: this
    one means the transaction did not commit, so a retry after a delay is
    safe and may succeed once the server is back. A ``StoreError`` still,
    so every caller that catches the general failure catches this. The
    transports render it as they render contention, with no denial audit
    event, which could not be appended to an unreachable store.
    """


class StoreContention(Exception):
    """A busy or locked timeout around a write transaction, typed (I-49).

    Every writer takes the store's write lock under a 5,000 ms timeout. A
    contender that outlasts it, at the start of the transaction, at a
    statement, at the commit or at the rollback, surfaces as this and not
    as a driver error. No denial audit event accompanies it, because
    appending one needs the very lock that was contended; the transports
    render ``contention_failure`` directly instead.
    """


class StoreCommitUnknown(Exception):
    """The store cannot say whether a commit took effect."""


class StoreFenced(Exception):
    """This process no longer owns the store and must stop writing."""


class Utf8Text(str):
    """Caller-supplied text bound to a column that may hold U+0000.

    The store binds the value as UTF-8 bytes.
    """

    __slots__ = ()


class StoreResult(Protocol):
    """What a statement gives back. A driver cursor satisfies it."""

    @property
    def rowcount(self) -> int: ...

    @property
    def description(self) -> Sequence[Sequence[Any]] | None:
        """One entry per result column, its name first (DB-API)."""
        ...

    def fetchone(self) -> Any: ...

    def fetchall(self) -> list[Any]: ...

    def __iter__(self) -> Iterator[Any]: ...


class StoreConnection(Protocol):
    """One transaction on the store, for reading."""

    def execute(
        self, sql: str, parameters: Sequence[object] = (), /
    ) -> StoreResult: ...

    def octets(self, column: str) -> str:
        """The SQL expression for a text column's UTF-8 octets.

        The verifier reads caller text as octets, because a text column
        can hold a value the driver refuses to decode. ``column`` is a
        column reference written in the source, never caller input.
        """
        ...

    def octet_length(self, column: str) -> str:
        """The SQL expression for a text column's length in UTF-8 octets."""
        ...


class StoreWriteConnection(StoreConnection, Protocol):
    """One write transaction. The caller decides when it commits."""

    def executemany(
        self, sql: str, parameters: Sequence[Sequence[object]], /
    ) -> StoreResult: ...

    def commit(self) -> None:
        """``StoreError``, ``StoreContention`` and ``StoreFenced`` prove that
        nothing was committed; anything else raised here does not."""
        ...

    def rollback(self) -> None: ...

    def begin(self) -> None:
        """Start a further write transaction on this connection, after a
        commit or a rollback. Takes the write lock again."""
        ...

    def attempt(self) -> AbstractContextManager[None]:
        """A savepoint inside this transaction, for a statement whose
        constraint violation the caller handles and then reads on.

        A ``StoreConstraintViolation`` raised inside undoes only what ran
        inside, leaves the transaction usable and propagates. Any other
        exception propagates and leaves the transaction as it would be
        without the savepoint. Attempts do not nest: entering one inside
        another raises ``StoreError``.
        """
        ...


class StoreResolveConnection(StoreWriteConnection, Protocol):
    """The one write transaction of a commit resolution (``resolve()``).

    It holds the write lock whoever owns the store now: ``owned`` says
    whether this process still does, sampled under that lock when the
    transaction began. A resolution reads under the lock either way and
    writes only while ``owned`` holds.
    """

    @property
    def owned(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class StoreIdentity:
    """What a store says it is, read as stored and not checked: the
    verifier is what judges it.

    ``schema_version`` is the newest ``schema_migrations`` version, or 0
    before the baseline. ``store_marker`` and ``instance_id`` are the stored
    marker and the catalogue metadata's instance ID, respectively, or
    None when their row is absent.
    """

    backend: Literal["postgres"]
    schema_version: int
    store_marker: int | None
    instance_id: str | None


class CatalogueStore(Protocol):
    def describe(self) -> StoreIdentity:
        """The store's identity, in one read transaction of its own."""
        ...

    def read(self) -> AbstractContextManager[StoreConnection]:
        """One read transaction with one snapshot.

        Every statement run on the connection sees the same committed
        state, whatever is committed meanwhile. The transaction ends when
        the context exits. Callers do not issue transaction control.
        """
        ...

    def write(self) -> AbstractContextManager[StoreWriteConnection]:
        """One write transaction holding the store's write lock.

        The transaction has begun when the context is entered. The caller
        commits; anything left uncommitted when the context exits is
        rolled back. Waiting for the lock past the timeout raises
        ``StoreContention``.
        """
        ...

    def resolve(self) -> AbstractContextManager[StoreResolveConnection]:
        """One write transaction for resolving a commit whose outcome is
        unknown, and for nothing else.

        It waits for the write lock longer than a lost writer can hold
        it, so that a commit still in flight has ended, one way or the
        other, when the transaction begins; waiting past that bound raises
        ``StoreContention``. Where a store can lose its ownership, losing
        it is not refused here but reported by the connection's ``owned``,
        because what was committed is read under the lock whoever owns
        the store. Otherwise it is ``write()``.
        """
        ...
