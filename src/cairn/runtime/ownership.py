"""Ownership of the PostgreSQL catalogue and the server's store handle.

``open_owner(config)`` is the one way into a catalogue. ``Owner.acquire()``
takes ownership and returns an ``Owned``: the concrete store and
``check()``; ``Owner.release()`` ends it. An owner is one generation: it
acquires once, and a new generation is a new owner.

Acquisition takes the lease, runs preflight and compares the catalogue's
instance identifier with the configuration. A mismatch raises
``LeaseError("instance_mismatch")`` and leaves the catalogue's gate as it
was. Once the identity matches, the owner publishes the lease and
constructs the store.
Nothing under ``paths.data`` is opened or created. ``acquire()`` is all
or nothing: whatever fails after the lease key is taken, an interrupt
included, closes what was opened, the lease connection last, before the
exception leaves. A publication followed by a failed store construction
releases the lease, and the next owner raises the epoch again. A
refusal is ``LeaseError``: ``already_locked``, ``instance_mismatch`` or
``data_unavailable``, the last with the preflight's closed code as
``detail`` when it was the preflight's. ``check()`` is the lease's probe.

The login is built once per owner (``build_login``), from the config
alone. Cairn refuses ``PGSERVICE`` because it selects a libpq service file.
Every libpq keyword that decides the endpoint, TLS, authentication or the
session's own settings is passed explicitly on every connection. An explicit
keyword wins over its ``PG*`` variable. See ``_parameters`` for what libpq
still reads from the environment. The password file is read then
(``credentials_unavailable`` if unreadable or empty). A DNS host is
resolved once, and the one ``PgLogin`` carries the name, for certificate
verification, beside that address as ``hostaddr``; the lease, the
publication, the preflight and the store's pool, reconnects included, all
connect with that object.

``ServingStore`` is the server's handle: the object graph is built before
the lifespan, and a ``PostgresStore`` cannot exist before publication. It
is bound once to the store of one generation, ``close()`` is final, and
its admission point is the entry of a block: a block obtained before
``close()`` and entered after it raises ``StoreUnavailable("store_not_open")``
before anything reaches the store. Work already admitted follows the
database's fence.

No exception raised here carries a password, a server message or a
psycopg exception.
"""

from __future__ import annotations

import importlib
import os
import re
import socket
import ssl
import struct
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Final
from uuid import uuid4

from cairn.catalogue.store import (
    CatalogueStore,
    StoreConnection,
    StoreError,
    StoreIdentity,
    StoreResolveConnection,
    StoreUnavailable,
    StoreWriteConnection,
)
from cairn.runtime.config import (
    REFUSED_ENVIRONMENT,
    CairnConfig,
    ConfigError,
    StoreConfig,
    store_host_literal,
)

# STORE_REFUSALS is re-exported: the allowlist of LeaseError.detail.
from cairn.runtime.lease import STORE_REFUSALS as STORE_REFUSALS
from cairn.runtime.lease import LeaseError

if TYPE_CHECKING:
    from cryptography import x509

    from cairn.catalogue.pg_lease import PostgresLease
    from cairn.catalogue.pg_migration import PgLogin, Roles, Secret
    from cairn.catalogue.postgres_store import PostgresStore

# Paths no file can have: /dev/null is not a directory. Passed so that
# libpq's home-directory defaults (~/.postgresql/root.crt, root.crl and the
# CRL directory) are never consulted. libpq treats a root certificate it
# cannot stat as absent, which only sslmode=require or disable accept, and
# ignores a CRL it cannot load: there is no CRL checking in this slice.
ABSENT_ROOT_CERTIFICATE: Final = "/dev/null/cairn-no-root-certificate"
ABSENT_CRL: Final = "/dev/null/cairn-no-crl"
ABSENT_CRL_DIRECTORY: Final = "/dev/null/cairn-no-crl-directory"
# Likewise for the client certificate and key (none is sent:
# sslcertmode=disable) and the password file (a password is always given).
ABSENT_CLIENT_CERTIFICATE: Final = "/dev/null/cairn-no-client-certificate"
ABSENT_CLIENT_KEY: Final = "/dev/null/cairn-no-client-key"
ABSENT_PASSWORD_FILE: Final = "/dev/null/cairn-no-password-file"
# The login's own connect timeout, in whole seconds, for a connection that
# does not set one (the preflight's): the lease's default wait. The lease
# and the store replace it with their own.
LOGIN_CONNECT_TIMEOUT_S: Final = 5
# The owner's pool on PostgreSQL, for a server and an offline command alike
# (Operator, 29 November 2026, slice 5 decision 2): requests, the delivery loop
# and the Attic, which is a table of the same database, share it. A larger
# pool needs a ruling of its own.
POOL_MAX_CONNECTIONS: Final = 10
# The pre-publication preflight (PR D, Step 4), a driver module.
_PREFLIGHT_MODULE: Final = "cairn.catalogue.pg_startup"
_CLOSED_CODE: Final = re.compile(r"[a-z][a-z0-9_]{0,62}")
# --- The login -------------------------------------------------------------------


def refuse_service_environment(environ: Mapping[str, str]) -> None:
    """``store_environment_override`` when ``PGSERVICE`` is set, whatever
    its value (an empty one is a service name to libpq too): the only
    variable a start refuses (Operator, 28 November 2026). Named, never valued;
    nothing else in the environment is read."""
    if REFUSED_ENVIRONMENT in environ:
        raise ConfigError("store_environment_override", variable=REFUSED_ENVIRONMENT)


def build_login(store: StoreConfig, *, hostaddr: str | None = None) -> PgLogin:
    """The one login of a generation: ``PGSERVICE`` refused, the password
    file read now, a DNS host resolved once unless ``hostaddr`` carries
    the numeric address already selected for this command.
    ``ConfigError("credentials_unavailable")`` for a password file that
    cannot be read or holds nothing; ``ConfigError("store_value_invalid")``
    for a keyword value holding a NUL, at which libpq would end it (the
    config refuses one at load; this is the second line);
    ``LeaseError("data_unavailable")`` for a name that resolves to
    nothing."""
    from cairn.catalogue.pg_migration import PgLogin

    refuse_service_environment(os.environ)
    if hostaddr is not None:
        _check_hostaddr(store.host, hostaddr)
    password = _read_password(store.password_file)
    login = PgLogin(
        host=store.host,
        port=store.port,
        dbname=store.database,
        user=store.user,
        password=password,
        parameters=_parameters(
            store,
            resolve_hostaddr(store.host, store.port) if hostaddr is None else hostaddr,
        ),
    )
    if any("\x00" in str(value) for value in login.keywords().values()):
        raise ConfigError("store_value_invalid", "store")
    return login


def _parameters(store: StoreConfig, hostaddr: str) -> tuple[tuple[str, str], ...]:
    """Every libpq keyword beside host, port, dbname, user and password
    (plan slice 4, PR D, G1, G6 and C1, and Operator's ruling of 28 November
    2026 that replaced the environment refusal). Each has a ``PG*``
    variable, and the explicit keyword wins over it, an empty one included
    (shown against the bundled libpq: tests/runtime/test_ownership.py).

    Every keyword the bundled libpq lists is passed, except the login's
    own fields and ``NOT_PASSED``; tests/runtime/test_ownership.py holds
    the list to ``Conninfo.get_defaults()``. What libpq still takes from
    the environment: ``PGTZ``, ``PGDATESTYLE`` and ``PGGEQO``, sent as
    session settings with no keyword (Cairn depends on none: the schema
    has no date or time type, the lease formats UTC itself and the digest
    pins both); and ``PGSYSCONFDIR`` and ``PGLOCALEDIR``. ``PGSERVICE`` is
    refused (``refuse_service_environment``)."""
    root = (
        ABSENT_ROOT_CERTIFICATE if store.sslrootcert is None else str(store.sslrootcert)
    )
    return (
        ("hostaddr", hostaddr),
        ("sslmode", store.sslmode),
        ("sslrootcert", root),
        # No client certificate is sent, and the paths name nothing, so no
        # certificate or key file is read whatever PGSSLCERT and PGSSLKEY
        # say.
        ("sslcertmode", "disable"),
        ("sslcert", ABSENT_CLIENT_CERTIFICATE),
        ("sslkey", ABSENT_CLIENT_KEY),
        ("sslcrl", ABSENT_CRL),
        ("sslcrldir", ABSENT_CRL_DIRECTORY),
        ("ssl_min_protocol_version", "TLSv1.2"),
        ("ssl_max_protocol_version", "TLSv1.3"),
        # libpq's defaults, pinned: SNI for the configured name, the
        # PostgreSQL negotiation, no compression.
        ("sslsni", "1"),
        ("sslnegotiation", "postgres"),
        ("sslcompression", "0"),
        ("gssencmode", "disable"),
        ("gssdelegation", "0"),
        ("krbsrvname", "postgres"),
        # Password methods: SCRAM only; md5 is not accepted.
        ("require_auth", "scram-sha-256"),
        # libpq's default, pinned: binding when the server offers it.
        ("channel_binding", "prefer"),
        # A password is always given, so no password file is consulted.
        ("passfile", ABSENT_PASSWORD_FILE),
        # A standby is refused at connect, and a role or database default
        # of default_transaction_read_only reaches the preflight.
        ("target_session_attrs", "primary"),
        ("load_balance_hosts", "disable"),
        # The protocol PostgreSQL 17 speaks; PGMINPROTOCOLVERSION=3.2
        # would otherwise refuse every connection.
        ("min_protocol_version", "3.0"),
        ("max_protocol_version", "3.0"),
        # The session: no PGOPTIONS settings (the backup and restore tools
        # replace this with their own pins, ``pg_tools._SESSION_OPTIONS``),
        # UTF8, a fixed name, never a replication connection.
        ("options", ""),
        ("client_encoding", "UTF8"),
        ("application_name", "cairn"),
        ("fallback_application_name", "cairn"),
        ("replication", "false"),
        # TLS traffic keys are written nowhere: the explicit empty value
        # clears one a service file might give.
        ("sslkeylogfile", ""),
        # No client key, so no passphrase; no peer check (Unix sockets
        # only); the GSS library libpq uses on this platform, GSS being
        # disabled; no OAuth, whose method require_auth refuses anyway.
        ("sslpassword", ""),
        ("requirepeer", ""),
        ("gsslib", "gssapi"),
        ("oauth_issuer", ""),
        ("oauth_client_id", ""),
        ("oauth_client_secret", ""),
        ("oauth_scope", ""),
        # TCP: keepalives on, with Linux's own defaults stated, since libpq
        # has no explicit value for "the system's" (0 and "" both refuse
        # the connection); the lease replaces them with its shorter ones.
        # No user timeout beyond the system's (0 is that value).
        ("keepalives", "1"),
        ("keepalives_idle", "7200"),
        ("keepalives_interval", "75"),
        ("keepalives_count", "9"),
        ("tcp_user_timeout", "0"),
        ("connect_timeout", str(LOGIN_CONNECT_TIMEOUT_S)),
    )


# The keywords of the bundled libpq the login does not pass, with the
# reason. host, hostaddr, port, dbname, user and password are its fields.
NOT_PASSED: Final = {
    "service": "an explicit empty service is looked up as a name and refused; "
    "PGSERVICE, the only other way to one, refuses the start",
    "scram_client_key": "no neutral value (an empty key is refused by libpq); "
    "only a service file could set it, closed by refusing PGSERVICE",
    "scram_server_key": "as scram_client_key",
}


def resolve_hostaddr(host: str, port: int) -> str:
    """An IP literal is its own address; a name is resolved once, stream,
    first result."""
    if store_host_literal(host) is not None:
        return host
    found: Sequence[object] = ()
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        found = ()
    address = _first_address(found)
    if address is None:
        raise LeaseError("data_unavailable")
    return address


def _check_hostaddr(host: str, hostaddr: str) -> None:
    selected = store_host_literal(hostaddr)
    literal = store_host_literal(host)
    if selected is None or (literal is not None and selected != literal):
        raise ConfigError("store_value_invalid", "store")


def _first_address(found: Sequence[object]) -> str | None:
    if not found:
        return None
    first = found[0]
    if not isinstance(first, tuple) or len(first) != 5:
        return None
    sockaddr = first[4]
    if not isinstance(sockaddr, tuple) or not sockaddr:
        return None
    address = sockaddr[0]
    return address if isinstance(address, str) and address else None


def _read_password(path: Path) -> Secret:
    """The project's credential-file rules (``composition._read_credential``):
    exactly one trailing newline stripped, an empty file is absence, the
    rest is the value, strict UTF-8 without NUL. The value is held in a
    ``Secret`` at once, and nothing of it survives in this frame when the
    refusal is raised."""
    from cairn.catalogue.pg_migration import Secret

    readable = True
    try:
        raw = path.read_bytes()
    except (OSError, ValueError):
        # ValueError: a path holding a NUL, which the config refuses.
        readable = False
        raw = b""
    text = password_text(raw) if readable else None
    del raw
    if text is None:
        raise ConfigError("credentials_unavailable", "store.password_file")
    return Secret(text)


def password_text(raw: bytes) -> str | None:
    """Decode a PostgreSQL password file for the login reader and provisioner."""
    value = raw.removesuffix(b"\n")
    if not value:
        return None
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return None if "\x00" in text else text


# --- The preflight seam ------------------------------------------------------------


def _preflight(login: PgLogin, roles: Roles, *, allow_unactivated: bool) -> str | None:
    """The pre-publication preflight, ``catalogue/pg_startup.preflight``,
    imported at call time: this module imports no driver, and the module
    attribute is a test seam. It returns the catalogue's stored instance
    identifier, or None when there is no single one to compare; it raises
    ``PgStartupError`` with a closed ``.code``, or
    ``LeaseError("data_unavailable")``."""
    module = importlib.import_module(_PREFLIGHT_MODULE)
    stored = module.preflight(login, roles, allow_unactivated=allow_unactivated)
    return stored if isinstance(stored, str) else None


def _startup_code(error: BaseException) -> str | None:
    """The closed code of the preflight's ``PgStartupError``, or None."""
    module = sys.modules.get(_PREFLIGHT_MODULE)
    kind = getattr(module, "PgStartupError", None)
    if not isinstance(kind, type) or not isinstance(error, kind):
        return None
    code = getattr(error, "code", None)
    return code if isinstance(code, str) and _CLOSED_CODE.fullmatch(code) else None


# --- The owner -------------------------------------------------------------------


class Owned:
    """One generation's ownership: ``store``, the concrete store, and
    ``check()``, which raises ``LeaseError`` once the lease is lost."""

    __slots__ = ("_lease", "store")

    def __init__(self, store: PostgresStore, lease: PostgresLease) -> None:
        self.store = store
        self._lease = lease

    @property
    def postgres_generation(self) -> tuple[int, str]:
        """The PostgreSQL generation this store opened under."""
        generation = self._lease.ownership
        return generation.epoch, generation.run_id

    def check(self) -> None:
        self._lease.check()


class Owner:
    """See the module docstring. Built by ``open_owner``. Its methods are
    serialised: ``release()`` called while ``acquire()`` runs waits for it,
    then ends what it acquired."""

    def __init__(
        self,
        config: CairnConfig,
        *,
        login: PgLogin,
        roles: Roles,
        write_idle_timeout_ms: int | None = None,
        allow_unactivated: bool = False,
    ) -> None:
        self._config = config
        self._login = login
        self._roles = roles
        self._write_idle_timeout_ms = write_idle_timeout_ms
        self._allow_unactivated = allow_unactivated
        self._lock = threading.Lock()
        self._used = False
        self._owned: Owned | None = None
        self._pg_lease: PostgresLease | None = None
        self._pg_store: PostgresStore | None = None

    @property
    def login(self) -> PgLogin:
        """The generation's one login."""
        return self._login

    def acquire(self) -> Owned:
        with self._lock:
            if self._used:
                raise LeaseError("data_unavailable")
            self._used = True
            return self._acquire_postgres(self._login, self._roles)

    # Whatever acquisition opens is registered on the owner before it is
    # opened, inside the region whose failure unwinds it, so that release()
    # finds it whatever interrupts acquire(): an interrupt after the store
    # was built and before acquire() returned included (G3). Every path
    # that ends something, the unwinding and release() alike, clears its
    # registration only after the end has returned, so release() can be
    # called again after an interrupt at any point.

    def _acquire_postgres(self, login: PgLogin, roles: Roles) -> Owned:
        from cairn.catalogue.pg_lease import PostgresLease
        from cairn.catalogue.pg_migration import discard_driver_traceback
        from cairn.catalogue.postgres_store import PostgresStore

        lease = PostgresLease(login, run_id=uuid4(), role=roles.app)
        self._pg_lease = lease
        refusal: LeaseError | None = None
        try:
            lease.acquire()
            stored = _preflight(login, roles, allow_unactivated=self._allow_unactivated)
            if stored is not None and stored != str(self._config.instance_id):
                # Before the publication, which would spend an ownership
                # generation in a database that is another instance's.
                raise LeaseError("instance_mismatch")
            lease.publish()
            self._pg_store = PostgresStore(
                login,
                lease=lease,
                write_idle_timeout_ms=self._write_idle_timeout_ms,
                max_connections=POOL_MAX_CONNECTIONS,
            )
            self._owned = Owned(self._pg_store, lease)
        except BaseException as error:
            # A store whose construction failed has closed what it opened;
            # one built before an interrupt reached this handler is closed
            # here. The lease connection is closed last.
            self._unwind_postgres()
            refusal = _refusal(error)
            if refusal is None:
                raise
            discard_driver_traceback(error)
        if refusal is not None:
            raise refusal
        assert self._owned is not None
        return self._owned

    def _unwind_postgres(self) -> None:
        """The store's pool, then the lease, always; each registration
        cleared once what it names is closed."""
        store, lease = self._pg_store, self._pg_lease
        self._owned = None
        try:
            if store is not None:
                store.close()
                self._pg_store = None
        finally:
            if lease is not None:
                lease.release()
                self._pg_lease = None

    def release(self) -> None:
        """Ends what ``acquire()`` took, or whatever part of it an
        interrupted ``acquire()`` left registered: the store's pool, then
        the lease, always."""
        with self._lock:
            self._used = True
            self._unwind_postgres()


def _refusal(error: BaseException) -> LeaseError | None:
    """What a failure of acquisition is, once unwound: None to let it go
    on as it is (a refusal of the lease's or the preflight's own, an
    interrupt, a fault of the code), or the refusal raised in its place,
    without its context."""
    if isinstance(error, LeaseError) or not isinstance(error, Exception):
        return None
    code = _startup_code(error)
    if code is not None:
        return LeaseError("data_unavailable", detail=code)
    if isinstance(error, StoreError):
        return LeaseError("data_unavailable", detail="store_open_failed")
    if _from_driver(error):
        # Never carried on: a driver exception's frames hold the login.
        return LeaseError("data_unavailable")
    return None


def _from_driver(error: BaseException) -> bool:
    """Whether ``error`` is the database driver's, told by the modules of
    its classes: this module imports no driver (the statement registry's
    test of its adapter modules)."""
    return any(
        kind.__module__.split(".")[0] in {"psycopg", "psycopg_pool"}
        for kind in type(error).__mro__
    )


class PackagingError(Exception):
    """The installation's own packaged migration set cannot be read:
    ``code`` is ``packaged_migrations_invalid``, as the verifier names the
    same fault. A broken build, not a refusal of the catalogue."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"packaging error: {code}")


def open_owner(
    config: CairnConfig,
    *,
    login: PgLogin | None = None,
    hostaddr: str | None = None,
    write_idle_timeout_ms: int | None = None,
    allow_unactivated: bool = False,
) -> Owner:
    """Build the login and read the packaged roles for an unacquired owner.
    A login failure raises ``ConfigError``, a host resolution failure raises
    ``LeaseError("data_unavailable")`` and an unreadable packaged set raises
    ``PackagingError``. A supplied login must match the configured app login
    and the command's separately supplied ``hostaddr``.

    ``write_idle_timeout_ms`` is the store's write idle allowance. An offline
    command can set it for a long computation between statements; a serving
    owner leaves it unset.

    Only restore verification sets ``allow_unactivated``, permitting an
    absent activation receipt. The rest of preflight and the instance
    comparison still run before publication."""
    from cairn.catalogue.pg_migration import PgMigrationError, load_pg_migration_set

    if login is None:
        login = build_login(config.store, hostaddr=hostaddr)
    else:
        refuse_service_environment(os.environ)
        store = config.store
        if hostaddr is None:
            raise ConfigError("store_value_invalid", "store")
        _check_hostaddr(store.host, hostaddr)
        if (login.host, login.port, login.dbname, login.user) != (
            store.host,
            store.port,
            store.database,
            store.user,
        ) or dict(login.parameters) != dict(_parameters(store, hostaddr)):
            raise ConfigError("store_value_invalid", "store")
    unreadable = False
    try:
        roles = load_pg_migration_set().roles
    except PgMigrationError:
        unreadable = True
    if unreadable:
        # Raised outside the handler: a closed code and nothing else.
        raise PackagingError("packaged_migrations_invalid")
    return Owner(
        config,
        login=login,
        roles=roles,
        write_idle_timeout_ms=write_idle_timeout_ms,
        allow_unactivated=allow_unactivated,
    )


# --- The server's handle -----------------------------------------------------------


class ServingStore:
    """The server's catalogue handle. ``describe``, ``read``, ``write`` and
    ``resolve`` reach the bound store directly. Each raises
    ``StoreUnavailable("store_not_open")`` before ``bind`` or after ``close``.

    ``bind`` is allowed once per handle and never on a closed one: a
    second is ``LeaseError("data_unavailable")``, so one application
    serves one generation and no caller holding the handle can reach a
    successor's ownership. ``used`` says whether that has happened, for a
    lifespan that must refuse a second run before it acquires anything.
    ``close()`` is final and does not close the store: its owner does.

    The admission point is the entry of a block: ``read()``, ``write()``
    and ``resolve()`` return a block of the handle's own that checks
    "bound and not closed" in ``__enter__``, immediately before entering
    the store's. A block already entered goes on under the database's
    rules."""

    def __init__(self) -> None:
        self._store: CatalogueStore | None = None
        self._used = False
        self._lock = threading.Lock()

    @property
    def used(self) -> bool:
        return self._used

    def bind(self, store: CatalogueStore) -> None:
        with self._lock:
            if self._used:
                raise LeaseError("data_unavailable")
            self._used = True
            self._store = store

    def close(self) -> None:
        with self._lock:
            self._used = True
            self._store = None

    def _admitted(self) -> CatalogueStore:
        store = self._store
        if store is None:
            # Closed for a lost lease or a shutdown: nothing was sent, and
            # the instance that restarts may serve the retry.
            raise StoreUnavailable("store_not_open")
        return store

    def describe(self) -> StoreIdentity:
        return self._admitted().describe()

    def reachable(self, within: float) -> bool:
        """Check whether the bound store responds within the readiness budget."""
        store = self._store
        if store is None:
            return False
        from cairn.catalogue.postgres_store import PostgresStore

        # Injected test stores have no server to ask.
        if not isinstance(store, PostgresStore):
            return True
        return store.reachable(within)

    def read(self) -> AbstractContextManager[StoreConnection]:
        return _Admission(self, _forward_read)

    def write(self) -> AbstractContextManager[StoreWriteConnection]:
        return _Admission(self, _forward_write)

    def resolve(self) -> AbstractContextManager[StoreResolveConnection]:
        return _Admission(self, _forward_resolve)


# The handle's forwarding calls: reviewed pass-through sites of the write
# inventory (tests/catalogue/test_pg_fence.py).
def _forward_read(store: CatalogueStore) -> AbstractContextManager[StoreConnection]:
    return store.read()


def _forward_write(
    store: CatalogueStore,
) -> AbstractContextManager[StoreWriteConnection]:
    return store.write()


def _forward_resolve(
    store: CatalogueStore,
) -> AbstractContextManager[StoreResolveConnection]:
    return store.resolve()


class _Admission[T]:
    """One block through the handle, entered once."""

    __slots__ = ("_block", "_entered", "_handle", "_open")

    def __init__(
        self,
        handle: ServingStore,
        open_block: Callable[[CatalogueStore], AbstractContextManager[T]],
    ) -> None:
        self._handle = handle
        self._open = open_block
        self._block: AbstractContextManager[T] | None = None
        self._entered = False

    def __enter__(self) -> T:
        if self._entered:
            raise StoreError("a store block is entered once")
        self._entered = True
        block = self._open(self._handle._admitted())
        value = block.__enter__()
        self._block = block
        return value

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        block, self._block = self._block, None
        if block is None:
            return None
        return block.__exit__(exc_type, exc_value, traceback)


# --- The store's TLS certificates at start -----------------------------------------

STORE_CERTIFICATE_TIMEOUT_S: Final = 2.0
# PostgreSQL's SSLRequest: length 8, then the code 1234 5679.
_SSL_REQUEST: Final = struct.pack("!ii", 8, 80877103)


def server_certificate(login: PgLogin, timeout: float) -> x509.Certificate | None:
    """The certificate the store presents, read by one TLS handshake made
    as libpq makes it: to ``hostaddr``, with the SSLRequest negotiation,
    TLS 1.2 or later, verified against ``sslrootcert`` and, for
    ``verify-full``, for ``host``. No startup message is sent, so nothing
    is authenticated; the close is announced, so the server logs nothing.
    None when the server declines TLS."""
    from cryptography import x509

    parameters = dict(login.parameters)
    # Construct the context directly: create_default_context also reads
    # SSLKEYLOGFILE, and the store's connections disable key logging.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=parameters["sslrootcert"])
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = parameters["sslmode"] == "verify-full"
    address = (parameters["hostaddr"], login.port)
    with socket.create_connection(address, timeout=timeout) as raw:
        raw.sendall(_SSL_REQUEST)
        if raw.recv(1) != b"S":
            return None
        tls = context.wrap_socket(raw, server_hostname=login.host)
        try:
            der = tls.getpeercert(binary_form=True)
            try:
                tls.unwrap()
            except (OSError, ValueError):
                pass
        finally:
            tls.close()
    return None if der is None else x509.load_der_x509_certificate(der)


def store_certificate_warnings(
    login: PgLogin,
    now: datetime,
    *,
    probe: Callable[[PgLogin, float], x509.Certificate | None] = server_certificate,
) -> list[tuple[str, x509.Certificate | None]]:
    """The store's TLS certificates that ``serve`` warns of at start:
    ``("server", certificate)`` when the server's is expiring and
    ``("ca", certificate)`` for each CA in ``sslrootcert`` that issued it and
    is expiring (``pg_secrets.leaf_expiring`` and ``ca_expiring``); with
    ``None`` for one that could not be read. When the server's could not be
    read, every CA in the file is judged. Nothing for ``sslmode`` without
    verification, which names no CA. Never raises an ``Exception``: the
    check is a warning and does not stop the start."""
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature

    from cairn.catalogue.pg_secrets import ca_expiring, leaf_expiring

    parameters = dict(login.parameters)
    if parameters.get("sslmode") not in {"verify-ca", "verify-full"}:
        return []
    found: list[tuple[str, x509.Certificate | None]] = []
    leaf: x509.Certificate | None
    try:
        leaf = probe(login, STORE_CERTIFICATE_TIMEOUT_S)
    except Exception:
        leaf = None
    if leaf is None:
        found.append(("server", None))
    elif leaf_expiring(leaf, now):
        found.append(("server", leaf))
    try:
        roots = x509.load_pem_x509_certificates(
            Path(parameters["sslrootcert"]).read_bytes()
        )
    except Exception:
        found.append(("ca", None))
        return found
    for root in roots:
        if leaf is not None:
            try:
                leaf.verify_directly_issued_by(root)
            except (ValueError, TypeError, InvalidSignature):
                continue
        if ca_expiring(root, now):
            found.append(("ca", root))
    return found
