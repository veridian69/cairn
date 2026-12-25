"""The PostgreSQL implementation of the catalogue seam (plan slice 3, PR C).

Only tests construct it in this slice: nothing in the server, the
transports or the configuration reaches it.

Every statement a caller hands in goes through the statement registry
(``pg_statements``) before anything is sent: an unregistered shape, a wrong
count of values or a value of the wrong Python type raises
``StatementRefused`` and the server receives nothing. What is sent is the
registered shape, rendered for the call's list lengths, with the registered
parameter type OIDs, every value in binary format, never untyped. The
store's own statements (the admission batch, commit, rollback, the reset on
return, the column lookup at opening and the savepoint of ``attempt()``)
are the constants listed in ``OWN_STATEMENTS`` and pass no registry. A
pooled connection is not probed on checkout: one that died while idle fails
its next caller once, at admission, and is discarded.

Every transaction, read or write, begins explicitly at its isolation level
and access mode and pins its settings with ``SET LOCAL``, then reads them
back, ``session_replication_role`` among them, which cairn_app cannot set
and which must be ``origin``. ``jit`` is turned off the same way but not
read back: it changes how long a statement takes, never its result.
A store is built for a published ownership lease (``pg_lease``), and every
transaction then proves it. A write ends
its admission with the fence: one statement locks the gate row and gives
its epoch and run identifier, and the next, run once that lock is held,
says whether the lease is held by the published lease transaction; unless
all three are as published the transaction is rolled back and
``StoreFenced`` is raised. The one exception is ``resolve()``, the write
transaction that resolves a commit whose outcome is unknown: it passes the
same fence under a longer bound and, once it holds the gate row, is
admitted whoever owns the catalogue, reporting what the fence found as its
``owned``, and its commit is refused with ``StoreFenced`` if that is false.
A read ends its admission with the gate row,
not locked, and is refused the same way on another epoch or run; it does
not ask for the lease, so a read admitted just before a takeover answers
from the committed state before it, as a request arriving a moment
earlier would have, and no read of a replaced process can lead to a
write, because the write's fence refuses. That is one batch, one round
trip. A read may be given the identifier of a
snapshot another session exported and still holds: it adopts it, first
thing after BEGIN, and sees exactly the rows that session sees, which is
how the verifier's two connections read one snapshot of table data. ``idle_in_transaction_session_timeout``
differs by kind. A write transaction holds the gate, so its bound is the
store's wait bound: a backend whose client is gone, behind a partition,
ends its transaction and frees the gate within that bound. A read
transaction holds no writer gate, but it can retain its snapshot and its
ACCESS SHARE relation locks until it ends, which is why it too has a finite
bound, the store's separate, longer read idle bound (ten minutes by
default): long enough for a caller that works through many rows between two
statements, such as an offline verification of a large catalogue, short
enough that a reader lost behind a partition does not keep its snapshot
until TCP keepalive gives up. A store built for an offline command may be
given a longer write idle bound, ``write_idle_timeout_ms``: such a command,
the scope-index rebuild for one, works through the whole catalogue between
two statements of its write transaction, and with it a lost writer holds
the gate for that long instead. Either
bound runs from the moment the backend becomes idle in the transaction, not
from the transaction's start; a caller that leaves its transaction idle for
longer loses it. The client's wait for any one round trip, read or write,
is the wait bound, and the store's connections are made with a
``connect_timeout`` from it.

``_send`` is the store's one call into libpq; it waits with psycopg's own
generator and wait function, bounded by the store's timeouts plus a margin.
Tests replace the module attribute to record what is sent; production code
reaches it only through ``_exchange``, where every transport failure closes
the connection and becomes the seam's exception.

A connection handle belongs to the thread that entered its block and is
dead once the block ends: every SQL and transaction method, and the
block's own exit, raises ``StoreError`` and sends nothing when called on
another thread or after the end.

With ``statement_log`` set to a directory, which only tests do, the store
opens ``pg-statements-<pid>.jsonl`` there when it opens and appends one JSON
line per successful wire execution of a registered statement: the shape's
segments, the text sent, the method, and the frames above the store under
``src/cairn``, innermost first, as file, line and qualified name, up to the
first frame outside it. Which of them is the producer, past the forwarders,
and the site its line belongs to are for the test tool to decide.

No exception of the seam the store raises carries the server's message,
detail, hint or context, the statement text or a value: only the SQLSTATE
(also as the ``sqlstate`` attribute), the constraint or trigger code
(``name``, ``code``) and the store's own wording. Each is raised outside
any handler of the store's, so its ``__cause__`` is None and its
``__context__`` is None unless the caller's own exception was being handled
when the call was made (inside ``attempt()`` or a caller's ``except``), when
it is that exception. This covers the exception object, its arguments and
attributes and its chain, not the locals of its traceback's frames, which
are the caller's and the store's.
"""

from __future__ import annotations

import json
import math
import os
import re
import struct
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from importlib.resources import files
from pathlib import Path
from types import FrameType
from typing import Any, Final

import psycopg
from psycopg import errors, generators, pq, waiting
from psycopg.adapt import Loader, Transformer
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout

from cairn.catalogue.pg_lease import (
    FENCE_RESULTS,
    READ_GATE,
    STORE_STATEMENTS,
    Ownership,
    PostgresLease,
    fence_statements,
    owned,
    resample_statements,
    same_gate,
    still_held,
)
from cairn.catalogue.pg_migration import (
    EXTENSION_STATE,
    Extension,
    PgLogin,
    discard_driver_traceback,
    sound_extension,
)
from cairn.catalogue.pg_statements import (
    Bound,
    ParameterType,
    StatementRegistry,
    packaged_registry,
    postgres_octet_length,
    postgres_octets,
)
from cairn.catalogue.sql_scan import to_numbered
from cairn.catalogue.store import (
    UNDECODABLE_TEXT,
    StoreCommitUnknown,
    StoreConnection,
    StoreConstraintViolation,
    StoreContention,
    StoreError,
    StoreFenced,
    StoreIdentity,
    StoreImmutableViolation,
    StoreResolveConnection,
    StoreUnavailable,
    StoreWriteConnection,
)
from cairn.runtime.logging import postgres_pool_name

# --- The store's own statements ----------------------------------------------

# Templates: pgvector's schema (design note 1, decision 5), as the server
# quotes it (quote_ident) for the path and as it prints it as an element of
# a name[] for the effective path, fills the braces, read from the
# server's EXTENSION_STATE at opening. It comes last, after Cairn's own.
SEARCH_PATH: Final = "pg_catalog, cairn, cairn_index, {}, pg_temp"
# current_schemas(true) as text: the effective path, ordered. pg_temp is
# absent because cairn_app cannot create a temporary schema.
EFFECTIVE_SCHEMAS: Final = "{{pg_catalog,cairn,cairn_index,{}}}"
# The same two for the store's own read of the server's catalogues at
# opening, which has no Cairn schema on its path.
SERVER_PATH: Final = "pg_catalog, pg_temp"
SERVER_SCHEMAS: Final = "{pg_catalog}"
CLIENT_ENCODING: Final = "UTF8"
DEFAULT_TIMEOUT_MS: Final = 5000
# The server ends a read transaction left idle this long: ten minutes.
DEFAULT_READ_IDLE_TIMEOUT_MS: Final = 600_000

_BEGIN_READ: Final = "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"
_BEGIN_WRITE: Final = "BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE"
_SET_SEARCH_PATH: Final = (
    "SET LOCAL search_path = pg_catalog, cairn, cairn_index, {}, pg_temp"
)
# For the two transactions of the store's that read the server's own
# catalogues and nothing of Cairn's: no Cairn schema is on the path, so
# nothing a tampered catalogue holds can be resolved in them.
_SET_SERVER_PATH: Final = "SET LOCAL search_path = pg_catalog, pg_temp"
_SET_SYNCHRONOUS_COMMIT: Final = "SET LOCAL synchronous_commit = on"
_SET_CLIENT_ENCODING: Final = "SET LOCAL client_encoding = 'UTF8'"
_SET_STANDARD_STRINGS: Final = "SET LOCAL standard_conforming_strings = on"
# Compiling a statement's plan at every execution costs more than it saves.
_SET_JIT: Final = "SET LOCAL jit = off"
# Templates: the store's timeouts, validated integers, fill the braces.
_SET_STATEMENT_TIMEOUT: Final = "SET LOCAL statement_timeout = {}"
_SET_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = {}"
_SET_IDLE_TIMEOUT: Final = "SET LOCAL idle_in_transaction_session_timeout = {}"
_READ_BACK: Final = (
    "SELECT pg_catalog.current_schemas(true)::pg_catalog.text, "
    "pg_catalog.current_setting('search_path'), "
    "pg_catalog.current_setting('synchronous_commit'), "
    "pg_catalog.current_setting('client_encoding'), "
    "pg_catalog.current_setting('standard_conforming_strings'), "
    "pg_catalog.current_setting('session_replication_role'), "
    "pg_catalog.current_setting('idle_in_transaction_session_timeout')"
)
# The end of an admission, from pg_lease: for a write the fence, the gate
# row locked and then the lease; for a read the gate row alone. A write
# connection's still_owned() sends the lease alone.
_FENCE, _RESAMPLE, _READ_GATE = STORE_STATEMENTS
assert _READ_GATE == READ_GATE
# read(snapshot=...): a template. The identifier fills the braces only
# after it has matched _SNAPSHOT_ID whole, which admits no quote.
_SET_SNAPSHOT: Final = "SET TRANSACTION SNAPSHOT '{}'"
_SNAPSHOT_ID: Final = re.compile(r"[0-9A-F]{1,16}-[0-9A-F]{1,16}-[0-9]{1,10}")
_COMMIT: Final = "COMMIT"
_ROLLBACK: Final = "ROLLBACK"
_RESET_ALL: Final = "RESET ALL"
# attempt(): one savepoint name, since attempts do not nest.
_SAVEPOINT: Final = "SAVEPOINT cairn_attempt"
_RELEASE: Final = "RELEASE SAVEPOINT cairn_attempt"
_ROLLBACK_TO: Final = "ROLLBACK TO SAVEPOINT cairn_attempt"
_BYTEA_COLUMNS: Final = (
    "SELECT c.oid, a.attnum, c.relname, a.attname "
    "FROM pg_catalog.pg_attribute a "
    "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'cairn' AND c.relkind = 'r' AND a.attnum > 0 "
    "AND NOT a.attisdropped AND a.atttypid = 'pg_catalog.bytea'::pg_catalog.regtype"
)
# pg_migration's, read at opening beside the column lookup, for the store's
# own role.
_EXTENSION_STATE: Final = EXTENSION_STATE % {"app": "current_user"}
# describe(): each a singleton or an aggregate, so one row of three.
_DESCRIBE: Final = (
    "SELECT (SELECT pg_catalog.max(version) FROM cairn.schema_migrations), "
    "(SELECT marker FROM cairn.store_marker), "
    "(SELECT instance_id FROM cairn.catalogue_metadata)"
)
# reachable(): outside any transaction, reading nothing and setting nothing.
_PROBE: Final = "SELECT 1"
_PROBE_FLOOR_S: Final = 0.25

# Every statement the store sends that is not a caller's registered one.
# A static test holds this to the constants the module passes to _own.
OWN_STATEMENTS: Final = (
    _BEGIN_READ,
    _BEGIN_WRITE,
    _SET_SEARCH_PATH,
    _SET_SERVER_PATH,
    _SET_SYNCHRONOUS_COMMIT,
    _SET_CLIENT_ENCODING,
    _SET_STANDARD_STRINGS,
    _SET_JIT,
    _SET_STATEMENT_TIMEOUT,
    _SET_LOCK_TIMEOUT,
    _SET_IDLE_TIMEOUT,
    _READ_BACK,
    _FENCE,
    _RESAMPLE,
    _READ_GATE,
    _SET_SNAPSHOT,
    _COMMIT,
    _ROLLBACK,
    _RESET_ALL,
    _BYTEA_COLUMNS,
    _EXTENSION_STATE,
    _SAVEPOINT,
    _RELEASE,
    _ROLLBACK_TO,
    _DESCRIBE,
    _PROBE,
)

# What the read-back must give, in its column order, and the names of
# those columns for a refusal: the effective path and the path, the store's
# own (EFFECTIVE_SCHEMAS, SEARCH_PATH) or the server path; these four; and
# the idle timeout, the store's read or write bound.
_EXPECTED_SETTINGS: Final = ("on", CLIENT_ENCODING, "on", "origin")
_SETTING_NAMES: Final = (
    "current_schemas",
    "search_path",
    "synchronous_commit",
    "client_encoding",
    "standard_conforming_strings",
    "session_replication_role",
    "idle_in_transaction_session_timeout",
)
# Results of an admission batch: BEGIN, eight SET LOCAL, the read-back.
_READ_BACK_INDEX: Final = 9
# After a resolution's fence: the statement and lock timeouts set back.
_RESET_RESULTS: Final = 2

# --- Constants of the error map ----------------------------------------------

_CONSTRAINT_STATES: Final = frozenset({"23505", "23503", "23502", "23514"})
_TRIGGER_STATE: Final = "23Q01"
_CONTENTION_STATES: Final = frozenset({"55P03", "57014"})
# The server unreachable or going away: a connection exception other than
# 08007 (transaction resolution unknown) and 08P01 (protocol violation),
# and the three shutdown states. Not 57P04: a dropped database stays gone.
_UNAVAILABLE_STATES: Final = frozenset(
    {"08000", "08001", "08003", "08004", "08006", "57P01", "57P02", "57P03"}
)
# SQLSTATE classes that, reported for a COMMIT, do not prove it was refused:
# connection exceptions, operator intervention, system and internal errors
# (the migration runner's rule too, ``pg_migration._commit_error``).
_UNCERTAIN_CLASSES: Final = frozenset({"08", "57", "58", "XX"})
_IMMUTABLE_PREFIX: Final = "immutable_"
_FROZEN_SUFFIX: Final = "_identity_frozen"
# A trigger's message is a closed code only if it reads as one.
_TRIGGER_CODE: Final = re.compile(r"[a-z][a-z0-9_]{0,62}")
_TRIGGER_UNNAMED: Final = "trigger_refusal"

_BINARY: Final = 1
_FATAL: Final = pq.ExecStatus.FATAL_ERROR
_SUCCEEDED: Final = frozenset({pq.ExecStatus.COMMAND_OK, pq.ExecStatus.TUPLES_OK})
_IDLE: Final = pq.TransactionStatus.IDLE
_IN_TRANSACTION: Final = pq.TransactionStatus.INTRANS
_OPEN_OR_FAILED: Final = frozenset(
    {pq.TransactionStatus.INTRANS, pq.TransactionStatus.INERROR}
)
_TEXT_CACHE_LIMIT: Final = 4096
_MAX_TIMEOUT_MS: Final = 2**31 - 1
# The client's bound on every wait: the longer of the server's timeouts
# plus this margin. psycopg wakes every interval to check for interrupts.
_WAIT_MARGIN_S: Final = 1.0
_WAIT_INTERVAL_S: Final = 0.1


def _libpq(
    pgconn: Any,
    text: bytes,
    values: Sequence[bytes | None] | None,
    oids: Sequence[int] | None,
    wait: float,
) -> list[Any]:
    """The store's one call into libpq. With ``oids`` None, ``text`` is the
    store's own and goes by the simple protocol, which allows a batch;
    otherwise it is one registered statement with its typed parameters, by
    the extended protocol, which allows one statement only. Every
    parameter and every result is in binary format.

    psycopg's own generator flushes and reads (draining input while it
    flushes) and its wait function waits on the socket without the
    interpreter's lock, for at most ``wait`` seconds."""
    if oids is None:
        pgconn.send_query(text)
    else:
        pgconn.send_query_params(text, values, oids, [_BINARY] * len(oids), _BINARY)
    return waiting.wait(
        generators.execute(pgconn),
        pgconn.socket,
        interval=_WAIT_INTERVAL_S,
        timeout=wait,
    )


# The test seam: a test replaces this attribute to record what is sent.
_send = _libpq


def _exchange(
    pgconn: Any,
    text: bytes,
    values: Sequence[bytes | None] | None,
    oids: Sequence[int] | None,
    wait: float,
    *,
    committing: bool = False,
) -> list[Any]:
    """Every send. A transport failure, a wait past its bound or anything
    else raised while a statement is in flight leaves the connection in a
    state nobody can know: it is closed, so the pool discards it, and the
    caller sees ``StoreUnavailable``, or ``StoreCommitUnknown`` for a
    COMMIT."""
    try:
        return _send(pgconn, text, values, oids, wait)
    except BaseException as error:
        pgconn.finish()
        if not isinstance(error, (psycopg.Error, OSError)):
            raise
        discard_driver_traceback(error)
    if committing:
        raise StoreCommitUnknown("store_commit_unknown")
    raise StoreUnavailable("store_connection_lost")


def _own(pgconn: Any, text: str, wait: float, *, committing: bool = False) -> list[Any]:
    return _exchange(pgconn, text.encode(), None, None, wait, committing=committing)


def _admission(
    begin: str,
    statement_ms: int,
    lock_ms: int,
    idle_ms: int,
    *,
    gate: str | None,
    path: str,
    snapshot: str | None = None,
) -> str:
    parts = [
        begin,
        # Before any query of the transaction, as the server requires.
        *([] if snapshot is None else [_SET_SNAPSHOT.format(snapshot)]),
        path,
        _SET_SYNCHRONOUS_COMMIT,
        _SET_CLIENT_ENCODING,
        _SET_STANDARD_STRINGS,
        _SET_JIT,
        _SET_STATEMENT_TIMEOUT.format(statement_ms),
        _SET_LOCK_TIMEOUT.format(lock_ms),
        _SET_IDLE_TIMEOUT.format(idle_ms),
        _READ_BACK,
    ]
    if gate is not None:
        # A write's fence, two statements, or a read's gate row.
        parts.append(gate)
    return "; ".join(parts)


# --- Translation -------------------------------------------------------------


def _is_immutable(message: str) -> bool:
    return message.startswith(_IMMUTABLE_PREFIX) or message.endswith(_FROZEN_SUFFIX)


def _refused(error: psycopg.Error) -> bool:
    """Whether a server error in a COMMIT's result proves that nothing was
    committed. The proof needs a connection that is still open after the
    result and no COMMIT tag before the error, which ``commit()`` checks
    first. The severity must be ERROR: the server reports one and then aborts
    the transaction, which it can do only before the commit record is
    written. After it the server may still send the ERROR, but the abort is
    then a PANIC, which closes the connection. A backend that is ended (FATAL)
    may have written the record. A constraint or trigger (class 23), a
    serialisation failure or deadlock (40) and a lock timeout (55P03) are
    raised by the checks before the record; so is a statement timeout or
    cancel (57014), which after it only ends the wait for a standby, with a
    warning. The uncertain classes prove nothing whatever their severity."""
    state = error.sqlstate
    return (
        state is not None
        and error.diag.severity_nonlocalized == "ERROR"
        and (state in _CONTENTION_STATES or state[:2] not in _UNCERTAIN_CLASSES)
    )


def translated(
    error: psycopg.Error, *, writing: bool = False, committing: bool = False
) -> Exception:
    """The seam's exception for a server error, carrying only closed text.

    ``23505``, ``23503``, ``23502`` and ``23514`` are constraint violations
    named by the constraint (a NOT NULL failure, which PostgreSQL 17 does
    not name, by ``table.column``). ``23Q01`` is the baseline's triggers:
    by its code, an ``immutable_*`` or ``*_identity_frozen`` code is an
    immutable violation and any other a constraint violation named by its
    code; a message that is not a closed code is named ``trigger_refusal``.
    In a write transaction a lock or statement timeout is contention.
    A server that is unreachable or shutting down is ``StoreUnavailable``.
    Everything else is ``StoreError``. In a COMMIT's result (``committing``)
    an error that does not prove the commit refused (``_refused``) is
    ``StoreCommitUnknown`` instead. Each carries ``sqlstate``.
    """
    state = error.sqlstate
    diag = error.diag
    result: Exception
    if committing and not _refused(error):
        result = StoreCommitUnknown("store_commit_unknown")
    elif state in _CONSTRAINT_STATES:
        name = (
            diag.constraint_name
            or ".".join(part for part in (diag.table_name, diag.column_name) if part)
            or str(state)
        )
        violation = StoreConstraintViolation(f"{state} {name}")
        violation.name = name
        result = violation
    elif state == _TRIGGER_STATE:
        primary = diag.message_primary or ""
        code = primary if _TRIGGER_CODE.fullmatch(primary) else _TRIGGER_UNNAMED
        if _is_immutable(code):
            immutable = StoreImmutableViolation(f"{state} {code}")
            immutable.code = code
            immutable.name = code
            result = immutable
        else:
            refused = StoreConstraintViolation(f"{state} {code}")
            refused.name = code
            result = refused
    elif writing and state in _CONTENTION_STATES:
        result = StoreContention(f"{state} store_contention")
    elif state in _UNAVAILABLE_STATES:
        result = StoreUnavailable(f"{state} store_statement_failed")
    else:
        result = StoreError(
            f"{state} store_statement_failed" if state else "store_statement_failed"
        )
    vars(result)["sqlstate"] = state
    return result


def _result_error(result: Any) -> psycopg.Error:
    return errors.error_from_result(result, encoding="utf-8")


def _describe(error: Exception) -> str:
    if isinstance(error, StoreConstraintViolation):
        return f"{type(error).__name__} {error.name}"
    return f"{type(error).__name__}: {error}"


# --- Values ------------------------------------------------------------------


def _wire(value: object, kind: ParameterType) -> bytes | None:
    """One checked value in binary format: text as its UTF-8 octets (the
    server verifies them and refuses U+0000), ``Utf8Text`` at a bytea
    position as its UTF-8 octets, bigint and double precision as eight
    octets in network byte order."""
    if value is None:
        return None
    if kind == "bigint":
        assert isinstance(value, int)
        return value.to_bytes(8, "big", signed=True)
    if kind == "double precision":
        assert isinstance(value, float)
        return struct.pack("!d", value)
    if isinstance(value, str):
        return value.encode("utf-8")
    assert isinstance(value, bytes)
    return value


def _wire_rows(bound: Bound) -> list[list[bytes | None]]:
    try:
        return [
            [_wire(value, kind) for value, kind in zip(row, bound.types, strict=True)]
            for row in bound.rows
        ]
    except UnicodeEncodeError:
        pass
    # Raised outside the handler: the encoding error holds the value.
    raise StoreError("a text value is not encodable as UTF-8")


class _BoolAsInt(Loader):
    """``EXISTS`` and comparisons give ``int``, matching the store result contract."""

    format = pq.Format.BINARY

    def load(self, data: Any) -> int:
        return 1 if bytes(data) != b"\x00" else 0


class _BoolTextAsInt(Loader):
    format = pq.Format.TEXT

    def load(self, data: Any) -> int:
        return 1 if bytes(data) == b"t" else 0


def _configure(raw: psycopg.Connection[Any]) -> None:
    raw.adapters.register_loader("bool", _BoolAsInt)
    raw.adapters.register_loader("bool", _BoolTextAsInt)


def _reset(raw: psycopg.Connection[Any], wait: float) -> None:
    """On return to the pool: no session setting survives a checkout."""
    if any(result.status == _FATAL for result in _own(raw.pgconn, _RESET_ALL, wait)):
        raise StoreError("the reset on return failed")


class _Result:
    """A statement's result, held in memory. Each row is loaded when it is
    fetched, where a value that does not load, or invalid UTF-8 in one of
    the ``utf8_bytes_columns``, raises ``StoreError``. Verification sees a
    marker for malformed UTF-8 so its logical checks can diagnose the row."""

    __slots__ = (
        "_decode",
        "_keep_invalid_utf8",
        "_position",
        "_raw",
        "_result",
        "_rowcount",
        "_transformer",
        "_utf8",
    )

    def __init__(
        self,
        result: Any,
        raw: psycopg.Connection[Any],
        utf8: frozenset[tuple[int, int]],
        rowcount: int | None = None,
        *,
        keep_invalid_utf8: bool = False,
    ) -> None:
        self._result = result
        self._raw = raw
        self._utf8 = utf8
        self._keep_invalid_utf8 = keep_invalid_utf8
        self._transformer: Any = None
        self._decode: list[int] = []
        self._position = 0
        if rowcount is None:
            status = result.command_status or b""
            tuples = result.command_tuples
            rowcount = -1 if status.startswith(b"SELECT") or tuples is None else tuples
        self._rowcount = rowcount

    @property
    def rowcount(self) -> int:
        return self._rowcount

    @property
    def description(self) -> Sequence[Sequence[Any]] | None:
        result = self._result
        if result is None or result.nfields == 0:
            return None
        return tuple(
            (
                (result.fname(i) or b"").decode("utf-8"),
                result.ftype(i),
                None,
                None,
                None,
                None,
                None,
            )
            for i in range(result.nfields)
        )

    def _remaining(self) -> int:
        result = self._result
        if result is None or result.nfields == 0:
            return 0
        return int(result.ntuples) - self._position

    def _loader(self) -> Any:
        transformer = self._transformer
        if transformer is None:
            result = self._result
            transformer = Transformer(self._raw)
            transformer.set_pgresult(result)
            self._decode = [
                i
                for i in range(result.nfields)
                if (result.ftable(i), result.ftablecol(i)) in self._utf8
            ]
            self._transformer = transformer
        return transformer

    def _rows(self, count: int) -> list[tuple[Any, ...]]:
        start = self._position
        rows: list[tuple[Any, ...]] | None
        try:
            rows = self._loader().load_rows(start, start + count, tuple)
            if self._decode:
                rows = [
                    _decoded(row, self._decode, self._keep_invalid_utf8) for row in rows
                ]
        except Exception:
            rows = None
        # Raised outside the handler: a decoding error holds the value.
        if rows is None:
            raise StoreError("store_value_unreadable")
        self._position = start + count
        return rows

    def fetchone(self) -> Any:
        if self._remaining() <= 0:
            return None
        return self._rows(1)[0]

    def fetchall(self) -> list[Any]:
        remaining = self._remaining()
        return self._rows(remaining) if remaining > 0 else []

    def __iter__(self) -> Iterator[Any]:
        while (row := self.fetchone()) is not None:
            yield row


def _decoded(
    row: tuple[Any, ...], decode: list[int], keep_invalid_utf8: bool
) -> tuple[Any, ...]:
    values = list(row)
    for index in decode:
        if values[index] is not None:
            octets = bytes(values[index])
            try:
                values[index] = octets.decode("utf-8")
            except UnicodeDecodeError:
                if not keep_invalid_utf8:
                    raise
                values[index] = UNDECODABLE_TEXT
    return tuple(values)


# --- Connections ---------------------------------------------------------------


# Each thread's own token, made on its first use in that thread.
_THREAD_TOKENS: Final = threading.local()


def _thread_token() -> object:
    """The calling thread's unique token: neither a thread number nor a
    ``threading`` thread object, both of which a later thread can share."""
    token = getattr(_THREAD_TOKENS, "token", None)
    if token is None:
        token = _THREAD_TOKENS.token = object()
    return token


class _Connection:
    """A handle on one pooled connection for the length of one block.

    Its SQL and transaction methods (``execute``, ``executemany``,
    ``commit``, ``rollback``, ``begin``, entering and leaving ``attempt()``)
    and the block's own exit run only on the thread that entered the block
    and only until the block ends: on any other thread they raise
    ``StoreError`` (``store_connection_wrong_thread``), after the end
    ``StoreError`` (``store_connection_finished``), and send nothing. An
    attempt whose exit was refused on another thread stays entered: the
    transaction can then only be left, by the block's end, which rolls it
    back. ``octets`` and ``octet_length`` are text helpers and touch no
    connection."""

    _writing = False
    _attempting = False
    _keep_invalid_utf8 = False

    def __init__(self, store: PostgresStore, raw: psycopg.Connection[Any]) -> None:
        self._store = store
        self._raw = raw
        # The owning thread's token, held for the handle's life so that it
        # cannot be recycled: a thread number is reused once its thread
        # ends, and so can be the dummy thread object of a thread not
        # started through ``threading``.
        self._thread = _thread_token()
        # None once the block that handed this out has ended.
        self._live: Any = raw.pgconn
        # The first failure of the transaction, named by every later refusal.
        self._failure: str | None = None
        # The client's wait for each round trip of this transaction.
        self._wait = store._wait

    def _confined(self) -> None:
        if _thread_token() is not self._thread:
            raise StoreError("store_connection_wrong_thread")

    def _allow_invalid_utf8(self) -> None:
        self._keep_invalid_utf8 = True

    @property
    def _pgconn(self) -> Any:
        """The one way to the connection, refused on another thread and
        once the block ended: the pooled connection may by then be another
        caller's."""
        self._confined()
        live = self._live
        if live is None:
            raise StoreError("store_connection_finished")
        return live

    def _failed(self, error: Exception) -> Exception:
        if self._failure is None:
            self._failure = _describe(error)
        return error

    def _require_open(self) -> None:
        """The second D13 layer: whatever a statement was, the transaction
        the store opened must still be open after it."""
        if self._pgconn.transaction_status != _IN_TRANSACTION:
            raise self._failed(StoreError("a statement ended the store's transaction"))

    def _require_usable(self) -> None:
        pgconn = self._pgconn
        if self._failure is not None:
            raise StoreError(
                f"an earlier statement failed ({self._failure}); "
                "nothing more runs in this transaction"
            )
        if pgconn.transaction_status != _IN_TRANSACTION:
            raise StoreError("no transaction is open")

    def _run(
        self, text: bytes, values: list[bytes | None], oids: tuple[int, ...]
    ) -> Any:
        lost: StoreError | None = None
        try:
            results = _exchange(self._pgconn, text, values, oids, self._wait)
        except StoreError as error:
            lost = error
        if lost is not None:
            raise self._failed(lost)
        if len(results) != 1:
            raise self._failed(StoreError("the statement gave no single result"))
        (result,) = results
        if result.status == _FATAL:
            raise self._failed(
                translated(_result_error(result), writing=self._writing)
            ) from None
        if result.status not in _SUCCEEDED:
            raise self._failed(
                StoreError("the statement gave no result the store reads")
            )
        self._require_open()
        return result

    def _logged(self, method: str, segments: tuple[str, ...], text: bytes) -> None:
        log = self._store._log
        if log is None:
            return
        written = False
        try:
            log.append(method, segments, text, sys._getframe(1))
            written = True
        except (OSError, StoreError):
            pass
        if not written:
            raise self._failed(StoreError("store_log_failed"))

    def execute(self, sql: str, parameters: Sequence[object] = (), /) -> _Result:
        self._require_usable()
        bound = self._store._registry.bind(sql, parameters)
        (values,) = _wire_rows(bound)
        segments, text = self._store._wire_text(sql)
        result = self._run(text, values, bound.type_oids)
        self._logged("execute", segments, text)
        return _Result(
            result,
            self._raw,
            self._store._utf8,
            keep_invalid_utf8=self._keep_invalid_utf8,
        )

    def octets(self, column: str) -> str:
        return postgres_octets(column)

    def octet_length(self, column: str) -> str:
        return postgres_octet_length(column)


class _WriteConnection(_Connection):
    _writing = True

    def _control(self, text: str) -> None:
        """One of the store's own statements inside the transaction; a
        failure is recorded like a caller's."""
        lost: StoreError | None = None
        try:
            results = _own(self._pgconn, text, self._wait)
        except StoreError as error:
            lost = error
        if lost is not None:
            raise self._failed(lost)
        for result in results:
            if result.status == _FATAL:
                raise self._failed(
                    translated(_result_error(result), writing=True)
                ) from None
        self._require_open()

    def _require_no_attempt(self) -> None:
        if self._attempting:
            raise StoreError("transaction control is refused inside an attempt")

    def still_owned(self) -> bool:
        """Whether the lease is still held by the published lease
        transaction, sampled now, under the gate this transaction holds.
        For a write that worked for long since its admission and must not
        commit as a former owner: the scope-index rebuild. It takes no
        lock and changes nothing; the caller rolls back on False."""
        self._require_usable()
        self._require_no_attempt()
        lost: StoreError | None = None
        try:
            results = _own(
                self._pgconn,
                resample_statements(self._store._ownership),
                self._wait,
            )
        except StoreError as error:
            lost = error
        if lost is not None:
            raise self._failed(lost)
        for result in results:
            if result.status == _FATAL:
                raise self._failed(
                    translated(_result_error(result), writing=True)
                ) from None
        self._require_open()
        return still_held(results)

    @contextmanager
    def attempt(self) -> Iterator[None]:
        """A savepoint. A constraint violation inside rolls back to it,
        clears the recorded failure, which can only have arisen inside,
        and propagates. Any other exception releases the savepoint, keeping
        what ran inside, while the transaction is still usable, and
        propagates; after a failure the transaction stays failed."""
        self._require_usable()
        if self._attempting:
            raise StoreError("attempts do not nest")
        self._control(_SAVEPOINT)
        self._attempting = True
        # Each way out checks the thread before it changes anything.
        try:
            yield
        except StoreConstraintViolation:
            self._confined()
            self._attempting = False
            self._failure = None
            self._control(_ROLLBACK_TO)
            self._control(_RELEASE)
            raise
        except BaseException:
            self._confined()
            self._attempting = False
            live = self._live
            if (
                self._failure is None
                and live is not None
                and live.transaction_status == _IN_TRANSACTION
            ):
                self._control(_RELEASE)
            raise
        else:
            self._confined()
            self._attempting = False
            self._require_usable()
            self._control(_RELEASE)

    def executemany(
        self, sql: str, parameters: Sequence[Sequence[object]], /
    ) -> _Result:
        self._require_usable()
        bound = self._store._registry.bind_many(sql, parameters)
        if bound.statement.verb == "select":
            raise StoreError("executemany runs no SELECT")
        rows = _wire_rows(bound)
        segments, text = self._store._wire_text(sql)
        total = 0
        for values in rows:
            total += self._run(text, values, bound.type_oids).command_tuples or 0
            self._logged("executemany", segments, text)
        return _Result(None, self._raw, self._store._utf8, rowcount=total)

    def commit(self) -> None:
        """``StoreError`` or ``StoreContention`` only if nothing was
        committed; ``StoreCommitUnknown`` if that is not known, and then the
        connection is closed, so the pool never lends it again."""
        self._require_usable()
        self._require_no_attempt()
        pgconn = self._pgconn
        results = _own(pgconn, _COMMIT, self._wait, committing=True)
        failure: Exception | None = None
        if pgconn.status != pq.ConnStatus.OK or not results:
            failure = StoreCommitUnknown("store_commit_unknown")
        elif results[-1].status == _FATAL and any(
            result.command_status == b"COMMIT" for result in results[:-1]
        ):
            # The server confirmed the commit and failed afterwards.
            failure = StoreCommitUnknown("store_commit_unknown")
        elif results[-1].status == _FATAL:
            # Deferred keys are checked here; the transaction is over.
            failure = translated(
                _result_error(results[-1]), writing=True, committing=True
            )
        elif results[-1].command_status == b"ROLLBACK":
            failure = StoreError("the commit did not commit")
        elif results[-1].command_status != b"COMMIT":
            failure = StoreCommitUnknown("store_commit_unknown")
        if isinstance(failure, StoreCommitUnknown):
            pgconn.finish()
        if failure is not None:
            raise failure

    def rollback(self) -> None:
        """Sends ROLLBACK if a transaction is open. On a connection the
        store has closed, after a commit whose outcome is unknown among
        others, no transaction is open: it sends nothing and cannot raise
        over that outcome."""
        pgconn = self._pgconn
        self._require_no_attempt()
        self._failure = None
        if pgconn.transaction_status not in _OPEN_OR_FAILED:
            return
        for result in _own(pgconn, _ROLLBACK, self._wait):
            if result.status == _FATAL:
                state = _result_error(result).sqlstate
                raise StoreError(f"{state} the rollback failed")

    def begin(self) -> None:
        pgconn = self._pgconn
        self._require_no_attempt()
        if pgconn.transaction_status != _IDLE:
            raise StoreError("a transaction is already open")
        self._failure = None
        self._store._admit(self, write=True)


class _ResolveConnection(_WriteConnection):
    """``resolve()``'s connection: one write transaction holding the gate,
    admitted under the resolution's bound and then bound as an ordinary
    write, with ``owned`` as the fence found it when the gate was taken.
    It reads whoever owns the catalogue. Unless ``owned`` it sends no
    statement but a registered SELECT and commits nothing: a write that is
    rolled back still leaves what a rollback does not undo, a sequence
    value an INSERT drew for one."""

    _owned = False

    def __init__(self, store: PostgresStore, raw: psycopg.Connection[Any]) -> None:
        super().__init__(store, raw)
        self._wait = store._resolve_wait

    @property
    def owned(self) -> bool:
        return self._owned

    def _require_read(self, sql: str, parameters: Sequence[object]) -> None:
        """Before anything is sent for a resolution that is not the
        owner's: the statement is registered, or the registry refuses it,
        and it is a SELECT, or ``StoreFenced``."""
        if self._owned:
            return
        if self._store._registry.bind(sql, parameters).statement.verb != "select":
            raise StoreFenced("store_fenced")

    def execute(self, sql: str, parameters: Sequence[object] = (), /) -> _Result:
        self._require_read(sql, parameters)
        return super().execute(sql, parameters)

    def executemany(
        self, sql: str, parameters: Sequence[Sequence[object]], /
    ) -> _Result:
        if not self._owned:
            # No registered batch is a read.
            raise StoreFenced("store_fenced")
        return super().executemany(sql, parameters)

    def commit(self) -> None:
        """Refused with ``StoreFenced`` unless ``owned``: a resolution of
        a process that no longer owns the catalogue may read under the
        gate and persists nothing. The block's end then rolls the
        transaction back."""
        if not self._owned:
            raise StoreFenced("store_fenced")
        super().commit()

    def begin(self) -> None:
        raise StoreError("a resolution is one transaction")


# --- The statement log -----------------------------------------------------------

_SELF: Final = os.path.abspath(__file__)
_CATALOGUE: Final = os.path.dirname(_SELF)
_CAIRN: Final = os.path.dirname(_CATALOGUE) + os.sep
_SEAM_FILE: Final = os.path.join(_CATALOGUE, "store.py")
# Guards every write to and the closing of any log's descriptor.
_LOG_LOCK: Final = threading.Lock()
_LOG_FLAGS: Final = (
    os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
)


def _frames(frame: FrameType | None) -> list[list[object]]:
    """File, line and qualified name of each frame above the store under
    ``src/cairn``, innermost first, up to the first frame outside it."""
    found: list[list[object]] = []
    while frame is not None:
        filename = frame.f_code.co_filename
        if filename not in (_SELF, _SEAM_FILE):
            if not filename.startswith(_CAIRN):
                break
            relative = "src/cairn/" + filename[len(_CAIRN) :].replace(os.sep, "/")
            found.append([relative, frame.f_lineno, frame.f_code.co_qualname])
        frame = frame.f_back
    return found


class _StatementLog:
    """This process's log file, opened once, appended to, never followed
    through a symbolic link. Appending and closing hold one lock; once
    closed, an append writes nothing and raises ``StoreError``."""

    __slots__ = ("_descriptor",)

    def __init__(self, directory: Path) -> None:
        path = Path(directory) / f"pg-statements-{os.getpid()}.jsonl"
        self._descriptor: int | None = None
        try:
            self._descriptor = os.open(path, _LOG_FLAGS, 0o600)
        except OSError:
            pass
        if self._descriptor is None:
            raise StoreError("store_open_failed: the statement log")

    def append(
        self,
        method: str,
        segments: tuple[str, ...],
        text: bytes,
        frame: FrameType | None,
    ) -> None:
        record = {
            "method": method,
            "shape": list(segments),
            "text": text.decode("utf-8"),
            "frames": _frames(frame),
        }
        line = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode()
        with _LOG_LOCK:
            descriptor = self._descriptor
            if descriptor is None:
                raise StoreError("store_log_failed")
            written = os.write(descriptor, line)
        if written != len(line):
            raise OSError("a short write to the statement log")

    def close(self) -> None:
        with _LOG_LOCK:
            descriptor, self._descriptor = self._descriptor, None
            if descriptor is not None:
                os.close(descriptor)


# --- The store -----------------------------------------------------------------


def _utf8_columns() -> frozenset[tuple[str, str]]:
    manifest = json.loads(
        files("cairn.catalogue.pg").joinpath("manifest.json").read_text("utf-8")
    )
    return frozenset(
        (entry["table"], entry["column"]) for entry in manifest["utf8_bytes_columns"]
    )


def _shown(ms: int) -> str:
    """A setting in milliseconds as ``current_setting`` shows it: in the
    largest unit it is a whole number of."""
    for unit, size in (("d", 86_400_000), ("h", 3_600_000), ("min", 60_000)):
        if ms % size == 0:
            return f"{ms // size}{unit}"
    return f"{ms // 1000}s" if ms % 1000 == 0 else f"{ms}ms"


def _timeout(value: int) -> int:
    if type(value) is not int or not 1 <= value <= _MAX_TIMEOUT_MS:
        raise ValueError("a timeout is a whole number of milliseconds")
    return value


class PostgresStore:
    """The catalogue store on PostgreSQL, connecting as ``login``, for
    the owner ``lease`` has published.

    ``lease`` is required and must be published: there is no store without
    an owner. The store keeps what the lease published and proves it in
    every admission; it never asks the lease object again, so a lease that
    has died is found by the fence, in the database, not by a flag. Stores
    of one process on one database share one lease.

    ``registry`` is the packaged one unless a test extends it through the
    tool. ``statement_timeout_ms``, ``lock_timeout_ms`` and
    ``pool_timeout`` are shortened by tests only. ``pool_timeout`` is the
    wait bound unless given: with the server gone, the pool has no
    connection to hand out and only retries in the background, so a
    caller would otherwise wait out the pool's own allowance before
    hearing ``StoreUnavailable``.

    The wait bound is the longer of the statement and lock timeouts plus
    one second. It bounds the client's wait for the server to answer any
    one round trip, read or write, and it is the server's idle bound for a
    write transaction, which holds the gate: a writer lost behind a
    partition frees it within that bound. ``read_idle_timeout_ms`` is the
    server's idle bound for a read transaction, which holds no writer gate
    and so may sit idle between two statements for much longer, but can
    retain its snapshot and its ACCESS SHARE relation locks until it ends,
    which is why that bound is finite: ten minutes by default.

    ``write_idle_timeout_ms`` replaces the wait bound as the server's idle
    bound for a write transaction, and nothing else: the client's wait for
    a round trip stays the wait bound. It is for a store that an offline
    command builds for itself, whose write transaction computes for long
    between two statements. A writer lost behind a partition then holds
    the gate for that long, so a store that serves requests leaves it
    unset. It may not be shorter than the wait bound.

    Each timeout is a whole number of milliseconds from 1 to 2**31 - 1,
    PostgreSQL's limit for these settings.

    ``statement_log`` is set
    by tests only, to a fresh directory private to the test, and the store
    owns the descriptor it opens there: it is closed if the construction
    fails after opening it, and by ``close()``.
    """

    def __init__(
        self,
        login: PgLogin,
        *,
        lease: PostgresLease,
        registry: StatementRegistry | None = None,
        statement_timeout_ms: int = DEFAULT_TIMEOUT_MS,
        lock_timeout_ms: int = DEFAULT_TIMEOUT_MS,
        read_idle_timeout_ms: int = DEFAULT_READ_IDLE_TIMEOUT_MS,
        write_idle_timeout_ms: int | None = None,
        max_connections: int = 4,
        pool_timeout: float | None = None,
        statement_log: Path | None = None,
    ) -> None:
        if not isinstance(login, PgLogin):
            raise TypeError("a PgLogin is required, not a connection string")
        if not isinstance(lease, PostgresLease):
            raise TypeError("a store is built for a PostgresLease")
        # LeaseError unless the lease is published and alive.
        self._ownership: Ownership = lease.ownership
        self._lease = lease
        self._registry = packaged_registry() if registry is None else registry
        statement_ms = _timeout(statement_timeout_ms)
        lock_ms = _timeout(lock_timeout_ms)
        read_idle_ms = _timeout(read_idle_timeout_ms)
        wait_ms = max(statement_ms, lock_ms) + round(_WAIT_MARGIN_S * 1000)
        self._wait = wait_ms / 1000
        # The server ends a write transaction left idle for the wait bound,
        # or for the longer allowance an offline command asked for, and a
        # read transaction left idle for the read idle bound.
        idle_ms = min(wait_ms, _MAX_TIMEOUT_MS)
        if write_idle_timeout_ms is not None:
            if _timeout(write_idle_timeout_ms) < wait_ms:
                raise ValueError("a write idle bound is at least the wait bound")
            idle_ms = write_idle_timeout_ms
        # libpq's connect_timeout is whole seconds, at least 2.
        self._connect_timeout = max(2, math.ceil(self._wait))
        # For the lookups at opening alone, which read the server's
        # catalogues: no gate row is read and no Cairn schema is on the
        # path, so a store can be opened on a catalogue whose gate is
        # damaged, for the verifier to report, and nothing of a catalogue
        # not yet shown to be the pinned one runs or is resolved, an
        # operator planted in it for the lookup's comparisons included.
        self._lookup_admission = _admission(
            _BEGIN_READ,
            statement_ms,
            lock_ms,
            read_idle_ms,
            gate=None,
            path=_SET_SERVER_PATH,
        ).encode()
        self._expected_lookup = (
            SERVER_SCHEMAS,
            SERVER_PATH,
            *_EXPECTED_SETTINGS,
            _shown(read_idle_ms),
        )
        self._pool_timeout = self._wait if pool_timeout is None else pool_timeout
        self._texts: dict[str, tuple[tuple[str, ...], bytes]] = {}
        self._login = login
        self._log: _StatementLog | None = None
        self._utf8: frozenset[tuple[int, int]] = frozenset()
        self._utf8, extension = self._resolve_utf8(login)
        # Every other transaction's path ends with pgvector's schema.
        path = _SET_SEARCH_PATH.format(extension.quoted)
        expected = (
            EFFECTIVE_SCHEMAS.format(extension.element),
            SEARCH_PATH.format(extension.quoted),
            *_EXPECTED_SETTINGS,
        )
        self._path = path
        self._expected_read = (*expected, _shown(read_idle_ms))
        self._expected_write = (*expected, _shown(idle_ms))
        self._read_admission = _admission(
            _BEGIN_READ, statement_ms, lock_ms, read_idle_ms, gate=_READ_GATE, path=path
        ).encode()
        self._read_bounds = (statement_ms, lock_ms, read_idle_ms)
        self._write_admission = _admission(
            _BEGIN_WRITE,
            statement_ms,
            lock_ms,
            idle_ms,
            gate=fence_statements(self._ownership),
            path=path,
        ).encode()
        # resolve(): a writer whose client was lost holds the gate until
        # the write idle bound ends its transaction, so resolution waits
        # for the gate that long plus a margin. Its lock and statement
        # timeouts are that bound, and its client waits that bound plus
        # the margin for the admission, so neither the server nor the
        # client gives up before it. Once the fence holds the gate, the
        # ordinary timeouts are set back, and the client's wait returns to
        # the ordinary one: what the resolution then does holds the gate
        # no longer than an ordinary write could. Its idle bound is a
        # write's.
        resolve_ms = min(idle_ms + round(_WAIT_MARGIN_S * 1000), _MAX_TIMEOUT_MS)
        self._resolve_wait = resolve_ms / 1000 + _WAIT_MARGIN_S
        self._resolve_admission = _admission(
            _BEGIN_WRITE,
            resolve_ms,
            resolve_ms,
            idle_ms,
            gate="; ".join(
                (
                    fence_statements(self._ownership),
                    _SET_STATEMENT_TIMEOUT.format(statement_ms),
                    _SET_LOCK_TIMEOUT.format(lock_ms),
                )
            ),
            path=path,
        ).encode()
        if statement_log is not None:
            self._log = _StatementLog(statement_log)
        try:
            # The keywords, the password among them, exist only in this call.
            self._pool: ConnectionPool[psycopg.Connection[Any]] = ConnectionPool(
                kwargs={
                    **login.keywords(),
                    "client_encoding": CLIENT_ENCODING,
                    "autocommit": True,
                    "connect_timeout": self._connect_timeout,
                },
                min_size=1,
                max_size=max_connections,
                open=True,
                configure=_configure,
                timeout=self._pool_timeout,
                num_workers=1,
                name=postgres_pool_name(),
            )
        except BaseException:
            if self._log is not None:
                self._log.close()
            raise

    def _resolve_utf8(
        self, login: PgLogin
    ) -> tuple[frozenset[tuple[int, int]], Extension]:
        """The seven ``utf8_bytes_columns`` as (table OID, column number),
        and pgvector's place (``pg_migration.EXTENSION_STATE``, its rules
        those of ``sound_extension``), once per store, on a connection of
        its own, in one transaction."""
        raw: psycopg.Connection[Any] | None = None
        state: str | None = None
        try:
            raw = psycopg.connect(
                **{
                    **login.keywords(),
                    "connect_timeout": self._connect_timeout,
                    "client_encoding": CLIENT_ENCODING,
                },
                autocommit=True,
            )
        except psycopg.Error as cause:
            state = cause.sqlstate
            discard_driver_traceback(cause)
        # Raised outside the handler: psycopg's exception and its frames
        # hold the keywords, the password among them.
        if raw is None:
            raise StoreError(
                f"store_open_failed: {state}" if state else "store_open_failed"
            )
        message: str | None = None
        try:
            _configure(raw)
            connection = _Connection(self, raw)
            self._admit(connection, write=False, lookup=True)
            results = _own(raw.pgconn, _BYTEA_COLUMNS, self._wait)
            if len(results) != 1 or results[0].status not in _SUCCEEDED:
                raise StoreError("store_open_failed: the column lookup failed")
            result = results[0]
            found = {}
            for row in range(result.ntuples):
                oid, number, table, column = (
                    result.get_value(row, i).decode() for i in range(4)
                )
                found[(table, column)] = (int(oid), int(number))
            wanted = _utf8_columns()
            if not wanted <= found.keys():
                raise StoreError("store_open_failed: a utf8 bytes column is missing")
            results = _own(raw.pgconn, _EXTENSION_STATE, self._wait)
            if len(results) != 1 or results[0].status not in _SUCCEEDED:
                raise StoreError("store_open_failed: the extension lookup failed")
            place = results[0]
            extension = sound_extension(
                [
                    tuple(
                        None if value is None else value.decode()
                        for value in (place.get_value(row, i) for i in range(8))
                    )
                    for row in range(place.ntuples)
                ]
            )
            if extension is None:
                raise StoreError("store_open_failed: the vector extension is invalid")
            return frozenset(found[name] for name in wanted), extension
        except StoreError as error:
            message = str(error)
        finally:
            raw.close()
        assert message is not None
        if not message.startswith("store_open_failed"):
            message = f"store_open_failed: {message}"
        raise StoreError(message)

    def _wire_text(self, sql: str) -> tuple[tuple[str, ...], bytes]:
        """The registered shape ``sql`` was bound to, and the text sent
        for it: that shape rendered for the call's list lengths, numbered.
        ``sql`` has been bound, so the registry finds it."""
        cache = self._texts
        try:
            return cache[sql]
        except KeyError:
            pass
        found = self._registry.lookup(sql)
        assert found is not None
        statement, lengths = found
        rendered = statement.shape.render(lengths)
        entry = (statement.shape.segments, to_numbered(rendered)[0].encode("utf-8"))
        if len(cache) >= _TEXT_CACHE_LIMIT:
            cache.clear()
        cache[sql] = entry
        return entry

    def _admit(
        self,
        connection: _Connection,
        *,
        write: bool,
        snapshot: str | None = None,
        lookup: bool = False,
    ) -> None:
        """The one admission function, for read(), write() and begin(): the
        explicit BEGIN, for a read given one the snapshot it adopts, the
        settings, their read-back and the proof of ownership: for a write
        the fence, the gate row locked and then the lease, and for a read
        the gate row as it stands. A transaction that does not prove it is
        refused with ``StoreFenced``. Whatever refuses a transaction whose
        batch ran rolls it back here: a write's holds the gate by then, and
        ``begin()`` has no block entry to roll it back. ``lookup`` is the
        store's own read of the server's catalogues at opening, which
        proves nothing and reads nothing of Cairn's.

        A resolution's connection is admitted by the fence too, under the
        resolution's bound, but once the gate row is locked it is admitted
        whoever owns the catalogue: what the fence found is its ``owned``.
        Only a gate row that could not be locked refuses it."""
        pgconn = connection._pgconn
        lost: StoreError | None = None
        resolving = isinstance(connection, _ResolveConnection)
        if lookup:
            admission = self._lookup_admission
        elif resolving:
            admission = self._resolve_admission
        elif snapshot is None:
            admission = self._write_admission if write else self._read_admission
        else:
            admission = _admission(
                _BEGIN_READ,
                *self._read_bounds,
                gate=_READ_GATE,
                path=self._path,
                snapshot=snapshot,
            ).encode()
        read_back = _READ_BACK_INDEX + (snapshot is not None)
        try:
            results = _exchange(
                pgconn,
                admission,
                None,
                None,
                connection._wait,
            )
        except StoreError as error:
            lost = error
        if lost is not None:
            raise connection._failed(lost)
        for result in results:
            if result.status == _FATAL:
                raise connection._failed(
                    translated(_result_error(result), writing=write)
                ) from None
        proof = 0 if lookup else FENCE_RESULTS if write else 1
        # A resolution's batch ends with the two timeouts set back.
        reset = _RESET_RESULTS if resolving else 0
        if len(results) != read_back + 1 + proof + reset:
            self._abandon(pgconn)
            raise connection._failed(StoreError("the admission batch was cut short"))
        back = results[read_back]
        held = tuple(
            (back.get_value(0, i) or b"").decode("utf-8") for i in range(back.nfields)
        )
        if lookup:
            wanted = self._expected_lookup
        else:
            wanted = self._expected_write if write else self._expected_read
        if back.ntuples != 1 or held != wanted:
            differing = [
                name
                for name, value, expected in zip(
                    _SETTING_NAMES, held, wanted, strict=False
                )
                if value != expected
            ]
            self._abandon(pgconn)
            raise connection._failed(
                StoreError(f"the transaction's settings differ: {', '.join(differing)}")
            )
        if lookup:
            proved = True
        elif write:
            fence = results[read_back + 1 : read_back + 1 + FENCE_RESULTS]
            proved = owned(self._ownership, fence)
            if resolving:
                assert isinstance(connection, _ResolveConnection)
                connection._owned = proved
                connection._wait = self._wait
                gate = fence[0]
                proved = gate.status == pq.ExecStatus.TUPLES_OK and gate.ntuples == 1
        else:
            proved = same_gate(self._ownership, results[-1])
        if not proved:
            connection._failure = "store_fenced"
            self._abandon(pgconn)
            raise StoreFenced("store_fenced")
        connection._require_open()

    def _abandon(self, pgconn: Any) -> None:
        """Rolls back a transaction ``_admit`` refuses. A failure to is not
        raised: the refusal is, and the connection is then closed."""
        try:
            _own(pgconn, _ROLLBACK, self._wait)
        except StoreError:
            pass

    def _checkout(self) -> psycopg.Connection[Any]:
        try:
            return self._pool.getconn(timeout=self._pool_timeout)
        except (PoolTimeout, PoolClosed, psycopg.Error) as error:
            discard_driver_traceback(error)
        raise StoreUnavailable("store_no_connection")

    def _checkin(self, raw: psycopg.Connection[Any]) -> None:
        """An uncommitted transaction is rolled back, then RESET ALL, before
        the connection goes back to the pool. A connection in any other
        state, or that cannot roll back or reset, is closed, and the pool
        replaces it."""
        try:
            status = raw.pgconn.transaction_status
            if status in _OPEN_OR_FAILED:
                if any(
                    result.status == _FATAL
                    for result in _own(raw.pgconn, _ROLLBACK, self._wait)
                ):
                    raw.close()
            elif status != _IDLE:
                raw.close()
            if not raw.closed:
                _reset(raw, self._wait)
        except (psycopg.Error, StoreError) as error:
            discard_driver_traceback(error)
            raw.close()
        finally:
            self._pool.putconn(raw)

    @property
    def login(self) -> PgLogin:
        """The login the store connects with. The verifier's engine module
        opens its own read-only connection with it, for the catalogue
        reads that are not registered shapes (``postgres_verifier``)."""
        return self._login

    def describe(self) -> StoreIdentity:
        """One read transaction, one statement of the store's own."""
        with self.read() as connection:
            assert isinstance(connection, _Connection)
            connection._require_usable()
            results = _own(connection._pgconn, _DESCRIBE, self._wait)
        if len(results) != 1 or results[0].status not in _SUCCEEDED:
            raise StoreError("store_describe_failed")
        result = results[0]
        if result.ntuples != 1 or result.nfields != 3:
            raise StoreError("store_describe_failed")
        version, marker, instance = (result.get_value(0, i) for i in range(3))
        return StoreIdentity(
            backend="postgres",
            schema_version=0 if version is None else int(version),
            store_marker=None if marker is None else int(marker),
            instance_id=None if instance is None else instance.decode("utf-8"),
        )

    def owned_now(self) -> bool:
        """Whether the lease is held, now, by the published lease
        transaction: one round trip of the store's own, a read-only
        transaction that reads the server's own views and nothing of
        Cairn's, with no Cairn schema on its search path and every
        operator named as pg_catalog's, takes no lock and is rolled
        back. For an operation that has only read, a
        verification, to learn when it ends whether it was the owner
        throughout: the lease is one transaction, so one that holds the
        lock at the end has held it all along, and nothing that needs the
        lease, a migration or another owner's publication, ran beside it.
        It does not consult the gate row, so it answers on a catalogue
        whose gate is damaged. ``StoreError`` when it cannot be asked."""
        raw = self._checkout()
        try:
            results = _own(
                raw.pgconn,
                "; ".join(
                    (
                        _BEGIN_READ,
                        _SET_SERVER_PATH,
                        _SET_JIT,
                        resample_statements(self._ownership),
                        _ROLLBACK,
                    )
                ),
                self._wait,
            )
        finally:
            self._checkin(raw)
        # BEGIN and two SET LOCAL, the two of the sample, ROLLBACK.
        if len(results) != 4 + FENCE_RESULTS or any(
            result.status == _FATAL for result in results
        ):
            raise StoreError("store_ownership_unknown")
        return still_held(results[3 : 3 + FENCE_RESULTS])

    def reachable(self, within: float) -> bool:
        """Whether the server answers one round trip on a pooled
        connection within about ``within`` seconds, for readiness. A pooled
        connection is reused; the pool opens one only when it has none.
        Nothing of Cairn's is read and no transaction is begun, so it says
        nothing of ownership, which the fence and the lease keep. Never
        raises: anything short of an answer is False."""
        deadline = time.monotonic() + within
        try:
            raw = self._pool.getconn(timeout=within)
        except (PoolTimeout, PoolClosed, psycopg.Error) as error:
            # A pool with nothing to lend for this long is not told apart
            # from a server that is gone: the pool counts the connections
            # it is still trying to replace, so its size says nothing.
            discard_driver_traceback(error)
            return False
        try:
            left = deadline - time.monotonic()
            if left < _PROBE_FLOOR_S:
                # Too little left to send anything: a round trip that then
                # timed out would cost the pool a healthy connection. No
                # answer was had, so none is claimed.
                return False
            results = _own(raw.pgconn, _PROBE, left)
        except StoreError:
            # _exchange closed it, so the pool discards it.
            return False
        finally:
            # Returned without _checkin's RESET ALL: the probe changed no
            # setting, and that round trip would stretch the bound.
            self._pool.putconn(raw)
        return len(results) == 1 and results[0].status == pq.ExecStatus.TUPLES_OK

    def read(
        self, *, snapshot: str | None = None
    ) -> AbstractContextManager[StoreConnection]:
        """A read transaction. With ``snapshot``, the identifier another
        session of this database got from ``pg_export_snapshot()`` in a
        transaction it still has open, this one adopts that snapshot and
        sees exactly the rows that one sees: the verifier's engine checks
        and its logical checks then read the same rows. A snapshot fixes
        rows, not the definition a statement runs under. The identifier is
        refused here, before anything is sent, unless it has the form the
        server gives one; a snapshot the server no longer holds fails the
        admission like any other refused statement."""
        if snapshot is not None and (
            type(snapshot) is not str or not _SNAPSHOT_ID.fullmatch(snapshot)
        ):
            raise ValueError("not a snapshot identifier")
        return _Block(self, write=False, snapshot=snapshot)

    def write(self) -> AbstractContextManager[StoreWriteConnection]:
        return _Block(self, write=True)

    def resolve(self) -> AbstractContextManager[StoreResolveConnection]:
        """A write transaction for resolving a commit whose outcome is
        unknown. It waits for the gate for the write idle bound plus a
        margin, so a writer lost behind a partition has been ended by then
        and a commit still running has finished, and it is admitted
        whoever owns the catalogue once it holds the gate: the connection's
        ``owned`` says whether this store's owner still does, and its
        commit is refused with ``StoreFenced`` if not. Once the gate is
        held, its statements are bound as an ordinary write's. Not getting
        the gate within that bound is ``StoreContention``."""
        return _Block(self, write=True, resolve=True)

    def close(self) -> None:
        """The pool, then the log; an append after this raises."""
        self._pool.close()
        if self._log is not None:
            self._log.close()


_CLAIMS = threading.Lock()


class _Block:
    """One read() or write() block, entered once, from any thread: the
    entry claims the block under a lock before it borrows a connection, so
    a second entry raises ``StoreError`` and borrows nothing, and a failed
    entry releases only the connection it borrowed itself.

    A block exited on a thread other than its owner refuses and changes
    nothing. If the owner never returns, that pool slot is not recovered
    for the life of the process, while the server ends the idle
    transaction and frees the gate within the idle bound."""

    __slots__ = (
        "_claimed",
        "_connection",
        "_raw",
        "_resolve",
        "_snapshot",
        "_store",
        "_write",
    )

    def __init__(
        self,
        store: PostgresStore,
        *,
        write: bool,
        snapshot: str | None = None,
        resolve: bool = False,
    ) -> None:
        self._store = store
        self._write = write
        self._resolve = resolve
        self._snapshot = snapshot
        self._claimed = False
        self._connection: _Connection | None = None
        self._raw: psycopg.Connection[Any] | None = None

    def __enter__(self) -> Any:
        with _CLAIMS:
            if self._claimed:
                raise StoreError("a block is entered once")
            self._claimed = True
        store = self._store
        raw = store._checkout()
        kind = (
            _ResolveConnection
            if self._resolve
            else _WriteConnection
            if self._write
            else _Connection
        )
        connection = kind(store, raw)
        try:
            store._admit(connection, write=self._write, snapshot=self._snapshot)
        except BaseException:
            connection._live = None
            store._checkin(raw)
            raise
        self._raw, self._connection = raw, connection
        return connection

    def __exit__(self, *exc: object) -> None:
        if self._connection is not None:
            self._connection._confined()
            self._end()

    def _end(self) -> None:
        connection, raw = self._connection, self._raw
        assert connection is not None and raw is not None
        self._connection = None
        connection._live = None
        self._store._checkin(raw)
