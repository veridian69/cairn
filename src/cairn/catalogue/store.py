"""The catalogue seam: what the rest of Cairn may ask of its store.

Nothing here names a database engine. ``sqlite_store`` is the only
implementation today; a second one will sit beside it. Callers hold a
``CatalogueStore`` and never a path or a driver connection.
"""

from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Literal, Protocol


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

    A store that cannot keep such a value in a text column binds its
    UTF-8 bytes instead. On SQLite it binds as the string it is.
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

    def commit(self) -> None: ...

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

    ``schema_version`` is SQLite's ``user_version`` or the newest
    ``schema_migrations`` version on PostgreSQL, 0 if there is none;
    ``store_marker`` is SQLite's ``application_id`` or the marker row on
    PostgreSQL, None if there is none; ``instance_id`` is
    ``catalogue_metadata``'s, None if the row is absent.
    """

    backend: Literal["sqlite", "postgres"]
    schema_version: int
    store_marker: int | None
    instance_id: str | None


class CatalogueStore(Protocol):
    dialect: Literal["sqlite", "postgres"]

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
