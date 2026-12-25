"""The store factory and the server's handle (plan slice 4, PR D, Steps 1
and 2): the login, the environment refusal, ``open_owner`` and its
unwinding on both backends, ``ServingStore``."""

from __future__ import annotations

import os
import select
import signal
import socket
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import psycopg
import pytest
from cryptography import x509
from psycopg import pq
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from support.postgres import PostgresDatabase
from support.served import lease_free
from support.tamper import connect as pg_connect

from cairn.catalogue import pg_lease, pg_secrets, postgres_store
from cairn.catalogue.pg_lease import PostgresLease
from cairn.catalogue.pg_migration import PgLogin, initialise_instance
from cairn.catalogue.postgres_store import PostgresStore
from cairn.catalogue.store import StoreError
from cairn.catalogue.verification import _rebuild_scope_index, verify_catalogue
from cairn.operations import pg_tools
from cairn.runtime import ownership
from cairn.runtime.config import CairnConfig, ConfigError, HttpConfig, PathConfig
from cairn.runtime.config import StoreConfig as Store
from cairn.runtime.lease import LeaseError
from cairn.runtime.ownership import (
    ABSENT_CLIENT_CERTIFICATE,
    ABSENT_CLIENT_KEY,
    ABSENT_CRL,
    ABSENT_CRL_DIRECTORY,
    ABSENT_PASSWORD_FILE,
    ABSENT_ROOT_CERTIFICATE,
    Owned,
    Owner,
    ServingStore,
    build_login,
    open_owner,
    resolve_hostaddr,
)

INSTANCE = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
FAKE_PASSWORD = "not-a-real-password"
LOGIN_KEYWORDS = frozenset(
    {
        "host",
        "hostaddr",
        "port",
        "dbname",
        "user",
        "password",
        "sslmode",
        "sslrootcert",
        "sslcertmode",
        "sslcrl",
        "sslcrldir",
        "ssl_min_protocol_version",
        "gssencmode",
        "gssdelegation",
        "require_auth",
        "target_session_attrs",
        "connect_timeout",
        "sslcert",
        "sslkey",
        "ssl_max_protocol_version",
        "sslsni",
        "sslnegotiation",
        "sslcompression",
        "krbsrvname",
        "channel_binding",
        "passfile",
        "load_balance_hosts",
        "min_protocol_version",
        "max_protocol_version",
        "options",
        "client_encoding",
        "application_name",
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
    }
)


def _config(tmp_path: Path, store: Store) -> CairnConfig:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=INSTANCE,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=data, credentials=tmp_path / "credentials"),
        store=store,
    )


def _password_file(tmp_path: Path, content: bytes) -> Path:
    path = tmp_path / "store-password"
    path.write_bytes(content)
    return path


def _store(tmp_path: Path, **fields: Any) -> Store:
    values: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": 5432,
        "database": "cairn",
        "user": "cairn_app",
        "sslmode": "disable",
        **fields,
    }
    if "password_file" not in values:
        values["password_file"] = _password_file(
            tmp_path, FAKE_PASSWORD.encode() + b"\n"
        )
    return Store(**values)


# --- The login -----------------------------------------------------------------------


def test_the_login_carries_exactly_these_keywords(tmp_path: Path) -> None:
    login = build_login(_store(tmp_path))
    keywords = login.keywords()
    assert set(keywords) == LOGIN_KEYWORDS
    assert {k: v for k, v in keywords.items() if k != "password"} == {
        "host": "127.0.0.1",
        "hostaddr": "127.0.0.1",
        "port": 5432,
        "dbname": "cairn",
        "user": "cairn_app",
        "sslmode": "disable",
        "sslrootcert": ABSENT_ROOT_CERTIFICATE,
        "sslcertmode": "disable",
        "sslcrl": ABSENT_CRL,
        "sslcrldir": ABSENT_CRL_DIRECTORY,
        "ssl_min_protocol_version": "TLSv1.2",
        "gssencmode": "disable",
        "gssdelegation": "0",
        "require_auth": "scram-sha-256",
        "target_session_attrs": "primary",
        "sslcert": ABSENT_CLIENT_CERTIFICATE,
        "sslkey": ABSENT_CLIENT_KEY,
        "ssl_max_protocol_version": "TLSv1.3",
        "sslsni": "1",
        "sslnegotiation": "postgres",
        "sslcompression": "0",
        "krbsrvname": "postgres",
        "channel_binding": "prefer",
        "passfile": ABSENT_PASSWORD_FILE,
        "load_balance_hosts": "disable",
        "min_protocol_version": "3.0",
        "max_protocol_version": "3.0",
        "options": "",
        "client_encoding": "UTF8",
        "application_name": "cairn",
        "fallback_application_name": "cairn",
        "replication": "false",
        "sslkeylogfile": "",
        "sslpassword": "",
        "requirepeer": "",
        "gsslib": "gssapi",
        "oauth_issuer": "",
        "oauth_client_id": "",
        "oauth_client_secret": "",
        "oauth_scope": "",
        "keepalives": "1",
        "keepalives_idle": "7200",
        "keepalives_interval": "75",
        "keepalives_count": "9",
        "tcp_user_timeout": "0",
        "connect_timeout": "5",
    }
    assert login.password.reveal() == FAKE_PASSWORD
    assert FAKE_PASSWORD not in repr(login) + str(login)


def test_a_configured_root_certificate_is_passed(tmp_path: Path) -> None:
    root = tmp_path / "root.crt"
    login = build_login(_store(tmp_path, sslmode="verify-ca", sslrootcert=root))
    assert login.keywords()["sslrootcert"] == str(root)


def test_the_absent_paths_cannot_exist() -> None:
    for path in (
        ABSENT_ROOT_CERTIFICATE,
        ABSENT_CRL,
        ABSENT_CRL_DIRECTORY,
        ABSENT_CLIENT_CERTIFICATE,
        ABSENT_CLIENT_KEY,
        ABSENT_PASSWORD_FILE,
    ):
        assert path.startswith("/dev/null/")
        with pytest.raises(NotADirectoryError):
            os.stat(path)


def test_every_keyword_is_one_the_bundled_libpq_knows(tmp_path: Path) -> None:
    """sslcertmode, gssdelegation and require_auth need libpq 16; the
    bundled one is checked, and psycopg passes every keyword through."""
    assert pq.version() >= 160000
    known = {option.keyword.decode() for option in pq.Conninfo.get_defaults()}
    assert LOGIN_KEYWORDS <= known
    keywords = build_login(_store(tmp_path)).keywords()
    parsed = conninfo_to_dict(make_conninfo(**keywords))
    assert set(parsed) == LOGIN_KEYWORDS
    assert "service" not in parsed


@pytest.mark.parametrize(
    "content", [b"", b"\n", b"\xff\xfe", b"pass\x00word", None], ids=repr
)
def test_an_unusable_password_file_is_credentials_unavailable(
    tmp_path: Path, content: bytes | None
) -> None:
    path = tmp_path / "store-password"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(ConfigError) as raised:
        build_login(_store(tmp_path, password_file=path))
    assert (raised.value.code, raised.value.field) == (
        "credentials_unavailable",
        "store.password_file",
    )
    assert raised.value.__context__ is None


def test_a_password_file_read_fails_without_keeping_the_bytes(tmp_path: Path) -> None:
    path = _password_file(tmp_path, b"sentinel\x00password")
    with pytest.raises(ConfigError) as raised:
        build_login(_store(tmp_path, password_file=path))
    traceback = raised.value.__traceback__
    frames = 0
    while traceback is not None:
        frame = traceback.tb_frame
        if frame.f_code.co_filename == ownership.__file__:
            frames += 1
            assert "sentinel" not in repr(frame.f_locals)
        traceback = traceback.tb_next
    assert frames


def test_one_trailing_newline_is_stripped(tmp_path: Path) -> None:
    path = _password_file(tmp_path, b"secret\n\n")
    assert build_login(_store(tmp_path, password_file=path)).password.reveal() == (
        "secret\n"
    )


# --- The environment: explicit keywords, and PGSERVICE refused ----------------------

HOSTILE = "hostile-sentinel"
# The login's own fields, set by the test below where it must be.
OWN_FIELDS = frozenset({"host", "hostaddr", "port", "dbname", "user", "password"})


def _effective(keywords: dict[str, Any]) -> dict[str, str | None]:
    """What libpq resolves for ``keywords``, the environment applied, read
    from a connection started towards a closed port and finished at once.
    Only keywords' values are returned, the caller names the ones it
    compares; no environment mapping is read or shown."""
    attempt = pq.PGconn.connect_start(
        make_conninfo(**{**keywords, "hostaddr": "127.0.0.1", "port": 1}).encode()
    )
    try:
        return {
            option.keyword.decode(): (
                None if option.val is None else option.val.decode()
            )
            for option in attempt.info
        }
    finally:
        attempt.finish()


def test_every_libpq_keyword_is_passed_or_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every keyword the bundled libpq lists, with an environment variable
    or not: the login passes it, or it is one of ``NOT_PASSED``, each with
    its reason. Each passed one keeps its value with its variable set to
    something hostile, an empty value included."""
    login = build_login(_store(tmp_path))
    keywords = login.keywords()
    options = list(pq.Conninfo.get_defaults())
    listed = {option.keyword.decode() for option in options}
    assert listed - set(keywords) == set(ownership.NOT_PASSED)
    assert all(ownership.NOT_PASSED.values())
    assert set(keywords) <= listed
    for option in options:
        keyword = option.keyword.decode()
        if option.envvar and keyword in keywords and keyword not in OWN_FIELDS:
            monkeypatch.setenv(option.envvar.decode(), HOSTILE)
    effective = _effective(keywords)
    for keyword in set(keywords) - OWN_FIELDS:
        assert effective[keyword] == str(keywords[keyword]), keyword
    assert effective["options"] == ""
    assert effective["sslkeylogfile"] == ""


def test_a_service_file_overrides_nothing_the_login_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What PGSERVICE would open, read with the refusal bypassed: every
    keyword the login passes keeps its value, sslkeylogfile cleared by its
    explicit empty value; the SCRAM keys, which have no neutral value, are
    the service file's. That is why PGSERVICE refuses the start."""
    login = build_login(_store(tmp_path))
    services = tmp_path / "pg_service.conf"
    services.write_text(
        "[hostile]\nsslkeylogfile=/tmp/cairn-hostile-keys\nkeepalives_idle=1\n"
        "replication=database\noptions=-c work_mem=6666kB\n"
        "scram_client_key=AAAA\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PGSERVICEFILE", str(services))
    monkeypatch.setenv("PGSERVICE", "hostile")
    effective = _effective(login.keywords())
    assert effective["sslkeylogfile"] == ""
    assert effective["keepalives_idle"] == "7200"
    assert effective["replication"] == "false"
    assert effective["options"] == ""
    assert effective["scram_client_key"] == "AAAA"


@pytest.mark.parametrize("value", ["hostile", ""])
@pytest.mark.parametrize("carried", [False, True])
def test_pgservice_refuses_the_start_named_not_valued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str, carried: bool
) -> None:
    store = _store(tmp_path)
    hostaddr = store.host if carried else None
    login = build_login(store, hostaddr=hostaddr) if carried else None
    monkeypatch.setenv("PGSERVICE", value + "-service-sentinel" if value else "")
    with pytest.raises(ConfigError) as raised:
        open_owner(_config(tmp_path, store), login=login, hostaddr=hostaddr)
    error = raised.value
    assert (error.code, error.variable) == ("store_environment_override", "PGSERVICE")
    assert "sentinel" not in repr(error.args) + str(error)
    assert error.__context__ is None and error.__cause__ is None


@pytest.mark.parametrize(
    "unrelated",
    ["PG_EXAMPLE_HOST", "PG_EXAMPLE_PORT", "PGFOO_BAR", "PGSERVICEFILE", "PGHOST"],
)
def test_other_pg_variables_do_not_refuse_a_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unrelated: str
) -> None:
    monkeypatch.setenv(unrelated, "10.0.0.9")
    owner = open_owner(_config(tmp_path, _store(tmp_path)))
    assert owner.login is not None
    assert owner.login.keywords()["hostaddr"] == "127.0.0.1"


def test_a_nul_in_a_keyword_value_is_refused_by_the_login_builder(
    tmp_path: Path,
) -> None:
    """The second line behind the config's refusal: a block that bypassed
    validation still cannot make a login whose value libpq would cut."""
    root = tmp_path / "root.crt"
    store = Store.model_construct(
        **{
            **_store(tmp_path).model_dump(),
            "sslmode": "verify-full",
            "sslrootcert": Path(str(root) + "\x00sslmode=disable"),
        }
    )
    with pytest.raises(ConfigError) as raised:
        build_login(store)
    assert raised.value.code == "store_value_invalid"


def test_a_nul_in_the_password_file_path_is_credentials_unavailable(
    tmp_path: Path,
) -> None:
    store = Store.model_construct(
        **{
            **_store(tmp_path).model_dump(),
            "password_file": Path(str(tmp_path) + "/p\x00"),
        }
    )
    with pytest.raises(ConfigError) as raised:
        build_login(store)
    assert (raised.value.code, raised.value.field) == (
        "credentials_unavailable",
        "store.password_file",
    )
    assert raised.value.__context__ is None


@pytest.mark.parametrize("keyword", ["sslpassword", "oauth_client_secret"])
def test_a_secret_keyword_is_allowed_only_empty(keyword: str) -> None:
    from cairn.catalogue.pg_migration import Secret

    PgLogin("h", 1, "d", "u", Secret("p"), ((keyword, ""),))
    with pytest.raises(ValueError):
        PgLogin("h", 1, "d", "u", Secret("p"), ((keyword, "a-secret"),))


def _addresses(*found: str) -> list[tuple[Any, ...]]:
    return [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 5432))
        for address in found
    ]


def test_a_name_is_resolved_once_and_kept_beside_its_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Any, ...]] = []

    def resolve(*arguments: Any, **options: Any) -> list[tuple[Any, ...]]:
        calls.append((arguments, options))
        return _addresses("192.0.2.7", "192.0.2.8")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    login = build_login(
        _store(
            tmp_path,
            host="db.example.org",
            sslmode="verify-full",
            sslrootcert=tmp_path / "root.crt",
        )
    )
    assert (login.host, login.keywords()["hostaddr"]) == ("db.example.org", "192.0.2.7")
    assert calls == [(("db.example.org", 5432), {"type": socket.SOCK_STREAM})]


@pytest.mark.parametrize(
    "failure", [socket.gaierror(socket.EAI_NONAME, "x"), [], UnicodeError("label")]
)
def test_a_name_that_resolves_to_nothing_is_data_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Any
) -> None:
    def resolve(*arguments: Any, **options: Any) -> list[tuple[Any, ...]]:
        if isinstance(failure, BaseException):
            raise failure
        return list(failure)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    store = _store(
        tmp_path,
        host="db.example.org",
        sslmode="verify-full",
        sslrootcert=tmp_path / "root.crt",
    )
    with pytest.raises(LeaseError) as raised:
        build_login(store)
    assert raised.value.code == "data_unavailable"
    assert raised.value.__context__ is None


def test_an_ip_literal_is_not_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def resolve(*arguments: Any, **options: Any) -> Any:
        raise AssertionError("resolved")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    login = build_login(_store(tmp_path, host="::1", sslmode="require"))
    assert login.keywords()["hostaddr"] == "::1"


def test_one_resolved_address_is_carried_through_all_the_role_logins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def resolve(host: str, port: int, *, type: int) -> list[tuple[Any, ...]]:
        calls.append((host, port, type))
        return [
            (socket.AF_INET, type, 0, "", (address, port))
            for address in ("192.0.2.10", "192.0.2.11")
        ]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    store = _store(
        tmp_path,
        host="database.example.org",
        sslmode="verify-full",
        sslrootcert=tmp_path / "root.crt",
    )
    hostaddr = resolve_hostaddr(store.host, store.port)
    backup = build_login(
        store.model_copy(update={"user": "cairn_backup"}), hostaddr=hostaddr
    )
    owner = build_login(
        store.model_copy(update={"user": "cairn_owner"}), hostaddr=hostaddr
    )
    app = build_login(store, hostaddr=hostaddr)
    other_address = build_login(store, hostaddr="192.0.2.11")
    store.password_file.unlink()
    config = _config(tmp_path, store)
    assert open_owner(config, login=app, hostaddr=hostaddr).login is app
    with pytest.raises(ConfigError) as caught:
        open_owner(config, login=other_address, hostaddr=hostaddr)
    assert caught.value.code == "store_value_invalid"
    with pytest.raises(ConfigError) as caught:
        open_owner(config, login=app)
    assert caught.value.code == "store_value_invalid"
    assert calls == [(store.host, store.port, socket.SOCK_STREAM)]
    assert [login.user for login in (backup, owner, app)] == [
        "cairn_backup",
        "cairn_owner",
        "cairn_app",
    ]
    for login in (backup, owner, app):
        assert login.host == store.host
        assert dict(login.parameters)["hostaddr"] == hostaddr


def test_owner_refuses_a_carried_login_for_a_different_store(tmp_path: Path) -> None:
    store = _store(tmp_path)
    other = build_login(store.model_copy(update={"database": "other"}))
    with pytest.raises(ConfigError) as caught:
        open_owner(_config(tmp_path, store), login=other, hostaddr=store.host)
    assert caught.value.code == "store_value_invalid"


@pytest.mark.parametrize("hostaddr", ["db.example", "192.0.2.10"])
def test_build_login_refuses_an_invalid_hostaddr(tmp_path: Path, hostaddr: str) -> None:
    with pytest.raises(ConfigError) as caught:
        build_login(_store(tmp_path), hostaddr=hostaddr)
    assert caught.value.code == "store_value_invalid"


@pytest.mark.parametrize("hostaddr", ["db.example", "192.0.2.10"])
def test_open_owner_refuses_an_invalid_carried_hostaddr(
    tmp_path: Path, hostaddr: str
) -> None:
    store = _store(tmp_path)
    login = build_login(store)
    # Match the supplied address so the login comparison cannot mask the guard.
    login = replace(
        login,
        parameters=tuple({**dict(login.parameters), "hostaddr": hostaddr}.items()),
    )
    with pytest.raises(ConfigError) as caught:
        open_owner(_config(tmp_path, store), login=login, hostaddr=hostaddr)
    assert caught.value.code == "store_value_invalid"


# --- Offline PostgreSQL tools -------------------------------------------------------


@pytest.mark.parametrize(
    ("server", "dump", "restore", "detail"),
    [
        (170012, b"17.12 (Debian 17.12-1)", b"17.12", ""),
        (
            160013,
            b"17.12",
            b"17.12",
            "server_version_num=160013, pg_dump=17, pg_restore=17",
        ),
        (
            170012,
            b"18.1",
            b"16.9",
            "server_version_num=170012, pg_dump=18, pg_restore=16",
        ),
        (
            170012,
            b"17.12",
            b"unrecognised",
            "server_version_num=170012, pg_dump=17, pg_restore=unknown",
        ),
    ],
)
def test_tool_pair_and_server_version_gate(
    monkeypatch: pytest.MonkeyPatch,
    server: int,
    dump: bytes,
    restore: bytes,
    detail: str,
) -> None:
    calls = []

    def popen(argv: list[str], **kwargs: Any) -> MagicMock:
        calls.append(argv)
        tool = Path(argv[0]).name
        version = dump if tool == "pg_dump" else restore
        process = MagicMock()
        process.__enter__.return_value = process
        process.returncode = 0
        process.communicate.return_value = (
            f"{tool} (PostgreSQL) ".encode() + version + b"\n",
            None,
        )
        return process

    monkeypatch.setattr(pg_tools, "_tool_argv", lambda argv: argv)
    monkeypatch.setattr(pg_tools, "Popen", popen)
    if detail:
        with pytest.raises(pg_tools.ToolError) as caught:
            pg_tools.check_versions(server)
        assert caught.value.code == "postgres_version_unsupported"
        assert caught.value.detail == detail
    else:
        pg_tools.check_versions(server)
    assert calls == [
        ["/usr/lib/postgresql/17/bin/pg_dump", "--version"],
        ["/usr/lib/postgresql/17/bin/pg_restore", "--version"],
    ]


@pytest.mark.parametrize("operation", ["dump", "restore"])
@pytest.mark.parametrize("outcome", ["ok", "exit", "launch"])
def test_tool_streams_and_passfile_are_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, outcome: str
) -> None:
    password = b"fixture:pass\\word"
    login = build_login(
        _store(
            tmp_path,
            host="::1",
            password_file=_password_file(tmp_path, password + b"\n"),
        )
    )
    directories = []
    dump_options = (
        "--format=custom",
        "--snapshot",
        "00000003-00000001-1",
        "-n",
        "cairn",
        "-n",
        "cairn_index",
        "--exclude-table-data=cairn_index.*",
    )
    restore_options = (
        "--single-transaction",
        "--no-owner",
        "--no-acl",
        "--exit-on-error",
    )

    def popen(argv: list[str], **kwargs: Any) -> MagicMock:
        assert argv[:3] == [
            f"/usr/lib/postgresql/17/bin/pg_{operation}",
            "--no-password",
            "--dbname",
        ]
        assert all(password not in value.encode() for value in argv)
        assert all(password not in value.encode() for value in kwargs["env"].values())
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert kwargs["env"] == {
            "PATH": os.defpath,
            "PGCLIENTENCODING": "UTF8",
            "PGCONNECT_TIMEOUT": "5",
        }
        conninfo = conninfo_to_dict(argv[3])
        assert "password" not in conninfo
        passfile_name = conninfo.pop("passfile")
        assert isinstance(passfile_name, str)
        passfile = Path(passfile_name)
        assert kwargs["pass_fds"] == (int(passfile.name),)
        assert passfile.parent == Path("/dev/fd")
        [directory] = tmp_path.glob("cairn-pg-*")
        directories.append(directory)
        assert stat.S_IMODE(passfile.stat().st_mode) == 0o600
        assert passfile.stat().st_nlink == 0
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert list(directory.iterdir()) == []
        assert (
            passfile.read_bytes()
            == b"\\:\\:1:5432:cairn:cairn_app:fixture\\:pass\\\\word\n"
        )
        assert conninfo["host"] == conninfo["hostaddr"] == "::1"
        assert conninfo["require_auth"] == "scram-sha-256"
        assert conninfo["client_encoding"] == "UTF8"
        # Startup options outrank the role's stored defaults: a quoted
        # search_path in a loaded function moves the definition digest.
        assert conninfo["options"] == (
            "-c quote_all_identifiers=off -c synchronous_commit=on -c jit=off"
        )
        assert set(conninfo) == LOGIN_KEYWORDS - pg_tools._LIBPQ_18_ONLY - {
            "password",
            "passfile",
        }
        if operation == "dump":
            assert argv[4:] == ["--encoding=UTF8", *dump_options]
            assert kwargs["stdin"] == subprocess.DEVNULL
            os.write(kwargs["stdout"].fileno(), b"archive\x00bytes")
        else:
            assert argv[4:] == list(restore_options)
            assert kwargs["stdout"] == subprocess.DEVNULL
            assert os.read(kwargs["stdin"].fileno(), 32) == b"archive\x00bytes"
        if outcome == "launch":
            raise FileNotFoundError(password.decode())
        process = MagicMock()
        process.__enter__.return_value = process
        process.returncode = 1 if outcome == "exit" else 0
        process.communicate.return_value = (None, None)
        return process

    monkeypatch.setattr(pg_tools, "_tool_argv", lambda argv: argv)
    monkeypatch.setattr(pg_tools, "Popen", popen)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    for name in (
        "PGHOSTADDR",
        "PGSERVICE",
        "PGPASSFILE",
        "PGOPTIONS",
        "PGCLIENTENCODING",
        "PATH",
    ):
        monkeypatch.setenv(name, "ambient")
    with tempfile.TemporaryFile(buffering=0) as archive:

        def invoke() -> None:
            if operation == "dump":
                pg_tools.dump(login, archive, options=dump_options)
                archive.seek(0)
                assert archive.read() == b"archive\x00bytes"
            else:
                archive.write(b"archive\x00bytes")
                archive.seek(0)
                pg_tools.restore(archive, login=login, options=restore_options)

        if outcome == "ok":
            invoke()
        else:
            code = "tool_unavailable" if outcome == "launch" else "tool_failed"
            with pytest.raises(pg_tools.ToolError) as caught:
                invoke()
            assert caught.value.code == code
            assert password not in str(caught.value).encode()
            assert caught.value.__cause__ is caught.value.__context__ is None
    assert len(directories) == 1
    assert not directories[0].exists()


@pytest.mark.parametrize("operation", ["dump", "restore", "list"])
@pytest.mark.parametrize("suffix", ["", "=sentinel"])
@pytest.mark.parametrize(
    "switch",
    [
        "-d",
        "--dbname",
        "-h",
        "--host",
        "-p",
        "--port",
        "-U",
        "--username",
        "-f",
        "--file",
        "-E",
        "--encoding",
        "-W",
        "--password",
    ],
)
def test_tool_options_cannot_override_connection_archive_or_encoding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    switch: str,
    suffix: str,
) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("a refused option must not launch a child")

    monkeypatch.setattr(pg_tools, "Popen", unexpected)
    login = build_login(_store(tmp_path))
    option = switch + suffix
    with (
        tempfile.TemporaryFile(buffering=0) as archive,
        pytest.raises(pg_tools.ToolError) as caught,
    ):
        if operation == "dump":
            pg_tools.dump(login, archive, options=(option,))
        elif operation == "restore":
            pg_tools.restore(archive, login=login, options=(option,))
        else:
            pg_tools.restore(archive, options=("--list", option))
    assert str(caught.value) == "tool_options_invalid"


@pytest.mark.parametrize(
    ("options", "connected"),
    [
        ((), False),
        (("--list", "archive"), False),
        (("--schema-only", "--file=-"), False),
        (("--schema-only", "--no-owner"), False),
        (("--list", "-s"), False),
        (("-s", "-s"), False),
        (("-s",), True),
        (("--schema-only",), True),
    ],
)
def test_tool_refuses_invalid_inspection_options_before_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    options: tuple[str, ...],
    connected: bool,
) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("a refused inspection option must not launch a child")

    monkeypatch.setattr(pg_tools, "Popen", unexpected)
    login = build_login(_store(tmp_path)) if connected else None
    with (
        tempfile.TemporaryFile(buffering=0) as archive,
        pytest.raises(pg_tools.ToolError) as caught,
    ):
        pg_tools.restore(archive, login=login, options=options)
    assert str(caught.value) == "tool_options_invalid"


@pytest.mark.parametrize("option", ["-s", "--schema-only"])
def test_tool_returns_schema_only_output_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    tool = tmp_path / "pg_restore"
    schema = b"SET client_encoding = 'UTF8';\n"
    tool.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"assert sys.argv == {[str(tool), option, '--file=-']!r}\n"
        "assert sys.stdin.buffer.read() == b'archive'\n"
        f"sys.stdout.buffer.write({schema!r})\n",
        encoding="utf-8",
    )
    tool.chmod(0o700)
    monkeypatch.setattr(pg_tools, "_BIN", tmp_path)
    with tempfile.TemporaryFile(buffering=0) as archive:
        archive.write(b"archive")
        archive.seek(0)
        assert pg_tools.restore(archive, options=(option,), timeout=10) == schema


@pytest.mark.parametrize("option", ["-l", "--list"])
def test_tool_lists_offline_from_a_raw_descriptor(
    monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    with tempfile.TemporaryFile(buffering=0) as archive:
        fd = archive.fileno()

        def run(tool: str, options: tuple[str, ...], **kwargs: Any) -> bytes:
            assert tool == "pg_restore"
            assert options == (option,)
            assert kwargs["stdin"] == fd
            assert kwargs["stdout"] == subprocess.PIPE
            return b"archive listing"

        monkeypatch.setattr(pg_tools, "_run", run)
        assert pg_tools.restore(fd, options=(option,)) == b"archive listing"


def test_tool_refuses_a_subprocess_sentinel_as_an_archive_descriptor() -> None:
    with pytest.raises(pg_tools.ToolError) as caught:
        pg_tools.restore(subprocess.DEVNULL, options=("--list",))
    assert str(caught.value) == "tool_archive_stream_invalid"


def test_tool_refuses_a_closed_archive_descriptor_before_allocating_passfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    login = build_login(_store(tmp_path))
    with tempfile.TemporaryFile(buffering=0) as archive:
        fd = archive.fileno()

    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("a closed archive descriptor must be refused before allocation")

    monkeypatch.setattr(pg_tools, "TemporaryFile", unexpected)
    with pytest.raises(pg_tools.ToolError, match="^tool_archive_stream_invalid$"):
        pg_tools.dump(login, fd)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux passfile descriptors")
def test_tool_passfile_survives_closed_runner_stdin(tmp_path: Path) -> None:
    _password_file(tmp_path, FAKE_PASSWORD.encode() + b"\n")
    tool = tmp_path / "pg_dump"
    tool.write_text(
        f"#!{sys.executable}\n"
        """\
import sys
from pathlib import Path
from psycopg.conninfo import conninfo_to_dict

passfile = Path(conninfo_to_dict(sys.argv[3])["passfile"])
assert int(passfile.name) >= 3
assert passfile.read_text() == "127.0.0.1:5432:cairn:cairn_app:not-a-real-password\\n"
print("archive")
"""
    )
    tool.chmod(0o700)
    runner = """\
import os
import sys
from pathlib import Path
from cairn.operations import pg_tools
from cairn.runtime.config import StoreConfig
from cairn.runtime.ownership import build_login

directory = Path(sys.argv[1])
pg_tools._BIN = directory
login = build_login(StoreConfig(
    host="127.0.0.1", port=5432, database="cairn", user="cairn_app",
    sslmode="disable", password_file=directory / "store-password",
))
with (directory / "archive").open("wb", buffering=0) as archive:
    os.close(0)
    pg_tools.dump(login, archive, timeout=5)
"""
    subprocess.run(
        [sys.executable, "-c", runner, str(tmp_path)], check=True, timeout=10
    )
    assert (tmp_path / "archive").read_bytes() == b"archive\n"


def test_tool_refuses_a_buffered_archive_after_header_read_and_rewind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("a buffered archive must not launch a child")

    monkeypatch.setattr(pg_tools, "Popen", unexpected)
    path = tmp_path / "archive"
    path.write_bytes(b"PGDMP archive")
    with path.open("rb") as archive:
        assert archive.read(5) == b"PGDMP"
        archive.seek(0)
        assert archive.tell() == 0
        assert os.lseek(archive.fileno(), 0, os.SEEK_CUR) != 0
        with pytest.raises(pg_tools.ToolError) as caught:
            pg_tools.restore(archive, options=("--list",))
    assert str(caught.value) == "tool_archive_stream_invalid"


@pytest.mark.parametrize("separator", [b"\n", b"\r", b"\r\n"])
def test_multiline_tool_password_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, separator: bytes
) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("a multiline password must be refused before launch")

    monkeypatch.setattr(pg_tools, "Popen", unexpected)
    password = b"fixture-line-one" + separator + b"fixture-line-two"
    login = build_login(
        _store(tmp_path, password_file=_password_file(tmp_path, password + b"\n"))
    )
    with (
        tempfile.TemporaryFile(buffering=0) as archive,
        pytest.raises(pg_tools.ToolError) as caught,
    ):
        pg_tools.dump(login, archive)
    assert str(caught.value) == "tool_password_invalid"
    assert caught.value.__cause__ is caught.value.__context__ is None


def test_tool_login_requires_a_pinned_endpoint(tmp_path: Path) -> None:
    login = replace(build_login(_store(tmp_path)), parameters=())
    with (
        tempfile.TemporaryFile(buffering=0) as archive,
        pytest.raises(pg_tools.ToolError) as caught,
    ):
        pg_tools.dump(login, archive)
    assert caught.value.code == "tool_conninfo_invalid"


@pytest.mark.parametrize("changed_pin", ["sslmode", "hostaddr"])
def test_tool_refuses_weakened_tls_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_pin: str
) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("a login with weakened TLS must be refused before launch")

    monkeypatch.setattr(pg_tools, "Popen", unexpected)
    if changed_pin == "sslmode":
        login = build_login(
            _store(
                tmp_path,
                host="database.example.org",
                sslmode="verify-full",
                sslrootcert=tmp_path / "root.crt",
            ),
            hostaddr="192.0.2.10",
        )
        value = "disable"
    else:
        login = build_login(_store(tmp_path))
        value = "192.0.2.10"
    login = replace(
        login,
        parameters=tuple({**dict(login.parameters), changed_pin: value}.items()),
    )
    with (
        tempfile.TemporaryFile(buffering=0) as archive,
        pytest.raises(pg_tools.ToolError) as caught,
    ):
        pg_tools.dump(login, archive)
    assert str(caught.value) == "tool_conninfo_invalid"
    assert caught.value.__cause__ is caught.value.__context__ is None


@pytest.mark.parametrize("returncode", [0, 1])
def test_tool_outcome_survives_passfile_directory_cleanup_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, returncode: int
) -> None:
    tool = tmp_path / "pg_dump"
    tool.write_text(
        f"#!{sys.executable}\nraise SystemExit({returncode})\n", encoding="utf-8"
    )
    tool.chmod(0o700)
    monkeypatch.setattr(pg_tools, "_BIN", tmp_path)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    login = build_login(_store(tmp_path))
    rmdir = os.rmdir
    attempts: list[Path] = []

    def fail_passfile_rmdir(path: str, **kwargs: Any) -> None:
        directory = Path(path)
        if directory.parent == tmp_path and directory.name.startswith("cairn-pg-"):
            attempts.append(directory)
            raise OSError("cannot remove passfile directory")
        rmdir(path, **kwargs)

    with (
        tempfile.TemporaryFile(buffering=0) as archive,
        monkeypatch.context() as cleanup,
    ):
        cleanup.setattr(os, "rmdir", fail_passfile_rmdir)
        if returncode == 0:
            pg_tools.dump(login, archive, timeout=10)
        else:
            with pytest.raises(pg_tools.ToolError, match="^tool_failed$"):
                pg_tools.dump(login, archive, timeout=10)
    [directory] = attempts
    directory.rmdir()


@pytest.mark.parametrize("outcome", ["timeout", "sigterm", "interrupt", "wait error"])
def test_tool_is_reaped_and_its_passfile_is_anonymous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    tool = tmp_path / "pg_dump"
    tool.write_text(
        f"#!{sys.executable}\nimport time\ntime.sleep(60)\n", encoding="utf-8"
    )
    tool.chmod(0o700)
    children = []

    class ToolProcess(subprocess.Popen[bytes]):
        def communicate(
            self, input: bytes | None = None, timeout: float | None = None
        ) -> tuple[bytes, bytes]:
            children.append(self)
            assert self.poll() is None
            argv = self.args
            assert isinstance(argv, list)
            passfile = conninfo_to_dict(argv[argv.index("--dbname") + 1])["passfile"]
            assert isinstance(passfile, str)
            [directory] = tmp_path.glob("cairn-pg-*")
            assert list(directory.iterdir()) == []
            inherited = Path(f"/proc/{self.pid}/fd/{Path(passfile).name}")
            assert inherited.stat().st_nlink == 0
            if outcome == "sigterm":
                self.send_signal(signal.SIGTERM)
            if outcome == "interrupt":
                raise KeyboardInterrupt
            if outcome == "wait error":
                raise RuntimeError("wait failed")
            return super().communicate(input, timeout=timeout)

    monkeypatch.setattr(pg_tools, "Popen", ToolProcess)
    monkeypatch.setattr(pg_tools, "_BIN", tmp_path)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    login = build_login(_store(tmp_path))
    error = {
        "timeout": pg_tools.ToolError,
        "sigterm": pg_tools.ToolError,
        "interrupt": KeyboardInterrupt,
        "wait error": RuntimeError,
    }[outcome]
    with (
        tempfile.TemporaryFile(buffering=0) as archive,
        pytest.raises(error) as caught,
    ):
        pg_tools.dump(login, archive, timeout=0.1 if outcome == "timeout" else 10)
    if outcome == "timeout":
        assert str(caught.value) == "tool_timeout"
    if outcome == "sigterm":
        assert str(caught.value) == "tool_failed"
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert not list(tmp_path.glob("cairn-pg-*"))
    [child] = children
    assert child.returncode == -(
        signal.SIGTERM if outcome == "sigterm" else signal.SIGKILL
    )
    with pytest.raises(ChildProcessError):
        os.waitpid(child.pid, os.WNOHANG)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux parent-death signal")
@pytest.mark.parametrize("death_signal", [signal.SIGTERM, signal.SIGKILL])
def test_tool_dies_when_only_the_runner_is_signalled(
    tmp_path: Path, death_signal: signal.Signals
) -> None:
    tool = tmp_path / "pg_restore"
    tool.write_text(
        f"#!{sys.executable}\nimport os, time\nprint(os.getpid(), flush=True)\ntime.sleep(60)\n"
    )
    tool.chmod(0o700)
    runner = """\
import os
import sys
from pathlib import Path
from cairn.operations import pg_tools

pg_tools._BIN = Path(sys.argv[1])
with open(os.devnull, "rb", buffering=0) as archive:
    pg_tools.restore(archive, stdout=sys.stdout.buffer, options=("--list",))
"""
    with subprocess.Popen(
        [sys.executable, "-c", runner, str(tmp_path)], stdout=subprocess.PIPE
    ) as process:
        assert process.stdout is not None
        tool_pid = None
        try:
            assert select.select([process.stdout], [], [], 5)[0]
            tool_pid = int(process.stdout.readline())
            assert tool_pid != process.pid
            process.send_signal(death_signal)
            assert process.wait(timeout=5) == -death_signal
            # The sleeping tool keeps stdout open until it exits.
            assert select.select([process.stdout], [], [], 3)[0], "tool survived runner"
            assert process.stdout.read(1) == b""
        finally:
            if process.poll() is None:
                process.kill()
            if (
                tool_pid is not None
                and not select.select([process.stdout], [], [], 0)[0]
            ):
                try:
                    os.kill(tool_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


# --- The PostgreSQL owner, its order and its unwinding, with stand-ins ---------------


class _Events:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.logins: list[PgLogin] = []
        self.roles: list[str] = []
        self.fail: dict[str, BaseException] = {}
        self.pool_sizes: list[int] = []

    def happen(self, event: str) -> None:
        self.events.append(event)
        failure = self.fail.get(event)
        if failure is not None:
            raise failure


@pytest.fixture
def standins(monkeypatch: pytest.MonkeyPatch) -> _Events:
    """The lease, the preflight and the store replaced by recorders."""
    recorded = _Events()

    class Lease:
        def __init__(self, login: PgLogin, *, run_id: UUID, role: str) -> None:
            recorded.logins.append(login)
            recorded.roles.append(role)

        def acquire(self) -> None:
            recorded.happen("acquire")

        def publish(self) -> None:
            recorded.happen("publish")

        def check(self) -> None:
            recorded.happen("check")

        def release(self) -> None:
            recorded.events.append("release")

    class Store:
        def __init__(
            self,
            login: PgLogin,
            *,
            lease: Any,
            write_idle_timeout_ms: Any,
            max_connections: int,
        ) -> None:
            recorded.logins.append(login)
            recorded.pool_sizes.append(max_connections)
            recorded.happen("store")

        def close(self) -> None:
            recorded.events.append("close")

    def preflight(login: PgLogin, roles: Any, *, allow_unactivated: bool) -> None:
        recorded.logins.append(login)
        recorded.happen("preflight")

    monkeypatch.setattr(pg_lease, "PostgresLease", Lease)
    monkeypatch.setattr(postgres_store, "PostgresStore", Store)
    monkeypatch.setattr(ownership, "_preflight", preflight)
    return recorded


def test_acquisition_order_and_one_login_per_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, standins: _Events
) -> None:
    resolutions: list[str] = []

    def resolve(host: str, *arguments: Any, **options: Any) -> list[tuple[Any, ...]]:
        resolutions.append(host)
        return _addresses("192.0.2.7")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    config = _config(
        tmp_path,
        _store(
            tmp_path,
            host="db.example.org",
            sslmode="verify-full",
            sslrootcert=tmp_path / "root.crt",
        ),
    )
    owner = open_owner(config)
    owned = owner.acquire()
    owned.check()
    assert standins.events == ["acquire", "preflight", "publish", "store", "check"]
    # The owner's pool: ten connections (slice 5, decision 2).
    assert standins.pool_sizes == [10]
    assert all(login is owner.login for login in standins.logins)
    # The lease session is held to the manifest's application role.
    assert standins.roles == ["cairn_app"]
    assert len(standins.logins) == 3
    assert resolutions == ["db.example.org"]
    owner.release()
    assert standins.events[-2:] == ["close", "release"]
    # A new generation resolves again.
    open_owner(config)
    assert resolutions == ["db.example.org"] * 2
    assert os.listdir(config.paths.data) == []


@pytest.mark.parametrize("restore", [False, True], ids=["ordinary", "restore"])
def test_another_instances_catalogue_is_refused_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, standins: _Events, restore: bool
) -> None:
    """I-41: the stored identity is compared under the lease
    and before ``publish()``, which is a write. A mismatch publishes
    nothing, builds no store and releases the lease."""

    def preflight(login: PgLogin, roles: Any, *, allow_unactivated: bool) -> str:
        assert allow_unactivated is restore
        standins.happen("preflight")
        return str(uuid4())

    monkeypatch.setattr(ownership, "_preflight", preflight)
    owner = open_owner(_config(tmp_path, _store(tmp_path)), allow_unactivated=restore)
    with pytest.raises(LeaseError) as raised:
        owner.acquire()
    assert (raised.value.code, raised.value.detail) == ("instance_mismatch", None)
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert standins.events == ["acquire", "preflight", "release"]


def test_the_catalogues_own_identity_is_published_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, standins: _Events
) -> None:
    def preflight(login: PgLogin, roles: Any, *, allow_unactivated: bool) -> str:
        standins.happen("preflight")
        return str(INSTANCE)

    monkeypatch.setattr(ownership, "_preflight", preflight)
    owner = open_owner(_config(tmp_path, _store(tmp_path)))
    owner.acquire()
    assert standins.events == ["acquire", "preflight", "publish", "store"]
    owner.release()


@pytest.mark.parametrize(
    ("where", "failure", "raised", "detail"),
    [
        ("acquire", LeaseError("already_locked"), LeaseError, None),
        ("preflight", NotImplementedError("x"), NotImplementedError, None),
        ("preflight", KeyboardInterrupt(), KeyboardInterrupt, None),
        (
            "preflight",
            psycopg.OperationalError("password=sentinel"),
            LeaseError,
            None,
        ),
        ("publish", LeaseError("data_unavailable"), LeaseError, None),
        (
            "store",
            StoreError("store_open_failed: 08006"),
            LeaseError,
            "store_open_failed",
        ),
        ("store", KeyboardInterrupt(), KeyboardInterrupt, None),
    ],
)
def test_every_failure_of_acquisition_releases_the_lease_last(
    tmp_path: Path,
    standins: _Events,
    where: str,
    failure: BaseException,
    raised: type[BaseException],
    detail: str | None,
) -> None:
    standins.fail[where] = failure
    owner = open_owner(_config(tmp_path, _store(tmp_path)))
    with pytest.raises(raised) as caught:
        owner.acquire()
    order = ["acquire", "preflight", "publish", "store"]
    assert standins.events == [*order[: order.index(where) + 1], "release"]
    if isinstance(caught.value, LeaseError):
        assert caught.value.detail == detail
        if caught.value is not failure:
            assert caught.value.code == "data_unavailable"
            assert caught.value.__context__ is None
            assert caught.value.__cause__ is None
    # One generation: no second acquisition, and release is a no-op.
    with pytest.raises(LeaseError):
        owner.acquire()
    owner.release()
    assert standins.events[-1] == "release"
    assert standins.events.count("release") == 1


_REAL_PREFLIGHT = ownership._preflight


@pytest.mark.parametrize("code", ["store_role_invalid", "store_not_activated"])
def test_a_startup_refusal_keeps_its_closed_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, standins: _Events, code: str
) -> None:
    """The preflight's module, as the seam reads it: ``PgStartupError``
    with a closed code becomes a ``data_unavailable`` lease refusal with
    that code as its detail, and nothing of its own."""

    class PgStartupError(Exception):
        def __init__(self, code: str) -> None:
            self.code = code
            super().__init__(f"startup refusal: {code}: server said secret things")

    module = types.ModuleType(ownership._PREFLIGHT_MODULE)

    def preflight(login: PgLogin, roles: Any, *, allow_unactivated: bool) -> None:
        assert not allow_unactivated
        raise PgStartupError(code)

    module.PgStartupError = PgStartupError  # type: ignore[attr-defined]
    module.preflight = preflight  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, ownership._PREFLIGHT_MODULE, module)
    # The real seam, reading the module above.
    monkeypatch.setattr(ownership, "_preflight", _REAL_PREFLIGHT)
    owner = open_owner(_config(tmp_path, _store(tmp_path)))
    with pytest.raises(LeaseError) as caught:
        owner.acquire()
    assert (caught.value.code, caught.value.detail) == (
        "data_unavailable",
        code,
    )
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert "secret" not in str(caught.value)
    assert standins.events == ["acquire", "release"]


def test_open_owner_carries_the_configured_login(tmp_path: Path) -> None:
    config = _config(tmp_path, _store(tmp_path))
    owner = open_owner(config)
    assert isinstance(owner, Owner)
    assert owner.login.host == config.store.host
    assert owner.login.dbname == config.store.database


# --- The server's handle -----------------------------------------------------------


class _FakeStore:
    def __init__(self) -> None:
        self.opened: list[str] = []

    @contextmanager
    def _block(self, kind: str) -> Iterator[str]:
        self.opened.append(kind)
        yield kind

    def describe(self) -> str:
        self.opened.append("describe")
        return "identity"

    def read(self) -> AbstractContextManager[str]:
        return self._block("read")

    def write(self) -> AbstractContextManager[str]:
        return self._block("write")

    def resolve(self) -> AbstractContextManager[str]:
        return self._block("resolve")


NOT_OPEN = "^store_not_open$"


def _enter(block: AbstractContextManager[Any]) -> Any:
    with block as value:
        return value


def test_an_unbound_handle_admits_nothing() -> None:
    handle = ServingStore()
    assert not handle.used
    with pytest.raises(StoreError, match=NOT_OPEN):
        handle.describe()
    for open_block in (handle.read, handle.write, handle.resolve):
        with pytest.raises(StoreError, match=NOT_OPEN):
            _enter(open_block())


def test_a_bound_handle_reaches_the_store() -> None:
    store = _FakeStore()
    handle = ServingStore()
    handle.bind(store)  # type: ignore[arg-type]
    assert handle.describe() == "identity"  # type: ignore[comparison-overlap]
    assert [_enter(b()) for b in (handle.read, handle.write, handle.resolve)] == [
        "read",
        "write",
        "resolve",
    ]
    assert store.opened == ["describe", "read", "write", "resolve"]


def test_admission_is_at_entry() -> None:
    """A block obtained before ``close()`` and entered after it is refused,
    and the store's own block is never opened; one entered before goes on."""
    store = _FakeStore()
    handle = ServingStore()
    handle.bind(store)  # type: ignore[arg-type]
    early = handle.write()
    late_read, late_resolve = handle.read(), handle.resolve()
    with early as connection:
        handle.close()
        assert connection == "write"  # type: ignore[comparison-overlap]
    for block in (late_read, late_resolve, handle.write()):
        with pytest.raises(StoreError, match=NOT_OPEN):
            _enter(block)
    with pytest.raises(StoreError, match=NOT_OPEN):
        handle.describe()
    assert store.opened == ["write"]


def test_a_handle_is_bound_once_and_close_is_final() -> None:
    handle = ServingStore()
    handle.bind(_FakeStore())  # type: ignore[arg-type]
    assert handle.used
    with pytest.raises(LeaseError) as caught:
        handle.bind(_FakeStore())  # type: ignore[arg-type]
    assert caught.value.code == "data_unavailable"
    handle.close()
    handle.close()
    closed = ServingStore()
    closed.close()
    assert closed.used
    with pytest.raises(LeaseError):
        closed.bind(_FakeStore())  # type: ignore[arg-type]


def test_rebinding_a_handle_cannot_redirect_store_calls() -> None:
    store = _FakeStore()
    rival = _FakeStore()
    handle = ServingStore()
    handle.bind(store)  # type: ignore[arg-type]

    with pytest.raises(LeaseError):
        handle.bind(rival)  # type: ignore[arg-type]
    blocks = (handle.read(), handle.write(), handle.resolve())
    assert [_enter(block) for block in blocks] == ["read", "write", "resolve"]
    assert store.opened == ["read", "write", "resolve"]
    assert rival.opened == []


def test_a_block_of_the_handle_is_entered_once() -> None:
    handle = ServingStore()
    handle.bind(_FakeStore())  # type: ignore[arg-type]
    block = handle.read()
    _enter(block)
    with pytest.raises(StoreError):
        _enter(block)


@pytest.mark.postgres
def test_a_handle_on_a_real_postgres_store(pg_config: CairnConfig) -> None:
    owner = open_owner(pg_config)
    owned = owner.acquire()
    try:
        handle = ServingStore()
        handle.bind(owned.store)
        assert handle.describe().instance_id == str(INSTANCE)
        with handle.read() as connection:
            row = connection.execute(
                "SELECT instance_id FROM catalogue_metadata"
            ).fetchone()
        assert row is not None and row[0] == str(INSTANCE)
        with handle.write() as connection:
            connection.rollback()
    finally:
        owner.release()


# --- PostgreSQL, on the server ------------------------------------------------------


@pytest.fixture
def database(postgres_database: PostgresDatabase) -> PostgresDatabase:
    initialise_instance(postgres_database.owner.login(), INSTANCE, NOW)
    return postgres_database


@pytest.fixture
def admin(database: PostgresDatabase) -> Iterator[psycopg.Connection[Any]]:
    with pg_connect(database.conninfo(), autocommit=True) as connection:
        yield connection


@pytest.fixture
def pg_config(
    tmp_path: Path, database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> CairnConfig:
    """A ``store:`` config for the database, as cairn_app on loopback, with
    the preflight seam a recorder that passes (Step 4 is another stage)."""
    monkeypatch.setattr(ownership, "_preflight", lambda login, roles, **kwargs: None)
    password = _password_file(tmp_path, database.app.password.encode())
    return _config(
        tmp_path,
        Store(
            host=database.app.host,
            port=database.app.port,
            database=database.app.dbname,
            user=database.app.user,
            password_file=password,
            sslmode="disable",
        ),
    )


def _gate(admin: psycopg.Connection[Any]) -> tuple[int, str | None]:
    row = admin.execute("SELECT epoch, run_id FROM cairn.instance_gate").fetchone()
    assert row is not None
    return row[0], row[1]


def _app_sessions(admin: psycopg.Connection[Any], user: str) -> int:
    """The app role's sessions on this database, once any just closed has
    ended on the server."""
    deadline = time.monotonic() + 5
    while True:
        row = admin.execute(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND usename = %s",
            (user,),
        ).fetchone()
        assert row is not None
        if row[0] == 0 or time.monotonic() >= deadline:
            return int(row[0])
        time.sleep(0.02)


def _free(database: PostgresDatabase) -> None:
    """Once the last owner's session has ended nobody holds the lease:
    another can be taken at once, and it too has ended on return."""
    lease_free(database)
    rival = PostgresLease(database.app.login(), run_id=uuid4())
    try:
        rival.acquire()
    finally:
        rival.release()
    lease_free(database)


@pytest.mark.postgres
def test_the_built_login_connects_with_every_keyword(
    pg_config: CairnConfig, database: PostgresDatabase
) -> None:
    """The bundled libpq accepts every keyword and value of the login: the
    connection is made with all of them, SCRAM and a primary required."""
    owner = open_owner(pg_config)
    assert owner.login is not None
    with psycopg.connect(**owner.login.keywords(), autocommit=True) as connection:
        row = connection.execute("SELECT session_user, pg_is_in_recovery()").fetchone()
    assert row == (database.app.user, False)


@pytest.mark.postgres
def test_hostile_libpq_variables_change_nothing_the_login_decides(
    pg_config: CairnConfig,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each variable set against the configured server: another address
    and port, TLS required (this server has none), session settings, a
    client encoding, and an unused service file. The owner still acquires,
    publishes and serves on the configured server with the configured role
    and session. Unrelated ambient variables also leave startup unaffected."""
    services = tmp_path / "pg_service.conf"
    services.write_text(
        "[hostile]\nhostaddr=192.0.2.1\nport=1\nsslmode=require\n"
        "options=-c work_mem=6666kB\napplication_name=from-service\n",
        encoding="utf-8",
    )
    for name, value in {
        "PGHOSTADDR": "192.0.2.1",
        "PGPORT": "1",
        "PGSSLMODE": "require",
        "PGOPTIONS": "-c work_mem=7777kB -c search_path=hostile",
        "PGCLIENTENCODING": "LATIN1",
        "PGSERVICEFILE": str(services),
        "PG_EXAMPLE_HOST": "192.0.2.2",
        "PG_EXAMPLE_PORT": "tcp://192.0.2.3:5432",
    }.items():
        monkeypatch.setenv(name, value)
    before, _ = _gate(admin)
    owner = open_owner(pg_config)
    owned = owner.acquire()
    try:
        assert _gate(admin)[0] == before + 1
        assert owned.store.describe().instance_id == str(INSTANCE)
        assert owner.login is not None
        with psycopg.connect(**owner.login.keywords(), autocommit=True) as connection:
            row = connection.execute(
                "SELECT session_user::text, current_setting('work_mem'), "
                "current_setting('search_path'), current_setting('client_encoding'), "
                "current_setting('application_name'), inet_server_port(), "
                "(SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid())"
            ).fetchone()
    finally:
        owner.release()
    assert row == (
        database.app.user,
        "4MB",
        '"$user", public',
        "UTF8",
        "cairn",
        database.app.port,
        False,
    )


@pytest.mark.postgres
def test_a_postgres_owner_publishes_and_builds_its_store(
    pg_config: CairnConfig, database: PostgresDatabase, admin: psycopg.Connection[Any]
) -> None:
    before, _ = _gate(admin)
    owner = open_owner(pg_config)
    owned = owner.acquire()
    try:
        assert isinstance(owned.store, PostgresStore)
        assert owned.store.login is owner.login
        assert owned.store.describe().instance_id == str(INSTANCE)
        owned.check()
        epoch, run_id = _gate(admin)
        assert epoch == before + 1 and run_id is not None
        with pytest.raises(LeaseError) as caught:
            open_owner(pg_config).acquire()
        assert caught.value.code == "already_locked"
        owned.check()
    finally:
        owner.release()
    assert _app_sessions(admin, database.app.user) == 0
    second = open_owner(pg_config)
    second.acquire()
    second.release()
    assert _gate(admin)[0] == before + 2
    assert os.listdir(pg_config.paths.data) == []


@pytest.mark.postgres
@pytest.mark.parametrize("where", ["preflight", "publish", "store"])
def test_a_failed_acquisition_leaves_no_session_and_the_epoch_as_it_should(
    pg_config: CairnConfig,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    where: str,
) -> None:
    """Nothing is published before the preflight passes; a publication that
    failed raised nothing; a store that failed after the publication leaves
    the epoch raised, the lease released, and the next owner raises it
    again."""
    before, _ = _gate(admin)

    def fail(*arguments: Any, **options: Any) -> Any:
        if where == "store":
            raise StoreError("store_open_failed")
        raise LeaseError("data_unavailable")

    if where == "preflight":
        monkeypatch.setattr(ownership, "_preflight", fail)
    elif where == "publish":
        monkeypatch.setattr(pg_lease.PostgresLease, "publish", fail)
    else:
        monkeypatch.setattr(postgres_store, "PostgresStore", fail)
    with pytest.raises(LeaseError) as caught:
        open_owner(pg_config).acquire()
    assert caught.value.code == "data_unavailable"
    assert _app_sessions(admin, database.app.user) == 0
    _free(database)
    published = 1 if where == "store" else 0
    assert _gate(admin)[0] == before + published
    monkeypatch.undo()
    monkeypatch.setattr(ownership, "_preflight", lambda login, roles, **kwargs: None)
    owner = open_owner(pg_config)
    owner.acquire()
    owner.release()
    assert _gate(admin)[0] == before + published + 1


@pytest.mark.postgres
def test_verification_and_the_rebuild_take_the_factorys_store(
    pg_config: CairnConfig, database: PostgresDatabase, admin: psycopg.Connection[Any]
) -> None:
    before, _ = _gate(admin)
    report = verify_catalogue(pg_config)
    assert report.instance_id == INSTANCE
    lease_free(database)
    assert _rebuild_scope_index(pg_config).instance_id == INSTANCE
    assert _gate(admin)[0] == before + 2
    assert _app_sessions(admin, database.app.user) == 0
    assert os.listdir(pg_config.paths.data) == []


@pytest.mark.postgres
def test_a_verification_beside_an_owner_is_catalogue_unavailable(
    pg_config: CairnConfig,
) -> None:
    from cairn.catalogue.verification import VerificationError

    owner = open_owner(pg_config)
    owner.acquire()
    try:
        with pytest.raises(VerificationError) as caught:
            verify_catalogue(pg_config)
        assert caught.value.code == "catalogue_unavailable"
    finally:
        owner.release()


@pytest.mark.postgres
def test_bootstrap_and_recover_run_on_the_factorys_store(
    pg_config: CairnConfig, database: PostgresDatabase, admin: psycopg.Connection[Any]
) -> None:
    """One acquisition per procedure: the identity read and the writes on
    the one store, and the lease released at the end."""
    import secrets

    from cairn.bootstrap.procedures import bootstrap_realm, recover_realm

    before, _ = _gate(admin)
    result = bootstrap_realm(
        pg_config,
        realm_id="cairn",
        label="operator",
        clock=lambda: NOW,
        uuid_factory=uuid4,
        entropy=secrets.token_bytes,
    )
    lease_free(database)
    recovered = recover_realm(
        pg_config,
        realm_id="cairn",
        principal_id=result.principal_id,
        label=None,
        clock=lambda: NOW,
        uuid_factory=uuid4,
        entropy=secrets.token_bytes,
    )
    assert recovered.principal_id == result.principal_id
    assert _gate(admin)[0] == before + 2
    assert _app_sessions(admin, database.app.user) == 0
    assert os.listdir(pg_config.paths.data) == []
    assert verify_catalogue(pg_config).realm_count == 1


@pytest.mark.postgres
def test_no_command_publishes_to_another_instances_database(
    pg_config: CairnConfig,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configuration naming another instance than the
    database holds, with valid credentials for it: the owner, ``verify``,
    the scope-index rebuild, ``bootstrap`` and ``recover`` each refuse
    ``instance_mismatch`` and leave the gate's epoch and run identifier as
    they were, with the lease free. The real preflight reads the identity."""
    import secrets

    from cairn.bootstrap.procedures import (
        BootstrapError,
        bootstrap_realm,
        recover_realm,
    )
    from cairn.catalogue.verification import VerificationError

    monkeypatch.setattr(ownership, "_preflight", _REAL_PREFLIGHT)
    own = open_owner(pg_config)
    own.acquire()
    own.release()
    lease_free(database)
    before = _gate(admin)
    other = pg_config.model_copy(update={"instance_id": uuid4()})

    with pytest.raises(LeaseError) as refused:
        open_owner(other).acquire()
    assert (refused.value.code, refused.value.detail) == ("instance_mismatch", None)
    assert refused.value.__cause__ is None and refused.value.__context__ is None
    for command in (verify_catalogue, _rebuild_scope_index):
        lease_free(database)
        with pytest.raises(VerificationError) as unverified:
            command(other)
        assert unverified.value.code == "instance_mismatch"
    lease_free(database)
    with pytest.raises(BootstrapError) as unbooted:
        bootstrap_realm(
            other,
            realm_id="cairn",
            label="operator",
            clock=lambda: NOW,
            uuid_factory=uuid4,
            entropy=secrets.token_bytes,
        )
    assert unbooted.value.code == "instance_mismatch"
    lease_free(database)
    with pytest.raises(BootstrapError) as unrecovered:
        recover_realm(
            other,
            realm_id="cairn",
            principal_id=uuid4(),
            label=None,
            clock=lambda: NOW,
            uuid_factory=uuid4,
            entropy=secrets.token_bytes,
        )
    assert unrecovered.value.code == "instance_mismatch"

    assert _gate(admin) == before
    assert _app_sessions(admin, database.app.user) == 0
    again = open_owner(pg_config)
    again.acquire()
    again.release()
    assert _gate(admin)[0] == before[0] + 1


# --- An interrupt anywhere in acquisition (review round 1, G3) ---------------------


class _InterruptedOwned(Owned):
    """Owned whose construction is interrupted: everything is open by then
    and acquire() has not returned."""

    def __init__(self, *arguments: Any) -> None:
        raise KeyboardInterrupt


@pytest.mark.postgres
def test_an_interrupt_after_the_store_is_built_closes_its_pool_and_lease(
    pg_config: CairnConfig,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ownership, "Owned", _InterruptedOwned)
    closed: list[str] = []
    real_close = postgres_store.PostgresStore.close
    real_release = pg_lease.PostgresLease.release

    def close(self: PostgresStore) -> None:
        closed.append("pool")
        real_close(self)

    def release(self: PostgresLease) -> None:
        closed.append("lease")
        real_release(self)

    monkeypatch.setattr(postgres_store.PostgresStore, "close", close)
    monkeypatch.setattr(pg_lease.PostgresLease, "release", release)
    owner = open_owner(pg_config)
    with pytest.raises(KeyboardInterrupt):
        owner.acquire()
    owner.release()
    # Closed, not merely collected: the pool first, then the lease.
    assert closed[:2] == ["pool", "lease"]
    assert _app_sessions(admin, database.app.user) == 0
    _free(database)


@pytest.mark.postgres
def test_release_finds_what_an_interrupted_unwinding_left_open(
    pg_config: CairnConfig,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The interrupt lands, and then a second one in the unwinding's close
    of the store: the lease and the store stay registered, and a later
    release() closes the pool and ends the lease."""
    monkeypatch.setattr(ownership, "Owned", _InterruptedOwned)
    real_close = postgres_store.PostgresStore.close
    calls: list[str] = []

    def interrupted_close(self: PostgresStore) -> None:
        calls.append("close")
        if len(calls) == 1:
            raise KeyboardInterrupt
        real_close(self)

    monkeypatch.setattr(postgres_store.PostgresStore, "close", interrupted_close)
    owner = open_owner(pg_config)
    with pytest.raises(KeyboardInterrupt):
        owner.acquire()
    owner.release()
    assert calls == ["close", "close"]
    assert _app_sessions(admin, database.app.user) == 0
    _free(database)


# --- An interrupt at the entry of each release (review round 2) ---------------------


def _interrupted_once(
    monkeypatch: pytest.MonkeyPatch, cls: type, name: str
) -> list[str]:
    """``cls.name`` raises KeyboardInterrupt at its entry the first time it
    is called, before doing anything, and runs as before afterwards."""
    real = getattr(cls, name)
    calls: list[str] = []

    def interrupted(self: Any) -> None:
        calls.append(name)
        if len(calls) == 1:
            raise KeyboardInterrupt
        real(self)

    monkeypatch.setattr(cls, name, interrupted)
    return calls


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("path", "target"),
    [
        ("release", "store"),
        ("release", "lease"),
        ("unwind", "store"),
        ("unwind", "lease"),
    ],
)
def test_an_interrupt_at_the_entry_of_each_end_leaves_it_for_release(
    pg_config: CairnConfig,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    target: str,
) -> None:
    """The store's close or the lease's release interrupted at its entry,
    in release() or in an interrupted acquisition's unwinding: what was
    not ended stays registered, and a later release() ends it, the pool
    before the lease."""
    owner = open_owner(pg_config)
    if path == "unwind":
        monkeypatch.setattr(ownership, "Owned", _InterruptedOwned)
    else:
        owner.acquire()
    cls: type = (
        postgres_store.PostgresStore if target == "store" else pg_lease.PostgresLease
    )
    release = PostgresLease.release
    calls = _interrupted_once(
        monkeypatch, cls, "close" if target == "store" else "release"
    )
    with pytest.raises(KeyboardInterrupt):
        owner.acquire() if path == "unwind" else owner.release()
    if target == "lease":
        rival = PostgresLease(database.app.login(), run_id=uuid4())
        try:
            with pytest.raises(LeaseError) as caught:
                rival.acquire()
            assert caught.value.code == "already_locked"
        finally:
            release(rival)
    owner.release()
    assert len(calls) == 2
    assert _app_sessions(admin, database.app.user) == 0
    _free(database)


# --- The store's TLS certificates at start ----------------------------------------


def _tls_directory(tmp_path: Path, made: datetime, name: str = "tls") -> Path:
    directory = tmp_path / name
    directory.mkdir(mode=0o700)
    pg_secrets.prepare_tls(directory, now=made)
    return directory


def _certificate(directory: Path, name: str) -> x509.Certificate:
    return x509.load_pem_x509_certificate((directory / name).read_bytes())


@contextmanager
def _tls_store(directory: Path, *, accept: bool = True) -> Iterator[dict[str, Any]]:
    """A listener that answers PostgreSQL's SSLRequest as the server does
    and presents ``directory``'s server certificate, then records whether
    the client closed TLS cleanly."""
    seen: dict[str, Any] = {}
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(directory / "server.crt", directory / "server.key")
    listener = socket.create_server(("127.0.0.1", 0))
    seen["port"] = listener.getsockname()[1]

    def serve() -> None:
        connection, _ = listener.accept()
        with connection:
            connection.settimeout(10)
            seen["request"] = connection.recv(8)
            if not accept:
                connection.sendall(b"N")
                return
            connection.sendall(b"S")
            try:
                with context.wrap_socket(
                    connection, server_side=True, suppress_ragged_eofs=False
                ) as tls:
                    seen["after"] = tls.recv(1)
                    tls.unwrap()
            except (OSError, ssl.SSLError) as error:
                seen["error"] = type(error).__name__

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield seen
    finally:
        thread.join(10)
        listener.close()


def _tls_login(tmp_path: Path, port: int, root: Path, sslmode: str) -> PgLogin:
    return build_login(
        _store(tmp_path, port=port, sslmode=sslmode, sslrootcert=root),
    )


@pytest.mark.parametrize("sslmode", ["verify-full", "verify-ca"])
def test_the_store_certificate_is_read_by_one_handshake_closed_cleanly(
    tmp_path: Path, sslmode: str
) -> None:
    directory = _tls_directory(tmp_path, datetime.now(UTC))
    with _tls_store(directory) as seen:
        login = _tls_login(tmp_path, seen["port"], directory / "ca.crt", sslmode)
        certificate = ownership.server_certificate(login, 5.0)
    assert seen["request"] == struct.pack("!ii", 8, 80877103)
    # The client's close_notify reaches the server as an empty read.
    assert (seen.get("after"), seen.get("error")) == (b"", None)
    assert certificate == _certificate(directory, "server.crt")


def test_the_store_certificate_probe_writes_no_tls_key_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SSLKEYLOGFILE in the service environment must not make the probe
    write TLS secrets; the store's own connections disable key logging."""
    keylog = tmp_path / "keys.log"
    monkeypatch.setenv("SSLKEYLOGFILE", str(keylog))
    directory = _tls_directory(tmp_path, datetime.now(UTC))
    with _tls_store(directory) as seen:
        login = _tls_login(tmp_path, seen["port"], directory / "ca.crt", "verify-full")
        assert ownership.server_certificate(login, 5.0) is not None
    assert not keylog.exists()


def test_a_store_certificate_from_another_ca_is_not_read(tmp_path: Path) -> None:
    directory = _tls_directory(tmp_path, datetime.now(UTC))
    foreign = _tls_directory(tmp_path, datetime.now(UTC), "foreign")
    with _tls_store(directory) as seen:
        login = _tls_login(tmp_path, seen["port"], foreign / "ca.crt", "verify-full")
        with pytest.raises(ssl.SSLCertVerificationError):
            ownership.server_certificate(login, 5.0)
        assert ownership.store_certificate_warnings(
            login, datetime.now(UTC), probe=lambda *_: None
        ) == [("server", None)]


def test_a_store_that_declines_tls_is_unchecked(tmp_path: Path) -> None:
    directory = _tls_directory(tmp_path, datetime.now(UTC))
    with _tls_store(directory, accept=False) as seen:
        login = _tls_login(tmp_path, seen["port"], directory / "ca.crt", "verify-ca")
        warnings = ownership.store_certificate_warnings(login, datetime.now(UTC))
    assert warnings == [("server", None)]


def test_the_start_warns_of_each_certificate_inside_its_warning_only(
    tmp_path: Path,
) -> None:
    directory = _tls_directory(tmp_path, NOW)
    leaf = _certificate(directory, "server.crt")
    ca = _certificate(directory, "ca.crt")
    login = _tls_login(tmp_path, 5432, directory / "ca.crt", "verify-full")
    probed: list[float] = []

    def probe(given: PgLogin, timeout: float) -> x509.Certificate:
        assert given is login
        probed.append(timeout)
        return leaf

    def warnings(now: datetime) -> list[tuple[str, x509.Certificate | None]]:
        return ownership.store_certificate_warnings(login, now, probe=probe)

    warning = pg_secrets.EXPIRY_WARNING
    second = timedelta(seconds=1)
    assert warnings(NOW) == []
    assert warnings(leaf.not_valid_after_utc - warning) == []
    assert warnings(leaf.not_valid_after_utc - warning + second) == [("server", leaf)]
    ca_limit = ca.not_valid_after_utc - warning - timedelta(days=30)
    assert warnings(ca_limit) == [("server", leaf)]
    assert warnings(ca_limit + second) == [("server", leaf), ("ca", ca)]
    assert probed and set(probed) == {ownership.STORE_CERTIFICATE_TIMEOUT_S}


def test_the_start_judges_only_the_ca_that_issued_the_store_certificate(
    tmp_path: Path,
) -> None:
    directory = _tls_directory(tmp_path, NOW)
    other = _tls_directory(tmp_path, NOW - timedelta(days=800), "other")
    bundle = tmp_path / "roots.crt"
    bundle.write_bytes(
        (other / "ca.crt").read_bytes() + (directory / "ca.crt").read_bytes()
    )
    login = _tls_login(tmp_path, 5432, bundle, "verify-full")
    leaf = _certificate(directory, "server.crt")
    assert ownership.store_certificate_warnings(login, NOW, probe=lambda *_: leaf) == []
    # Unread, the server's certificate names no issuer, so every CA is judged.
    assert ownership.store_certificate_warnings(login, NOW, probe=lambda *_: None) == [
        ("server", None),
        ("ca", _certificate(other, "ca.crt")),
    ]


def test_the_start_check_never_raises(tmp_path: Path) -> None:
    def broken(*_: object) -> x509.Certificate:
        raise RuntimeError("probe")

    login = _tls_login(tmp_path, 5432, tmp_path / "missing.crt", "verify-full")
    assert ownership.store_certificate_warnings(login, NOW, probe=broken) == [
        ("server", None),
        ("ca", None),
    ]


@pytest.mark.parametrize("sslmode", ["disable", "require"])
def test_the_start_check_needs_a_verified_mode(tmp_path: Path, sslmode: str) -> None:
    def probe(*_: object) -> x509.Certificate:
        raise AssertionError("no probe without a root certificate")

    login = build_login(_store(tmp_path, sslmode=sslmode))
    assert ownership.store_certificate_warnings(login, NOW, probe=probe) == []
