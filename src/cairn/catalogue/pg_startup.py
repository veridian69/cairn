"""The store's pre-publication preflight (plan slice 4, PR D, Step 4;
design note, section 4 with G5, G6 and C1).

``preflight(login, roles)`` runs between ``PostgresLease.acquire()`` and
``publish()`` (``runtime.ownership``): a catalogue that fails it is never
published to, and no store is built on it. When every check passes it
returns the catalogue's stored instance identifier, which the owner
compares with its configuration before it publishes (I-41). It opens one connection from
``login`` (keywords, never a connection string, with a finite connect
timeout), in one ``REPEATABLE READ READ ONLY`` transaction whose search
path is ``pg_catalog, pg_temp``, and reads only catalogues that ``PUBLIC``
may read (``pg_roles``, never ``pg_authid``) and, last, the activation
receipt and stored instance identity from the pinned catalogue tables; of
a catalogue whose definition is not the head's, it also reads the highest
recorded schema version, once the history table has been guarded from the
catalogues (step 5).
Every operator and type it names is ``pg_catalog``'s, so nothing a role
planted in a schema it can create in is resolved. This includes the reused
runner statements. The expected roles are explicit (``roles``): the
session's identity is compared with ``roles.app``, and the Cairn objects'
owner with ``roles.owner`` (G5).

The order, first failure wins, each a closed ``PgStartupError.code``:

1. ``store_role_mismatch``: ``session_user`` and ``current_user`` of this
   connection are both ``roles.app``. (The lease's own session is
   checked the same way at ``acquire()``, with the encoding, before this.)
2. ``store_role_invalid``: the three roles exist and none is a superuser
   or has CREATEROLE, CREATEDB, REPLICATION or BYPASSRLS; none takes part
   in a membership, as member or as group (a superuser member of one
   excepted: it can become any role regardless).
3. ``store_extension_invalid``: pgvector's metadata, before any catalogue
   check, so that a dropped extension, whose columns go with it, is named
   as such (design note 1, decision 7): ``pg_migration.EXTENSION_STATE``
   under ``sound_extension``'s rules (one ``vector`` at 0.8.7 in a schema
   of its own name rule, holding nothing else, with no CREATE for the
   application role or PUBLIC), and USAGE on its schema for all three
   roles.
4. ``catalogue_definition_mismatch``: the runner's catalogue-only checks
   (``pg_migration.first_not_owned``, with ``roles.owner``, and
   ``first_foreign_access_method``), before any deparser runs.
5. ``catalogue_not_migrated`` (neither Cairn schema exists), then the
   definition digest, by the verifier's own function
   (``postgres_verifier.pinned_definition``): the head's pin passes; an
   earlier packaged version's pin is ``catalogue_schema_behind`` (serving
   never migrates: ``pg_migration.BEHIND_REMEDY`` says what to do); any
   other definition whose
   ``cairn.schema_migrations``, guarded from the catalogues first
   (``pg_migration.claimed_version``), holds this release's packaged rows
   and claims a version past the head is
   ``catalogue_schema_ahead``; the rest is
   ``catalogue_definition_mismatch``. ``catalogue_schema_behind`` also
   refuses the head's definition when the application role has USAGE on the
   schema but lacks a privilege of the manifest on a table that a step
   created: the grants follow the migration in a transaction of their own,
   and ``cairn store migrate``, run again, applies them.
6. ``store_public_create``: CREATE on schema ``public`` for PUBLIC or the
   application role. ``store_default_privileges``: a row of
   ``pg_default_acl`` for one of the three roles, or granting to one of
   them or to PUBLIC. ``store_role_defaults``: a default in
   ``pg_db_role_setting`` that applies to the application role in this
   database (for the role, for the database, for the role in the
   database, and for every role in every database) naming a setting the
   store pins in its transactions, with another value than the store's
   (``PINNED_ROLE_DEFAULTS``); one the store pins to more than one value admits no
   default, the search path among them, since its last schema is the
   extension's. ``store_durability_invalid``: ``fsync``,
   ``full_page_writes`` and the session's ``synchronous_commit`` are not
   all ``on``.
7. ``store_extension_invalid``: the proof, under the store's own path.
   ``vector``, ``cosine_distance(vector,vector)`` and
   ``vector_dims(vector)`` resolve to members of the extension; the
   application role holds EXECUTE on the two functions and the type's
   input (USAGE on the type is needed only to create an object that
   depends on it, the owner's work at migration); and one statement,
   two texts of 1024 components bound as text in binary format as the
   store binds them, cast through the type's input and compared, gives a
   score of 1 and,
   for the first, a width of 1024. These are the pgvector routines the
   store's statements name (the registry's ``vector:`` entries); a static
   test holds the two lists equal. A SQL error here, the connection still open and its
   SQLSTATE outside class 08, is this refusal too.

8. An empty activation table is refused as ``store_not_activated``.
   Restore can explicitly allow an absent receipt to verify its load.
9. The stored instance identifier is read by its schema-qualified name
   and returned. None when the table does not hold exactly one row, which
   the verification that follows publication refuses as it did before.

A connection that cannot be made, or a statement that fails otherwise, is
``LeaseError("data_unavailable")``, as any other failure to reach the
database is. No exception raised here carries the server's message, the
login or a statement, and psycopg's exception is never chained: its frames
hold the connection keywords, the password among them.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final, Literal, get_args

import psycopg

from cairn.catalogue.pg_definition import SCHEMAS
from cairn.catalogue.pg_migration import (
    EXTENSION_STATE,
    PgLogin,
    PgMigrationSet,
    Roles,
    claimed_version,
    discard_driver_traceback,
    first_foreign_access_method,
    first_not_owned,
    load_pg_migration_set,
    sound_extension,
)
from cairn.catalogue.pg_privileges import load_privilege_manifest
from cairn.catalogue.postgres_store import CLIENT_ENCODING, SEARCH_PATH
from cairn.catalogue.postgres_verifier import pinned_definition
from cairn.runtime.lease import LeaseError

PgStartupCode = Literal[
    "store_role_mismatch",
    "store_role_invalid",
    "catalogue_definition_mismatch",
    "catalogue_not_migrated",
    "catalogue_schema_behind",
    "catalogue_schema_ahead",
    "store_public_create",
    "store_default_privileges",
    "store_role_defaults",
    "store_extension_invalid",
    "store_durability_invalid",
    "store_not_activated",
]
CODES: Final[frozenset[str]] = frozenset(get_args(PgStartupCode))

# For a login that sets none (the store's sets its own), in whole seconds.
CONNECT_TIMEOUT_S: Final = 5
EXTENSION: Final = "vector"

# What the store pins in every transaction (postgres_store: its SET LOCAL
# list and the isolation and access mode of its BEGIN), with the value; None
# where it pins more than one value (by kind of transaction, by
# configuration or, for the path, by where pgvector is), so that any
# default for it differs from a pin. The store turns jit off too; it is not
# listed, because a stored default for it changes no result and refuses nothing.
PINNED_ROLE_DEFAULTS: Final[dict[str, str | None]] = {
    "search_path": None,
    "synchronous_commit": "on",
    "client_encoding": CLIENT_ENCODING,
    "standard_conforming_strings": "on",
    "session_replication_role": "origin",
    "default_transaction_read_only": "off",
    "default_transaction_isolation": None,
    "statement_timeout": None,
    "lock_timeout": None,
    "idle_in_transaction_session_timeout": None,
}

_BEGIN: Final = "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"
_SET_SEARCH_PATH: Final = "SET LOCAL search_path = pg_catalog, pg_temp"
_SET_STATEMENT_TIMEOUT: Final = "SET LOCAL statement_timeout = 30000"
_SET_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = 5000"
_SET_IDLE_TIMEOUT: Final = "SET LOCAL idle_in_transaction_session_timeout = 30000"
_SET_JIT: Final = "SET LOCAL jit = off"
_IDENTITY: Final = "SELECT session_user::pg_catalog.text, current_user::pg_catalog.text"
_IN_ROLES: Final = (
    "::pg_catalog.text OPERATOR(pg_catalog.=) ANY (%(roles)s::pg_catalog.text[])"
)
_ROLE_OIDS: Final = (
    "ARRAY(SELECT r.oid FROM pg_catalog.pg_roles r WHERE r.rolname" + _IN_ROLES + ")"
)
_ROLES: Final = (
    "SELECT r.rolname::pg_catalog.text, r.rolsuper, r.rolcreaterole, "
    "r.rolcreatedb, r.rolreplication, r.rolbypassrls "
    "FROM pg_catalog.pg_roles r WHERE r.rolname" + _IN_ROLES
)
_MEMBERSHIPS: Final = (
    "SELECT pg_catalog.count(*) FROM pg_catalog.pg_auth_members m "
    "JOIN pg_catalog.pg_roles member ON member.oid OPERATOR(pg_catalog.=) m.member "
    "JOIN pg_catalog.pg_roles grp ON grp.oid OPERATOR(pg_catalog.=) m.roleid "
    "WHERE member.rolname" + _IN_ROLES + " "
    "OR (grp.rolname" + _IN_ROLES + " AND NOT member.rolsuper)"
)
_PRESENT: Final = (
    "SELECT pg_catalog.count(*) FROM pg_catalog.pg_namespace n "
    "WHERE n.nspname::pg_catalog.text OPERATOR(pg_catalog.=) "
    "ANY (%(schemas)s::pg_catalog.text[])"
)
_PUBLIC_CREATE: Final = (
    "SELECT pg_catalog.has_schema_privilege(%(app)s::pg_catalog.text, n.oid, "
    "'CREATE'::pg_catalog.text) "
    "OR pg_catalog.has_schema_privilege('public'::pg_catalog.text, n.oid, "
    "'CREATE'::pg_catalog.text) "
    "FROM pg_catalog.pg_namespace n "
    "WHERE n.nspname OPERATOR(pg_catalog.=) 'public'::pg_catalog.name"
)
_DEFAULT_PRIVILEGES: Final = (
    "SELECT pg_catalog.count(*) FROM pg_catalog.pg_default_acl d "
    "WHERE d.defaclrole OPERATOR(pg_catalog.=) ANY (" + _ROLE_OIDS + ") "
    "OR EXISTS (SELECT 1 FROM pg_catalog.aclexplode(d.defaclacl) a "
    "WHERE a.grantee OPERATOR(pg_catalog.=) 0::pg_catalog.oid "
    "OR a.grantee OPERATOR(pg_catalog.=) ANY (" + _ROLE_OIDS + "))"
)
_ROLE_DEFAULTS: Final = (
    "SELECT pg_catalog.unnest(s.setconfig)::pg_catalog.text "
    "FROM pg_catalog.pg_db_role_setting s "
    "WHERE (s.setrole OPERATOR(pg_catalog.=) 0::pg_catalog.oid "
    "OR s.setrole OPERATOR(pg_catalog.=) (SELECT r.oid FROM pg_catalog.pg_roles r "
    "WHERE r.rolname::pg_catalog.text OPERATOR(pg_catalog.=) "
    "%(app)s::pg_catalog.text)) "
    "AND (s.setdatabase OPERATOR(pg_catalog.=) 0::pg_catalog.oid "
    "OR s.setdatabase OPERATOR(pg_catalog.=) (SELECT d.oid "
    "FROM pg_catalog.pg_database d "
    "WHERE d.datname OPERATOR(pg_catalog.=) pg_catalog.current_database()))"
)
_EXTENSION: Final = (
    "SELECT pg_catalog.has_schema_privilege(%(owner)s::pg_catalog.text, n.oid, "
    "'USAGE'::pg_catalog.text), "
    "pg_catalog.has_schema_privilege(%(app)s::pg_catalog.text, n.oid, "
    "'USAGE'::pg_catalog.text), "
    "pg_catalog.has_schema_privilege(%(backup)s::pg_catalog.text, n.oid, "
    "'USAGE'::pg_catalog.text) "
    "FROM pg_catalog.pg_extension e JOIN pg_catalog.pg_namespace n "
    "ON n.oid OPERATOR(pg_catalog.=) e.extnamespace "
    "WHERE e.extname OPERATOR(pg_catalog.=) %(extension)s::pg_catalog.name"
)
_DURABILITY: Final = (
    "SELECT pg_catalog.current_setting('fsync'::pg_catalog.text), "
    "pg_catalog.current_setting('full_page_writes'::pg_catalog.text), "
    "pg_catalog.current_setting('synchronous_commit'::pg_catalog.text)"
)
# The proof (step 7): the store's own path for the rest of the transaction,
# then what three names resolve to there, each one's membership of the
# extension, and the application role's privileges on them and on the
# type's input; then the score of a vector against itself.
_SET_STORE_PATH: Final = (
    "SELECT pg_catalog.set_config('search_path'::pg_catalog.text, "
    "%(path)s::pg_catalog.text, true)"
)
# The pgvector routines the proof names, as the statement registry writes
# them after "vector:". _VECTOR_NAMES is built from this tuple alone, so a
# routine is checked for membership and EXECUTE exactly when it is listed;
# the type's input (vector_in(cstring,oid,integer) in the registry) is
# checked beside them through the type. A static test holds both to the
# registry's.
NAMED_VECTOR_ROUTINES: Final = (
    "cosine_distance(vector,vector)",
    "vector_dims(vector)",
)
VECTOR_INPUT_ROUTINE: Final = "vector_in(cstring,oid,integer)"


def _vector_names() -> str:
    count = len(NAMED_VECTOR_ROUTINES)
    resolved = "".join(
        f"pg_catalog.to_regprocedure('{signature}'::pg_catalog.text) AS f{n}, "
        for n, signature in enumerate(NAMED_VECTOR_ROUTINES)
    )
    present = " AND ".join(
        ["r.t IS NOT NULL"] + [f"r.f{n} IS NOT NULL" for n in range(count)]
    )
    oids = ", ".join(f"r.f{n}::pg_catalog.oid" for n in range(count))
    executes = "".join(
        "pg_catalog.has_function_privilege(%(app)s::pg_catalog.text, "
        f"r.f{n}::pg_catalog.oid, 'EXECUTE'::pg_catalog.text) AND "
        for n in range(count)
    )
    return (
        f"WITH r AS (SELECT pg_catalog.to_regtype('vector'::pg_catalog.text) AS t, "
        f"{resolved[:-2]}), "
        "x AS (SELECT e.oid FROM pg_catalog.pg_extension e "
        "WHERE e.extname OPERATOR(pg_catalog.=) %(extension)s::pg_catalog.name) "
        f"SELECT {present} "
        "AND (SELECT pg_catalog.count(*) FROM pg_catalog.pg_depend d, x "
        "WHERE d.refclassid OPERATOR(pg_catalog.=) 'pg_catalog.pg_extension'::pg_catalog.regclass "
        "AND d.refobjid OPERATOR(pg_catalog.=) x.oid "
        "AND d.deptype OPERATOR(pg_catalog.=) 'e'::pg_catalog.\"char\" "
        "AND ((d.classid OPERATOR(pg_catalog.=) 'pg_catalog.pg_type'::pg_catalog.regclass "
        "AND d.objid OPERATOR(pg_catalog.=) r.t::pg_catalog.oid) "
        "OR (d.classid OPERATOR(pg_catalog.=) 'pg_catalog.pg_proc'::pg_catalog.regclass "
        f"AND d.objid OPERATOR(pg_catalog.=) ANY (ARRAY[{oids}])))) "
        f"OPERATOR(pg_catalog.=) {count + 1}, "
        f"{executes}"
        "pg_catalog.has_function_privilege(%(app)s::pg_catalog.text, "
        "(SELECT y.typinput::pg_catalog.oid FROM pg_catalog.pg_type y "
        "WHERE y.oid OPERATOR(pg_catalog.=) r.t::pg_catalog.oid), "
        "'EXECUTE'::pg_catalog.text) FROM r"
    )


_VECTOR_NAMES: Final = _vector_names()
# As the store sends a vector: a text parameter, cast through the type's
# input with no typmod, so that the proof needs no fixed-width cast
# function. The score of the vector against itself, and its width.
_PROOF: Final = (
    "SELECT (2 - cosine_distance(%(a)b::text::vector, %(b)b::text::vector)) / 2, "
    "vector_dims(%(a)b::text::vector)"
)
# A vector of 1024 ones: against itself its score is exactly 1, its width 1024.
_PROOF_WIDTH: Final = 1024
_PROOF_VECTOR: Final = "[" + ",".join(["1"] * _PROOF_WIDTH) + "]"
# Whether the application role lacks one of the privileges listed, each beside
# its table, in a schema it may use: the grants of an earlier version are there
# and this one's are not. A role without that USAGE has had no grants at all, as
# after a restore that stopped, whose remedy is another.
_UNGRANTED: Final = (
    "SELECT EXISTS (SELECT 1 FROM ROWS FROM ("
    "pg_catalog.unnest(%(tables)s::pg_catalog.text[]), "
    "pg_catalog.unnest(%(privileges)s::pg_catalog.text[])) AS g(name, privilege) "
    "JOIN pg_catalog.pg_namespace n ON n.nspname::pg_catalog.text "
    "OPERATOR(pg_catalog.=) pg_catalog.split_part(g.name, '.', 1) "
    "JOIN pg_catalog.pg_class c ON c.relnamespace OPERATOR(pg_catalog.=) n.oid "
    "AND c.relname::pg_catalog.text "
    "OPERATOR(pg_catalog.=) pg_catalog.split_part(g.name, '.', 2) "
    "WHERE pg_catalog.has_schema_privilege("
    "%(app)s::pg_catalog.text, n.oid, 'USAGE'::pg_catalog.text) "
    "AND NOT pg_catalog.has_table_privilege("
    "%(app)s::pg_catalog.text, c.oid, g.privilege))"
)
_ACTIVATION: Final = "SELECT EXISTS (SELECT 1 FROM cairn.store_activation)"
# The identity this catalogue was bound to at its first migration.
_INSTANCE: Final = (
    "SELECT m.instance_id::pg_catalog.text FROM cairn.catalogue_metadata m"
)

# Every statement of this module's own. Besides them the preflight sends
# pg_migration's NOT_OWNED and FOREIGN_ACCESS_METHOD and the definition
# digest's (pg_definition). A static test holds the module to this list.
STARTUP_STATEMENTS: Final = (
    _BEGIN,
    _SET_SEARCH_PATH,
    _SET_STATEMENT_TIMEOUT,
    _SET_LOCK_TIMEOUT,
    _SET_IDLE_TIMEOUT,
    _SET_JIT,
    _IDENTITY,
    _ROLES,
    _MEMBERSHIPS,
    _PRESENT,
    _UNGRANTED,
    _PUBLIC_CREATE,
    _DEFAULT_PRIVILEGES,
    _ROLE_DEFAULTS,
    _EXTENSION,
    _DURABILITY,
    _SET_STORE_PATH,
    _VECTOR_NAMES,
    _PROOF,
    _ACTIVATION,
    _INSTANCE,
)
_OPENING: Final = STARTUP_STATEMENTS[:6]

type Connection = psycopg.Connection[Any]


class PgStartupError(Exception):
    """A start-up refusal of the store: ``code`` is closed; the message is
    the code and nothing else."""

    def __init__(self, code: PgStartupCode) -> None:
        if code not in CODES:
            raise ValueError("not a start-up refusal code")
        self.code: PgStartupCode = code
        super().__init__(f"store start-up refusal: {code}")


def preflight(
    login: PgLogin, roles: Roles, *, allow_unactivated: bool = False
) -> str | None:
    """See the module docstring. Returns the stored instance identifier
    when every check passes (None if the catalogue holds no single one);
    raises ``PgStartupError`` with the first refusal's code, or
    ``LeaseError("data_unavailable")`` when the database cannot be asked."""
    if not isinstance(login, PgLogin):
        raise TypeError("a PgLogin is required, not a connection string")
    packaged = load_pg_migration_set()
    raw = _connect(login)
    if raw is None:
        raise LeaseError("data_unavailable")
    unanswered = False
    stored: str | None = None
    try:
        code = _judge(raw, roles, packaged)
        if code is None:
            if _row(raw, _ACTIVATION) != (True,) and not allow_unactivated:
                code = "store_not_activated"
            else:
                stored = _stored_instance(raw)
    except psycopg.Error as error:
        discard_driver_traceback(error)
        unanswered = True
        code = None
    finally:
        _close(raw)
    if unanswered:
        raise LeaseError("data_unavailable")
    if code is not None:
        raise PgStartupError(code)
    return stored


def _connect(login: PgLogin) -> Connection | None:
    keywords = {"connect_timeout": str(CONNECT_TIMEOUT_S), **login.keywords()}
    keywords["client_encoding"] = CLIENT_ENCODING
    try:
        return psycopg.connect(**keywords, autocommit=True)
    except psycopg.Error as error:
        discard_driver_traceback(error)
    return None


def _close(raw: Connection) -> None:
    try:
        raw.close()
    except psycopg.Error as error:
        discard_driver_traceback(error)


def _judge(
    raw: Connection, roles: Roles, packaged: PgMigrationSet
) -> PgStartupCode | None:
    for text in _OPENING:
        raw.execute(text)
    names = {"owner": roles.owner, "app": roles.app, "backup": roles.backup}
    every = {"roles": sorted(names.values())}
    session, current = _row(raw, _IDENTITY)
    if session != roles.app or current != roles.app:
        return "store_role_mismatch"
    if not _roles_sound(raw.execute(_ROLES, every).fetchall(), set(names.values())):
        return "store_role_invalid"
    if _row(raw, _MEMBERSHIPS, every)[0] != 0:
        return "store_role_invalid"
    extension = sound_extension(
        raw.execute(EXTENSION_STATE, {"app": roles.app}).fetchall()
    )
    usage = raw.execute(_EXTENSION, {**names, "extension": EXTENSION}).fetchall()
    if extension is None or usage != [(True, True, True)]:
        return "store_extension_invalid"
    if first_not_owned(raw, roles.owner) is not None:
        return "catalogue_definition_mismatch"
    if first_foreign_access_method(raw) is not None:
        return "catalogue_definition_mismatch"
    if _row(raw, _PRESENT, {"schemas": list(SCHEMAS)})[0] == 0:
        return "catalogue_not_migrated"
    digest, current = pinned_definition(raw, packaged.definition_digest)
    if not current:
        # Not read, or no connection left that could tell a newer catalogue
        # from drift.
        if digest.unread or raw.closed:
            raise LeaseError("data_unavailable")
        return _not_current(raw, roles, packaged, digest.value)
    if _row(raw, _UNGRANTED, _step_grants(roles.app, packaged))[0]:
        return "catalogue_schema_behind"
    public = raw.execute(_PUBLIC_CREATE, {"app": roles.app}).fetchone()
    if public is not None and public[0] is not False:
        return "store_public_create"
    if default_privileges_present(raw, roles):
        return "store_default_privileges"
    if conflicting_role_defaults(raw, roles.app):
        return "store_role_defaults"
    if _row(raw, _DURABILITY) != ("on", "on", "on"):
        return "store_durability_invalid"
    return _prove(raw, roles.app, SEARCH_PATH.format(extension.quoted))


def _step_grants(app: str, packaged: PgMigrationSet) -> dict[str, object]:
    """What the manifest grants the application role on the tables the
    packaged steps created and no later one dropped, as ``_UNGRANTED`` takes
    it."""
    created: set[str] = set()
    for migration in packaged.migrations:
        if migration.tables is not None:
            created.difference_update(migration.tables.dropped)
            created.update(migration.tables.created)
    granted = load_privilege_manifest().roles[app].tables
    pairs = [
        (table, privilege)
        for table in sorted(created & granted.keys())
        for privilege in sorted(granted[table].privileges)
    ]
    return {
        "app": app,
        "tables": [table for table, _ in pairs],
        "privileges": [privilege for _, privilege in pairs],
    }


def _not_current(
    raw: Connection, roles: Roles, packaged: PgMigrationSet, live: str | None
) -> PgStartupCode:
    """A definition that is not the head's: an earlier packaged version's
    pin is ``catalogue_schema_behind`` (start-up never migrates); a guarded
    history that holds this release's packaged rows and claims a version
    past the head (``claimed_version``, read in a savepoint, a failed read
    counting as no claim) is ``catalogue_schema_ahead``; anything else is
    drift."""
    if live is not None and live in packaged.digests[:-1]:
        return "catalogue_schema_behind"
    claimed: int | None = None
    try:
        with raw.transaction():
            claimed = claimed_version(raw, roles.owner, packaged)
    except psycopg.Error as error:
        discard_driver_traceback(error)
    if claimed is not None and claimed > packaged.head:
        return "catalogue_schema_ahead"
    return "catalogue_definition_mismatch"


def default_privileges_present(raw: Connection, roles: Roles) -> bool:
    every = {"roles": sorted((roles.owner, roles.app, roles.backup))}
    count: int = _row(raw, _DEFAULT_PRIVILEGES, every)[0]
    return count != 0


def conflicting_role_defaults(raw: Connection, app: str) -> bool:
    return not _defaults_sound(
        [row[0] for row in raw.execute(_ROLE_DEFAULTS, {"app": app})]
    )


def _prove(raw: Connection, app: str, path: str) -> PgStartupCode | None:
    """Step 7. A SQL error the server reported on a connection still open,
    outside class 08, is the extension's refusal; anything else propagates
    to ``preflight``, which makes it ``data_unavailable``. Limit: a cast
    from text to vector created in ``pg_cast`` would replace pgvector's
    input conversion unseen, and one that left the all-ones vector intact
    would pass; creating a cast takes a superuser or the type's owner acting
    deliberately, which is outside the accident standard this guards
    against."""
    try:
        raw.execute(_SET_STORE_PATH, {"path": path})
        names = _row(raw, _VECTOR_NAMES, {"app": app, "extension": EXTENSION})
        if names != (True, True):
            return "store_extension_invalid"
        score = _row(raw, _PROOF, {"a": _PROOF_VECTOR, "b": _PROOF_VECTOR})
    except psycopg.Error as error:
        state = error.sqlstate
        if state is None or state.startswith("08") or raw.closed or raw.broken:
            raise
        discard_driver_traceback(error)
        return "store_extension_invalid"
    return None if score == (1.0, _PROOF_WIDTH) else "store_extension_invalid"


def _stored_instance(raw: Connection) -> str | None:
    rows = raw.execute(_INSTANCE).fetchall()
    if len(rows) != 1 or not isinstance(rows[0][0], str):
        return None
    return rows[0][0]


def _row(raw: Connection, text: str, parameters: Any = None) -> tuple[Any, ...]:
    row = raw.execute(text, parameters).fetchone()
    if row is None:
        raise psycopg.ProgrammingError("no row")
    return tuple(row)


def _roles_sound(rows: Sequence[Any], expected: set[str]) -> bool:
    """Each expected role present once, with no attribute of the five."""
    if sorted(row[0] for row in rows) != sorted(expected):
        return False
    return all(tuple(row[1:]) == (False,) * 5 for row in rows)


def _defaults_sound(settings: Sequence[object]) -> bool:
    """No default names a pinned setting with another value than the pin.
    A setting is ``name=value`` as ``pg_db_role_setting`` holds it; the
    name is matched without regard to case, as the server matches it."""
    for setting in settings:
        if not isinstance(setting, str) or "=" not in setting:
            return False
        name, value = setting.split("=", 1)
        key = name.strip().lower()
        if key in PINNED_ROLE_DEFAULTS and value != PINNED_ROLE_DEFAULTS[key]:
            return False
    return True
