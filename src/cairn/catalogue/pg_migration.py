"""The PostgreSQL catalogue's migration runner (plan slice 3, Task B2).

The loader reads ``pg/manifest.json``, the baseline it lists and the
ordered steps after it. It rejects duplicate keys and invalid UTF-8 and
checks the SHA-256 of each packaged resource's raw bytes. Each entry pins the
definition digest after its version. Its splitter knows PostgreSQL's
lexical rules for statement boundaries, and every statement must match one
of its kind's allowlisted forms before any statement runs: a step may also
``DROP TABLE`` one Cairn table, a baseline may not. A step's DROP and
CREATE TABLE statements must name exactly the tables its manifest entry
declares, and none of ``PROTECTED_TABLES``; no step statement may index,
trigger on, insert into or reference a protected table
(``_step_targets``), except in one step, known by its exact bytes
(``_ACTIVATION_GUARD_STEP``). After every pending version is recorded the
runner compares the live definition with the head's pin once more
(``_check_head``). The grammar lets a step drop a
table that holds data: the review of the step, not the grammar, decides
whether that data may go.

What the allowlist does not bound. The grammar bounds the shape of each
statement: which object it creates, in which schema, with which clauses.
It does not bound the text inside a function body, nor any expression: a
column default, a CHECK, an index expression or predicate, a trigger's WHEN
clause. Those are reviewed text. What bounds them is the hash pin on the
baseline's bytes, and the confirmations the runner makes before it commits:
the catalogue-level checks in ``_confirm`` (keys, triggers, dependencies,
what the owner role owns and the shared state it can change, the
functions' security and settings) and, strongest, that the live definition
digest equals the one the manifest pins.

What the confirmations cannot see. A function body the migration runs can
change three things that no snapshot taken as the owner role shows: the
owner role's own password (``ALTER ROLE ... PASSWORD``: pg_authid is not
readable to it, and the change is transactional but invisible), rows in a
table outside the two schemas that it may write (the runner reads no data
outside them), and sequence values outside them (``nextval`` is not
transactional, so it survives the rollback a refusal makes). A body that
turns ``standard_conforming_strings`` off part-way through the pipeline can
make the server read a later statement's literals differently from the
grammar, which read them with it on: the grammar's verdict on that later
statement is then not the server's. The pins are re-issued after the
pipeline, not between its statements; what catches the result is the
function-safety confirmation (a SECURITY DEFINER or an unlisted setting the
grammar could not see) and the definition digest (anything else). On a
database the owner role owns, a body can also act on an object in another
schema that the owner role owns through ``pg_database_owner`` (a function in
schema ``public``, for example). A comment on such an object, and a drop that
changes no ACL entry the outside snapshot tracks, may go undetected; a drop
that removes a tracked entry (a routine with PUBLIC EXECUTE, for example, or
a table's row type) is detected.

What a step's own code can do. A step may create functions, and indexes,
triggers, CHECKs and DEFAULTs that call them. The load-time rules refuse a
step statement that names a protected table (``_ACTIVATION_GUARD_STEP``
aside), but they read statements, not function bodies. An expression or
partial index on an existing table runs the step's function over every row
while the index is built, inside the migration, and that function can write
any table the owner role may write, the history included: the definition
digest covers no data, so no check here sees it. A trigger, CHECK or
DEFAULT on a step's own table can do the same later, while serving. This
was demonstrated in review (a forged history row through an index
expression, 17 December 2026) and accepted: it is bounded by the review of
each step, which must read every function body and every expression the
step adds, not by this module.

The definition comparison trusts PostgreSQL's deparsers and the type I/O
routines they invoke, including routines for installed types referenced by
an unverified definition.

The runner opens its own connection from a ``PgLogin`` and never accepts
one from a caller. In one READ COMMITTED transaction it pins the session,
checks the server, its own identity and the session's settings, takes a
transaction-scoped advisory lock (waiting at most ``LOCK_TIMEOUT``), the
ownership lease (a serving instance is ``catalogue_in_use``) and reads
which Cairn schemas exist from the catalogues alone. On an empty database
it checks pgvector's place (``EXTENSION_STATE``, refused as
``extension_invalid``) and applies the baseline and then every step, each
with its two vector tables (if it creates them) with that schema on the
path and every other statement under ``pg_catalog`` alone, each confirmed,
its definition digest compared with its own pin and its history row
written. On one holding both schemas it requires the session's role to own
them and every relation in them, and requires the live definition digest
to be one of the packaged versions' pins before it reads any Cairn row, so
that no drifted policy, rule or trigger on a Cairn table runs first; a
digest that is none of them is ``catalogue_schema_ahead`` when the guarded
history claims a version past the head (``claimed_version``), else
``catalogue_definition_mismatch``. It then holds the gate, requires the
recorded history to be exactly that version's packaged prefix, and applies
every pending step in the same transaction. It commits last: a refusal or
an interruption leaves the version it found. It reports ``Current`` for a
catalogue at the head, ``Migrated`` when it applied steps and ``Created``
for a fresh build. A fresh build has two parts:
``apply_baseline``, the schema alone, and ``initialise_instance``, which
writes ``catalogue_metadata``, the instance audit head and the activation
receipt. ``migrate_catalogue`` runs both in one transaction. Serving never
migrates: start-up refuses a catalogue behind the head
(``pg_startup``).
"""

from __future__ import annotations

import hmac
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from traceback import clear_frames
from typing import Any, Final, cast
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.rows import tuple_row

from cairn.catalogue.migration_common import (
    Created,
    Current,
    Migrated,
    check_migration_digest,
    check_packaged_resources,
    decode_migration_sql,
    read_manifest_document,
    read_migration_resource,
    valid_migration_entry,
)
from cairn.catalogue.pg_definition import SCHEMAS, definition_digest
from cairn.catalogue.timestamps import canonical_timestamp

_PACKAGED = Path(__file__).with_name("pg")
_CATALOGUE_FORMAT = "cairn.catalogue/v1"
# 'cmig' as an integer: serialises runners on one database. Advisory locks
# are per database, so runners on two databases do not wait for each other.
MIGRATION_LOCK = 0x636D6967
# 'CAIR', and 1 for the ownership lease (pg_lease): a two-integer advisory
# key, which is a key space apart from the single-integer one above. The
# runner takes it too, for the length of its transaction.
LEASE_KEY = (0x43414952, 1)
_ROLE_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_ROLE_KEYS = frozenset({"owner", "app", "backup"})
# The manifest's sections. The runner reads "baseline", the optional
# "steps" and "roles"; "privileges" belongs to pg_privileges, the others to
# the tests.
_MANIFEST_KEYS = frozenset(
    {
        "baseline",
        "steps",
        "roles",
        "definition_digest",
        "triggers",
        "utf8_bytes_columns",
        "privileges",
    }
)
_REQUIRED_MANIFEST_KEYS = frozenset({"baseline", "roles", "definition_digest"})
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
# How long a runner waits for another's advisory lock before it refuses.
# Generous: a baseline applies in well under a second. A test seam.
LOCK_TIMEOUT = "60s"
_RECREATE = (
    "the database's recorded schema history is not one this release "
    "packaged: it was changed outside the migration runner. Restore a "
    "backup, or recreate the database."
)
_RECREATE_DEFINITION = (
    "the database's Cairn schemas match no schema version of this release: "
    "they were changed outside the migration runner. Restore a backup, or "
    "recreate the database."
)
# The confirmations that compare before with after. Another session's change
# can fail them, and is then part of the next run's "before". The others judge
# the state itself, so running again would be refused again.
_OTHERS_CHANGE = frozenset(
    {"owned object", "shared state", "outside schema", "database", "outside privilege"}
)
_RUN_AGAIN = (
    "something outside Cairn's schemas changed while the migration ran, for "
    "example a role's settings on the same server. Nothing was applied. Run "
    "the command again; if it is refused again, find what makes the change."
)
_AHEAD = (
    "this database was migrated by a later Cairn release (schema version "
    "{claimed}; this release knows up to {head}): run that release. "
    "Downgrade is not supported; to go back, restore a backup taken before "
    "the upgrade, with the release that took it."
)
BEHIND_REMEDY: Final = (
    "stop Cairn and take a backup with the release that last served this "
    "database, before switching to this release; then run `cairn store "
    "migrate` with this release"
)
_OUTCOME_UNKNOWN = (
    "the connection failed during COMMIT, so whether the migration "
    "committed is unknown; re-running `cairn store migrate` is safe: it "
    "answers current if the migration committed and applies it again if not"
)
_TABLE_LOCKED = (
    "a session held a lock on a Cairn table (a running backup holds one) "
    "past the lock timeout: wait for it to finish, then run the migration again"
)
_COMMIT_REFUSED = "the server refused the COMMIT, so the migration was rolled back"
# SQLSTATE classes that, reported for a COMMIT, do not prove it was refused:
# connection exceptions, operator intervention (a backend terminated
# mid-commit), system and internal errors.
_UNCERTAIN_CLASSES = frozenset({"08", "57", "58", "XX"})
# Each libpq keyword a login may carry beside its own fields: none of them
# holds a secret, so each may appear in repr. The two that libpq treats as
# secrets are allowed only empty (_EMPTY_ONLY), which is how the store's
# login pins them.
_EMPTY_ONLY = frozenset({"sslpassword", "oauth_client_secret"})
_LOGIN_KEYWORDS = frozenset(
    {
        "hostaddr",
        "sslmode",
        "sslrootcert",
        "sslcert",
        "sslkey",
        "sslcrl",
        "channel_binding",
        "gssencmode",
        "require_auth",
        # The store's login (runtime.ownership, plan slice 4, PR D, C1,
        # and the explicit keywords that replaced the environment refusal).
        "sslcrldir",
        "sslcertmode",
        "ssl_min_protocol_version",
        "ssl_max_protocol_version",
        "sslsni",
        "sslnegotiation",
        "sslcompression",
        "gssdelegation",
        "krbsrvname",
        "passfile",
        "load_balance_hosts",
        "min_protocol_version",
        "max_protocol_version",
        "options",
        "client_encoding",
        "fallback_application_name",
        "replication",
        "sslkeylogfile",
        "sslpassword",
        "requirepeer",
        "gsslib",
        "oauth_issuer",
        "oauth_client_id",
        "oauth_client_secret",
        "oauth_scope",
        "keepalives",
        "keepalives_idle",
        "keepalives_interval",
        "keepalives_count",
        "tcp_user_timeout",
        "connect_timeout",
        "application_name",
        "target_session_attrs",
    }
)

type Connection = psycopg.Connection[Any]


_MASK = "Secret(<withheld>)"


class Secret:
    """A secret string whose ``repr``, ``str`` and ``format`` are a fixed
    mask, so that neither a traceback nor pytest's assertion rewriting,
    which prints the differing fields of two dataclasses and each side of
    a failed comparison, can show it. ``reveal`` is the only way to the
    value. Two secrets compare by value, in constant time; every secret
    has the same hash, so that a hash cannot stand for the value, and none
    can be pickled."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError("a secret is a str")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return _MASK

    def __str__(self) -> str:
        return _MASK

    def __format__(self, spec: str) -> str:
        return _MASK

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Secret):
            return NotImplemented
        return hmac.compare_digest(self._value.encode(), other._value.encode())

    def __hash__(self) -> int:
        return 0

    def __reduce__(self) -> str | tuple[Any, ...]:
        raise TypeError("a secret cannot be pickled")


@dataclass(frozen=True, slots=True)
class PgLogin:
    """One role's login to one database, as libpq keywords. The password is
    a ``Secret`` and is left out of ``repr`` and ``str``, so a traceback
    that shows a login, as pytest's long one shows each frame's arguments,
    does not show it, nor does pytest's report of two logins that differ;
    the runner and ``apply_privileges`` connect with keyword arguments,
    never a connection string."""

    host: str
    port: int
    dbname: str
    user: str
    password: Secret = field(repr=False)
    # Other libpq keywords, from _LOGIN_KEYWORDS only.
    parameters: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.password, Secret):
            raise TypeError("a login's password is a Secret")
        if not {name for name, _ in self.parameters} <= _LOGIN_KEYWORDS:
            raise ValueError("a login parameter is not an allowed libpq keyword")
        if any(name in _EMPTY_ONLY and value for name, value in self.parameters):
            raise ValueError("a secret libpq keyword is allowed only empty")

    def __str__(self) -> str:
        return repr(self)

    def keywords(self) -> dict[str, Any]:
        return {
            **dict(self.parameters),
            "host": self.host,
            "port": self.port,
            "dbname": self.dbname,
            "user": self.user,
            "password": self.password.reveal(),
        }


_restore_error_scope = ContextVar("restore_error_scope", default=False)


@contextmanager
def discard_restore_driver_errors() -> Iterator[None]:
    token = _restore_error_scope.set(True)
    try:
        yield
    finally:
        _restore_error_scope.reset(token)


def discard_driver_traceback(error: BaseException) -> None:
    """Scrub driver errors replaced during restore."""
    if _restore_error_scope.get():
        clear_error_frames(error)


def clear_error_frames(error: BaseException) -> None:
    """Detach exception links and tracebacks after entry with no handled error."""
    slots = vars(BaseException)
    pending = [error]
    seen: set[int] = set()
    tracebacks = []
    while pending:
        error = pending.pop()
        if id(error) in seen:
            continue
        seen.add(id(error))
        pending.extend(
            link
            for link in (
                slots["__cause__"].__get__(error),
                slots["__context__"].__get__(error),
            )
            if link is not None
        )
        if issubclass(type(error), BaseExceptionGroup):
            pending.extend(vars(BaseExceptionGroup)["exceptions"].__get__(error))
        traceback = slots["__traceback__"].__get__(error)
        slots["__cause__"].__set__(error, None)
        slots["__context__"].__set__(error, None)
        slots["__traceback__"].__set__(error, None)
        if traceback is not None:
            tracebacks.append(traceback)
    # Detach the whole graph before clearing frames, which can run finalisers.
    for traceback in tracebacks:
        with suppress(Exception):
            clear_frames(traceback)


def connect(
    login: PgLogin, error: Callable[[str, str], Exception], code: str
) -> psycopg.Connection[Any]:
    """An autocommit connection for ``login``. A failure is ``code``, its
    cause kept without its traceback: psycopg's own frames hold the
    keywords, the password among them."""
    if not isinstance(login, PgLogin):
        raise TypeError("a PgLogin is required, not a connection string")
    try:
        return psycopg.connect(**login.keywords(), autocommit=True)
    except psycopg.Error as cause:
        cause.__traceback__ = None
        cause.__context__ = None
        cause.__cause__ = None
        raise error(code, str(cause)) from cause


class PgMigrationError(Exception):
    """A closed refusal of the PostgreSQL runner or its loader."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(
            f"migration error: {code}: {detail}"
            if detail
            else f"migration error: {code}"
        )


# --- Test seams, read at call time -------------------------------------------


def _session_opened(connection: Connection) -> None:
    """Runs once the runner's connection is open, before its transaction."""


def _before_commit(connection: Connection) -> None:
    """Runs inside the transaction, after everything but the commit."""


def _check_grammar(migrations: tuple[PgMigration, ...]) -> None:
    for migration in migrations:
        for statement in migration.statements:
            check_statement(statement.tokens, migration.kind)


# --- The manifest ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Roles:
    owner: str
    app: str
    backup: str


@dataclass(frozen=True, slots=True)
class StepTables:
    """What a step's manifest entry says it drops and creates, as
    schema-qualified table names. Validated for shape only here; a later
    change (backup and restore across steps) reads it."""

    dropped: tuple[str, ...]
    created: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PgMigration:
    version: int
    name: str
    resource: str
    sha256: bytes
    statements: tuple[Statement, ...]
    # "baseline" or "step": which grammar its statements are held to.
    kind: str = "baseline"
    # The definition digest once this version has been applied.
    definition_digest: str = ""
    # A step's declared tables; None for a baseline entry.
    tables: StepTables | None = None


@dataclass(frozen=True, slots=True)
class PgMigrationSet:
    """The baseline entries, then the ordered steps after it. ``digests``
    is the definition digest after each version, index-aligned with
    ``migrations``; ``definition_digest`` is the head's, the last of them."""

    migrations: tuple[PgMigration, ...]
    roles: Roles
    definition_digest: str
    digests: tuple[str, ...] = ()

    @property
    def head(self) -> int:
        return self.migrations[-1].version


_BASELINE_KEYS = frozenset(
    {"version", "name", "resource", "sha256", "definition_digest"}
)
_STEP_KEYS = _BASELINE_KEYS | {"tables"}
_TABLES_KEYS = frozenset({"dropped", "created"})
_QUALIFIED_TABLE = re.compile(r"(?:cairn|cairn_index)\.[a-z_][a-z0-9_]{0,62}\Z")


def load_pg_migration_set(root: Path = _PACKAGED) -> PgMigrationSet:
    """The manifest's baseline entries, its optional ordered ``steps`` and
    its roles, each resource read, digest-checked and split. Versions run
    contiguously from 1 across the baseline and the steps; each entry pins
    the definition digest after it, no two alike, and the top-level
    ``definition_digest`` (the head's) must equal the last entry's. Every
    statement is checked against its kind's allowlist by the runner, before
    it connects."""
    document = read_manifest_document(root, PgMigrationError)
    if not isinstance(document, dict):
        raise PgMigrationError("invalid_manifest")
    manifest = cast(dict[str, object], document)
    if not _REQUIRED_MANIFEST_KEYS <= set(manifest) <= _MANIFEST_KEYS:
        raise PgMigrationError("invalid_manifest")
    roles = _roles(manifest["roles"])
    pinned = manifest["definition_digest"]
    if not isinstance(pinned, str) or not _DIGEST.fullmatch(pinned):
        raise PgMigrationError("invalid_manifest")
    entries = manifest["baseline"]
    steps = manifest.get("steps", [])
    if not isinstance(entries, list) or not entries or not isinstance(steps, list):
        raise PgMigrationError("invalid_manifest")
    listed = [("baseline", entry) for entry in cast(list[object], entries)] + [
        ("step", entry) for entry in cast(list[object], steps)
    ]
    migrations: list[PgMigration] = []
    for expected_version, (kind, raw_entry) in enumerate(listed, start=1):
        migrations.append(_entry(root, kind, raw_entry, expected_version, migrations))
    digests = tuple(m.definition_digest for m in migrations)
    # Each version leaves a definition no other version leaves, so that a
    # live digest names exactly one version; the head is the top-level pin.
    if len(set(digests)) != len(digests) or digests[-1] != pinned:
        raise PgMigrationError("invalid_manifest")
    check_packaged_resources(root, {m.resource for m in migrations}, PgMigrationError)
    return PgMigrationSet(tuple(migrations), roles, pinned, digests)


def _entry(
    root: Path,
    kind: str,
    raw_entry: object,
    expected_version: int,
    earlier: list[PgMigration],
) -> PgMigration:
    if not isinstance(raw_entry, dict):
        raise PgMigrationError("invalid_manifest")
    entry = cast(dict[str, object], raw_entry)
    if set(entry) != (_BASELINE_KEYS if kind == "baseline" else _STEP_KEYS):
        raise PgMigrationError("invalid_manifest")
    version, name = entry["version"], entry["name"]
    resource, digest = entry["resource"], entry["sha256"]
    after = entry["definition_digest"]
    if (
        type(version) is not int
        or not isinstance(name, str)
        or not isinstance(resource, str)
        or not isinstance(digest, str)
        or not isinstance(after, str)
        or not _DIGEST.fullmatch(after)
        or version != expected_version
        or not valid_migration_entry(version, name, resource, digest)
        or any(m.name == name or m.resource == resource for m in earlier)
    ):
        raise PgMigrationError("invalid_manifest")
    tables = None if kind == "baseline" else _step_tables(entry["tables"])
    sql = read_migration_resource(root, resource, PgMigrationError)
    sha256 = bytes.fromhex(digest)
    check_migration_digest(sql, sha256, PgMigrationError)
    statements = split_statements(decode_migration_sql(sql, PgMigrationError))
    if tables is not None:
        _check_step_tables(statements, tables)
        if (version, name, digest) != _ACTIVATION_GUARD_STEP:
            _check_targets(statements)
    return PgMigration(version, name, resource, sha256, statements, kind, after, tables)


# The tables no step may drop or create, whatever its review says: the
# runner's history and the rows it writes or locks (gate, metadata, the
# instance audit head, activation), the marker the verifier and the store
# read, and the tables the lease and the start-up preflight read before or
# while a catalogue is judged. A step that replaced one could leave a
# catalogue no later run can place (its history gone), or one start-up
# reads differently. A change to one is a new baseline, not a step, with the
# one exception below.
PROTECTED_TABLES: Final = frozenset(
    {
        "cairn.schema_migrations",
        "cairn.instance_gate",
        "cairn.store_marker",
        "cairn.store_activation",
        "cairn.catalogue_metadata",
        "cairn.audit_heads",
    }
)

# The one step that may act on a protected table: its version, its name and
# the SHA-256 of its bytes. It adds the trigger that lets only the owner of
# the activation receipt's table insert a receipt. A new baseline would not
# bring that to the catalogues that exist, and the trigger changes nothing the
# runner or start-up reads. Naming the bytes, not a form of statement, admits
# nothing else: a step that differs in its trigger, function or place is held
# to the rule. Do not add another entry: it is not a precedent.
_ACTIVATION_GUARD_STEP: Final = (
    4,
    "activation_guard",
    "a862e79529e80e2d6feaa36dbb84318a681d947c71d7df3b1b49d11379b28667",
)


def _statement_table(t: tuple[Token, ...]) -> tuple[str, str] | None:
    """``("dropped" | "created", "<schema>.<name>")`` for a statement that
    drops or creates a Cairn table, by the grammar's own parse (names folded
    or unquoted as the server reads them); None for any other."""
    if _word(t, 1, "table") and _cairn_name(t, 2):
        qualified = f"{_name(t, 2)}.{_name(t, 4)}"
        if _drop_table(t):
            return "dropped", qualified
        if _word(t, 0, "create"):
            return "created", qualified
    return None


def _check_step_tables(statements: tuple[Statement, ...], tables: StepTables) -> None:
    """A step's ``DROP TABLE`` statements name exactly its ``dropped``
    tables and its ``CREATE TABLE`` statements exactly its ``created``
    ones, and neither names a ``PROTECTED_TABLES`` table; otherwise
    ``invalid_manifest``, before anything connects. A statement the grammar
    will refuse (a DROP with CASCADE, say) names no table here."""
    found: dict[str, list[str]] = {"dropped": [], "created": []}
    for statement in statements:
        named = _statement_table(statement.tokens)
        if named is not None:
            found[named[0]].append(named[1])
    if (
        sorted(found["dropped"]) != sorted(tables.dropped)
        or sorted(found["created"]) != sorted(tables.created)
        or PROTECTED_TABLES & {*tables.dropped, *tables.created}
    ):
        raise PgMigrationError("invalid_manifest")


def _step_targets(t: tuple[Token, ...]) -> set[str]:
    """Every existing relation a step statement acts on or attaches to, by
    the grammar's own parse and name folding, as ``<schema>.<name>``: an
    index's table (``CREATE [UNIQUE] INDEX ... ON``), a trigger's table
    (``CREATE TRIGGER ... ON``), an insert's table (``INSERT INTO``) and
    every foreign key's target (``REFERENCES``, in any statement: a key
    locks the referenced table and adds the engine's own triggers to it).
    A step's own CREATE TABLE and DROP TABLE are ``_check_step_tables``'s;
    CREATE SCHEMA and CREATE FUNCTION name no relation."""
    targets: set[str] = set()

    def qualified(at: int) -> None:
        if _cairn_name(t, at):
            targets.add(f"{_name(t, at)}.{_name(t, at + 2)}")

    if _word(t, 0, "create") and (
        _word(t, 1, "index") or (_word(t, 1, "unique") and _word(t, 2, "index"))
    ):
        at = 3 if _word(t, 1, "unique") else 2
        if _word(t, at + 1, "on"):
            qualified(at + 2)
    if _word(t, 0, "create") and _word(t, 1, "trigger"):
        on = next((p for p in _top_level(t, 3) if _word(t, p, "on")), None)
        if on is not None:
            qualified(on + 1)
    if _word(t, 0, "insert") and _word(t, 1, "into"):
        qualified(2)
    for position in range(len(t)):
        if _word(t, position, "references"):
            qualified(position + 1)
    return targets


def _check_targets(statements: tuple[Statement, ...]) -> None:
    """No step statement acts on or attaches to a ``PROTECTED_TABLES``
    table (``_step_targets``): ``forbidden_migration_sql`` at load, before
    anything connects. The baseline, which makes these tables, their
    triggers and their first rows, is not held to this, nor is
    ``_ACTIVATION_GUARD_STEP``. A test seam."""
    for statement in statements:
        if _step_targets(statement.tokens) & PROTECTED_TABLES:
            raise PgMigrationError("forbidden_migration_sql")


def _step_tables(raw: object) -> StepTables:
    """``{"dropped": [...], "created": [...]}``, each a list of distinct
    ``cairn.<name>`` or ``cairn_index.<name>``, no name in both."""
    if not isinstance(raw, dict) or set(raw) != _TABLES_KEYS:
        raise PgMigrationError("invalid_manifest")
    lists = cast(dict[str, object], raw)
    named: dict[str, tuple[str, ...]] = {}
    for key in sorted(_TABLES_KEYS):
        value = lists[key]
        if not isinstance(value, list) or not all(
            isinstance(item, str) and _QUALIFIED_TABLE.match(item)
            for item in cast(list[object], value)
        ):
            raise PgMigrationError("invalid_manifest")
        names = tuple(cast(list[str], value))
        if len(set(names)) != len(names):
            raise PgMigrationError("invalid_manifest")
        named[key] = names
    if set(named["dropped"]) & set(named["created"]):
        raise PgMigrationError("invalid_manifest")
    return StepTables(dropped=named["dropped"], created=named["created"])


def _roles(raw: object) -> Roles:
    if not isinstance(raw, dict) or set(raw) != _ROLE_KEYS:
        raise PgMigrationError("invalid_manifest")
    names = cast(dict[str, object], raw)
    if not all(
        isinstance(value, str)
        and _ROLE_NAME.fullmatch(value)
        and not value.startswith("pg_")
        for value in names.values()
    ):
        raise PgMigrationError("invalid_manifest")
    if len(set(names.values())) != len(names):
        raise PgMigrationError("invalid_manifest")
    return Roles(
        owner=cast(str, names["owner"]),
        app=cast(str, names["app"]),
        backup=cast(str, names["backup"]),
    )


# --- Splitting ------------------------------------------------------------------

# PostgreSQL's identifier characters: ASCII letters, digits, underscore and
# every non-ASCII character; '$' continues an identifier but cannot start one.
# The splitter reads token boundaries exactly as the server does and then
# refuses any word or dollar tag holding a non-ASCII character: outside
# string literals, quoted identifiers, dollar-quoted strings and comments,
# a migration is ASCII. Every rule here is an explicit ASCII one: the
# server's whitespace is the six characters of _WHITESPACE and its folding
# is ASCII, so no Unicode-aware str method (strip, split, isspace, lower
# and their kind) may classify or change migration text.
_IDENT_START = r"A-Za-z_\u0080-\U0010ffff"
_IDENT_CONT = _IDENT_START + r"0-9$"
_WORD = re.compile(f"[{_IDENT_START}][{_IDENT_CONT}]*")
_DOLLAR_TAG = re.compile(f"\\$(?:[{_IDENT_START}][{_IDENT_START}0-9]*)?\\$")
_PARAM = re.compile(r"\$[0-9]+")
_NUMBER = re.compile(
    r"0[xX][0-9A-Fa-f_]+|0[oO][0-7_]+|0[bB][01_]+"
    r"|(?:[0-9][0-9_]*(?:\.[0-9_]*)?|\.[0-9][0-9_]*)(?:[eE][+-]?[0-9]+)?"
)
_OPERATOR_CHARACTERS = frozenset("+-*/<>=~!@#%^&|`?")
_PUNCTUATION = frozenset("(),;[]:.")
_WHITESPACE = frozenset(" \t\n\r\f\v")
_NEWLINES = "\n\r"
# Every C0 and C1 control character and DEL, except tab, LF and CR. Form
# feed and vertical tab are whitespace to the server, but no baseline needs
# them, and refusing them leaves one meaning for every character kept.
_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
# The prefixes of a string literal (scan.l): E'' takes backslash escapes;
# B'' and X'' end at the first quote, as the server ends them, so a doubled
# quote in one reads as two literals there and here alike; N'' is standard.
_STRING_PREFIXES = {"e": "escape", "b": "bits", "x": "bits", "n": "standard"}
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


@dataclass(frozen=True, slots=True)
class Token:
    """``kind`` is word, quoted, string, dollar, number, param, operator or
    punct. ``value`` is a word folded to lower case (ASCII only, as the
    server folds it), a quoted identifier unescaped, or the text itself."""

    kind: str
    text: str
    value: str


@dataclass(frozen=True, slots=True)
class Statement:
    text: str
    tokens: tuple[Token, ...]


def split_statements(sql: str) -> tuple[Statement, ...]:
    """Splits on every ``;`` outside a string literal (with
    ``standard_conforming_strings`` on, so a backslash escapes only in an
    ``E''`` string), a quoted identifier, a dollar-quoted string and a line
    or nested block comment. A statement's text runs from after the
    previous ``;`` to before its own, less the server's own whitespace (the
    six characters of ``_WHITESPACE``, and only those) at either end: it is
    the text its tokens were read from, byte for byte, which is what the
    server receives; nothing a token or comment holds is removed. A word or
    dollar tag holding a non-ASCII character is ``forbidden_migration_sql``:
    the server would read it as an identifier, but the baseline needs none,
    and refusing it leaves no character whose class the splitter and the
    server could disagree on. An empty statement, an
    unterminated quote or comment, a character outside the lexicon, a NUL,
    and anything but whitespace and comments after the last ``;`` are
    ``invalid_migration_sql``, and so is any control character other than
    tab, line feed and carriage return. A line comment ends at a line feed
    or a carriage return, as the server's scanner ends it. A string literal
    continued on another line (``'a'``, whitespace holding a line break,
    ``'b'``), which the server joins into one literal in the first one's
    mode, is ``forbidden_migration_sql``: the baseline needs none."""
    if _CONTROL.search(sql):
        raise PgMigrationError("invalid_migration_sql")
    statements: list[Statement] = []
    tokens: list[Token] = []
    start = 0
    for token, end in _tokens(sql):
        if token.kind == "punct" and token.text == ";":
            if not tokens:
                raise PgMigrationError("invalid_migration_sql")
            statements.append(Statement(_trimmed(sql, start, end - 1), tuple(tokens)))
            tokens = []
            start = end
        else:
            tokens.append(token)
    if tokens or not statements:
        raise PgMigrationError("invalid_migration_sql")
    return tuple(statements)


def _trimmed(sql: str, start: int, stop: int) -> str:
    """``sql[start:stop]`` without the server's whitespace at either end:
    an explicit ASCII rule, where ``str.strip`` would also remove a
    no-break space or an em space, which the server reads as part of an
    identifier."""
    while start < stop and sql[start] in _WHITESPACE:
        start += 1
    while stop > start and sql[stop - 1] in _WHITESPACE:
        stop -= 1
    return sql[start:stop]


def _tokens(sql: str) -> Iterator[tuple[Token, int]]:
    """Each token and the offset just after it; comments are skipped."""
    index, length = 0, len(sql)
    while index < length:
        character = sql[index]
        if character in _WHITESPACE:
            index += 1
            continue
        if sql.startswith("--", index):
            index = _line_comment_end(sql, index)
            continue
        if sql.startswith("/*", index):
            index = _block_comment_end(sql, index)
            continue
        start = index
        if character == "'":
            index = _quoted_end(sql, index, "'", mode="standard")
            _refuse_continuation(sql, index)
            yield Token("string", sql[start:index], sql[start:index]), index
            continue
        if character == '"':
            index = _quoted_end(sql, index, '"', mode="standard")
            inner = sql[start + 1 : index - 1]
            if not inner:
                raise PgMigrationError("invalid_migration_sql")
            yield Token("quoted", sql[start:index], inner.replace('""', '"')), index
            continue
        if character == "$":
            tag = _DOLLAR_TAG.match(sql, index)
            if tag is not None:
                if not tag[0].isascii():
                    raise PgMigrationError("forbidden_migration_sql")
                close = sql.find(tag[0], tag.end())
                if close < 0:
                    raise PgMigrationError("invalid_migration_sql")
                index = close + len(tag[0])
                yield Token("dollar", sql[start:index], sql[start:index]), index
                continue
            param = _PARAM.match(sql, index)
            if param is None:
                raise PgMigrationError("invalid_migration_sql")
            index = param.end()
            yield Token("param", param[0], param[0]), index
            continue
        word = _WORD.match(sql, index)
        if word is not None:
            if not word[0].isascii():
                raise PgMigrationError("forbidden_migration_sql")
            index = word.end()
            folded = word[0].translate(_ASCII_LOWER)
            if folded in _STRING_PREFIXES and sql.startswith("'", index):
                index = _quoted_end(sql, index, "'", mode=_STRING_PREFIXES[folded])
                _refuse_continuation(sql, index)
                yield Token("string", sql[start:index], sql[start:index]), index
                continue
            if folded == "u" and sql.startswith(("&'", '&"'), index):
                # U&'' and U&"": their escapes, and UESCAPE, decode after the
                # scanner, so the text here would not be the name the server
                # reads. The baseline needs neither.
                raise PgMigrationError("invalid_migration_sql")
            yield Token("word", word[0], folded), index
            continue
        number = _NUMBER.match(sql, index)
        if number is not None and number.end() > index:
            index = number.end()
            yield Token("number", number[0], number[0]), index
            continue
        if character in _OPERATOR_CHARACTERS:
            index += 1
            while (
                index < length
                and sql[index] in _OPERATOR_CHARACTERS
                and not sql.startswith("--", index)
                and not sql.startswith("/*", index)
            ):
                index += 1
            text = sql[start:index]
            yield Token("operator", text, text), index
            continue
        if character in _PUNCTUATION:
            index += 2 if sql.startswith("::", index) else 1
            text = sql[start:index]
            yield Token("punct", text, text), index
            continue
        raise PgMigrationError("invalid_migration_sql")


def _block_comment_end(sql: str, index: int) -> int:
    depth = 0
    while index < len(sql):
        if sql.startswith("/*", index):
            depth += 1
            index += 2
        elif sql.startswith("*/", index):
            depth -= 1
            index += 2
            if depth == 0:
                return index
        else:
            index += 1
    raise PgMigrationError("invalid_migration_sql")


def _line_comment_end(sql: str, index: int) -> int:
    """The offset after the line feed or carriage return that ends the line
    comment at ``index`` (scan.l: ``non_newline [^\\n\\r]``)."""
    while index < len(sql) and sql[index] not in _NEWLINES:
        index += 1
    return min(index + 1, len(sql))


def _refuse_continuation(sql: str, index: int) -> None:
    """Refuses a string literal ending at ``index`` that the next line
    continues: whitespace and comments holding a line break, then a quote.
    The server reads that as one literal in the first one's mode, so an
    ``E''`` string would read the next quote's text with escapes. Block
    comments, which the server does not let stand in a continuation, are
    refused here too."""
    broken = False
    length = len(sql)
    while index < length:
        if sql[index] in _WHITESPACE:
            broken = broken or sql[index] in _NEWLINES
            index += 1
        elif sql.startswith("--", index):
            index = _line_comment_end(sql, index)
            broken = True
        elif sql.startswith("/*", index):
            end = _block_comment_end(sql, index)
            broken = broken or any(c in _NEWLINES for c in sql[index:end])
            index = end
        else:
            break
    if broken and sql.startswith("'", index):
        raise PgMigrationError("forbidden_migration_sql")


def _quoted_end(sql: str, index: int, quote: str, *, mode: str) -> int:
    """The offset after the closing ``quote`` of the quoted text opening at
    ``index``. In ``standard`` and ``escape`` mode a doubled quote stands
    for itself; in ``escape`` mode a backslash also escapes the next
    character; in ``bits`` mode the first quote closes."""
    index += 1
    while index < len(sql):
        character = sql[index]
        if mode == "escape" and character == "\\":
            index += 2
        elif character == quote:
            if mode != "bits" and sql.startswith(quote, index + 1):
                index += 2
            else:
                return index + 1
        else:
            index += 1
    raise PgMigrationError("invalid_migration_sql")


# --- The allowlist ------------------------------------------------------------------

# The forms the baseline uses and no others (plan, "PR B: answers to the
# open findings", scoped review rounds 1 and 2). A later amendment that
# needs another form adds it here in a reviewed change.
_INSERT_TABLES = frozenset({"store_marker", "instance_gate"})
# The tables whose columns are of pgvector's type (slice 6, design note 1,
# decision 4; recall v2's question vectors): their CREATE TABLE alone runs
# with the extension's schema on the search path.
VECTOR_TABLES: Final = frozenset(
    {
        ("cairn_index", "fact_state"),
        ("cairn_index", "fact_chunk"),
        ("cairn_index", "fact_question"),
    }
)
_LANGUAGES = frozenset({"sql", "plpgsql"})
_VALUE_WORDS = frozenset({"null", "true", "false"})
# The settings a function may pin with SET, the two the baseline uses, each
# with the one value it uses, as tokens. Any other setting (role,
# session_replication_role and the rest) or value would change the
# identity or the rules a function runs under. The runner's confirmation
# reads the same two back from pg_proc.proconfig.
_FUNCTION_SETTINGS = {
    "search_path": ("pg_catalog", ",", "pg_temp"),
    "standard_conforming_strings": ("on",),
}
FUNCTION_CONFIG = frozenset(
    {"search_path=pg_catalog, pg_temp", "standard_conforming_strings=on"}
)


_KINDS = frozenset({"baseline", "step"})


def check_statement(tokens: tuple[Token, ...], kind: str = "baseline") -> None:
    """Refuses, with ``forbidden_migration_sql``, a statement that matches
    none of the allowlisted forms of its resource's ``kind``. A baseline
    has the forms below; a step has those and exactly one more,
    ``DROP TABLE <cairn|cairn_index>.<name>``: one table, no ``IF EXISTS``,
    no ``CASCADE`` (nor ``RESTRICT``, the default, written out)."""
    if kind not in _KINDS:
        raise ValueError("a migration's kind is baseline or step")
    if kind == "step" and _drop_table(tokens):
        return
    if not _allowed(tokens) or not _references_stay_inside(tokens):
        raise PgMigrationError("forbidden_migration_sql")


def _drop_table(t: tuple[Token, ...]) -> bool:
    return (
        len(t) == 5
        and _word(t, 0, "drop")
        and _word(t, 1, "table")
        and _cairn_name(t, 2)
    )


def _allowed(t: tuple[Token, ...]) -> bool:
    if _word(t, 0, "create"):
        if _word(t, 1, "schema"):
            return len(t) == 3 and _name(t, 2) in SCHEMAS
        if _word(t, 1, "table"):
            return _create_table(t)
        if _word(t, 1, "index") or (_word(t, 1, "unique") and _word(t, 2, "index")):
            return _create_index(t)
        if _word(t, 1, "function"):
            return _create_function(t)
        if _word(t, 1, "trigger"):
            return _create_trigger(t)
        return False
    if _word(t, 0, "insert") and _word(t, 1, "into"):
        return _insert(t)
    return False


def _word(t: tuple[Token, ...], index: int, *values: str) -> bool:
    return index < len(t) and t[index].kind == "word" and t[index].value in values


def _punct(t: tuple[Token, ...], index: int, value: str) -> bool:
    return index < len(t) and t[index].kind == "punct" and t[index].text == value


def _name(t: tuple[Token, ...], index: int) -> str | None:
    if index < len(t) and t[index].kind in ("word", "quoted"):
        return t[index].value
    return None


def _cairn_name(t: tuple[Token, ...], index: int) -> bool:
    """``<schema>.<name>`` at ``index``, the schema one of the two."""
    return (
        _name(t, index) in SCHEMAS
        and _punct(t, index + 1, ".")
        and _name(t, index + 2) is not None
    )


def _closing(t: tuple[Token, ...], index: int) -> int | None:
    """The index of the bracket closing the one at ``index``."""
    depth = 0
    for position in range(index, len(t)):
        if t[position].kind != "punct":
            continue
        if t[position].text in ("(", "["):
            depth += 1
        elif t[position].text in (")", "]"):
            depth -= 1
            if depth == 0:
                return position
    return None


def _top_level(t: tuple[Token, ...], start: int) -> Iterator[int]:
    """The indices from ``start`` that are outside every bracket."""
    depth = 0
    for position in range(start, len(t)):
        token = t[position]
        if token.kind == "punct" and token.text in ("(", "["):
            depth += 1
        elif token.kind == "punct" and token.text in (")", "]"):
            depth -= 1
        elif depth == 0:
            yield position


def _create_table(t: tuple[Token, ...]) -> bool:
    # CREATE TABLE <schema>.<name> (…) and nothing after the list: that
    # refuses AS <query>, INHERITS, PARTITION, TABLESPACE, WITH, USING and
    # ON COMMIT; TEMP and UNLOGGED cannot stand between CREATE and TABLE.
    if not (_cairn_name(t, 2) and _punct(t, 5, "(")):
        return False
    close = _closing(t, 5)
    if close != len(t) - 1:
        return False
    # USING INDEX TABLESPACE puts a constraint's index in another
    # tablespace from inside the list.
    if any(_word(t, position, "tablespace") for position in range(len(t))):
        return False
    # LIKE as a table element copies another table's definition.
    depth = 0
    element_start = True
    for position in range(6, close):
        token = t[position]
        if element_start and depth == 0 and _word(t, position, "like"):
            return False
        element_start = False
        if token.kind == "punct" and token.text in ("(", "["):
            depth += 1
        elif token.kind == "punct" and token.text in (")", "]"):
            depth -= 1
        elif token.kind == "punct" and token.text == "," and depth == 0:
            element_start = True
    return True


def _create_index(t: tuple[Token, ...]) -> bool:
    # CREATE [UNIQUE] INDEX <name> ON <schema>.<table> …, the name given.
    at = 3 if _word(t, 1, "unique") else 2
    if _name(t, at) is None or not _word(t, at + 1, "on"):
        return False
    if not _cairn_name(t, at + 2):
        return False
    return not any(
        _word(t, position, "concurrently", "tablespace") for position in range(len(t))
    )


def _create_function(t: tuple[Token, ...]) -> bool:
    # CREATE FUNCTION <schema>.<name>(…): one LANGUAGE, sql or plpgsql,
    # never SECURITY DEFINER, and SET only for the settings allowed. OR
    # REPLACE cannot stand before FUNCTION.
    if not (_cairn_name(t, 2) and _punct(t, 5, "(")):
        return False
    close = _closing(t, 5)
    if close is None:
        return False
    outside = list(_top_level(t, close + 1))
    languages = [p for p in outside if _word(t, p, "language")]
    if len(languages) != 1 or _name(t, languages[0] + 1) not in _LANGUAGES:
        return False
    if not all(_function_setting(t, p) for p in outside if _word(t, p, "set")):
        return False
    return not any(_word(t, p, "definer") for p in outside)


def _function_setting(t: tuple[Token, ...], at: int) -> bool:
    """``SET <name> = <value>`` at ``at``, name and value exactly one of
    the allowed pairs, the value not continued by a comma or a dot."""
    name = _name(t, at + 1)
    if name not in _FUNCTION_SETTINGS:
        return False
    if not (
        _word(t, at + 2, "to")
        or (at + 2 < len(t) and t[at + 2].kind == "operator" and t[at + 2].text == "=")
    ):
        return False
    value = _FUNCTION_SETTINGS[name]
    end = at + 3 + len(value)
    if (
        tuple(
            token.value if token.kind in ("word", "punct") else None
            for token in t[at + 3 : end]
        )
        != value
    ):
        return False
    return not (_punct(t, end, ",") or _punct(t, end, "."))


def _create_trigger(t: tuple[Token, ...]) -> bool:
    # CREATE TRIGGER <name> … ON <schema>.<table> … EXECUTE FUNCTION
    # <schema>.<function>(…), ending there. CONSTRAINT and OR REPLACE cannot
    # stand before TRIGGER.
    if _name(t, 2) is None or _punct(t, 3, "."):
        return False
    outside = list(_top_level(t, 3))
    on = next((p for p in outside if _word(t, p, "on")), None)
    if on is None or not _cairn_name(t, on + 1):
        return False
    executes = [p for p in outside if _word(t, p, "execute")]
    if len(executes) != 1:
        return False
    execute = executes[0]
    if execute < on or not _word(t, execute + 1, "function"):
        return False
    if not (_cairn_name(t, execute + 2) and _punct(t, execute + 5, "(")):
        return False
    return _closing(t, execute + 5) == len(t) - 1


def _insert(t: tuple[Token, ...]) -> bool:
    # INSERT INTO cairn.store_marker or cairn.instance_gate, an optional
    # column list, and VALUES of constants only.
    if not (
        _name(t, 2) == "cairn" and _punct(t, 3, ".") and _name(t, 4) in _INSERT_TABLES
    ):
        return False
    at = 5
    if _punct(t, at, "("):
        close = _closing(t, at)
        if close is None or not all(
            t[p].kind in ("word", "quoted") or _punct(t, p, ",")
            for p in range(at + 1, close)
        ):
            return False
        at = close + 1
    if not _word(t, at, "values") or at + 1 >= len(t):
        return False
    return all(
        token.kind in ("number", "string")
        or (token.kind == "word" and token.value in _VALUE_WORDS)
        or (token.kind == "punct" and token.text in ("(", ")", ","))
        or (token.kind == "operator" and token.text in ("-", "+"))
        for token in t[at + 1 :]
    )


def _references_stay_inside(t: tuple[Token, ...]) -> bool:
    """Every REFERENCES target is written ``<schema>.<table>`` in one of
    the two schemas."""
    return all(
        _cairn_name(t, position + 1)
        for position in range(len(t))
        if _word(t, position, "references")
    )


# --- The runner --------------------------------------------------------------------


def migrate_catalogue(
    login: PgLogin,
    instance_id: UUID,
    clock: Callable[[], datetime],
    *,
    root: Path = _PACKAGED,
    initialise_existing: bool = False,
) -> Created | Current | Migrated:
    """On an empty database, the baseline, every step and the instance in
    one transaction: ``Created``. On a catalogue at an earlier packaged
    version, every pending step in one transaction: ``Migrated``; at the
    head, ``Current``. An existing catalogue must already have an instance
    unless the caller explicitly allows template initialisation."""
    return _run(
        login,
        root,
        clock,
        instance_id,
        apply=True,
        initialise_existing=initialise_existing,
    )


def apply_baseline(
    login: PgLogin,
    clock: Callable[[], datetime],
    *,
    root: Path = _PACKAGED,
) -> Created | Current | Migrated:
    """The baseline and every step without the instance, as the test
    template gets it, so that each clone can be initialised with its own
    identity and clock."""
    return _run(login, root, clock, None, apply=True)


def apply_baseline_held(
    connection: Connection,
    holder: tuple[int, str, str],
    clock: Callable[[], datetime],
    *,
    root: Path = _PACKAGED,
) -> Created:
    """The baseline and every step, in the caller's owner transaction, on a
    database that holds neither Cairn schema. The caller sets the lock
    timeout and holds the ownership lease on a separate connection. The
    runner proves its exact holder (``pg_lease.require_holder``) in place of
    the runner's try-lock, which that lease would refuse. A database holding
    the baseline is ``catalogue_present``: this never answers ``Current``.
    Nothing is committed here; the caller proves the holder again after its
    last write and commits, or rolls back on any error."""
    from cairn.catalogue.pg_lease import require_holder

    migration_set = load_pg_migration_set(root)
    _check_grammar(migration_set.migrations)
    now = _timestamp(clock())
    previous, _ = _migrate(
        connection,
        migration_set,
        now,
        None,
        apply=True,
        initialise_existing=False,
        lease=lambda held: require_holder(held, holder),
    )
    if previous != 0:
        raise PgMigrationError("catalogue_present")
    return Created(version=migration_set.head)


def apply_steps_held(
    connection: Connection,
    holder: tuple[int, str, str],
    from_version: int,
    clock: Callable[[], datetime],
    *,
    root: Path = _PACKAGED,
) -> Current | Migrated:
    """The steps after ``from_version``, in the caller's owner transaction,
    on a catalogue that holds exactly that packaged version: its definition
    digest that version's pin and its history that version's prefix, or
    ``catalogue_history_mismatch`` (another packaged version),
    ``catalogue_definition_mismatch`` or ``catalogue_schema_ahead``. Every
    pending step is applied and confirmed as ``migrate_catalogue`` applies
    it, and ``Current`` answers a catalogue already at the head. As
    ``apply_baseline_held``: the caller sets the lock timeout, holds the
    lease on a separate connection, proves the holder again after its last
    write and commits, or rolls back on any error. The connection must be
    inside the caller's open transaction (``caller_transaction_required``);
    the work runs in a savepoint of it, so a refusal leaves nothing behind
    for the caller to commit."""
    from cairn.catalogue.pg_lease import require_holder

    migration_set = load_pg_migration_set(root)
    if type(from_version) is not int or not 1 <= from_version <= migration_set.head:
        raise ValueError("from_version is a packaged schema version")
    _check_grammar(migration_set.migrations)
    now = _timestamp(clock())
    # On an idle connection psycopg's transaction() would be an outer
    # transaction that commits at its end, before the caller's own proof.
    if connection.info.transaction_status != psycopg.pq.TransactionStatus.INTRANS:
        raise PgMigrationError(
            "caller_transaction_required",
            "apply_steps_held runs inside the caller's open transaction",
        )
    # A savepoint on the caller's open transaction: any refusal rolls back
    # everything done here, so a caller that catches it and commits keeps
    # the catalogue exactly as it was, never a half-applied set of steps.
    with connection.transaction():
        previous, applied = _migrate(
            connection,
            migration_set,
            now,
            None,
            apply=True,
            initialise_existing=False,
            lease=lambda held: require_holder(held, holder),
            expected=from_version,
        )
    result = _result(migration_set, previous, applied)
    if isinstance(result, Created):
        # _migrate refuses an empty catalogue when a version is expected;
        # this keeps the refusal typed should that ever change.
        raise PgMigrationError("catalogue_not_migrated")
    return result


def initialise_instance(
    login: PgLogin,
    instance_id: UUID,
    now: datetime,
    *,
    root: Path = _PACKAGED,
) -> Current:
    """Create the instance metadata, audit head and activation receipt on
    a catalogue at the packaged head, when no instance has been recorded
    yet. One at an earlier version is ``catalogue_schema_behind``."""
    result = _run(
        login, root, lambda: now, instance_id, apply=False, initialise_existing=True
    )
    assert isinstance(result, Current)
    return result


def _result(
    migration_set: PgMigrationSet, previous: int, applied: tuple[str, ...]
) -> Created | Current | Migrated:
    head = migration_set.head
    if previous == 0:
        return Created(version=head)
    if not applied:
        return Current(version=head)
    return Migrated(previous_version=previous, version=head, applied=applied)


def _run(
    login: PgLogin,
    root: Path,
    clock: Callable[[], datetime],
    instance_id: UUID | None,
    *,
    apply: bool,
    initialise_existing: bool = False,
) -> Created | Current | Migrated:
    """Every statement the runner sends, and the commit, inside one closed
    mapping: a refusal is its own code; any other server error before the
    commit is ``migration_failed``, its cause kept, and the transaction is
    rolled back. At the commit, ``_commit_error`` decides between a refusal
    the server reported (``migration_failed``) and an outcome that cannot
    be known (``migration_outcome_unknown``)."""
    migration_set = load_pg_migration_set(root)
    _check_grammar(migration_set.migrations)
    now = _timestamp(clock())
    try:
        with connect(login, PgMigrationError, "migration_connection_failed") as (
            connection
        ):
            # BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE: a second
            # runner that waited on the lock must see what the first
            # committed, whatever the role's default isolation.
            connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            connection.read_only = False
            _session_opened(connection)
            committing = False
            try:
                with connection.transaction():
                    previous, applied = _migrate(
                        connection,
                        migration_set,
                        now,
                        instance_id,
                        apply=apply,
                        initialise_existing=initialise_existing,
                    )
                    _before_commit(connection)
                    committing = True
            except psycopg.Error as error:
                if committing:
                    raise _commit_error(connection, error) from error
                raise
    except PgMigrationError:
        raise
    except psycopg.Error as error:
        raise PgMigrationError("migration_failed", type(error).__name__) from error
    return _result(migration_set, previous, applied)


def _commit_error(connection: Connection, error: psycopg.Error) -> PgMigrationError:
    """The rule for an error at COMMIT. It is ``migration_failed``, the
    transaction known rolled back, only when the server answered the COMMIT
    with an error (the error carries a SQLSTATE), that SQLSTATE's class is
    not one of ``_UNCERTAIN_CLASSES``, and the connection is still open and
    not broken, idle outside a transaction: a deferred constraint (23xxx)
    or a serialisation failure (40xxx) reported at commit is such a
    refusal. Anything else, a lost connection above all, is
    ``migration_outcome_unknown``: the commit may have happened."""
    state = error.sqlstate
    if (
        state is not None
        and state[:2] not in _UNCERTAIN_CLASSES
        and not connection.closed
        and not connection.broken
        and connection.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    ):
        return PgMigrationError(
            "migration_failed", f"{_COMMIT_REFUSED}: {type(error).__name__}"
        )
    return PgMigrationError("migration_outcome_unknown", _OUTCOME_UNKNOWN)


def _migrate(
    connection: Connection,
    migration_set: PgMigrationSet,
    now: str,
    instance_id: UUID | None,
    *,
    apply: bool,
    initialise_existing: bool,
    lease: Callable[[Connection], None] | None = None,
    expected: int | None = None,
) -> tuple[int, tuple[str, ...]]:
    """The transaction's work, in order: the version the catalogue held (0
    when it held neither schema) and the names of the steps applied after
    it. ``lease`` proves a lease the caller already holds, in place of the
    runner's own try-lock (``apply_baseline_held``, ``apply_steps_held``);
    ``expected`` is the version the caller says the catalogue holds.

    On a catalogue that exists, the live definition digest must be one of
    the packaged versions' pins (``_held_version``) before the runner reads
    or writes any Cairn row, so that a drifted trigger, rule or policy there
    cannot run first; then the gate, then the recorded history, which must
    be exactly that version's packaged prefix. Each pending migration, on a
    fresh build the baseline first, is applied, confirmed and compared with
    its own pin (``_advance``) before its history row is written, so only
    pinned triggers fire for it; the instance is written last."""
    _pin_and_check(connection, migration_set.roles)
    if lease is None:
        connection.execute(
            "SELECT pg_catalog.set_config('lock_timeout', %s, true)", (LOCK_TIMEOUT,)
        )
    try:
        connection.execute(
            "SELECT pg_catalog.pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,)
        )
    except psycopg.errors.LockNotAvailable as error:
        raise PgMigrationError(
            "migration_lock_timeout",
            f"another session held the migration lock for {LOCK_TIMEOUT}",
        ) from error
    _check_owner(connection, migration_set.roles)
    if lease is None:
        _take_lease(connection)
    else:
        lease(connection)
    empty = _discover(connection, migration_set.roles)
    if empty and (not apply or expected is not None):
        raise PgMigrationError("catalogue_not_migrated")
    version = 0
    applied: tuple[str, ...] = ()
    if empty:
        applied = _advance(connection, migration_set, 0, now)
    else:
        version = _held_version(connection, migration_set)
        _drain_gate(connection)
        _check_history(connection, migration_set, version)
        if expected is not None and version != expected:
            raise PgMigrationError(
                "catalogue_history_mismatch",
                f"the catalogue holds schema version {version}, not {expected}",
            )
        if version < migration_set.head:
            if not apply:
                raise PgMigrationError("catalogue_schema_behind", BEHIND_REMEDY)
            applied = _advance(connection, migration_set, version, now)
    if instance_id is not None:
        _initialise(
            connection, str(instance_id), now, seed=empty or initialise_existing
        )
    if applied:
        # Each version was compared with its pin before its history row;
        # a trigger firing at that insert, or at the instance's, runs after.
        _check_head(connection, migration_set)
    return version, applied


def _check_head(connection: Connection, migration_set: PgMigrationSet) -> None:
    """Once every pending version is applied and recorded and the instance
    written, the live definition is still the head's pin; otherwise
    ``definition_digest_mismatch`` and the transaction (or, under
    ``apply_steps_held``, its savepoint) rolls back. A test seam."""
    if definition_digest(connection) != migration_set.definition_digest:
        raise PgMigrationError(
            "definition_digest_mismatch", "after the history was recorded"
        )


def _held_version(connection: Connection, migration_set: PgMigrationSet) -> int:
    """The packaged version whose pinned definition digest the live
    definition has. Otherwise the catalogue is ahead of this release, when
    its guarded claim (``claimed_version``) is past the head, and drifted
    in every other case."""
    live = definition_digest(connection)
    if live in migration_set.digests:
        return migration_set.digests.index(live) + 1
    claimed = claimed_version(connection, migration_set.roles.owner, migration_set)
    if claimed is not None and claimed > migration_set.head:
        raise PgMigrationError(
            "catalogue_schema_ahead",
            _AHEAD.format(claimed=claimed, head=migration_set.head),
        )
    raise PgMigrationError("catalogue_definition_mismatch", _RECREATE_DEFINITION)


def _advance(
    connection: Connection, migration_set: PgMigrationSet, version: int, now: str
) -> tuple[str, ...]:
    """Every migration after ``version``, in order, in the caller's
    transaction: its statements, the confirmations, its own pinned
    definition digest (else ``definition_digest_mismatch``, and the whole
    transaction rolls back) and its history row. The names applied."""
    extension = sound_extension(
        connection.execute(EXTENSION_STATE, {"app": migration_set.roles.app}).fetchall()
    )
    if extension is None:
        raise PgMigrationError("extension_invalid")
    applied: list[str] = []
    for migration, pinned in zip(
        migration_set.migrations, migration_set.digests, strict=True
    ):
        if migration.version <= version:
            continue
        # A fresh build makes every table it waits on, so no other session
        # can hold one: a lock timeout there stays migration_execution_failed.
        _apply(
            connection, migration, migration_set.roles, extension, existing=version > 0
        )
        _check_definition(connection, migration, pinned)
        _record(connection, migration, now)
        applied.append(migration.name)
    return tuple(applied)


# A guard read from the system catalogues alone, as NOT_OWNED is, before
# ``claimed_version`` reads cairn.schema_migrations on a catalogue whose
# definition is not a pinned one. It counts the table's three history
# columns, so 3 when the table is an ordinary (relkind 'r') heap table
# owned by the expected owner, with no rewrite rule, neither row-security
# flag nor any policy, and no inheritance link either way (a partition has
# one, its parent being partitioned, so ``pg_inherits`` covers
# ``relispartition``; a partitioned parent is relkind 'p'), each column
# stored (not generated), present and of the baseline's type: ``version``
# int8, ``name`` text and ``sql_sha256`` bytea, whose output routines are
# the server's own. ``heap`` is required as FOREIGN_ACCESS_METHOD requires
# it, so that no table access method's handler runs for the read; no other
# table access method exists on the test server, so that predicate is the
# one held by reading alone.
CLAIMED_GUARD: Final = """
SELECT pg_catalog.count(*) FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid OPERATOR(pg_catalog.=) c.relnamespace
JOIN pg_catalog.pg_roles r ON r.oid OPERATOR(pg_catalog.=) c.relowner
JOIN pg_catalog.pg_am a ON a.oid OPERATOR(pg_catalog.=) c.relam
JOIN pg_catalog.pg_attribute t ON t.attrelid OPERATOR(pg_catalog.=) c.oid
WHERE n.nspname OPERATOR(pg_catalog.=) 'cairn'::pg_catalog.name
AND c.relname OPERATOR(pg_catalog.=) 'schema_migrations'::pg_catalog.name
AND c.relkind OPERATOR(pg_catalog.=) 'r'::pg_catalog."char"
AND NOT c.relrowsecurity
AND NOT c.relforcerowsecurity
AND r.rolname::pg_catalog.text OPERATOR(pg_catalog.=) %(owner)s::pg_catalog.text
AND a.amname OPERATOR(pg_catalog.=) 'heap'::pg_catalog.name
AND NOT t.attisdropped
AND t.attgenerated OPERATOR(pg_catalog.=) ''::pg_catalog."char"
AND ((t.attname OPERATOR(pg_catalog.=) 'version'::pg_catalog.name
      AND t.atttypid OPERATOR(pg_catalog.=)
          'pg_catalog.int8'::pg_catalog.regtype::pg_catalog.oid)
  OR (t.attname OPERATOR(pg_catalog.=) 'name'::pg_catalog.name
      AND t.atttypid OPERATOR(pg_catalog.=)
          'pg_catalog.text'::pg_catalog.regtype::pg_catalog.oid)
  OR (t.attname OPERATOR(pg_catalog.=) 'sql_sha256'::pg_catalog.name
      AND t.atttypid OPERATOR(pg_catalog.=)
          'pg_catalog.bytea'::pg_catalog.regtype::pg_catalog.oid))
AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_rewrite w
    WHERE w.ev_class OPERATOR(pg_catalog.=) c.oid)
AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_policy p
    WHERE p.polrelid OPERATOR(pg_catalog.=) c.oid)
AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_inherits i
    WHERE i.inhrelid OPERATOR(pg_catalog.=) c.oid
    OR i.inhparent OPERATOR(pg_catalog.=) c.oid)
"""
CLAIMED_VERSION: Final = (
    "SELECT pg_catalog.max(m.version) FROM cairn.schema_migrations m"
)
# The recorded rows up to this release's head, for the comparison with its
# packaged ones; nothing past the head is read but the maximum above.
CLAIMED_PREFIX: Final = (
    "SELECT m.version, m.name, m.sql_sha256 FROM cairn.schema_migrations m "
    "WHERE m.version OPERATOR(pg_catalog.<=) %(head)s::pg_catalog.int8 "
    "ORDER BY m.version"
)


def claimed_version(
    connection: Connection, owner: str, migration_set: PgMigrationSet
) -> int | None:
    """The highest version ``cairn.schema_migrations`` records, when the
    table is the plain table the baseline makes, owned by ``owner``
    (``CLAIMED_GUARD``; explicit, as for ``first_not_owned``: the store's
    preflight runs as another role), and its rows 1 to this release's head
    are exactly the packaged ones (version, name, sql_sha256). None
    otherwise, or when the table is empty: the caller treats that as drift.
    Only a catalogue that grew from this release's history can be ahead of
    it."""
    if _one(connection, CLAIMED_GUARD, {"owner": owner})[0] != 3:
        return None
    claimed = _one(connection, CLAIMED_VERSION)[0]
    if claimed is None:
        return None
    rows = connection.execute(CLAIMED_PREFIX, {"head": migration_set.head}).fetchall()
    expected = [(m.version, m.name, m.sha256) for m in migration_set.migrations]
    recorded = []
    for version, name, digest in rows:
        # The guard pins the columns' types, not their nullability: a NULL
        # here is drift, not a value to convert.
        if version is None or name is None or digest is None:
            return None
        recorded.append((version, name, bytes(digest)))
    if recorded != expected:
        return None
    return int(claimed)


# The owner role's attributes, its memberships either way (a superuser as
# member of it excepted: a superuser can become any role regardless), and
# the owner of an existing cairn schema, by name.
_OWNER_STATE = """
SELECT r.rolcreaterole, r.rolcreatedb, r.rolreplication, r.rolbypassrls,
  (SELECT count(*) FROM pg_catalog.pg_auth_members m
     JOIN pg_catalog.pg_roles member ON member.oid = m.member
    WHERE m.member = r.oid OR (m.roleid = r.oid AND NOT member.rolsuper)),
  (SELECT pg_catalog.pg_get_userbyid(n.nspowner)::text
     FROM pg_catalog.pg_namespace n WHERE n.nspname = 'cairn')
FROM pg_catalog.pg_roles r WHERE r.rolname = %s
"""


def _check_owner(connection: Connection, roles: Roles) -> None:
    """The runner's own preflight, before it takes the lease or reads,
    applies or initialises anything (plan slice 4, PR D, Step 4): the owner
    role has none of CREATEROLE, CREATEDB, REPLICATION and BYPASSRLS
    (SUPERUSER is ``migration_role_is_superuser``, before this), takes part
    in no membership, and owns the ``cairn`` schema if one exists.
    Otherwise ``migration_owner_invalid``."""
    row = connection.execute(_OWNER_STATE, (roles.owner,)).fetchone()
    if row is None:
        raise PgMigrationError("migration_owner_invalid", "the owner role is missing")
    createrole, createdb, replication, bypassrls, memberships, schema_owner = row
    if (createrole, createdb, replication, bypassrls) != (False, False, False, False):
        raise PgMigrationError(
            "migration_owner_invalid",
            "the owner role has CREATEROLE, CREATEDB, REPLICATION or BYPASSRLS",
        )
    if memberships != 0:
        raise PgMigrationError(
            "migration_owner_invalid",
            "the owner role is a member of a role, or a role is a member of it",
        )
    if schema_owner is not None and schema_owner != roles.owner:
        raise PgMigrationError(
            "migration_owner_invalid",
            "the cairn schema is owned by another role: recreate the database",
        )


def _take_lease(connection: Connection) -> None:
    """The ownership lease, for this transaction: the runner changes or
    judges the catalogue, so it is an owner like any other, and runs
    beside none. Held by a server, a verifier or another command, it is
    ``catalogue_in_use`` at once; the runner does not wait for an owner
    to finish. Transaction-scoped, it ends with the runner's commit or
    rollback, which is exactly as long as the runner needs it, so the
    runner keeps no second connection for it."""
    held = _one(
        connection,
        "SELECT pg_catalog.pg_try_advisory_xact_lock(%s, %s)",
        LEASE_KEY,
    )[0]
    if not held:
        raise PgMigrationError(
            "catalogue_in_use",
            "another Cairn process owns this database: stop the server, or "
            "wait for the command that holds it",
        )


def _drain_gate(connection: Connection) -> None:
    """On a catalogue that exists, whose definition has just been shown to
    be the pinned one: the gate row, locked until the commit. A write that
    an earlier owner had admitted before its lease ended still holds the
    gate, and finishes first; none can begin while the runner works. The
    order is fixed, migration lock, lease, gate, and a writer takes the
    gate alone, so there is no cycle."""
    try:
        rows = connection.execute(
            "SELECT singleton FROM cairn.instance_gate FOR UPDATE"
        ).fetchall()
    except psycopg.errors.LockNotAvailable as error:
        raise PgMigrationError(
            "catalogue_in_use",
            f"a write transaction held the catalogue's gate for {LOCK_TIMEOUT}",
        ) from error
    if len(rows) != 1:
        raise PgMigrationError("catalogue_definition_mismatch", _RECREATE_DEFINITION)


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise PgMigrationError("invalid_clock")
    return canonical_timestamp(value)


def _one(connection: Connection, query: str, parameters: Any = None) -> Any:
    row = connection.execute(query, parameters).fetchone()
    assert row is not None
    return row


_PIN_PATH: Final = "SET LOCAL search_path = pg_catalog, pg_temp"
WRITE_TRANSACTION_TIMEOUT_MIN: Final = 10
# Ten minutes bounds a suspended client holding the lease. The pins follow
# the first round trip, so millisecond idle or transaction timeouts can fire first.
# With synchronous_commit on, a commit waits for any required synchronous
# standby, even if the stored setting was off.
MIGRATION_SESSION_PINS: Final = (
    "SET LOCAL statement_timeout = 0; "
    "SET LOCAL idle_in_transaction_session_timeout = 0; "
    f"SET LOCAL transaction_timeout = '{WRITE_TRANSACTION_TIMEOUT_MIN}min'; "
    "SET LOCAL jit = off; " + _PIN_PATH
)
MIGRATION_WRITE_PINS: Final = (
    MIGRATION_SESSION_PINS + "; SET LOCAL synchronous_commit = on; "
    "SET LOCAL quote_all_identifiers = off"
)


def pin_migration_transaction(connection: Connection, pins: str) -> None:
    """Send a phase's first pins. A transaction timer armed at BEGIN from a
    stored setting keeps running when a new positive value is set; only 0
    disarms it, after which the pins arm the ten-minute budget."""
    connection.execute("SET LOCAL transaction_timeout = 0; " + pins)


def ensure_lock_timeout(connection: Connection, default: str) -> None:
    """Install the transaction-local fallback if the timeout is disabled.
    The cursor is Psycopg's own, whatever factories the connection carries."""
    with psycopg.Cursor(connection, row_factory=tuple_row) as cursor:
        cursor.execute(
            "SELECT pg_catalog.set_config('lock_timeout', %s, true) "
            "WHERE pg_catalog.current_setting('lock_timeout') OPERATOR(pg_catalog.=) '0'",
            (default,),
        )


# Fix what baseline DDL builds and how its literals are read.
_PINS = (
    MIGRATION_WRITE_PINS + "; SET LOCAL standard_conforming_strings = on; "
    "SET LOCAL check_function_bodies = on; "
    "SET LOCAL default_tablespace = ''; "
    "SET LOCAL default_table_access_method = heap; "
    "SET LOCAL default_toast_compression = pglz; "
    "SET LOCAL transform_null_equals = off; "
    "SET LOCAL DateStyle = 'ISO, MDY'; "
    "SET LOCAL IntervalStyle = postgres; "
    "SET LOCAL TimeZone = 'UTC'"
)


def _pin_and_check(connection: Connection, roles: Roles) -> None:
    """The session is pinned first, so that no setting of the role or the
    database changes what any later text means, the checks' own included;
    then one read answers every check, taken in the plan's order: the
    server, the identity, CREATE, and the pinned session read back, with
    the transaction's isolation and the replication role, which a role
    setting could make ``replica`` and so switch every trigger off. A
    temporary schema, which a session that has used one holds, fails the
    search path check; the runner's own fresh session has none."""
    pin_migration_transaction(connection, _PINS)
    (
        encoding,
        session,
        current,
        superuser,
        create,
        schemas,
        conforming,
        bodies,
        isolation,
        read_only,
        replication,
    ) = _one(
        connection,
        "SELECT pg_catalog.current_setting('server_encoding'), "
        "session_user::text, current_user::text, "
        "(SELECT r.rolsuper FROM pg_catalog.pg_roles r "
        " WHERE r.rolname = current_user), "
        "pg_catalog.has_database_privilege("
        " current_user, pg_catalog.current_database(), 'CREATE'), "
        "pg_catalog.current_schemas(true)::text[], "
        "pg_catalog.current_setting('standard_conforming_strings'), "
        "pg_catalog.current_setting('check_function_bodies'), "
        "pg_catalog.current_setting('transaction_isolation'), "
        "pg_catalog.current_setting('transaction_read_only'), "
        "pg_catalog.current_setting('session_replication_role')",
    )
    # A SQL_ASCII database gives psycopg bytes, never the string "UTF8".
    if encoding != "UTF8":
        raise PgMigrationError("server_encoding_not_utf8")
    if superuser is not False:
        raise PgMigrationError("migration_role_is_superuser")
    if session != roles.owner or current != roles.owner:
        raise PgMigrationError("migration_role_mismatch")
    if create is not True:
        raise PgMigrationError("database_create_missing")
    if schemas != ["pg_catalog"]:
        raise PgMigrationError("search_path_unsafe")
    if (conforming, bodies, isolation, read_only) != (
        "on",
        "on",
        "read committed",
        "off",
    ):
        raise PgMigrationError("session_settings_unsafe")
    if replication != "origin":
        raise PgMigrationError("session_settings_unsafe", "session_replication_role")


# The first of the two schemas, or of the relations in them, that the
# expected owner role does not own. Catalogues only, every operator and
# type named in pg_catalog, so that the store's preflight, which runs as
# cairn_app and judges a catalogue before anything of it is trusted, can
# send it too (catalogue/pg_startup.py). A missing owner role owns nothing.
NOT_OWNED: Final = """
SELECT n.nspname::pg_catalog.text FROM pg_catalog.pg_namespace n
WHERE n.nspname::pg_catalog.text OPERATOR(pg_catalog.=)
      ANY (%(schemas)s::pg_catalog.text[])
AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles r
    WHERE r.oid OPERATOR(pg_catalog.=) n.nspowner
    AND r.rolname::pg_catalog.text OPERATOR(pg_catalog.=) %(owner)s::pg_catalog.text)
UNION ALL
SELECT n.nspname::pg_catalog.text OPERATOR(pg_catalog.||) '.'::pg_catalog.text
       OPERATOR(pg_catalog.||) c.relname::pg_catalog.text
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n
  ON n.oid OPERATOR(pg_catalog.=) c.relnamespace
WHERE n.nspname::pg_catalog.text OPERATOR(pg_catalog.=)
      ANY (%(schemas)s::pg_catalog.text[])
AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles r
    WHERE r.oid OPERATOR(pg_catalog.=) c.relowner
    AND r.rolname::pg_catalog.text OPERATOR(pg_catalog.=) %(owner)s::pg_catalog.text)
ORDER BY 1 LIMIT 1
"""

# The first relation in the two schemas whose access method is not a
# built-in one the baseline uses: ``heap`` for every table, TOAST-bearing
# or not, and ``btree`` or ``gin`` for every index (``gin`` for the Attic's
# search vectors, slice 5; an access method's name is unique, and both are
# the server's own). Which index uses which method is the definition
# digest's to pin. Raw rows only: no deparser, and no table's own handler,
# runs before this. Named in pg_catalog as above.
FOREIGN_ACCESS_METHOD: Final = """
SELECT n.nspname::pg_catalog.text OPERATOR(pg_catalog.||) '.'::pg_catalog.text
       OPERATOR(pg_catalog.||) c.relname::pg_catalog.text,
       a.amname::pg_catalog.text
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid OPERATOR(pg_catalog.=) c.relnamespace
JOIN pg_catalog.pg_am a ON a.oid OPERATOR(pg_catalog.=) c.relam
WHERE n.nspname::pg_catalog.text OPERATOR(pg_catalog.=)
      ANY (%(schemas)s::pg_catalog.text[])
AND a.amname::pg_catalog.text OPERATOR(pg_catalog.<>) ALL (CASE
    WHEN c.relkind OPERATOR(pg_catalog.=) ANY (ARRAY['i', 'I']::pg_catalog."char"[])
    THEN ARRAY['btree', 'gin']::pg_catalog.text[]
    ELSE ARRAY['heap']::pg_catalog.text[] END)
ORDER BY 1 LIMIT 1
"""


# pgvector, where the DBA put it (slice 6, design note 1, decisions 4 to 7):
# the extension's schema by name, as quote_ident gives it and as an element
# of a name[] prints it (an effective path's own form), its version, the
# OID of its member type vector, CREATE on the schema for the application
# role and for PUBLIC, and how many routines, operators and types in the
# schema are not members of it (a relation's row type and its array
# excepted). Every column is text, so the runner, the preflight and the
# store, whose own read is in text, read it alike. Catalogues only, every
# operator named in pg_catalog, sent under pg_catalog, pg_temp, as NOT_OWNED
# is. One row when the extension is installed, none otherwise. The store
# fills %(app)s with current_user, its own role.
EXTENSION_STATE: Final = """
WITH e AS (
    SELECT x.oid, x.extnamespace, x.extversion FROM pg_catalog.pg_extension x
    WHERE x.extname OPERATOR(pg_catalog.=) 'vector'::pg_catalog.name
), m AS (
    SELECT d.classid, d.objid FROM pg_catalog.pg_depend d JOIN e
      ON d.refobjid OPERATOR(pg_catalog.=) e.oid
    WHERE d.refclassid OPERATOR(pg_catalog.=)
          'pg_catalog.pg_extension'::pg_catalog.regclass
    AND d.deptype OPERATOR(pg_catalog.=) 'e'::pg_catalog."char"
)
SELECT n.nspname::pg_catalog.text,
  pg_catalog.quote_ident(n.nspname::pg_catalog.text),
  ARRAY[n.nspname]::pg_catalog.text,
  e.extversion,
  (SELECT t.oid FROM pg_catalog.pg_type t JOIN m
     ON m.objid OPERATOR(pg_catalog.=) t.oid
    AND m.classid OPERATOR(pg_catalog.=) 'pg_catalog.pg_type'::pg_catalog.regclass
    WHERE t.typname OPERATOR(pg_catalog.=) 'vector'::pg_catalog.name
    AND t.typnamespace OPERATOR(pg_catalog.=) n.oid)::pg_catalog.text,
  pg_catalog.has_schema_privilege(%(app)s::pg_catalog.text, n.oid,
    'CREATE'::pg_catalog.text)::pg_catalog.text,
  pg_catalog.has_schema_privilege('public'::pg_catalog.text, n.oid,
    'CREATE'::pg_catalog.text)::pg_catalog.text,
  ((SELECT pg_catalog.count(*) FROM pg_catalog.pg_proc p
     WHERE p.pronamespace OPERATOR(pg_catalog.=) n.oid
     AND NOT EXISTS (SELECT 1 FROM m
       WHERE m.classid OPERATOR(pg_catalog.=) 'pg_catalog.pg_proc'::pg_catalog.regclass
       AND m.objid OPERATOR(pg_catalog.=) p.oid))
   OPERATOR(pg_catalog.+) (SELECT pg_catalog.count(*) FROM pg_catalog.pg_operator o
     WHERE o.oprnamespace OPERATOR(pg_catalog.=) n.oid
     AND NOT EXISTS (SELECT 1 FROM m
       WHERE m.classid OPERATOR(pg_catalog.=)
             'pg_catalog.pg_operator'::pg_catalog.regclass
       AND m.objid OPERATOR(pg_catalog.=) o.oid))
   OPERATOR(pg_catalog.+) (SELECT pg_catalog.count(*) FROM pg_catalog.pg_type y
     WHERE y.typnamespace OPERATOR(pg_catalog.=) n.oid
     AND y.typrelid OPERATOR(pg_catalog.=) 0::pg_catalog.oid
     AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_type r
       WHERE r.oid OPERATOR(pg_catalog.=) y.typelem
       AND r.typrelid OPERATOR(pg_catalog.<>) 0::pg_catalog.oid)
     AND NOT EXISTS (SELECT 1 FROM m
       WHERE m.classid OPERATOR(pg_catalog.=) 'pg_catalog.pg_type'::pg_catalog.regclass
       AND m.objid OPERATOR(pg_catalog.=) y.oid)))::pg_catalog.text
FROM e JOIN pg_catalog.pg_namespace n ON n.oid OPERATOR(pg_catalog.=) e.extnamespace
"""
EXTENSION_VERSION: Final = "0.8.7"
_EXTENSION_SCHEMA = re.compile(r"[a-z_][a-z0-9_]{0,62}\Z")
_RESERVED_SCHEMAS = frozenset(
    {"pg_catalog", "cairn", "cairn_index", "information_schema"}
)


@dataclass(frozen=True, slots=True)
class Extension:
    """pgvector's schema, as ``EXTENSION_STATE`` gave it: its name, its
    ``quote_ident`` form for a search path, its form as an element of the
    effective path's read-back, and the OID of the type ``vector``."""

    schema: str
    quoted: str
    element: str
    vector_type: int


def valid_extension_schema(name: str) -> bool:
    """A schema name pgvector may have: ``[a-z_][a-z0-9_]{0,62}``, and
    neither a Cairn schema, ``information_schema`` nor a ``pg_`` name."""
    return (
        _EXTENSION_SCHEMA.match(name) is not None
        and name not in _RESERVED_SCHEMAS
        and not name.startswith("pg_")
    )


def sound_extension(rows: list[Any]) -> Extension | None:
    """The extension's place from ``EXTENSION_STATE``'s rows, or None
    unless every rule holds: exactly one ``vector``, at
    ``EXTENSION_VERSION``, with its member type; a schema name that
    ``valid_extension_schema`` accepts; no CREATE on it for the
    application role or PUBLIC; and nothing in it but pgvector."""
    if len(rows) != 1:
        return None
    schema, quoted, array, version, vector, app_create, public_create, foreign = rows[0]
    if (
        version != EXTENSION_VERSION
        or vector is None
        or not valid_extension_schema(schema)
        or (app_create, public_create, foreign) != ("false", "false", "0")
    ):
        return None
    return Extension(schema, quoted, array[1:-1], int(vector))


def first_not_owned(connection: Connection, owner: str) -> str | None:
    """The first Cairn schema, or relation in one, that ``owner`` does not
    own, by name; None when every one is. The definition digest leaves
    ownership out, and a table another role owns applies its row-security
    policies to the owner role's reads. ``owner`` is the expected owner,
    explicit: the runner's session is that role, the store's preflight's is
    not (plan slice 4, PR D, G5)."""
    row = connection.execute(
        NOT_OWNED, {"schemas": list(SCHEMAS), "owner": owner}
    ).fetchone()
    return None if row is None else str(row[0])


def first_foreign_access_method(connection: Connection) -> tuple[str, str] | None:
    """The first relation in the Cairn schemas, and its access method, that
    does not use a built-in one the baseline uses (``heap`` for tables,
    ``btree`` or ``gin`` for indexes); None when none does. The deparsers
    the digest calls open relations, and opening one can start its table
    access method's handler."""
    row = connection.execute(
        FOREIGN_ACCESS_METHOD, {"schemas": list(SCHEMAS)}
    ).fetchone()
    return None if row is None else (str(row[0]), str(row[1]))


def _discover(connection: Connection, roles: Roles) -> bool:
    """True when the database holds neither Cairn schema, read from the
    catalogues alone. A database holding one is ``catalogue_incomplete``;
    one holding both must have them and every relation in them owned by
    ``roles.owner`` (``first_not_owned``), and every relation in them must
    use a built-in access method the baseline uses
    (``first_foreign_access_method``), or it is
    ``catalogue_definition_mismatch`` naming the first object."""
    present = _one(
        connection,
        "SELECT (SELECT count(*) FROM pg_catalog.pg_namespace "
        "        WHERE nspname = ANY(%s))",
        (list(SCHEMAS),),
    )[0]
    if present == 0:
        return True
    if present != len(SCHEMAS):
        raise PgMigrationError(
            "catalogue_incomplete",
            "the database holds one Cairn schema and not the other: "
            "recreate the database",
        )
    foreign = first_not_owned(connection, roles.owner)
    if foreign is not None:
        raise PgMigrationError(
            "catalogue_definition_mismatch",
            f"{foreign} is not owned by the migration role: {_RECREATE_DEFINITION}",
        )
    method = first_foreign_access_method(connection)
    if method is not None:
        raise PgMigrationError(
            "catalogue_definition_mismatch",
            f"{method[0]} uses access method {method[1]}: {_RECREATE_DEFINITION}",
        )
    return False


def _check_history(
    connection: Connection, migration_set: PgMigrationSet, version: int
) -> None:
    """The recorded history is exactly the packaged prefix up to
    ``version``, the version whose pin the live definition has. Read only
    after the definition matched a pin, so that the history table is the
    pinned plain table, owned by the session's role, with no policy, rule
    or trigger to run."""
    rows = connection.execute(
        "SELECT version, name, sql_sha256 FROM cairn.schema_migrations ORDER BY version"
    ).fetchall()
    expected = [
        (m.version, m.name, m.sha256) for m in migration_set.migrations[:version]
    ]
    if [(row[0], row[1], bytes(row[2])) for row in rows] != expected:
        raise PgMigrationError("catalogue_history_mismatch", _RECREATE)


def _vector_table(statement: Statement) -> bool:
    """A CREATE TABLE of one of ``VECTOR_TABLES``, by its parsed name."""
    t = statement.tokens
    return (
        _word(t, 0, "create")
        and _word(t, 1, "table")
        and _cairn_name(t, 2)
        and (_name(t, 2), _name(t, 4)) in VECTOR_TABLES
    )


def _apply(
    connection: Connection,
    migration: PgMigration,
    roles: Roles,
    extension: Extension,
    *,
    existing: bool = False,
) -> None:
    """One migration's statements, then the pins again and the
    confirmations. A statement that waited past the lock timeout for a lock
    on a Cairn table (a ``pg_dump`` holds ACCESS SHARE on each, which a
    step's DROP TABLE waits for) is ``catalogue_in_use``."""
    before = _outside_state(connection, roles)
    # Only the vector tables' statements see the extension's schema, after
    # pg_catalog, so that their unqualified type resolves there; the path
    # is pinned back after each (design note 1, decision 4).
    widen = sql.SQL("SET LOCAL search_path = pg_catalog, {}, pg_temp").format(
        sql.Identifier(extension.schema)
    )
    try:
        # A pipeline sends every statement with the extended protocol, which
        # the server refuses for a text holding two commands: a splitter
        # mistake cannot run a statement the allowlist has not seen.
        with connection.pipeline():
            for statement in migration.statements:
                widened = _vector_table(statement)
                if widened:
                    connection.execute(widen)
                connection.execute(statement.text)
                if widened:
                    connection.execute(_PIN_PATH)
    except psycopg.Error as error:
        if existing and isinstance(error, psycopg.errors.LockNotAvailable):
            raise PgMigrationError("catalogue_in_use", _TABLE_LOCKED) from error
        raise PgMigrationError("migration_execution_failed") from error
    # A function the migration ran (a trigger on its INSERT) may have
    # changed a setting for the rest of the transaction.
    connection.execute(_PINS)
    _confirm(connection, before, roles, extension.vector_type)


def _record(connection: Connection, migration: PgMigration, now: str) -> None:
    connection.execute(
        "INSERT INTO cairn.schema_migrations "
        "(version, name, sql_sha256, applied_at) VALUES (%s, %s, %s, %s)",
        (migration.version, migration.name, migration.sha256, now),
    )


def _check_definition(
    connection: Connection, migration: PgMigration, pinned: str
) -> None:
    """The live definition digest, read on the runner's own connection
    inside its transaction once ``migration`` has been applied, equals the
    digest the manifest pins for that version; otherwise
    ``definition_digest_mismatch`` and the transaction rolls back. A test
    seam."""
    if definition_digest(connection) != pinned:
        raise PgMigrationError(
            "definition_digest_mismatch",
            f"after version {migration.version} ({migration.name})",
        )


# --- The confirmations ---------------------------------------------------------------

_FOREIGN_KEYS_LEAVING = """
SELECT count(*) FROM pg_catalog.pg_constraint k
JOIN pg_catalog.pg_class c ON c.oid = k.conrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_class r ON r.oid = k.confrelid
JOIN pg_catalog.pg_namespace rn ON rn.oid = r.relnamespace
WHERE k.contype = 'f' AND n.nspname = ANY(%(schemas)s)
  AND NOT rn.nspname = ANY(%(schemas)s)
"""

_TRIGGERS_LEAVING = """
SELECT count(*) FROM pg_catalog.pg_trigger g
JOIN pg_catalog.pg_class c ON c.oid = g.tgrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_proc p ON p.oid = g.tgfoid
JOIN pg_catalog.pg_namespace pn ON pn.oid = p.pronamespace
WHERE NOT g.tgisinternal AND n.nspname = ANY(%(schemas)s)
  AND NOT pn.nspname = ANY(%(schemas)s)
"""

# Every object of the two schemas, as (classid, objid) in pg_depend's and
# pg_shdepend's terms: the schemas, every catalogue with a namespace column,
# a Cairn relation's TOAST table and its index (in pg_toast), and the
# objects that hang off a Cairn relation without a namespace column.
_MEMBERS = """
WITH ns AS (
    SELECT oid FROM pg_catalog.pg_namespace WHERE nspname = ANY(%(schemas)s)
), members (classid, objid) AS (
    SELECT 'pg_catalog.pg_namespace'::pg_catalog.regclass::oid, oid FROM ns
    UNION ALL SELECT 'pg_catalog.pg_class'::pg_catalog.regclass::oid, oid
      FROM pg_catalog.pg_class WHERE relnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_class'::pg_catalog.regclass::oid, t.oid
      FROM pg_catalog.pg_class c JOIN pg_catalog.pg_class t ON t.oid = c.reltoastrelid
     WHERE c.relnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_class'::pg_catalog.regclass::oid, i.indexrelid
      FROM pg_catalog.pg_class c JOIN pg_catalog.pg_index i ON i.indrelid = c.reltoastrelid
     WHERE c.relnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_type'::pg_catalog.regclass::oid, oid
      FROM pg_catalog.pg_type WHERE typnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_proc'::pg_catalog.regclass::oid, oid
      FROM pg_catalog.pg_proc WHERE pronamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_constraint'::pg_catalog.regclass::oid, oid
      FROM pg_catalog.pg_constraint WHERE connamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_operator'::pg_catalog.regclass::oid, oid
      FROM pg_catalog.pg_operator WHERE oprnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_opclass'::pg_catalog.regclass::oid, oid
      FROM pg_catalog.pg_opclass WHERE opcnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_opfamily'::pg_catalog.regclass::oid, oid
      FROM pg_catalog.pg_opfamily WHERE opfnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_collation'::pg_catalog.regclass::oid, oid
      FROM pg_catalog.pg_collation WHERE collnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_conversion'::pg_catalog.regclass::oid, oid
      FROM pg_catalog.pg_conversion WHERE connamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_statistic_ext'::pg_catalog.regclass::oid, oid
      FROM pg_catalog.pg_statistic_ext WHERE stxnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_ts_config'::pg_catalog.regclass::oid, oid
      FROM pg_catalog.pg_ts_config WHERE cfgnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_ts_dict'::pg_catalog.regclass::oid, oid
      FROM pg_catalog.pg_ts_dict WHERE dictnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_ts_parser'::pg_catalog.regclass::oid, oid
      FROM pg_catalog.pg_ts_parser WHERE prsnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_ts_template'::pg_catalog.regclass::oid, oid
      FROM pg_catalog.pg_ts_template WHERE tmplnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_trigger'::pg_catalog.regclass::oid, g.oid
      FROM pg_catalog.pg_trigger g JOIN pg_catalog.pg_class c ON c.oid = g.tgrelid
     WHERE c.relnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_rewrite'::pg_catalog.regclass::oid, r.oid
      FROM pg_catalog.pg_rewrite r JOIN pg_catalog.pg_class c ON c.oid = r.ev_class
     WHERE c.relnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_attrdef'::pg_catalog.regclass::oid, d.oid
      FROM pg_catalog.pg_attrdef d JOIN pg_catalog.pg_class c ON c.oid = d.adrelid
     WHERE c.relnamespace IN (SELECT oid FROM ns)
    UNION ALL SELECT 'pg_catalog.pg_policy'::pg_catalog.regclass::oid, p.oid
      FROM pg_catalog.pg_policy p JOIN pg_catalog.pg_class c ON c.oid = p.polrelid
     WHERE c.relnamespace IN (SELECT oid FROM ns)
)
"""

# Each pg_depend edge with exactly one end on a Cairn object, unless that
# end is the dependent one and the other is in pg_catalog or is one of the
# unnamespaced objects below. pg_depend records nothing for a pinned
# built-in (btree, hash, heap, the sql language, every pg_catalog type), so
# what it holds is what the migration made reachable. The comparison is
# null-safe: an unnamespaced target (a language, an extension, an access
# method, a foreign server, ...) has no schema, and one not listed here is
# refused, not dropped by a NULL. Of an extension's objects, only the type
# vector that EXTENSION_STATE found may be a target, and only as a column's
# type (slice 6, design note 1, decision 4).
_DEPENDENCIES_LEAVING = (
    _MEMBERS
    + """
, edges AS (
    SELECT d.classid, d.objsubid, d.deptype, d.refclassid, d.refobjid,
           (d.classid, d.objid) IN (SELECT classid, objid FROM members) AS inside,
           (d.refclassid, d.refobjid) IN (SELECT classid, objid FROM members)
             AS target_inside
    FROM pg_catalog.pg_depend d
)
SELECT count(*) FROM edges e
WHERE e.inside <> e.target_inside
  AND NOT (e.inside AND (
        (pg_catalog.pg_identify_object(e.refclassid, e.refobjid, 0)).schema
          IS NOT DISTINCT FROM 'pg_catalog'
     -- The baseline's plpgsql functions depend on the plpgsql language,
     -- which is not pinned (it is an extension's member).
     OR (e.refclassid = 'pg_catalog.pg_language'::pg_catalog.regclass
         AND e.refobjid = (SELECT oid FROM pg_catalog.pg_language
                           WHERE lanname = 'plpgsql'))
     -- A column of a Cairn table of pgvector's type vector.
     OR (e.classid = 'pg_catalog.pg_class'::pg_catalog.regclass
         AND e.objsubid > 0 AND e.deptype = 'n'
         AND e.refclassid = 'pg_catalog.pg_type'::pg_catalog.regclass
         AND e.refobjid = %(vector)s::pg_catalog.oid)))
"""
)

# What the owner role owns, in this database or shared, that is not a Cairn
# object: a schema, a function, a large object, anything with an owner.
# Databases are left out: no transaction can create one or take one over
# (CREATE DATABASE cannot run in a transaction block, and ALTER DATABASE
# OWNER needs the database already owned), while another session may give
# the owner role a new one at any moment, as the tests' other workers do.
_OWNED_OUTSIDE = (
    _MEMBERS
    + """
SELECT s.classid, s.objid FROM pg_catalog.pg_shdepend s
WHERE s.deptype = 'o'
  AND s.refclassid = 'pg_catalog.pg_authid'::pg_catalog.regclass
  AND s.refobjid = (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = current_user)
  AND s.dbid IN (0, (SELECT oid FROM pg_catalog.pg_database
                     WHERE datname = pg_catalog.current_database()))
  AND s.classid <> 'pg_catalog.pg_database'::pg_catalog.regclass
  AND (s.classid, s.objid) NOT IN (SELECT classid, objid FROM members)
ORDER BY 1, 2
"""
)

# State outside the two schemas that the owner role can change without
# owning anything new: default privileges, role settings for this database
# or every database, and the database's own ACL.
_SHARED_STATE = """
SELECT
  (SELECT pg_catalog.array_agg(ROW(defaclrole, defaclnamespace, defaclobjtype,
          defaclacl)::text ORDER BY oid) FROM pg_catalog.pg_default_acl),
  (SELECT pg_catalog.array_agg(ROW(setdatabase, setrole, setconfig)::text
          ORDER BY setdatabase, setrole)
     FROM pg_catalog.pg_db_role_setting
    WHERE setdatabase IN (0, (SELECT oid FROM pg_catalog.pg_database
                              WHERE datname = pg_catalog.current_database()))),
  (SELECT datacl::text FROM pg_catalog.pg_database
    WHERE datname = pg_catalog.current_database()),
  (SELECT pg_catalog.array_agg(ROW(n.oid, n.nspname, n.nspowner, n.nspacl)::text
          ORDER BY n.oid)
     FROM pg_catalog.pg_namespace n
    WHERE NOT n.nspname = ANY(%(schemas)s)
      AND n.nspname !~ '^pg_(toast_)?temp_'),
  (SELECT ROW(d.datdba, d.datconnlimit, d.datallowconn, d.datistemplate, d.datacl,
              pg_catalog.shobj_description(d.oid, 'pg_database'))::text
     FROM pg_catalog.pg_database d
    WHERE d.datname = pg_catalog.current_database())
"""
# What each column of _SHARED_STATE is, for a refusal's detail.
_SHARED_DETAILS = (
    "shared state",
    "shared state",
    "shared state",
    "outside schema",
    "database",
)

# Every ACL entry, on an object of this database outside the two schemas,
# that names a manifest role or PUBLIC as grantee or grantor, a NULL ACL
# read as the default it stands for: relations and sequences, columns,
# functions and procedures, schemas, types, languages, large objects,
# foreign-data wrappers and servers. TOAST relations are left out (no grant
# reaches one; the migration's own make new ones there), and so are shared
# objects, whose ACLs other databases' sessions may change at any time, and
# every object in a temporary or temporary-TOAST schema, whoever owns it:
# another session's temporary table, its row type given PUBLIC USAGE by
# default, may come or go between two snapshots, and the runner's own
# session has no temporary schema (the preflight requires the search path
# to be pg_catalog alone). The rows are returned and compared in Python.
_OUTSIDE_ACLS = """
WITH named AS (
    SELECT 0::pg_catalog.oid AS oid
    UNION ALL SELECT oid FROM pg_catalog.pg_roles WHERE rolname = ANY(%(roles)s)
), cairn AS (
    SELECT oid FROM pg_catalog.pg_namespace
    WHERE nspname = ANY(%(schemas)s) OR nspname = 'pg_toast'
       OR nspname ~ '^pg_(toast_)?temp_'
), acls (kind, objid, sub, acl) AS (
    SELECT 'class', c.oid, 0, COALESCE(c.relacl, pg_catalog.acldefault(
               CASE WHEN c.relkind = 'S' THEN 's' ELSE 'r' END::"char", c.relowner))
      FROM pg_catalog.pg_class c WHERE c.relnamespace NOT IN (SELECT oid FROM cairn)
    UNION ALL SELECT 'column', a.attrelid, a.attnum, a.attacl
      FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
     WHERE a.attacl IS NOT NULL AND c.relnamespace NOT IN (SELECT oid FROM cairn)
    UNION ALL SELECT 'function', p.oid, 0, COALESCE(p.proacl,
               pg_catalog.acldefault('f'::"char", p.proowner))
      FROM pg_catalog.pg_proc p WHERE p.pronamespace NOT IN (SELECT oid FROM cairn)
    UNION ALL SELECT 'schema', n.oid, 0, COALESCE(n.nspacl,
               pg_catalog.acldefault('n'::"char", n.nspowner))
      FROM pg_catalog.pg_namespace n WHERE n.oid NOT IN (SELECT oid FROM cairn)
    UNION ALL SELECT 'type', t.oid, 0, COALESCE(t.typacl,
               pg_catalog.acldefault('T'::"char", t.typowner))
      FROM pg_catalog.pg_type t WHERE t.typnamespace NOT IN (SELECT oid FROM cairn)
    UNION ALL SELECT 'language', l.oid, 0, COALESCE(l.lanacl,
               pg_catalog.acldefault('l'::"char", l.lanowner))
      FROM pg_catalog.pg_language l
    UNION ALL SELECT 'large object', m.oid, 0, COALESCE(m.lomacl,
               pg_catalog.acldefault('L'::"char", m.lomowner))
      FROM pg_catalog.pg_largeobject_metadata m
    UNION ALL SELECT 'foreign-data wrapper', w.oid, 0, COALESCE(w.fdwacl,
               pg_catalog.acldefault('F'::"char", w.fdwowner))
      FROM pg_catalog.pg_foreign_data_wrapper w
    UNION ALL SELECT 'foreign server', s.oid, 0, COALESCE(s.srvacl,
               pg_catalog.acldefault('S'::"char", s.srvowner))
      FROM pg_catalog.pg_foreign_server s
)
SELECT ROW(kind, objid, sub, (x).grantor, (x).grantee, (x).privilege_type,
           (x).is_grantable)::text
FROM (SELECT kind, objid, sub, pg_catalog.aclexplode(acl) AS x FROM acls) e
WHERE (x).grantee IN (SELECT oid FROM named)
   OR (x).grantor IN (SELECT oid FROM named)
"""

_UNSAFE_FUNCTIONS = """
SELECT count(*) FROM pg_catalog.pg_proc p
JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
JOIN pg_catalog.pg_language l ON l.oid = p.prolang
WHERE n.nspname = ANY(%(schemas)s)
  AND (p.prosecdef
       OR NOT l.lanname = ANY(%(languages)s)
       OR NOT COALESCE(p.proconfig, '{}') <@ %(config)s::text[])
"""


@dataclass(frozen=True, slots=True)
class _Outside:
    owned: list[tuple[int, int]]
    shared: tuple[Any, ...]
    acls: list[str]


def _outside_state(connection: Connection, roles: Roles) -> _Outside:
    parameters = {
        "schemas": list(SCHEMAS),
        "roles": [roles.owner, roles.app, roles.backup],
    }
    owned = [
        (row[0], row[1])
        for row in connection.execute(_OWNED_OUTSIDE, parameters).fetchall()
    ]
    return _Outside(
        owned,
        tuple(_one(connection, _SHARED_STATE, parameters)),
        sorted(row[0] for row in connection.execute(_OUTSIDE_ACLS, parameters)),
    )


def _confirm(
    connection: Connection, before: _Outside, roles: Roles, vector_type: int
) -> None:
    """The server's confirmation of the grammar's verdict, before the
    commit, each failure ``migration_leaves_schemas`` with the check named
    in its detail, or ``migration_function_unsafe``:

    1. every foreign key on a Cairn table references a Cairn table, and
       every trigger on one that is not the engine's own calls a Cairn
       function ("foreign key", "trigger");
    2. every pg_depend edge from a Cairn object leads to a Cairn object, to
       pg_catalog, or to plpgsql, or from a Cairn column to the type
       ``vector_type``, and none leads into one from outside ("dependency");
    3. the owner role owns nothing outside the two schemas that it did not
       own before ("owned object"); default privileges, role settings and
       the database ACL are as they were ("shared state"); every schema
       outside the two, its name, owner and ACL, is as it was ("outside
       schema"); the database's owner, connection limit, ALLOW_CONNECTIONS,
       IS_TEMPLATE, ACL and comment are as they were ("database"); and
       every ACL entry naming a manifest role or PUBLIC on an object
       outside the two schemas is as it was ("outside privilege"). What
       this cannot see, the module docstring names;
    4. no Cairn function is SECURITY DEFINER, is in a language other than
       sql or plpgsql, or pins a setting other than the two the grammar
       allows, with their values (``migration_function_unsafe``).

    The definition digest, checked after these, is the fifth."""
    parameters = {"schemas": list(SCHEMAS), "vector": vector_type}
    for query, detail in (
        (_FOREIGN_KEYS_LEAVING, "foreign key"),
        (_TRIGGERS_LEAVING, "trigger"),
        (_DEPENDENCIES_LEAVING, "dependency"),
    ):
        if _one(connection, query, parameters)[0] != 0:
            raise PgMigrationError("migration_leaves_schemas", detail)
    after = _outside_state(connection, roles)
    if set(after.owned) - set(before.owned):
        raise PgMigrationError("migration_leaves_schemas", "owned object")
    for detail, was, now in zip(
        _SHARED_DETAILS, before.shared, after.shared, strict=True
    ):
        if was != now:
            raise PgMigrationError("migration_leaves_schemas", detail)
    if after.acls != before.acls:
        raise PgMigrationError("migration_leaves_schemas", "outside privilege")
    unsafe = _one(
        connection,
        _UNSAFE_FUNCTIONS,
        {
            "schemas": list(SCHEMAS),
            "languages": sorted(_LANGUAGES),
            "config": sorted(FUNCTION_CONFIG),
        },
    )[0]
    if unsafe != 0:
        raise PgMigrationError("migration_function_unsafe")


def _initialise(
    connection: Connection, instance_id: str, now: str, *, seed: bool
) -> None:
    rows = connection.execute(
        "SELECT format, instance_id FROM cairn.catalogue_metadata"
    ).fetchall()
    if rows == [(_CATALOGUE_FORMAT, instance_id)]:
        return
    if rows:
        if len(rows) == 1 and rows[0][0] == _CATALOGUE_FORMAT:
            raise PgMigrationError("instance_mismatch")
        raise PgMigrationError("catalogue_metadata_invalid")
    if not seed:
        raise PgMigrationError("catalogue_metadata_missing")
    connection.execute(
        "INSERT INTO cairn.catalogue_metadata "
        "(singleton, format, instance_id, created_at) VALUES (1, %s, %s, %s)",
        (_CATALOGUE_FORMAT, instance_id, now),
    )
    connection.execute(
        "INSERT INTO cairn.audit_heads "
        "(chain_kind, chain_identity, last_sequence, last_hash) "
        "VALUES ('instance', %s, 0, %s)",
        (instance_id, bytes(32)),
    )
    connection.execute(
        "INSERT INTO cairn.store_activation "
        "(singleton, run_id, archive_sha256, created_at) VALUES (1, %s, NULL, %s)",
        (str(uuid4()), now),
    )
