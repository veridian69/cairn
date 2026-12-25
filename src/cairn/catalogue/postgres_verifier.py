"""Schema, row-integrity and ownership checks for catalogue verification.

The store is constructed for a published ownership lease. Each run
confirms that the lease still holds through ``confirm_owned`` for verification
or ``confirm_owned_write`` for a scope-index rebuild.

**Two connections.** The logical checks run through the store, as
``cairn_app``, inside one ``read()`` (or, for the scope-index rebuild, one
``write()``) transaction: every statement they send is a registered shape.
What the engine checks read, ``pg_catalog`` and the anti-joins generated
from ``pg_constraint``, is not a registered shape and never passes through
the store. It runs on a connection of this module's own, opened from the
store's own login (``PostgresStore.login``), autocommit, in one
``REPEATABLE READ READ ONLY`` transaction whose settings are pinned with
``SET LOCAL``: the search path to ``pg_catalog, pg_temp``, so that no name
this module sends resolves through a schema a role can create in, and the
lock and idle bounds to the store's defaults (``DEFAULT_TIMEOUT_MS``),
whatever the target store was built with. ``jit`` is off, as in the
store's own transactions. Its statement timeout is off: an
anti-join over a large table is legitimately slow, and the verifier is an
offline tool. ``ENGINE_STATEMENTS`` lists every fixed text it sends; besides
those it sends the generated anti-joins and the definition digest's own
statements (``pg_definition``), and a test holds the module to that.

**The engine phase runs first, and the definition comes first in it.**
``open_verification_connection`` reads the packaged manifest, then, on the
engine connection, the live definition digest. Only if that equals the
manifest's pin does it read anything else, the schema identity and then the
engine checks, and only then is the store's transaction opened at all. A
malformed manifest, a digest that cannot be read and a definition that is
not the pinned one are each refused there, with their code, before any
store transaction: no anti-join is generated from such a catalogue's
``pg_constraint``, and the store sends it nothing, not even the write
admission's lock on the gate row, whose table's rules and policies are not
the reviewed ones. Each later outcome is recorded, a failure to read
included. ``read_schema``, ``read_schema_identity`` and ``check_engine``
then report what was recorded, where ``verification`` asks.

**A verification reads one snapshot of table data.** Before it closes,
the engine transaction exports its snapshot (``pg_export_snapshot()``), and
the store's read transaction adopts it in its admission
(``PostgresStore.read(snapshot=...)``, ``SET TRANSACTION SNAPSHOT``). The
engine connection is closed once that admission has returned. The rows the
anti-joins judged and the rows the logical checks read are therefore the
same rows, whatever inserts, updates and deletes any other session commits
meanwhile; an owner's DDL is another matter, below. If the engine
transaction is ended before the store has adopted its snapshot (its idle
bound is five seconds, and a pool with no free connection can wait
longer), the admission fails and the run is ``catalogue_unavailable``.

A snapshot fixes rows, not the definition a statement runs under. The
server resolves policies, rules, columns and functions from the catalogue
as it is when each statement runs, and the deparsing functions the digest
calls read the latest committed catalogue too, inside one transaction.
While the engine transaction is open, an owner's ALTER TABLE on a table it
has read waits for its lock; once it has closed, nothing holds that lock.

**The closing check.** So after the logical checks of a verification, and
immediately before the commit of a rebuild, ``confirm_unchanged`` opens a
second engine transaction and reads the definition digest, the schema
identity and the catalogue's own state flags again (every pinned trigger
enabled, no index invalid, every constraint validated). A run whose digest
or identity differs from the first reading, or whose flags no longer hold,
is refused with ``catalogue_changed``, and a rebuild commits nothing; one
whose closing transaction cannot be opened or read is
``catalogue_unavailable``, the comparison not having been made. The
readings are judged in the order they are taken, so a difference already
read is reported even if a later reading fails. A verification that
passes says: these rows, under a definition that was the pinned one before
they were read and is the pinned one after.

The rebuild's write transaction is READ COMMITTED and takes the gate after
the engine connection is closed, so it has no one snapshot: each of its
statements sees what is committed when it runs. The gate shuts out every
other writer through a store, not an owner's or a superuser's session.

What the closing check does not see, for either:

* a definition changed and changed back between the two readings, a
  function replaced and restored for one;
* a table emptied by an owner's TRUNCATE, or rewritten, after the engine
  connection closed and before the run first read it: the server shows
  such a table empty to an older snapshot. Where the definition is left
  as it was (a TRUNCATE, a rewrite in place), the closing check finds
  nothing. A verification then reports a sound catalogue as damaged, by
  the logical checks, or as ``catalogue_changed`` where the rewrite
  changed the definition. A rebuild is not sure to refuse: it does not
  check the scope index it is about to replace, so with that table
  emptied it writes the index again and commits;
* for the rebuild, a change to table data, since the anti-joins are not
  run a second time; anything in the moment between the second reading
  and the commit; and a statement of the rebuild that ran against a
  definition changed after the engine phase, which has run, as
  ``cairn_app``, before the closing check refuses the commit.

Nothing but an owner's or a superuser's session can do any of this:
``cairn_app`` can alter neither the definition nor the marker, nor
truncate, nor write with the triggers off. Cairn's own migration runner
is such a session, and the ownership lease keeps it and a run apart: the
runner takes the lease and is refused while a run holds it, and on a
catalogue that exists it locks the gate, so it waits for a rebuild that
was admitted before its lease ended. A run whose lease ended meanwhile
reports ``catalogue_unavailable``, never what it read. What remains
outside this module's guarantee is a session that takes no lease: DDL an
operator types as ``cairn_owner``, or a superuser's (Operator, 27 November
2026, for the time before the lease; unchanged by it for such sessions).

**The order a run reports**, on PostgreSQL: a malformed packaged manifest
(``packaged_migrations_invalid``), a definition digest that cannot be read
(``migration_history_invalid``), the definition digest against the
manifest's pin (``catalogue_schema_invalid``), a snapshot that cannot be
exported or a store transaction that cannot be opened
(``catalogue_unavailable``), the store marker
(``application_id_mismatch``), the newest ``schema_migrations`` version
(``schema_version_mismatch``), the history rows
(``migration_history_invalid``), then the engine checks
(``postgres_integrity_failed``, and ``foreign_key_failed`` for a dangling
reference), then the logical checks, then the closing check
(``catalogue_changed``). At any of these places a read or a count that a
statement or lock timeout ends (``57014``, ``55P03``), or a lost connection,
is ``catalogue_unavailable``, not the finding of that place: the catalogue was
not read. A finding of an earlier place, or one that the same check has
already read, goes before it, and so does an engine check's finding if the
store marker and version could not be read, or the snapshot not exported. A
disabled trigger, user or foreign-key, moves the digest, so the run reports
``catalogue_schema_invalid``; the engine check's own trigger clause is what
holds if the digest ever stopped covering the enabled state, and its tests
call the engine checks directly.

The anti-joins' identifiers come from ``pg_catalog`` rows, never from table
data, and are quoted with ``psycopg.sql.Identifier``; the equality operator
is named in ``pg_catalog`` explicitly, and each table is read with ``ONLY``,
as the server's own foreign-key check reads it.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.resources import files
from typing import Any, Final, cast

import psycopg
from psycopg import sql

from cairn.catalogue.migration_common import MigrationError
from cairn.catalogue.pg_definition import SCHEMAS, definition_digest
from cairn.catalogue.pg_migration import (
    PgMigrationError,
    discard_driver_traceback,
    load_pg_migration_set,
)
from cairn.catalogue.postgres_store import (
    _UNAVAILABLE_STATES,
    CLIENT_ENCODING,
    DEFAULT_TIMEOUT_MS,
    PostgresStore,
    _Connection,
)
from cairn.catalogue.store import StoreConnection, StoreError, StoreFenced

type SchemaIdentity = tuple[object, object]
type HistoryRows = list[tuple[object, ...]]

# The marker the baseline inserts into cairn.store_marker ('CAIR').
STORE_MARKER: Final = 0x43414952
INTEGRITY_FAILED: Final = "postgres_integrity_failed"
FOREIGN_KEY_FAILED: Final = "foreign_key_failed"
CHANGED: Final = "catalogue_changed"

_BEGIN: Final = "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"
_SET_SEARCH_PATH: Final = "SET LOCAL search_path = pg_catalog, pg_temp"
_SET_STATEMENT_TIMEOUT: Final = "SET LOCAL statement_timeout = 0"
# Templates: the store's bound, a validated integer, fills the braces.
_SET_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = {}"
_SET_IDLE_TIMEOUT: Final = "SET LOCAL idle_in_transaction_session_timeout = {}"
_SET_JIT: Final = "SET LOCAL jit = off"
_IDENTITY: Final = (
    "SELECT (SELECT pg_catalog.array_agg(marker) FROM cairn.store_marker), "
    "(SELECT pg_catalog.max(version) FROM cairn.schema_migrations)"
)
_EXPORT_SNAPSHOT: Final = "SELECT pg_catalog.pg_export_snapshot()"
_TRIGGERS: Final = (
    "SELECT c.relname::text, g.tgname::text, g.tgenabled::text "
    "FROM pg_catalog.pg_trigger g "
    "JOIN pg_catalog.pg_class c ON c.oid = g.tgrelid "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'cairn' AND NOT g.tgisinternal"
)
_DISABLED_INTERNAL_TRIGGERS: Final = (
    "SELECT pg_catalog.count(*) FROM pg_catalog.pg_trigger g "
    "JOIN pg_catalog.pg_class c ON c.oid = g.tgrelid "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = ANY(%s::text[]) AND g.tgisinternal AND g.tgenabled <> 'O'"
)
_INVALID_INDEXES: Final = (
    "SELECT pg_catalog.count(*) FROM pg_catalog.pg_index i "
    "JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = ANY(%s::text[]) "
    "AND NOT (i.indisvalid AND i.indisready AND i.indislive)"
)
_UNVALIDATED_CONSTRAINTS: Final = (
    "SELECT pg_catalog.count(*) FROM pg_catalog.pg_constraint k "
    "JOIN pg_catalog.pg_namespace n ON n.oid = k.connamespace "
    "WHERE n.nspname = ANY(%s::text[]) AND NOT k.convalidated"
)
# Every foreign key whose referencing table is a Cairn table, with its
# columns in key order. A key from another schema into a Cairn table is the
# definition digest's, not this check's.
_FOREIGN_KEYS: Final = (
    "SELECT rn.nspname::text, r.relname::text, fn.nspname::text, "
    "f.relname::text, k.conname::text, k.confmatchtype::text, "
    "ARRAY(SELECT a.attname::text FROM pg_catalog.unnest(k.conkey) "
    "WITH ORDINALITY AS u(attnum, position) JOIN pg_catalog.pg_attribute a "
    "ON a.attrelid = k.conrelid AND a.attnum = u.attnum ORDER BY u.position), "
    "ARRAY(SELECT a.attname::text FROM pg_catalog.unnest(k.confkey) "
    "WITH ORDINALITY AS u(attnum, position) JOIN pg_catalog.pg_attribute a "
    "ON a.attrelid = k.confrelid AND a.attnum = u.attnum ORDER BY u.position) "
    "FROM pg_catalog.pg_constraint k "
    "JOIN pg_catalog.pg_class r ON r.oid = k.conrelid "
    "JOIN pg_catalog.pg_namespace rn ON rn.oid = r.relnamespace "
    "JOIN pg_catalog.pg_class f ON f.oid = k.confrelid "
    "JOIN pg_catalog.pg_namespace fn ON fn.oid = f.relnamespace "
    "WHERE k.contype = 'f' AND rn.nspname = ANY(%s::text[]) "
    "ORDER BY rn.nspname, r.relname, k.conname"
)

# Every fixed text the engine connection sends, each sent somewhere. The
# anti-joins are built by _anti_join from _FOREIGN_KEYS' rows; the digest
# sends pg_definition's. The connection is closed, not rolled back.
ENGINE_STATEMENTS: Final = (
    _BEGIN,
    _SET_SEARCH_PATH,
    _SET_STATEMENT_TIMEOUT,
    _SET_LOCK_TIMEOUT,
    _SET_IDLE_TIMEOUT,
    _SET_JIT,
    _IDENTITY,
    _EXPORT_SNAPSHOT,
    _TRIGGERS,
    _DISABLED_INTERNAL_TRIGGERS,
    _INVALID_INDEXES,
    _UNVALIDATED_CONSTRAINTS,
    _FOREIGN_KEYS,
)


class EngineCheckFailed(Exception):
    """An engine check refused the catalogue. ``code`` is the closed
    verification code the caller reports."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"engine check failed: {code}")


class PostgresUnavailable(Exception):
    """The engine connection or the store's transaction could not be
    opened, or a reading of the engine phase did not finish:
    ``catalogue_unavailable``. It carries the SQLSTATE at most, never the
    server's message, which can hold the login's keywords."""


# A statement timeout and a lock timeout: the catalogue was not read, so they
# are ``catalogue_unavailable``, never a finding (decision 7).
UNREAD_STATES: Final = frozenset({"57014", "55P03"})


@dataclass(frozen=True, slots=True)
class _Outcome[T]:
    """One reading of the engine phase: its value, or the failure to read
    it, which is raised where the shared order asks for it. ``unread`` says
    that a timeout or a lost connection ended the reading, which is no
    finding about the catalogue."""

    value: T | None = None
    failure: str | None = None
    unread: bool = False

    def get(self) -> T:
        if self.unread:
            raise PostgresUnavailable(self.failure)
        if self.failure is not None:
            raise StoreError(self.failure)
        assert self.value is not None
        return self.value


@dataclass(frozen=True, slots=True)
class EngineFacts:
    digest: _Outcome[str]
    identity: _Outcome[SchemaIdentity]
    # The engine checks' code, "" when they all pass.
    engine: _Outcome[str]


class _Verifying:
    """The store's connection, with what the engine phase recorded and the
    store it came from. It defines no SQL method of its own: each resolves
    to the store connection's bound method, so every statement is a
    registered shape and no frame of this module stands between a
    statement and the code that sent it."""

    def __init__(
        self,
        connection: StoreConnection,
        target: PostgresStore,
        packaged: _Packaged,
        facts: EngineFacts,
    ) -> None:
        self._connection = connection
        self.target = target
        self.packaged = packaged
        self.facts = facts

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


@contextmanager
def open_verification_connection(
    target: PostgresStore, *, write: bool = False
) -> Iterator[StoreConnection]:
    """The engine phase on a connection of its own, then the store's read
    transaction, or its write transaction with ``write``."""
    if not isinstance(target, PostgresStore):
        raise TypeError("the PostgreSQL verifier takes a PostgresStore")
    packaged = _packaged_or_refuse()
    block, connection, facts = _admitted(target, packaged, write)
    with _exiting(block):
        yield cast(StoreConnection, _Verifying(connection, target, packaged, facts))


def _admitted(
    target: PostgresStore, packaged: _Packaged, write: bool
) -> tuple[Any, StoreConnection, EngineFacts]:
    """The engine phase, its refusals, and then the store's block, entered:
    a read on the engine transaction's own snapshot, taken while that
    transaction is still open, or a write after it has closed."""
    with _engine_transaction(target) as raw:
        facts = _engine_phase(raw, packaged)
        # Refused here, before any store transaction: the store sends
        # nothing to a catalogue whose definition was not shown to be the
        # pinned one.
        if facts.digest.unread:
            raise PostgresUnavailable(facts.digest.failure)
        if facts.digest.failure is not None:
            raise EngineCheckFailed("migration_history_invalid")
        if facts.digest.value != packaged.digest:
            raise EngineCheckFailed("catalogue_schema_invalid")
        # What the phase has found goes before what it could not read.
        found = _first_finding(facts)
        if facts.identity.unread and found:
            raise EngineCheckFailed(found)
        if not write:
            try:
                snapshot = _exported_snapshot(raw)
            except PostgresUnavailable:
                if found:
                    raise EngineCheckFailed(found) from None
                raise
            block = target.read(snapshot=snapshot)
            return block, _entered(block), facts
    block = target.write()
    return block, _entered(block), facts


def _first_finding(facts: EngineFacts) -> str:
    """The code of the first finding that the phase recorded after the
    definition, "" for none. An unread outcome is none."""
    identity, engine = facts.identity, facts.engine
    if identity.failure is None:
        code = schema_identity_failure(identity.get())
    else:
        code = None if identity.unread else "migration_history_invalid"
    if code is None and not engine.unread:
        code = INTEGRITY_FAILED if engine.failure is not None else engine.get()
    return code or ""


def _exported_snapshot(raw: psycopg.Connection[Any]) -> str:
    """The engine transaction's snapshot, exported. Not inside a savepoint,
    as the other readings are: the server exports from no subtransaction."""
    failure: str | None = None
    try:
        row = raw.execute(_EXPORT_SNAPSHOT).fetchone()
    except psycopg.Error as error:
        failure = f"snapshot_export_failed: {error.sqlstate or 'unknown'}"
        discard_driver_traceback(error)
    if failure is not None or row is None:
        raise PostgresUnavailable(failure)
    return str(row[0])


def _entered(block: Any) -> StoreConnection:
    failure: str | None = None
    try:
        connection: StoreConnection = block.__enter__()
    except (StoreError, psycopg.Error) as error:
        failure = getattr(error, "sqlstate", None) or "store_open_failed"
        discard_driver_traceback(error)
    except StoreFenced:
        # Not the owner at the outset: nothing is read, and nothing found.
        failure = OWNERSHIP_LOST
    if failure is not None:
        raise PostgresUnavailable(failure)
    cast(_Connection, connection)._allow_invalid_utf8()
    return connection


@contextmanager
def _exiting(block: Any) -> Iterator[None]:
    try:
        yield
    except BaseException as error:
        if not block.__exit__(type(error), error, error.__traceback__):
            raise
    else:
        block.__exit__(None, None, None)


def _connect(target: PostgresStore) -> psycopg.Connection[Any]:
    login = target.login
    raw: psycopg.Connection[Any] | None = None
    state: str | None = None
    try:
        raw = psycopg.connect(
            **{
                **login.keywords(),
                "connect_timeout": max(2, math.ceil(DEFAULT_TIMEOUT_MS / 1000) + 1),
                "client_encoding": CLIENT_ENCODING,
            },
            autocommit=True,
        )
    except psycopg.Error as cause:
        state = cause.sqlstate or "connection_failed"
        discard_driver_traceback(cause)
    # Raised outside the handler: psycopg's frames hold the keywords.
    if raw is None:
        raise PostgresUnavailable(state)
    return raw


@contextmanager
def _engine_transaction(target: PostgresStore) -> Iterator[psycopg.Connection[Any]]:
    raw = _connect(target)
    try:
        failure: str | None = None
        try:
            for text in (
                _BEGIN,
                _SET_SEARCH_PATH,
                _SET_STATEMENT_TIMEOUT,
                _SET_LOCK_TIMEOUT.format(DEFAULT_TIMEOUT_MS),
                _SET_IDLE_TIMEOUT.format(DEFAULT_TIMEOUT_MS),
                _SET_JIT,
            ):
                raw.execute(text)
        except psycopg.Error as error:
            failure = error.sqlstate or "engine_open_failed"
            discard_driver_traceback(error)
        if failure is not None:
            raise PostgresUnavailable(failure)
        yield raw
    finally:
        raw.close()


def pinned_definition(
    raw: psycopg.Connection[Any], pinned: str
) -> tuple[_Outcome[str], bool]:
    """The live definition digest, read inside a savepoint of ``raw``'s
    transaction, and whether it was read and is ``pinned``. The engine
    phase's first reading, and the store's pre-publication preflight's
    (``pg_startup``): one function, so that the two cannot judge a
    definition differently."""
    digest: _Outcome[str] = _reading(
        raw, definition_digest, lambda value: value != pinned
    )
    return digest, digest.failure is None and digest.value == pinned


def _engine_phase(raw: psycopg.Connection[Any], packaged: _Packaged) -> EngineFacts:
    """The definition first; the identity and the engine checks only of a
    catalogue whose definition is the pinned one."""
    digest, pinned = pinned_definition(raw, packaged.digest)
    if not pinned:
        unread: _Outcome[Any] = _Outcome(failure="definition_not_the_pinned_one")
        return EngineFacts(digest, unread, unread)
    identity: _Outcome[SchemaIdentity] = _reading(
        raw, _identity, lambda value: schema_identity_failure(value) is not None
    )
    triggers = packaged.triggers
    engine: _Outcome[str] = _reading(
        raw, lambda connection: _engine_code(connection, triggers), bool
    )
    return EngineFacts(digest, identity, engine)


def _reading[T](
    raw: psycopg.Connection[Any],
    read: Callable[[psycopg.Connection[Any]], T],
    finding: Callable[[T], bool],
) -> _Outcome[T]:
    """One reading inside a savepoint, so that a failed one leaves the
    transaction usable for the next. A value that is a ``finding`` stands
    although the savepoint could not be released after it; any other value
    is then unread, so that no broken transaction passes a check."""
    state: str | None = None
    found: _Outcome[T] | None = None
    try:
        with raw.transaction():
            value = read(raw)
            if finding(value):
                found = _Outcome(value=value)
        return _Outcome(value=value)
    except psycopg.Error as error:
        state = error.sqlstate
        discard_driver_traceback(error)
    if found is not None:
        return found
    return _Outcome(
        failure=f"engine_read_failed: {state or 'unknown'}",
        unread=raw.closed or state in UNREAD_STATES or state in _UNAVAILABLE_STATES,
    )


def _identity(raw: psycopg.Connection[Any]) -> SchemaIdentity:
    row = raw.execute(_IDENTITY).fetchone()
    assert row is not None
    markers, version = row
    return (sorted(markers) if markers is not None else [], version)


def _count(raw: psycopg.Connection[Any], text: str) -> int:
    row = raw.execute(text, (list(SCHEMAS),)).fetchone()
    assert row is not None
    return int(row[0])


@dataclass(frozen=True, slots=True)
class _Packaged:
    rows: HistoryRows
    digest: str
    triggers: frozenset[tuple[str, str]]


def _manifest_triggers() -> frozenset[tuple[str, str]]:
    """The manifest's triggers as (table, name). ``load_pg_migration_set``
    validates the rest of the manifest and not this section."""
    try:
        manifest = json.loads(
            files("cairn.catalogue.pg").joinpath("manifest.json").read_text("utf-8")
        )
        found = frozenset(
            (entry["table"], entry["name"]) for entry in manifest["triggers"]
        )
    except (OSError, ValueError, KeyError, TypeError) as cause:
        raise PgMigrationError("invalid_manifest") from cause
    if not found or not all(
        isinstance(part, str) and part for pair in found for part in pair
    ):
        raise PgMigrationError("invalid_manifest")
    return found


def _packaged() -> _Packaged:
    """What the packaged files say a catalogue is. A malformed manifest or
    resource, its trigger section included, raises ``MigrationError``."""
    try:
        migration_set = load_pg_migration_set()
        triggers = _manifest_triggers()
    except PgMigrationError as error:
        raise MigrationError(error.code) from error
    rows: HistoryRows = [
        (migration.version, migration.name, migration.sha256)
        for migration in migration_set.migrations
    ]
    return _Packaged(rows, migration_set.definition_digest, triggers)


def _packaged_or_refuse() -> _Packaged:
    try:
        return _packaged()
    except MigrationError as error:
        raise EngineCheckFailed("packaged_migrations_invalid") from error


def _state_code(
    raw: psycopg.Connection[Any], triggers: frozenset[tuple[str, str]]
) -> str:
    """The catalogue's own state flags, which the definition digest leaves
    out or which must hold whatever it covers: every pinned trigger and
    every foreign-key trigger enabled in origin mode, no index invalid,
    every constraint validated."""
    enabled = {(table, name): state for table, name, state in raw.execute(_TRIGGERS)}
    if any(enabled.get(trigger) != "O" for trigger in triggers):
        return INTEGRITY_FAILED
    for text in (
        _DISABLED_INTERNAL_TRIGGERS,
        _INVALID_INDEXES,
        _UNVALIDATED_CONSTRAINTS,
    ):
        if _count(raw, text):
            return INTEGRITY_FAILED
    return ""


def _engine_code(
    raw: psycopg.Connection[Any], triggers: frozenset[tuple[str, str]]
) -> str:
    """The engine checks, in order; the first that fails gives the code."""
    state = _state_code(raw, triggers)
    if state:
        return state
    for key in raw.execute(_FOREIGN_KEYS, (list(SCHEMAS),)).fetchall():
        statement = _anti_join(*key)
        if statement is None:
            return INTEGRITY_FAILED
        if raw.execute(statement).fetchone() is not None:
            return FOREIGN_KEY_FAILED
    return ""


def _anti_join(
    schema: str,
    table: str,
    parent_schema: str,
    parent: str,
    name: str,
    match: str,
    columns: list[str],
    parent_columns: list[str],
) -> sql.Composed | None:
    """One row of ``table`` that the key ``name`` does not admit, if any.
    MATCH SIMPLE ('s') checks a row whose key columns are all non-null;
    MATCH FULL ('f') also refuses a row with some, not all, null. Any other
    match type, or a key whose column lists differ in length, is refused
    by the caller."""
    del name
    if match not in ("s", "f") or not columns or len(columns) != len(parent_columns):
        return None
    child = sql.Identifier("child")
    referenced = sql.Identifier("referenced")
    pairs = sql.SQL(" AND ").join(
        sql.SQL("{}.{} OPERATOR(pg_catalog.=) {}.{}").format(
            referenced, sql.Identifier(theirs), child, sql.Identifier(ours)
        )
        for ours, theirs in zip(columns, parent_columns, strict=True)
    )
    present = sql.SQL(" AND ").join(
        sql.SQL("{}.{} IS NOT NULL").format(child, sql.Identifier(column))
        for column in columns
    )
    missing = sql.SQL(
        "{present} AND NOT EXISTS (SELECT 1 FROM ONLY {parent_schema}.{parent} AS "
        "{referenced} WHERE {pairs})"
    ).format(
        present=present,
        parent_schema=sql.Identifier(parent_schema),
        parent=sql.Identifier(parent),
        referenced=referenced,
        pairs=pairs,
    )
    if match == "f":
        some_null = sql.SQL(" OR ").join(
            sql.SQL("{}.{} IS NULL").format(child, sql.Identifier(column))
            for column in columns
        )
        missing = sql.SQL(
            "({missing}) OR (({some_null}) AND NOT ({present_none}))"
        ).format(
            missing=missing,
            some_null=some_null,
            present_none=sql.SQL(" AND ").join(
                sql.SQL("{}.{} IS NULL").format(child, sql.Identifier(column))
                for column in columns
            ),
        )
    return sql.SQL(
        "SELECT 1 FROM ONLY {schema}.{table} AS {child} WHERE {missing} LIMIT 1"
    ).format(
        schema=sql.Identifier(schema),
        table=sql.Identifier(table),
        child=child,
        missing=missing,
    )


def _verifying(connection: StoreConnection) -> _Verifying:
    if not isinstance(connection, _Verifying):
        raise StoreError("not a PostgreSQL verification connection")
    return connection


def _facts(connection: StoreConnection) -> EngineFacts:
    return _verifying(connection).facts


def expected_history() -> tuple[HistoryRows, str]:
    """The baseline's ``schema_migrations`` rows and the manifest's pinned
    definition digest; no reference database is built. A malformed
    packaged manifest or resource raises ``MigrationError``."""
    packaged = _packaged()
    return packaged.rows, packaged.digest


def current_schema_version() -> int:
    """The newest packaged baseline version, which a report names."""
    return load_pg_migration_set().migrations[-1].version


def confirm_unchanged(connection: StoreConnection) -> None:
    """The closing check, of a verification and of a rebuild. In a second
    engine transaction the definition digest and the schema identity are
    what the engine phase read, and the state flags still hold; otherwise
    ``catalogue_changed``. Each reading is
    judged before the next is taken: a difference already read is
    reported, a catalogue whose definition changed is read no further, and
    a reading that fails, or a closing transaction that cannot be opened,
    raises ``PostgresUnavailable``."""
    verifying = _verifying(connection)
    first, triggers = verifying.facts, verifying.packaged.triggers
    with _engine_transaction(verifying.target) as raw:
        _same(
            _reading(raw, definition_digest, lambda now: now != first.digest.value),
            first.digest,
        )
        _same(
            _reading(raw, _identity, lambda now: now != first.identity.value),
            first.identity,
        )
        _same(
            _reading(raw, lambda connection: _state_code(connection, triggers), bool),
            _Outcome(value=""),
        )


OWNERSHIP_LOST = "ownership_lost"


def confirm_owned(target: PostgresStore) -> None:
    """After a verification, when every transaction of it has ended: the
    store's lease is still held by the lease transaction it was published
    from, and so was held throughout. Otherwise ``PostgresUnavailable``,
    and the caller discards whatever the run found: a catalogue that a
    migration or a new owner changed under a verifier that had lost its
    lease is not reported as damaged. A sample that cannot be taken is
    the same."""
    failure: str | None = None
    try:
        if not target.owned_now():
            failure = OWNERSHIP_LOST
    except StoreError as error:
        failure = getattr(error, "sqlstate", None) or "store_ownership_unknown"
    if failure is not None:
        raise PostgresUnavailable(failure)


def confirm_owned_write(connection: StoreConnection) -> None:
    """Before a rebuild's commit, in its own write transaction, which
    holds the gate and so cannot take it again: the lease resampled there.
    Otherwise ``PostgresUnavailable``, and the caller rolls back."""
    failure: str | None = None
    try:
        if not _verifying(connection).still_owned():
            failure = OWNERSHIP_LOST
    except StoreError as error:
        failure = getattr(error, "sqlstate", None) or "store_ownership_unknown"
    if failure is not None:
        raise PostgresUnavailable(failure)


def _same(now: _Outcome[Any], first: _Outcome[Any]) -> None:
    if now.failure is not None:
        raise PostgresUnavailable(now.failure)
    if now != first:
        raise EngineCheckFailed(CHANGED)


def check_engine(connection: StoreConnection) -> None:
    try:
        code = _facts(connection).engine.get()
    except StoreError as error:
        raise EngineCheckFailed(INTEGRITY_FAILED) from error
    if code:
        raise EngineCheckFailed(code)


def read_schema_identity(connection: StoreConnection) -> SchemaIdentity:
    """The marker rows, sorted, and the newest ``schema_migrations``
    version."""
    return _facts(connection).identity.get()


def schema_identity_failure(identity: SchemaIdentity) -> str | None:
    markers, version = identity
    if markers != [STORE_MARKER]:
        return "application_id_mismatch"
    try:
        expected = current_schema_version()
    except PgMigrationError:
        return "schema_version_mismatch"
    if version != expected:
        return "schema_version_mismatch"
    return None


def read_schema(connection: StoreConnection) -> str:
    """The live definition digest."""
    return _facts(connection).digest.get()
