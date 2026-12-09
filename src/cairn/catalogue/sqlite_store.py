"""The SQLite implementation of the catalogue seam."""

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
from pathlib import Path
from typing import Any, Literal

from cairn.catalogue.sqlite import (
    CatalogueStorageError,
    _open_verification_connection,
    _open_write_connection,
    read_connection,
)
from cairn.catalogue.store import (
    StoreConnection,
    StoreConstraintViolation,
    StoreContention,
    StoreError,
    StoreIdentity,
    StoreImmutableViolation,
    StoreResolveConnection,
    StoreWriteConnection,
)

_BUSY_PRIMARY_CODES = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})
_IMMUTABLE_PREFIX = "immutable_"
_FROZEN_SUFFIX = "_identity_frozen"
_CONTROL_ACTIONS = frozenset({sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT})
# attempt(): one savepoint name, since attempts do not nest.
_SAVEPOINT = "SAVEPOINT cairn_attempt"
_RELEASE = "RELEASE SAVEPOINT cairn_attempt"
_ROLLBACK_TO = "ROLLBACK TO SAVEPOINT cairn_attempt"


class SqliteConstraintViolation(StoreConstraintViolation, sqlite3.IntegrityError):
    """Both the seam's exception and the driver's.

    Code written against the seam catches ``StoreConstraintViolation``.
    Code and tests written before it still catch ``sqlite3.IntegrityError``
    and read the same message.
    """


class SqliteImmutableViolation(StoreImmutableViolation, sqlite3.IntegrityError):
    pass


_GENERAL: dict[type[sqlite3.Error], type[sqlite3.Error]] = {}


def _general(kind: type[sqlite3.Error]) -> type[sqlite3.Error]:
    """The class that is both ``StoreError`` and the driver's ``kind``, so
    a handler written for either catches it."""
    found = _GENERAL.get(kind)
    if found is None:
        # Named as the driver's class, so a log that records an exception's
        # type name reads as it did before the seam.
        found = type(kind.__name__, (StoreError, kind), {})
        _GENERAL[kind] = found
    return found


def _is_immutable(message: str) -> bool:
    # The schema's triggers raise a closed code. Two families refuse a
    # change to a row that must not change: immutable_* and
    # *_identity_frozen.
    return message.startswith(_IMMUTABLE_PREFIX) or message.endswith(_FROZEN_SUFFIX)


def translated(error: sqlite3.Error, *, writing: bool = False) -> Exception:
    """The seam's exception for a driver error.

    A general or constraint failure keeps the driver's class, message and
    result code, so a handler written for either catches it. With
    ``writing``, a busy or locked timeout is ``StoreContention`` at the
    statement that met it, not only when the write context exits: a
    handler inside the transaction must not take it for a storage failure.
    """
    if isinstance(error, StoreError):
        return error
    if (
        writing
        and isinstance(error, sqlite3.OperationalError)
        and _is_contention(error)
    ):
        return StoreContention()
    message = str(error)
    result: sqlite3.Error
    if isinstance(error, sqlite3.IntegrityError):
        constraint: SqliteConstraintViolation | SqliteImmutableViolation
        if _is_immutable(message):
            constraint = SqliteImmutableViolation(message)
            constraint.code = message
        else:
            constraint = SqliteConstraintViolation(message)
        constraint.name = message
        result = constraint
    else:
        result = _general(type(error))(*error.args)
    for attribute in ("sqlite_errorcode", "sqlite_errorname"):
        if hasattr(error, attribute):
            setattr(result, attribute, getattr(error, attribute))
    return result


def begin_write(raw: sqlite3.Connection) -> None:
    """``BEGIN IMMEDIATE`` on a connection its caller opened itself, with
    the busy timeout typed as contention (I-49). Backup uses it: it holds
    the write lock over a file copy and is not converted to the store."""
    try:
        _begin_immediate(raw)
    except sqlite3.OperationalError as error:
        if _is_contention(error):
            raise StoreContention() from error
        raise


def _begin_immediate(raw: sqlite3.Connection) -> None:
    """Takes the write lock. Every write transaction the store opens
    starts here and nowhere else, which is also where a test can watch a
    writer arrive. ``write()`` maps a busy timeout raised here."""
    raw.execute("BEGIN IMMEDIATE")


def _is_contention(error: sqlite3.OperationalError) -> bool:
    # The primary result code decides: extended codes such as
    # SQLITE_BUSY_SNAPSHOT carry the primary in their low byte. Any other
    # OperationalError is not contention, and calling it retryable would
    # mislabel a defect.
    # An error raised outside a statement, at a fetch that fails to
    # decode for instance, carries no result code and is not contention.
    code = getattr(error, "sqlite_errorcode", None)
    return code is not None and code & 0xFF in _BUSY_PRIMARY_CODES


class _Guard:
    """Refuses transaction control unless the store issues it itself.

    SQLite asks the authoriser about every statement as it is prepared,
    whatever comments or case it is written in, so this does not depend on
    reading the SQL text. ``BEGIN``, ``COMMIT``, ``END`` and ``ROLLBACK`` are
    ``SQLITE_TRANSACTION``; ``SAVEPOINT``, ``RELEASE`` and ``ROLLBACK TO`` are
    ``SQLITE_SAVEPOINT``.
    """

    __slots__ = ("_permitted", "_raw")

    def __init__(self, raw: sqlite3.Connection) -> None:
        self._permitted = False
        self._raw = raw

    def __call__(
        self,
        action: int,
        _first: str | None,
        _second: str | None,
        _database: str | None,
        _trigger: str | None,
    ) -> int:
        if action in _CONTROL_ACTIONS and not self._permitted:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    @contextmanager
    def store_control(self) -> Iterator[None]:
        self._permitted = True
        try:
            yield
        finally:
            self._permitted = False
            # SQLite consults the authoriser when it prepares a statement,
            # and the driver caches prepared statements by their text. A
            # BEGIN prepared here, while permitted, would otherwise be reused
            # for a caller's identical text without being asked about again.
            # Installing the authoriser again expires every prepared
            # statement, so the next one is authorised afresh.
            self._raw.set_authorizer(self)


def _guarded(raw: sqlite3.Connection) -> _Guard:
    guard = _Guard(raw)
    raw.set_authorizer(guard)
    return guard


class _Result:
    """A cursor whose late failures are the seam's too. SQLite steps a
    statement as rows are fetched, so a damaged page or an undecodable
    text value surfaces at the fetch and not at ``execute``."""

    __slots__ = ("_cursor", "_writing")

    def __init__(self, cursor: sqlite3.Cursor, writing: bool) -> None:
        self._cursor = cursor
        self._writing = writing

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def description(self) -> Sequence[Sequence[Any]] | None:
        return self._cursor.description

    def fetchone(self) -> Any:
        try:
            return self._cursor.fetchone()
        except sqlite3.Error as error:
            raise translated(error, writing=self._writing) from error

    def fetchall(self) -> list[Any]:
        try:
            return self._cursor.fetchall()
        except sqlite3.Error as error:
            raise translated(error, writing=self._writing) from error

    def __iter__(self) -> Iterator[Any]:
        try:
            yield from self._cursor
        except sqlite3.Error as error:
            raise translated(error, writing=self._writing) from error


class _Connection:
    _writing = False

    def __init__(
        self,
        raw: sqlite3.Connection,
        *,
        guard: _Guard | None = None,
    ) -> None:
        self._raw = raw
        # The authoriser the store installed; None on a connection a caller
        # opened itself and handed in through ``as_connection``.
        self._guard = guard

    def execute(self, sql: str, parameters: Sequence[object] = (), /) -> _Result:
        try:
            result = _Result(self._raw.execute(sql, parameters), self._writing)
        except sqlite3.Error as error:
            raise translated(error, writing=self._writing) from error
        self._require_open_transaction()
        return result

    def _require_open_transaction(self) -> None:
        """The definitive check behind the authoriser, which guards against
        mistakes rather than adversaries: whatever the statement was, the
        transaction the store opened must still be open after it. A read
        that lost it lost its one snapshot; a write that lost it has
        committed or discarded work outside the caller's commit."""
        if self._guard is not None and not self._raw.in_transaction:
            raise StoreError("a statement ended the store's transaction")

    def octets(self, column: str) -> str:
        return f"CAST({column} AS BLOB)"

    def octet_length(self, column: str) -> str:
        return f"length(CAST({column} AS BLOB))"


class _WriteConnection(_Connection):
    _writing = True

    def __init__(self, raw: sqlite3.Connection, guard: _Guard) -> None:
        super().__init__(raw, guard=guard)
        self._control = guard
        self._attempting = False

    def _savepoint(self, text: str) -> None:
        # The authoriser permits savepoint control only while the store
        # issues its own, as for BEGIN and COMMIT; a caller's SAVEPOINT
        # stays refused.
        try:
            with self._control.store_control():
                self._raw.execute(text)
        except sqlite3.Error as error:
            raise translated(error, writing=True) from error
        self._require_open_transaction()

    @contextmanager
    def attempt(self) -> Iterator[None]:
        if self._attempting:
            raise StoreError("attempts do not nest")
        self._require_open_transaction()
        self._savepoint(_SAVEPOINT)
        self._attempting = True
        try:
            yield
        except StoreConstraintViolation:
            self._attempting = False
            self._savepoint(_ROLLBACK_TO)
            self._savepoint(_RELEASE)
            raise
        except BaseException:
            # Anything else keeps what ran inside, as it would be without
            # the savepoint, which must not outlive the attempt.
            self._attempting = False
            if self._raw.in_transaction:
                self._savepoint(_RELEASE)
            raise
        else:
            self._attempting = False
            self._savepoint(_RELEASE)
        finally:
            self._attempting = False

    def _require_no_attempt(self) -> None:
        if self._attempting:
            raise StoreError("transaction control is refused inside an attempt")

    def execute(self, sql: str, parameters: Sequence[object] = (), /) -> _Result:
        # After a rollback the caller must begin again; a statement run
        # outside the transaction would autocommit on its own.
        self._require_open_transaction()
        return super().execute(sql, parameters)

    def executemany(
        self, sql: str, parameters: Sequence[Sequence[object]], /
    ) -> _Result:
        self._require_open_transaction()
        try:
            result = _Result(self._raw.executemany(sql, parameters), True)
        except sqlite3.Error as error:
            raise translated(error, writing=True) from error
        self._require_open_transaction()
        return result

    def commit(self) -> None:
        self._require_no_attempt()
        try:
            with self._control.store_control():
                self._raw.commit()
        except sqlite3.Error as error:
            # Deferred foreign keys are checked at commit.
            raise translated(error, writing=True) from error

    def rollback(self) -> None:
        self._require_no_attempt()
        try:
            with self._control.store_control():
                self._raw.rollback()
        except sqlite3.Error as error:
            raise translated(error, writing=True) from error

    def begin(self) -> None:
        self._require_no_attempt()
        try:
            with self._control.store_control():
                _begin_immediate(self._raw)
        except sqlite3.Error as error:
            raise translated(error, writing=True) from error


class _ResolveConnection(_WriteConnection):
    """``resolve()``'s connection. A SQLite catalogue's owner is the
    process holding the data directory lease, for the process's life, so
    ownership always holds. A resolution is one transaction."""

    owned = True

    def begin(self) -> None:
        raise StoreError("a resolution is one transaction")


class SqliteStore:
    dialect: Literal["sqlite", "postgres"] = "sqlite"

    def __init__(
        self, data_path: Path, *, verification_temp_store_memory: bool = False
    ) -> None:
        self._data_path = data_path
        self.verification_temp_store_memory = verification_temp_store_memory

    @property
    def data_path(self) -> Path:
        """The data directory, for the modules that still read SQLite
        files themselves: the Attic, backup and restore."""
        return self._data_path

    def describe(self) -> StoreIdentity:
        """Read on a connection that does not insist on the identity it
        reports, as the verifier's does."""
        try:
            with _open_verification_connection(self._data_path) as raw:
                raw.execute("BEGIN")
                try:
                    (marker,) = raw.execute("PRAGMA application_id").fetchone()
                    (version,) = raw.execute("PRAGMA user_version").fetchone()
                    rows = raw.execute(
                        "SELECT instance_id FROM catalogue_metadata"
                    ).fetchall()
                finally:
                    raw.rollback()
        except sqlite3.Error as error:
            raise translated(error) from error
        except CatalogueStorageError as error:
            raise StoreError(f"store_open_failed: {error}") from error
        if len(rows) > 1 or any(type(row[0]) is not str for row in rows):
            raise StoreError("catalogue_metadata is not one row of text")
        return StoreIdentity(
            backend="sqlite",
            schema_version=version,
            store_marker=marker,
            instance_id=rows[0][0] if rows else None,
        )

    @contextmanager
    def read(self) -> Iterator[StoreConnection]:
        with ExitStack() as stack:
            try:
                raw = stack.enter_context(read_connection(self._data_path))
                guard = _guarded(raw)
                # Deferred: SQLite takes the snapshot at the first read, and
                # every later statement in the transaction sees it.
                with guard.store_control():
                    raw.execute("BEGIN")
            except sqlite3.Error as error:
                raise translated(error) from error
            try:
                yield _Connection(raw, guard=guard)
            finally:
                if raw.in_transaction:
                    with guard.store_control():
                        raw.rollback()

    def write(self) -> AbstractContextManager[StoreWriteConnection]:
        return self._write(_WriteConnection)

    @contextmanager
    def resolve(self) -> Iterator[StoreResolveConnection]:
        """``write()``, the busy timeout being the bound, since a writer
        that lost its connection has lost its lock with it, but with the
        seam's exceptions only: a failure to open the catalogue, and a
        driver error of the transaction's own end, are ``StoreError``,
        contention ``StoreContention``. A seam exception the caller
        raises inside passes as it is; a ``CatalogueStorageError`` or a
        raw driver error raised inside is converted the same way."""
        try:
            with self._write(_ResolveConnection) as connection:
                yield connection
        except CatalogueStorageError as error:
            raise StoreError(f"store_open_failed: {error.code}") from error
        except sqlite3.Error as error:
            if isinstance(error, StoreError):
                raise
            raise translated(error, writing=True) from error

    @contextmanager
    def _write[C: _WriteConnection](self, kind: type[C]) -> Iterator[C]:
        with _open_write_connection(self._data_path, create=False) as raw:
            guard = _guarded(raw)
            try:
                try:
                    with guard.store_control():
                        _begin_immediate(raw)
                except sqlite3.Error as error:
                    raise translated(error, writing=True) from error
                try:
                    yield kind(raw, guard)
                finally:
                    if raw.in_transaction:
                        with guard.store_control():
                            raw.rollback()
            except sqlite3.OperationalError as error:
                # Contention normally lands at the BEGIN, but a statement,
                # the commit or the rollback can time out as well, and
                # I-49's promise is about the busy timeout, not about one
                # statement.
                if _is_contention(error):
                    raise StoreContention() from error
                raise


def as_connection(value: StoreConnection | sqlite3.Connection) -> StoreConnection:
    """The seam's connection for one named either way.

    The verifier's checks are also run on a connection a caller opened
    itself, as the offline tools and the tamper tests do. Wrapping it gives
    those checks the seam's exceptions.
    """
    return _Connection(value) if isinstance(value, sqlite3.Connection) else value
