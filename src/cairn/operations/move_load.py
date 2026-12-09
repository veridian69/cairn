"""Load a stopped schema-13 SQLite source into an empty PostgreSQL target
(slice 10, PR 10.3: the move's steps 3 and 4).

Both steps run in a transaction the caller has begun as the manifest's
owner role, on a connection of its own, while it holds the owner's
ownership lease (``pg_lease.PostgresLease``) on another. Each proves that
lease's exact holder first and last (``pg_lease.require_holder``). Neither
commits: the caller commits after a step returns, and rolls back on any
error if the connection is still usable. Both steps require Psycopg's
default tuple row factory.

``create_baseline`` checks again, under the lease, that neither Cairn
schema is present (``target_not_empty`` before any write), then applies the
packaged baseline with the holder proven in place of the runner's
try-lock. The baseline seeds the gate row ``(1, 0, NULL)``.

``load_source`` copies every inventory table (``move_inventory``) and the
Attic's payloads in one transaction: the gate row locked, the manifest's
insert guards disabled by name, the deferrable keys deferred, the tables
in baseline order, the identity columns restarted at the source's next
value and read back from their sequences, never through ``nextval``; then
every key checked, the guards enabled again and every trigger confirmed
enabled, and each table's rows compared with the source's by digest. The
audit heads are the ``audit_heads`` table's rows, compared by its digest.

Every failure leaves as a fresh ``MoveLoadError`` with a closed code; a
row the target refuses names its table and constraint only, never a value
(design D8). A driver error, its message, SQLSTATE text and any row
content stay behind: its frames are cleared and nothing is chained. An
interrupt leaves as a plain ``KeyboardInterrupt``. Both functions refuse
to run while their caller is handling an exception, as restore does.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from importlib.resources import files
from types import MappingProxyType
from typing import Any, Final, Literal, cast, get_args

import psycopg
from psycopg import pq, sql
from psycopg.rows import tuple_row
from psycopg.types.string import StrDumper

from cairn.catalogue.pg_definition import SCHEMAS
from cairn.catalogue.pg_lease import LeaseHolder, require_holder
from cairn.catalogue.pg_migration import (
    LOCK_TIMEOUT,
    PgMigrationError,
    apply_baseline_held,
    clear_error_frames,
    discard_restore_driver_errors,
    ensure_lock_timeout,
    load_pg_migration_set,
)
from cairn.catalogue.pg_startup import _PRESENT
from cairn.legacy_sqlite.schema13 import Schema13, SourceError
from cairn.operations.move_inventory import (
    ATTIC_COPY,
    CATALOGUE_COPIES,
    IDENTITY_COLUMNS,
    TARGET_TABLES,
    RowValue,
    TableDigest,
    digest_rows,
)
from cairn.runtime.lease import LeaseError
from cairn.runtime.logging import quiet_postgres_driver

type Connection = psycopg.Connection[Any]
type MoveLoadCode = Literal[
    "baseline_failed",
    "catalogue_in_use",
    "client_encoding_not_utf8",
    "digest_mismatch",
    "identity_out_of_range",
    "lease_not_held",
    "load_failed",
    "load_row_refused",
    "move_called_while_handling_error",
    "server_logging_unsafe",
    "sequence_mismatch",
    "source_read_failed",
    "source_table_unknown",
    "source_text_invalid",
    "store_role_mismatch",
    "target_not_empty",
    "target_state_invalid",
    "transaction_required",
    "transaction_settings_invalid",
    "trigger_disabled",
]
CODES: Final = frozenset(get_args(MoveLoadCode.__value__))

_ATTIC_SOURCE, _ATTIC_TARGET = ATTIC_COPY
ATTIC_COLUMNS: Final = ("id", "evidence_id", "payload", "digest")
# The tables a refusal may name: the copied ones and the identities', by
# target name.
_NAMED: Final = frozenset(
    {*CATALOGUE_COPIES, _ATTIC_TARGET, *(table for _, table in IDENTITY_COLUMNS)}
)
_IDENTIFIER: Final = re.compile(r"[a-z_][a-z0-9_]{0,62}\Z")
_SEQUENCE: Final = re.compile(r"cairn\.([a-z_][a-z0-9_]{0,62})\Z")
# The SQLSTATE every Cairn trigger refuses with (cairn.refuse and guards).
_CAIRN_REFUSAL: Final = "23Q01"
_SEEDED_GATE: Final = [(1, 0, None)]
_GATE: Final = "SELECT singleton, epoch, run_id FROM cairn.instance_gate FOR UPDATE"
_SESSION: Final = (
    "SELECT pg_catalog.current_setting('client_encoding'), "
    "session_user::pg_catalog.text, current_user::pg_catalog.text, "
    "pg_catalog.current_setting('session_replication_role'), "
    "pg_catalog.current_setting('transaction_isolation'), "
    "pg_catalog.current_setting('transaction_read_only')"
)
_SAFE_LOG_SETTINGS: Final = {
    "log_destination": "stderr",
    "log_error_verbosity": "terse",
    "log_statement": "none",
    "log_min_error_statement": "panic",
    "log_parameter_max_length": "0",
    "log_parameter_max_length_on_error": "0",
    "log_min_duration_statement": "-1",
    "log_transaction_sample_rate": "0",
    "debug_print_parse": "off",
    "debug_print_rewritten": "off",
    "debug_print_plan": "off",
}
_SAFE_LOG_LEVELS: Final = frozenset({"warning", "error", "log", "fatal", "panic"})
# Every trigger of the two schemas that is not enabled for ordinary
# sessions ('O'), by table and name.
_NOT_ENABLED: Final = """
SELECT c.relname::pg_catalog.text, t.tgname::pg_catalog.text
FROM pg_catalog.pg_trigger t
JOIN pg_catalog.pg_class c ON c.oid OPERATOR(pg_catalog.=) t.tgrelid
JOIN pg_catalog.pg_namespace n ON n.oid OPERATOR(pg_catalog.=) c.relnamespace
WHERE n.nspname::pg_catalog.text OPERATOR(pg_catalog.=)
      ANY (%(schemas)s::pg_catalog.text[])
AND NOT t.tgisinternal
AND t.tgenabled OPERATOR(pg_catalog.<>) 'O'::pg_catalog."char"
ORDER BY 1, 2
"""


class MoveLoadError(Exception):
    """A closed refusal of the load. ``table`` and ``constraint`` name a
    copied table and the constraint or guard that refused its row, when
    known; neither is ever a value."""

    def __init__(
        self, code: MoveLoadCode, *, table: str = "", constraint: str = ""
    ) -> None:
        if type(cast(object, code)) is not str or code not in CODES:
            code = "load_failed"
        self.code: MoveLoadCode = code
        self.table = table if table in _NAMED else ""
        self.constraint = (
            constraint
            if type(cast(object, constraint)) is str and _IDENTIFIER.match(constraint)
            else ""
        )
        super().__init__(
            " ".join(part for part in (code, self.table, self.constraint) if part)
        )


@dataclass(frozen=True, slots=True)
class AuditHeads:
    """The target's audit heads, for the receipt: how many, the sum of
    their sequences, and one SHA-256 over them in key order."""

    count: int
    sequence_sum: int
    sha256: str


@dataclass(frozen=True, slots=True)
class MoveLoadResult:
    """What the load proved equal, read inside its transaction: each copied
    table's digest by target name, each identity's ``last_value`` and
    ``is_called`` by target table, and the audit heads."""

    tables: Mapping[str, TableDigest]
    identities: Mapping[str, tuple[int, bool]]
    audit_heads: AuditHeads


# --- Entry points ------------------------------------------------------------


def create_baseline(
    connection: Connection,
    holder: LeaseHolder,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Step 3, in the caller's owner transaction under its owner lease:
    neither Cairn schema present, then the packaged baseline. Not
    committed."""
    try:
        _boundary(partial(_create_baseline, connection, holder, clock))
    finally:
        del connection, holder, clock


def load_source(
    connection: Connection, holder: LeaseHolder, source: Schema13
) -> MoveLoadResult:
    """Step 4, in the caller's owner transaction under its owner lease, on
    a target that ``create_baseline`` built and nothing has written to
    since. ``source`` is the open, verified schema-13 reader. Not
    committed."""
    try:
        return _boundary(partial(_load, connection, holder, source))
    finally:
        del connection, holder, source


def _boundary[T](step: Callable[[], T]) -> T:
    """Run ``step`` and let nothing of a failure out but a fresh closed
    refusal, a plain ``KeyboardInterrupt`` or a plain ``SystemExit``."""
    refusal: BaseException
    try:
        if sys.exception() is None:
            with discard_restore_driver_errors(), quiet_postgres_driver():
                return step()
        refusal = MoveLoadError("move_called_while_handling_error")
    except BaseException as error:
        try:
            clear_error_frames(error)
        except BaseException:  # noqa: BLE001 - the refusal below stands
            pass
        refusal = _refusal(error)
    finally:
        del step
    try:
        raise refusal from None
    except BaseException:
        refusal.__context__ = None
        raise


def _refusal(error: BaseException) -> BaseException:
    if isinstance(error, SystemExit):
        code = vars(SystemExit)["code"].__get__(error)
        return SystemExit(code if code is None or type(code) is int else 1)
    if not isinstance(error, Exception):
        return KeyboardInterrupt()
    if isinstance(error, MoveLoadError):
        return MoveLoadError(error.code, table=error.table, constraint=error.constraint)
    if isinstance(error, SourceError):
        code = error.code if error.code in CODES else "source_read_failed"
        return MoveLoadError(cast(MoveLoadCode, code))
    if isinstance(error, LeaseError):
        return MoveLoadError("lease_not_held")
    if isinstance(error, PgMigrationError):
        if error.code == "catalogue_present":
            return MoveLoadError("target_not_empty")
        if error.code == "migration_lock_timeout":
            return MoveLoadError("catalogue_in_use")
        return MoveLoadError("baseline_failed")
    if isinstance(error, psycopg.errors.LockNotAvailable):
        return MoveLoadError("catalogue_in_use")
    return MoveLoadError("load_failed")


# --- Step 3 --------------------------------------------------------------------


def _create_baseline(
    connection: Connection, holder: LeaseHolder, clock: Callable[[], datetime]
) -> None:
    _prepare_transaction(connection)
    require_holder(connection, holder)
    _check_session(connection)
    # Either schema, not only both: the runner would call one alone
    # catalogue_incomplete.
    if connection.execute(_PRESENT, {"schemas": list(SCHEMAS)}).fetchone() != (0,):
        raise MoveLoadError("target_not_empty")
    # Proves the holder before its first write, in place of its try-lock.
    apply_baseline_held(connection, holder, clock)
    require_holder(connection, holder)


# --- Step 4 --------------------------------------------------------------------


def _load(
    connection: Connection, holder: LeaseHolder, source: Schema13
) -> MoveLoadResult:
    _prepare_transaction(connection)
    require_holder(connection, holder)
    _check_session(connection)
    _check_logging(connection)
    gate = connection.execute(_GATE).fetchall()
    require_holder(connection, holder)
    if gate != _SEEDED_GATE:
        raise MoveLoadError("target_state_invalid")
    _require_empty(connection)
    restarts = _identity_restarts(source)
    guards = insert_guards()
    for table, name in guards:
        connection.execute(_trigger("DISABLE", table, name))
    connection.execute("SET CONSTRAINTS ALL DEFERRED")
    for name in CATALOGUE_COPIES:
        columns = tuple(column.name for column in source.tables[name].columns)
        _copy(connection, name, columns, source.rows(name), overriding=False)
    _copy(
        connection, _ATTIC_TARGET, ATTIC_COLUMNS, source.attic_rows(), overriding=True
    )
    identities = _restart_identities(connection, restarts)
    try:
        connection.execute("SET CONSTRAINTS ALL IMMEDIATE")
    except psycopg.Error as error:
        raise _row_refused(error, None) from None
    for table, name in guards:
        connection.execute(_trigger("ENABLE", table, name))
    if connection.execute(_NOT_ENABLED, {"schemas": list(SCHEMAS)}).fetchall():
        raise MoveLoadError("trigger_disabled")
    tables = _compare(connection, source)
    heads = _audit_heads(connection)
    require_holder(connection, holder)
    return MoveLoadResult(MappingProxyType(tables), MappingProxyType(identities), heads)


def insert_guards() -> tuple[tuple[str, str], ...]:
    """The manifest's insert guards as (table, trigger), in its order."""
    try:
        manifest = json.loads(
            files("cairn.catalogue.pg").joinpath("manifest.json").read_text("utf-8")
        )
        guards = tuple(
            (entry["table"], entry["name"])
            for entry in manifest["triggers"]
            if entry["class"] == "insert_guard"
        )
    except (OSError, ValueError, KeyError, TypeError):
        raise MoveLoadError("baseline_failed") from None
    if not guards or not all(
        table in CATALOGUE_COPIES and type(name) is str and _IDENTIFIER.match(name)
        for table, name in guards
    ):
        raise MoveLoadError("baseline_failed")
    return guards


def _trigger(action: str, table: str, name: str) -> sql.Composed:
    return sql.SQL("ALTER TABLE {} {} TRIGGER {}").format(
        sql.Identifier("cairn", table), sql.SQL(action), sql.Identifier(name)
    )


def _copy(
    connection: Connection,
    table: str,
    columns: tuple[str, ...],
    rows: Iterable[tuple[RowValue, ...]],
    *,
    overriding: bool,
) -> None:
    statement = sql.SQL("INSERT INTO {} ({}) {}VALUES ({})").format(
        sql.Identifier("cairn", table),
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL("OVERRIDING SYSTEM VALUE " if overriding else ""),
        sql.SQL(", ").join(sql.Placeholder() * len(columns)),
    )
    try:
        _insert_rows(connection, table, columns, statement, rows)
    except SourceError:
        raise
    except psycopg.Error as error:
        raise _row_refused(error, table) from None


def _insert_rows(
    connection: Connection,
    table: str,
    columns: tuple[str, ...],
    statement: sql.Composed,
    rows: Iterable[tuple[RowValue, ...]],
) -> None:
    """Row-wise, one ``executemany`` per table (psycopg pipelines it). A
    test seam: S2 times ``COPY`` through it."""
    # An explicit binding cursor keeps rows out of Parse SQL even when the
    # caller uses ClientCursor. Type strings as text so a misplaced string
    # cannot appear in a non-text input function's primary error message.
    with psycopg.Cursor(connection) as cursor:
        cursor.adapters.register_dumper(str, StrDumper)
        cursor.executemany(statement, rows)


def _row_refused(error: psycopg.Error, table: str | None) -> MoveLoadError:
    """A row the target refused, by table and constraint or guard; any
    other driver error is ``load_failed``. Only names leave: the table is
    the one being copied or the one the server reports, the constraint is
    the server's name for it, and a guard is named by its closed message."""
    if isinstance(error, psycopg.errors.LockNotAvailable):
        return MoveLoadError("catalogue_in_use")
    state = error.sqlstate or ""
    refused = isinstance(error, (psycopg.DataError, psycopg.IntegrityError)) or (
        state[:2] in ("22", "23")
    )
    if not refused:
        return MoveLoadError("load_failed", table=table or "")
    diagnostic = error.diag
    named = table if table is not None else (diagnostic.table_name or "")
    if state == _CAIRN_REFUSAL:
        message = diagnostic.message_primary or ""
        constraint = message if message in _guard_messages() else ""
    else:
        constraint = diagnostic.constraint_name or ""
    return MoveLoadError("load_row_refused", table=named, constraint=constraint)


def _guard_messages() -> frozenset[str]:
    try:
        manifest = json.loads(
            files("cairn.catalogue.pg").joinpath("manifest.json").read_text("utf-8")
        )
        return frozenset(str(entry["message"]) for entry in manifest["triggers"])
    except (OSError, ValueError, KeyError, TypeError):
        return frozenset()


def _identity_restarts(source: Schema13) -> dict[str, int]:
    restarts: dict[str, int] = {}
    for (_, table), column in IDENTITY_COLUMNS.items():
        following = source.next_identity(
            _ATTIC_SOURCE if table == _ATTIC_TARGET else table, column
        )
        # The packaged baseline uses ascending bigint identities with the
        # default bounds. Prove both fit before disabling guards or copying.
        if not 1 <= following <= 2**63 - 1:
            raise MoveLoadError("identity_out_of_range", table=table)
        restarts[table] = following
    return restarts


def _restart_identities(
    connection: Connection, restarts: Mapping[str, int]
) -> dict[str, tuple[int, bool]]:
    """Each identity column restarted at the source's next value, then its
    sequence's ``last_value`` and ``is_called`` read back inside the
    transaction, never through ``nextval``: a restarted sequence answers
    the restart value, not yet called."""
    identities: dict[str, tuple[int, bool]] = {}
    for (_, table), column in IDENTITY_COLUMNS.items():
        following = restarts[table]
        connection.execute(
            sql.SQL("ALTER TABLE {} ALTER COLUMN {} RESTART WITH {}").format(
                sql.Identifier("cairn", table),
                sql.Identifier(column),
                sql.Literal(following),
            )
        )
        _after_restart(connection)
        state = _sequence_state(connection, table, column)
        if state != (following, False):
            raise MoveLoadError("sequence_mismatch", table=table)
        identities[table] = state
    return identities


def _after_restart(connection: Connection) -> None:
    """Runs after each restart, before its read-back. A test seam."""


def _sequence_state(
    connection: Connection, table: str, column: str
) -> tuple[int, bool]:
    row = connection.execute(
        "SELECT pg_catalog.pg_get_serial_sequence(%s, %s)",
        (f"cairn.{table}", column),
    ).fetchone()
    found = None if row is None or type(row[0]) is not str else _SEQUENCE.match(row[0])
    if found is None:
        raise MoveLoadError("sequence_mismatch", table=table)
    state = connection.execute(
        sql.SQL("SELECT last_value, is_called FROM {}").format(
            sql.Identifier("cairn", found[1])
        )
    ).fetchone()
    if state is None or type(state[0]) is not int or type(state[1]) is not bool:
        raise MoveLoadError("sequence_mismatch", table=table)
    return state[0], state[1]


def _compare(connection: Connection, source: Schema13) -> dict[str, TableDigest]:
    """Each copied table's rows, source and target, by digest over the same
    columns in primary-key order."""
    tables: dict[str, TableDigest] = {}
    for name in CATALOGUE_COPIES:
        table = source.tables[name]
        columns = tuple(column.name for column in table.columns)
        tables[name] = _equal(
            name,
            digest_rows(source.rows(name)),
            _target_rows(connection, name, columns, table.primary_key),
        )
    tables[_ATTIC_TARGET] = _equal(
        _ATTIC_TARGET,
        digest_rows(source.attic_rows()),
        _target_rows(connection, _ATTIC_TARGET, ATTIC_COLUMNS, ("id",)),
    )
    return tables


def _equal(
    table: str, expected: TableDigest, rows: Iterator[tuple[RowValue, ...]]
) -> TableDigest:
    try:
        found = digest_rows(rows)
    except SourceError:
        raise MoveLoadError("digest_mismatch", table=table) from None
    if found != expected:
        raise MoveLoadError("digest_mismatch", table=table)
    return found


def _target_rows(
    connection: Connection,
    table: str,
    columns: tuple[str, ...],
    key: tuple[str, ...],
) -> Iterator[tuple[RowValue, ...]]:
    # Server-side, so that a large table is not held whole in memory.
    with connection.cursor(name=f"move_{table}") as cursor:
        cursor.execute(
            sql.SQL("SELECT {} FROM {} ORDER BY {}").format(
                sql.SQL(", ").join(map(sql.Identifier, columns)),
                sql.Identifier("cairn", table),
                sql.SQL(", ").join(map(sql.Identifier, key)),
            )
        )
        yield from cast("Iterator[tuple[RowValue, ...]]", cursor)


def _audit_heads(connection: Connection) -> AuditHeads:
    """The target's heads, already compared with the source's as the
    ``audit_heads`` table's digest, summarised for the receipt."""
    rows = connection.execute(
        "SELECT chain_kind, chain_identity, last_sequence, last_hash "
        "FROM cairn.audit_heads ORDER BY chain_kind, chain_identity"
    ).fetchall()
    digest = sha256()
    for kind, identity, sequence, last in rows:
        digest.update(
            json.dumps(
                [kind, identity, sequence, bytes(last).hex()], separators=(",", ":")
            ).encode()
            + b"\n"
        )
    return AuditHeads(len(rows), sum(row[2] for row in rows), digest.hexdigest())


def _prepare_transaction(connection: Connection) -> None:
    if connection.pgconn.transaction_status != pq.TransactionStatus.INTRANS:
        raise MoveLoadError("transaction_required")
    ensure_lock_timeout(connection, LOCK_TIMEOUT)
    if connection.row_factory is not tuple_row:
        raise MoveLoadError("transaction_settings_invalid")


def _check_session(connection: Connection) -> None:
    """The caller's session is the manifest's owner role on both counts,
    its client encoding UTF8 and every trigger in force."""
    row = connection.execute(_SESSION).fetchone()
    if row is None:
        raise MoveLoadError("load_failed")
    client, session, current, replication, isolation, read_only = row
    # The server's encoding is the lease's to refuse; it is the database's.
    if client != "UTF8":
        raise MoveLoadError("client_encoding_not_utf8")
    owner = load_pg_migration_set().roles.owner
    if (session, current) != (owner, owner):
        raise MoveLoadError("store_role_mismatch")
    if replication != "origin":
        raise MoveLoadError("target_state_invalid")
    if (isolation, read_only) != ("read committed", "off"):
        raise MoveLoadError("transaction_settings_invalid")


def _check_logging(connection: Connection) -> None:
    """Check logging settings visible to the load role before sending source data.

    This is defence in depth. The operator is responsible for what the
    dedicated target logs beyond these settings.
    """
    try:
        rows = connection.execute(
            "SELECT name, setting, reset_val FROM pg_catalog.pg_settings "
            "WHERE name = ANY(%s)",
            (
                [
                    *_SAFE_LOG_SETTINGS,
                    "log_min_messages",
                    "log_min_duration_sample",
                    "log_statement_sample_rate",
                    "auto_explain.log_min_duration",
                    "local_preload_libraries",
                ],
            ),
        ).fetchall()
    except psycopg.errors.InsufficientPrivilege:
        raise MoveLoadError("server_logging_unsafe") from None
    settings = {name: setting for name, setting, _ in rows}
    # A module preloaded at login stays loaded when the current value is cleared.
    login_preloads = {name: reset for name, _, reset in rows}.get(
        "local_preload_libraries"
    )
    sample_duration = settings.get("log_min_duration_sample")
    sample_rate = settings.get("log_statement_sample_rate")
    if (
        any(settings.get(name) != value for name, value in _SAFE_LOG_SETTINGS.items())
        or settings.get("log_min_messages") not in _SAFE_LOG_LEVELS
        or sample_duration is None
        or sample_rate is None
        or (sample_duration != "-1" and sample_rate != "0")
        or settings.get("local_preload_libraries") != ""
        or login_preloads != ""
        or settings.get("auto_explain.log_min_duration", "-1") != "-1"
    ):
        raise MoveLoadError("server_logging_unsafe")


def _require_empty(connection: Connection) -> None:
    """Every table the move writes or the target keeps for itself holds no
    row; the seeded ones (history, marker, gate) are the baseline's."""
    for (schema, table), disposition in TARGET_TABLES.items():
        if disposition == "seeded":
            continue
        found = connection.execute(
            sql.SQL("SELECT EXISTS (SELECT FROM {})").format(
                sql.Identifier(schema, table)
            )
        ).fetchone()
        if found != (False,):
            raise MoveLoadError("target_not_empty")
