"""Ownership of a PostgreSQL catalogue (plan slice 4, PR A).

One Cairn process owns a database at a time: the server, or an offline
command that changes or judges the catalogue. Ownership has two parts.

The lease is a transaction-scoped advisory lock, taken on a connection of
its own and held by leaving that transaction open for the whole tenure.
PostgreSQL releases it the moment that backend's transaction ends, however
it ends, so no stale lease survives its holder. The session switches off
the two server timeouts that would end an idle transaction, whatever the
role's or the database's defaults, and reads them back. The transaction is
read only, runs nothing of the catalogue's and holds no snapshot: every
statement of the lease goes by the simple protocol, after which an idle
READ COMMITTED transaction retains none, so a long tenure does not hold
back vacuum.

Publication writes the owner into the one row of ``cairn.instance_gate``:
under that row's lock, and only if ``pg_locks`` shows the lease held by
this lease's backend, it raises the epoch by one and records the run
identifier. Both sessions require UTF8 as the server's and the client's
encoding before the gate changes: the lease refuses otherwise, and the
publication's update is conditional on it. The row's lock is the store's write gate, so publication waits
for a write in flight, the previous owner's included, and every write
admitted after it reads the new epoch.

``fence_statements`` is what a store's write admission ends with: two
statements, in this order. The first locks the gate row and returns its
epoch and run identifier. The second, which the server runs only once the
first has the lock, asks ``pg_locks`` whether the lease is held by the
published lease transaction. The order matters: one statement doing both
samples the lease before it waits for the row, and a writer that queued
for the gate while its lease died would be admitted (demonstrated on the
pinned server). A store compares the three answers with ``Ownership``;
nothing cached takes part.

The lease transaction is identified by more than its backend identifier,
which the system reuses: by the virtual transaction that holds the lock
and by the backend's start time as well. A session of another role shows
no start time to ``cairn_app`` and so never matches.

Ownership is lost, for the fence, when the lock leaves ``pg_locks``. A
backend that has been signalled and has not yet released its lock still
owns: no other session can take the lease before that release, and a
replacement's publication then queues behind any write the old owner had
admitted.

Whatever escapes ``acquire()``, ``publish()`` or ``check()``, an interrupt
included, ends the lease first: its connection is closed, so the lock is
released, and the object is dead. Each marks the object dead before its
round trip and alive again only once the answer is in, so a second interrupt
that stops that ending leaves no object that claims a lease: the connection
is then closed by ``release()``.

``check()`` is a probe on the lease connection for a heartbeat: it lets a
process that has lost its lease stop promptly. No write depends on it.

No exception raised here carries the server's message, a statement or the
login; psycopg's exception is never chained, because its frames hold the
connection keywords, the password among them.
"""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

import psycopg
from psycopg import generators, pq, waiting

from cairn.catalogue.pg_migration import LEASE_KEY, PgLogin, discard_driver_traceback
from cairn.runtime.lease import LeaseError

DEFAULT_WAIT_MS: Final = 5000
# Publication waits for the gate behind a write in flight; a writer lost
# behind a partition holds it for a store's write idle bound, six seconds
# by default.
DEFAULT_PUBLISH_WAIT_MS: Final = 15_000
_MAX_TIMEOUT_MS: Final = 2**31 - 1
_WAIT_MARGIN_S: Final = 1.0
_WAIT_INTERVAL_S: Final = 0.1
_UUID: Final = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)

_VXID: Final = re.compile(r"[0-9]{1,10}/[0-9]{1,10}")
_STARTED: Final = re.compile(r"[0-9]{20}")

# Templates. Every brace is filled with an integer this module validated,
# or with text that matched one of the patterns above whole, none of which
# admits a quote.
#
# Every comparison names its operator, OPERATOR(pg_catalog.=), and types
# its literal. A store sends the fence under a search path that holds
# Cairn's schemas, and an operator planted there for the very types of a
# comparison, cairn.=(oid, integer) for one, would otherwise be chosen
# over pg_catalog's, which needs a cast: a catalogue someone tampered with
# could then run its own code in the check and answer for it
# (demonstrated by the security review).
_EQ: Final = "OPERATOR(pg_catalog.=)"
# A backend's start time as twenty digits, UTC. pg_stat_get_activity is
# what the pg_stat_activity view reads, asked for one backend: the view
# itself joins every backend with its role and database, at several times
# the cost, on every write. It shows a role no start time of another
# role's backend, and a transaction keeps the copy it first read.
_START: Final = (
    "(SELECT pg_catalog.to_char(a.backend_start AT TIME ZONE 'UTC'::pg_catalog.text, "
    "'YYYYMMDDHH24MISSUS'::pg_catalog.text) "
    "FROM pg_catalog.pg_stat_get_activity({backend}) a)"
)
_LEASE_LOCK: Final = (
    "FROM pg_catalog.pg_locks l "
    f"WHERE l.locktype {_EQ} 'advisory'::pg_catalog.text "
    f"AND l.database {_EQ} (SELECT d.oid FROM pg_catalog.pg_database d "
    f"WHERE d.datname {_EQ} pg_catalog.current_database()) "
    f"AND l.classid {_EQ} {{key1}}::pg_catalog.oid "
    f"AND l.objid {_EQ} {{key2}}::pg_catalog.oid "
    f"AND l.objsubid {_EQ} 2::pg_catalog.int2 "
    f"AND l.mode {_EQ} 'ExclusiveLock'::pg_catalog.text AND l.granted"
)
_HELD: Final = (
    "EXISTS (SELECT 1 "
    + _LEASE_LOCK
    + f" AND l.pid {_EQ} {{pid}}::pg_catalog.int4 "
    + f"AND l.virtualtransaction {_EQ} '{{vxid}}'::pg_catalog.text AND "
    + _START.replace("{backend}", "{pid}::pg_catalog.int4")
    + f" {_EQ} '{{started}}'::pg_catalog.text)"
)
_GATE: Final = "SELECT epoch, run_id FROM cairn.instance_gate FOR UPDATE"
# The gate first, then the lease: see the module docstring.
_FENCE: Final = _GATE + "; SELECT " + _HELD
# The lease alone, for a transaction that already holds the gate and has
# passed the fence. A transaction keeps the copy of the backends' status
# it first read, the start time included, so that copy is dropped first.
_RESAMPLE: Final = "SELECT pg_catalog.pg_stat_clear_snapshot(); SELECT " + _HELD
# What a read admission ends with: the gate row, not locked.
READ_GATE: Final = "SELECT epoch, run_id FROM cairn.instance_gate"
# The templates a store sends, for its list of its own statements.
STORE_STATEMENTS: Final = (_FENCE, _RESAMPLE, READ_GATE)
_TAKE: Final = (
    "SET search_path = pg_catalog, pg_temp; "
    "SET idle_in_transaction_session_timeout = 0; "
    "SET transaction_timeout = 0; "
    "SET statement_timeout = {wait}; "
    "SET lock_timeout = {wait}; "
    # So that the server notices a lease holder that vanished, a crashed
    # host or a partition, in about a minute and not in the two hours of
    # the system's default: nobody can take over while its backend lives.
    "SET tcp_keepalives_idle = 30; "
    "SET tcp_keepalives_interval = 10; "
    "SET tcp_keepalives_count = 3; "
    "BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY; "
    "SET LOCAL jit = off; "
    "SELECT pg_catalog.pg_try_advisory_xact_lock({key1}, {key2}), "
    "pg_catalog.pg_backend_pid(), "
    "pg_catalog.current_setting('idle_in_transaction_session_timeout'), "
    "pg_catalog.current_setting('transaction_timeout'), "
    "pg_catalog.current_setting('client_encoding'), "
    "pg_catalog.current_setting('server_encoding'), "
    "session_user::pg_catalog.text, current_user::pg_catalog.text; "
    "SELECT l.virtualtransaction, "
    + _START.replace("{backend}", "pg_catalog.pg_backend_pid()")
    + " "
    + _LEASE_LOCK
    + f" AND l.pid {_EQ} pg_catalog.pg_backend_pid()"
)
_PUBLISH: Final = (
    "BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE; "
    "SET LOCAL search_path = pg_catalog, pg_temp; "
    "SET LOCAL synchronous_commit = on; "
    "SET LOCAL jit = off; "
    "SET LOCAL statement_timeout = {wait}; "
    "SET LOCAL lock_timeout = {wait}; "
    # The gate first, then the lease, as in the fence.
    "SELECT singleton FROM cairn.instance_gate FOR UPDATE; "
    "UPDATE cairn.instance_gate SET epoch = epoch OPERATOR(pg_catalog.+) "
    "1::pg_catalog.int8, run_id = '{run_id}'::pg_catalog.text "
    "WHERE " + _HELD + " "
    # With the triggers off the gate's own rule would not run: the role a
    # store and the runner refuse too. cairn_app cannot set it; a role or
    # database default can.
    f"AND pg_catalog.current_setting('session_replication_role') {_EQ} "
    "'origin'::pg_catalog.text "
    f"AND pg_catalog.current_setting('server_encoding') {_EQ} "
    "'UTF8'::pg_catalog.text "
    f"AND pg_catalog.current_setting('client_encoding') {_EQ} "
    "'UTF8'::pg_catalog.text "
    "RETURNING epoch; "
    "COMMIT"
)
_PROBE: Final = "SELECT 1"
# Results of _TAKE: eight SET, BEGIN, SET LOCAL, the two SELECT. Of _PUBLISH:
# BEGIN, five SET LOCAL, the gate, the UPDATE, COMMIT.
_TAKE_RESULTS: Final = 12
_PUBLISH_RESULTS: Final = 9
_PUBLISH_UPDATE: Final = 7
# In a fence's results: the gate row, then the lease.
FENCE_RESULTS: Final = 2

# Every statement the lease sends. A static test holds this to the
# constants the module passes to _ask.
OWN_STATEMENTS: Final = (_TAKE, _PUBLISH, _PROBE, _RESAMPLE)

_IN_TRANSACTION: Final = pq.TransactionStatus.INTRANS
_TUPLES: Final = pq.ExecStatus.TUPLES_OK
_COMMAND: Final = pq.ExecStatus.COMMAND_OK

type LeaseHolder = tuple[int, str, str]


@dataclass(frozen=True, slots=True)
class Ownership:
    """What a lease published: the lease transaction (its backend, the
    virtual transaction that holds the lock and the backend's start time),
    the gate's epoch from that publication on, and the run identifier
    written beside it."""

    pid: int
    vxid: str
    started: str
    epoch: int
    run_id: str


def _integer(value: int, limit: int) -> int:
    if type(value) is not int or not 0 < value <= limit:
        raise ValueError("not a positive integer in range")
    return value


def _held(pid: int, vxid: str, started: str) -> dict[str, object]:
    if type(vxid) is not str or not _VXID.fullmatch(vxid):
        raise ValueError("not a virtual transaction identifier")
    if type(started) is not str or not _STARTED.fullmatch(started):
        raise ValueError("not a backend start time")
    return {
        "key1": LEASE_KEY[0],
        "key2": LEASE_KEY[1],
        "pid": _integer(pid, _MAX_TIMEOUT_MS),
        "vxid": vxid,
        "started": started,
    }


def fence_statements(ownership: Ownership) -> str:
    """The end of a write admission, for ``ownership``: two statements for
    one batch, ``FENCE_RESULTS`` results. The first locks the gate row and
    gives its epoch and run identifier; the second says whether the lease
    is held by the published lease transaction, read once the first has
    the lock."""
    return _FENCE.format(**_held(ownership.pid, ownership.vxid, ownership.started))


def resample_statements(ownership: Ownership) -> str:
    """Two statements for a write transaction that holds the gate: the
    activity snapshot dropped, then whether the lease is still held by the
    published lease transaction. ``FENCE_RESULTS`` results."""
    return _RESAMPLE.format(**_held(ownership.pid, ownership.vxid, ownership.started))


def require_holder(connection: psycopg.Connection[Any], holder: LeaseHolder) -> None:
    """Resample the exact holder from the same role's writing transaction."""
    raw = connection.pgconn
    if raw.transaction_status != _IN_TRANSACTION:
        raise LeaseError("data_unavailable")
    results = _ask(
        raw,
        _RESAMPLE.format(**_held(*holder)),
        DEFAULT_WAIT_MS / 1000 + _WAIT_MARGIN_S,
    )
    if results is None or not still_held(results):
        raise LeaseError("data_unavailable")


def still_held(results: list[Any]) -> bool:
    """Whether ``resample_statements``' results show the lease held."""
    if len(results) != FENCE_RESULTS:
        return False
    cleared, lease = results
    return (
        cleared.status == _TUPLES
        and lease.status == _TUPLES
        and lease.ntuples == 1
        and _text(lease, 0) == "t"
    )


def same_gate(ownership: Ownership, gate: Any) -> bool:
    """Whether a gate row's result, locked or not, shows the published
    epoch and run identifier: exactly one row, both equal."""
    return (
        gate.status == _TUPLES
        and gate.ntuples == 1
        and _text(gate, 0) == str(ownership.epoch)
        and _text(gate, 1) == ownership.run_id
    )


def owned(ownership: Ownership, results: list[Any]) -> bool:
    """Whether a fence's two results show ``ownership``: exactly one gate
    row, with the published epoch and run identifier, and the lease held."""
    if len(results) != FENCE_RESULTS:
        return False
    gate, lease = results
    return (
        same_gate(ownership, gate)
        and lease.status == _TUPLES
        and lease.ntuples == 1
        and _text(lease, 0) == "t"
    )


def _ask(pgconn: Any, text: str, wait: float) -> list[Any] | None:
    """One round trip by the simple protocol, bounded by ``wait`` seconds.
    None when the connection failed or the wait ran out: the connection is
    then finished, since nobody can know its state."""
    try:
        pgconn.send_query(text.encode())
        results: list[Any] = waiting.wait(
            generators.execute(pgconn),
            pgconn.socket,
            interval=_WAIT_INTERVAL_S,
            timeout=wait,
        )
        return results
    except BaseException as error:
        pgconn.finish()
        if not isinstance(error, (psycopg.Error, OSError)):
            raise
        discard_driver_traceback(error)
    return None


def _text(result: Any, column: int) -> str:
    value = result.get_value(0, column)
    return "" if value is None else value.decode("utf-8")


class PostgresLease:
    """The ownership lease of one database, for one run.

    ``acquire()`` takes it or raises ``LeaseError("already_locked")``,
    after refusing, as ``LeaseError("data_unavailable")`` with a closed
    ``detail``, a session that is not ``role`` as both ``session_user`` and
    ``current_user`` (``store_role_mismatch``) and a server or client
    encoding other than UTF8 (``server_encoding_not_utf8``,
    ``client_encoding_not_utf8``);
    ``publish()`` makes this run the owner and gives ``ownership``;
    ``check()`` probes it; ``release()`` gives it up. A lease that failed
    a check, a publication or a release is dead: it is never reopened, and
    a new owner needs a new lease and a new run identifier. Any failure
    other than the lease being held is ``LeaseError("data_unavailable")``,
    unless ``propagate_connect_error`` is set: a failed connection then
    raises the driver's own error, for a caller that scrubs it itself.

    ``wait_ms`` bounds each round trip of the lease connection, on the
    server and on the client. ``publish_wait_ms`` bounds publication's
    wait for the gate. Methods may be called from any thread; they are
    serialised.
    """

    def __init__(
        self,
        login: PgLogin,
        *,
        run_id: UUID,
        role: str | None = None,
        wait_ms: int = DEFAULT_WAIT_MS,
        publish_wait_ms: int = DEFAULT_PUBLISH_WAIT_MS,
        propagate_connect_error: bool = False,
    ) -> None:
        if not isinstance(login, PgLogin):
            raise TypeError("a PgLogin is required, not a connection string")
        # The role the lease session must be, as session_user and
        # current_user: the manifest's application role for a server
        # (runtime.ownership passes it), the login's own user otherwise.
        self._role = login.user if role is None else role
        if not isinstance(self._role, str) or not self._role:
            raise TypeError("a role is a non-empty str")
        if not isinstance(run_id, UUID):
            raise TypeError("a run identifier is a UUID")
        self._login = login
        self._run_id = str(run_id)
        if not _UUID.fullmatch(self._run_id):
            raise ValueError("not a canonical run identifier")
        self._wait_ms = _integer(wait_ms, _MAX_TIMEOUT_MS)
        self._publish_wait_ms = _integer(publish_wait_ms, _MAX_TIMEOUT_MS)
        self._propagate_connect_error = propagate_connect_error
        self._raw: psycopg.Connection[Any] | None = None
        self._holder: LeaseHolder | None = None
        self._ownership: Ownership | None = None
        self._dead = False
        self._lock = threading.Lock()

    # --- Connections ---------------------------------------------------------

    def _connect(self, wait_ms: int) -> psycopg.Connection[Any] | None:
        try:
            return psycopg.connect(
                **{
                    **self._login.keywords(),
                    # libpq's connect_timeout is whole seconds, at least 2.
                    "connect_timeout": max(2, math.ceil(wait_ms / 1000)),
                    # The client's side of the keepalive the session sets.
                    "keepalives": 1,
                    "keepalives_idle": 30,
                    "keepalives_interval": 10,
                    "keepalives_count": 3,
                    # In the mapping, so that a login carrying its own
                    # (the store's does) is overridden, not doubled.
                    "client_encoding": "UTF8",
                },
                autocommit=True,
            )
        except psycopg.Error as error:
            # Restore scrubs the driver traceback at its outer boundary.
            if self._propagate_connect_error:
                raise
            discard_driver_traceback(error)
        return None

    def _end(self) -> None:
        """The lease connection is closed and the lease is dead. The
        connection is forgotten only once its close has returned, so that
        release() can be called again after an interrupt at any point:
        closing a closed connection does nothing."""
        self._dead = True
        self._ownership = None
        if self._raw is not None:
            try:
                self._raw.close()
            except psycopg.Error as error:
                discard_driver_traceback(error)
            self._raw = None

    # --- The lease -------------------------------------------------------------

    @contextmanager
    def _guarded(self) -> Iterator[None]:
        """The lock, and the rule for whatever escapes while it is held
        that is not this module's own refusal: an interrupt, say, between
        a statement and the reading of its answer, or between an answer
        and the state that records it. Nobody then knows what the lease
        holds, so it is ended and holds nothing."""
        with self._lock:
            try:
                yield
            except LeaseError:
                raise
            except BaseException:
                self._end()
                raise

    def acquire(self) -> None:
        with self._guarded():
            if self._dead:
                raise LeaseError("data_unavailable")
            if self._raw is not None:
                return
            self._dead = True
            refusal = self._take()
            if refusal is not None:
                self._end()
                raise LeaseError(refusal[0], detail=refusal[1])
            self._dead = False

    def _take(self) -> tuple[str, str | None] | None:
        """None once the lease is taken; otherwise the refusal's code and
        its closed detail, if it has one."""
        raw = self._raw = self._connect(self._wait_ms)
        if raw is None:
            return "data_unavailable", None
        results = _ask(
            raw.pgconn,
            _TAKE.format(wait=self._wait_ms, key1=LEASE_KEY[0], key2=LEASE_KEY[1]),
            self._wait_ms / 1000 + _WAIT_MARGIN_S,
        )
        if (
            results is None
            or len(results) != _TAKE_RESULTS
            or any(result.status != _COMMAND for result in results[:-2])
            or any(result.status != _TUPLES for result in results[-2:])
            or results[-2].ntuples != 1
        ):
            return "data_unavailable", None
        answer, holder = results[-2:]
        # The order an operator sees (plan slice 4, PR D, G6): the
        # session's identity, the encodings, then the lease itself. The
        # key may have been taken by this very statement; it is let go
        # with the connection.
        if (_text(answer, 6), _text(answer, 7)) != (self._role, self._role):
            return "data_unavailable", "store_role_mismatch"
        # A SQL_ASCII database answers in bytes that are not "UTF8" either.
        if _text(answer, 5) != "UTF8":
            return "data_unavailable", "server_encoding_not_utf8"
        if _text(answer, 4) != "UTF8":
            return "data_unavailable", "client_encoding_not_utf8"
        if (_text(answer, 2), _text(answer, 3)) != ("0", "0"):
            return "data_unavailable", None
        if _text(answer, 0) != "t":
            return "already_locked", None
        if raw.pgconn.transaction_status != _IN_TRANSACTION or holder.ntuples != 1:
            return "data_unavailable", None
        vxid, started = _text(holder, 0), _text(holder, 1)
        if not _VXID.fullmatch(vxid) or not _STARTED.fullmatch(started):
            return "data_unavailable", None
        self._holder = (int(_text(answer, 1)), vxid, started)
        return None

    def publish(self) -> Ownership:
        """Makes this run the owner. A publication that fails, or whose
        commit cannot be known, ends the lease: ownership is never
        assumed."""
        with self._guarded():
            if self._dead or self._raw is None or self._holder is None:
                raise LeaseError("data_unavailable")
            if self._ownership is not None:
                return self._ownership
            # Interrupted, the epoch may or may not have moved: the lease
            # is given up, and a later owner raises it again.
            self._dead = True
            epoch = self._publish(self._holder)
            if epoch is None:
                self._end()
                raise LeaseError("data_unavailable")
            self._dead = False
            self._ownership = Ownership(*self._holder, epoch, self._run_id)
            return self._ownership

    def _publish(self, holder: LeaseHolder) -> int | None:
        raw = self._connect(self._publish_wait_ms)
        if raw is None:
            return None
        try:
            results = _ask(
                raw.pgconn,
                _PUBLISH.format(
                    wait=self._publish_wait_ms,
                    run_id=self._run_id,
                    **_held(*holder),
                ),
                self._publish_wait_ms / 1000 + _WAIT_MARGIN_S,
            )
        finally:
            try:
                raw.close()
            except psycopg.Error as error:
                discard_driver_traceback(error)
        if results is None or len(results) != _PUBLISH_RESULTS:
            return None
        update, commit = results[_PUBLISH_UPDATE], results[-1]
        if (
            update.status != _TUPLES
            or update.ntuples != 1
            or commit.status != _COMMAND
            or commit.command_status != b"COMMIT"
        ):
            return None
        return int(_text(update, 0))

    @property
    def holder(self) -> LeaseHolder:
        """The identity to prove on another connection, before publication too."""
        with self._lock:
            if self._dead or self._holder is None:
                raise LeaseError("data_unavailable")
            return self._holder

    @property
    def ownership(self) -> Ownership:
        """What was published. ``LeaseError`` before publication and once
        the lease is dead."""
        with self._lock:
            if self._dead or self._ownership is None:
                raise LeaseError("data_unavailable")
            return self._ownership

    def check(self) -> None:
        """A bounded probe on the lease connection, which must still be in
        the lease's transaction. One failure ends the lease for good."""
        with self._guarded():
            raw = self._raw
            if self._dead or raw is None:
                raise LeaseError("data_unavailable")
            self._dead = True
            results = _ask(raw.pgconn, _PROBE, self._wait_ms / 1000 + _WAIT_MARGIN_S)
            if (
                results is None
                or len(results) != 1
                or results[0].status != _TUPLES
                or raw.pgconn.transaction_status != _IN_TRANSACTION
            ):
                self._end()
                raise LeaseError("data_unavailable")
            self._dead = False

    def release(self) -> None:
        """Closes the lease connection, which ends its transaction and
        with it the lock. The gate keeps the epoch: the next owner raises
        it."""
        with self._lock:
            self._end()
