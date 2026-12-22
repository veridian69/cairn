import fcntl
import gc
import hashlib
import importlib
import io
import json
import logging
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from traceback import walk_tb
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock
from uuid import UUID

import psycopg
import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from support.memory_catalogue import hand_over, store_for

from cairn import __version__
from cairn.catalogue import pg_provisioning, pg_secrets
from cairn.catalogue.pg_migration import PgLogin, PgMigrationError, Secret
from cairn.runtime.config import (
    GRAPHITI_REMOVED_HINT,
    STORE_REQUIRED_HINT,
    CairnConfig,
    HttpConfig,
    PathConfig,
    StoreConfig,
)

CONFIG = """\
schema_version: cairn.config/v1
instance_id: 11111111-1111-4111-8111-111111111111
mode: test
http:
  host: 127.0.0.1
  port: 8000
paths:
  data: /tmp/cairn-test/data
  credentials: /tmp/cairn-test/credentials
"""
# A loopback store, never connected to: what check-config needs to load.
STORE = """\
store:
  host: 127.0.0.1
  port: 5432
  database: cairn
  user: cairn_app
  password_file: /tmp/cairn-test/store-password
  sslmode: disable
"""


def make_config(tmp_path: Path) -> CairnConfig:
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=UUID("11111111-1111-4111-8111-111111111111"),
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8123),
        paths=PathConfig(
            data=tmp_path / "data",
            credentials=tmp_path / "credentials",
        ),
        store=StoreConfig(
            host="127.0.0.1",
            port=5432,
            database="cairn",
            user="cairn_app",
            password_file=tmp_path / "absent-password",
            sslmode="disable",
        ),
    )


def test_package_has_nonempty_version() -> None:
    assert __version__


_STORE_FILES = (
    "postgres",
    "cairn_owner",
    "cairn_app",
    "cairn_backup",
    "ca.key",
    "ca.crt",
    "server.key",
    "server.crt",
)


def _store_snapshot(
    directory: Path, names: tuple[str, ...]
) -> dict[str, tuple[int, str]]:
    return {
        name: (
            (directory / name).stat().st_ino,
            hashlib.sha256((directory / name).read_bytes()).hexdigest(),
        )
        for name in names
    }


def test_store_secrets_needs_no_config_and_keeps_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    args = ["store", "secrets", "--dir", str(directory)]
    assert cli.main(args) == 0
    captured = capsys.readouterr()
    visible = (captured.out + captured.err + caplog.text).encode()
    leaks = any(
        line in visible
        for name in _STORE_FILES
        if not name.endswith(".crt")
        for line in (directory / name).read_bytes().splitlines()
        if not line.startswith(b"-----")
    )
    assert not leaks
    assert captured.err == ""
    assert captured.out.count("\n") == 1
    assert json.loads(captured.out)["created"] == list(_STORE_FILES)
    for name in _STORE_FILES:
        found = (directory / name).stat()
        assert (found.st_mode & 0o777, found.st_nlink, found.st_uid) == (
            0o600,
            1,
            os.geteuid(),
        )
    before = _store_snapshot(directory, _STORE_FILES)
    assert cli.main(args) == 0
    replay = json.loads(capsys.readouterr().out)
    assert replay["created"] == []
    assert replay["existing"] == list(_STORE_FILES)
    assert _store_snapshot(directory, _STORE_FILES) == before


def test_store_secrets_accepts_explicit_sans_and_an_immutable_marker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    instance = "33333333-3333-4333-8333-333333333333"
    base = ["store", "secrets", "--dir", str(directory)]
    marker_args = ["--instance-id", instance, "--database", "cairn"]
    args = [
        *base,
        "--tls-name",
        "postgres.db.svc",
        "--tls-name",
        "2001:db8::1",
        *marker_args,
    ]
    assert cli.main(args) == 0
    assert "database.json" in json.loads(capsys.readouterr().out)["created"]
    marker_path = directory / "database.json"
    marker = json.loads(marker_path.read_bytes())
    assert marker == {
        "database": "cairn",
        "instance_id": instance,
        "oid": marker["oid"],
    }
    assert type(marker["oid"]) is int and 16384 <= marker["oid"] < 2**32
    assert marker_path.stat().st_mode & 0o777 == 0o600
    leaf = x509.load_pem_x509_certificate((directory / "server.crt").read_bytes())
    names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert list(names) == [
        x509.DNSName("postgres.db.svc"),
        x509.IPAddress(ip_address("2001:db8::1")),
    ]
    paths = (*_STORE_FILES, "database.json")
    before = _store_snapshot(directory, paths)
    assert cli.main(args) == 0
    replay = json.loads(capsys.readouterr().out)
    assert replay["created"] == []
    assert set(replay["existing"]) == set(paths)
    assert cli.main([*args[:-1], "other"]) == 4
    assert json.loads(capsys.readouterr().err)["code"] == "database_mismatch"
    assert cli.main([*base, *marker_args]) == 4
    assert json.loads(capsys.readouterr().err)["code"] == "tls_leaf_invalid"
    assert _store_snapshot(directory, paths) == before

    for name in pg_secrets.LEAF_FILES:
        (directory / name).unlink()
    assert cli.main(args) == 0
    renewal = json.loads(capsys.readouterr().out)
    assert renewal["created"] == list(pg_secrets.LEAF_FILES)
    assert set(renewal["existing"]) == set(paths) - set(pg_secrets.LEAF_FILES)
    after = _store_snapshot(directory, paths)
    assert after["server.crt"][1] != before["server.crt"][1]
    assert all(after[name] == before[name] for name in renewal["existing"])


@pytest.mark.parametrize(
    "prerequisite",
    [
        "The host source directory must be outside any Git work tree",
        "A renewal must repeat every --tls-name",
    ],
)
def test_store_secrets_help_names_the_host_mount_and_renewal_prerequisites(
    capsys: pytest.CaptureFixture[str], prerequisite: str
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    with pytest.raises(SystemExit) as caught:
        cli.main(["store", "secrets", "--help"])
    assert caught.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert prerequisite in help_text


# --- Reissuing the server certificate, and its expiry warning -----------------------

_DAY = timedelta(days=1)


def _tls_bundle(tmp_path: Path, made: datetime, name: str = "store") -> Path:
    """A TLS bundle as ``store secrets`` would have made it at ``made``."""
    directory = tmp_path / name
    directory.mkdir(mode=0o700)
    assert pg_secrets.prepare_tls(directory, now=made) == list(pg_secrets.TLS_FILES)
    return directory


def _cert(directory: Path, name: str) -> x509.Certificate:
    return x509.load_pem_x509_certificate((directory / name).read_bytes())


def _leaf_names(leaf: x509.Certificate) -> list[x509.GeneralName]:
    return list(
        leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    )


def _bundle_bytes(directory: Path) -> dict[str, bytes]:
    return {name: (directory / name).read_bytes() for name in pg_secrets.TLS_FILES}


def test_a_reissue_keeps_the_ca_and_renews_a_due_server_certificate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    now = datetime.now(UTC)
    directory = _tls_bundle(tmp_path, now - 350 * _DAY)
    before = _bundle_bytes(directory)
    old = _cert(directory, "server.crt")
    args = ["store", "secrets", "--dir", str(directory)]
    assert cli.main([*args, "--reissue-server-certificate"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["reissued"] == list(pg_secrets.LEAF_FILES)
    assert report["created"] == list(_STORE_FILES[:4])
    assert report["existing"] == list(pg_secrets.CA_FILES)
    after = _bundle_bytes(directory)
    assert after["ca.crt"] == before["ca.crt"]
    assert after["ca.key"] == before["ca.key"]
    assert after["server.key"] != before["server.key"]
    leaf = _cert(directory, "server.crt")
    ca = _cert(directory, "ca.crt")
    leaf.verify_directly_issued_by(ca)
    assert _leaf_names(leaf) == _leaf_names(old)
    assert leaf.serial_number != old.serial_number
    assert abs(leaf.not_valid_before_utc - (now - timedelta(minutes=5))) < _DAY
    assert abs(leaf.not_valid_after_utc - (now + 397 * _DAY)) < _DAY
    for name in _STORE_FILES:
        found = (directory / name).stat()
        assert (found.st_mode & 0o777, found.st_nlink, found.st_uid) == (
            0o600,
            1,
            os.geteuid(),
        )
    assert _mode(directory) == 0o700
    assert sorted(os.listdir(directory)) == sorted(
        [*_STORE_FILES, pg_secrets.LOCK_NAME]
    )
    pg_secrets.validate_tls(directory)

    # Idempotent: the renewed certificate is no longer due.
    snapshot = _store_snapshot(directory, _STORE_FILES)
    assert cli.main([*args, "--reissue-server-certificate"]) == 0
    again = json.loads(capsys.readouterr().out)
    assert (again["created"], again["reissued"]) == ([], [])
    assert again["existing"] == list(_STORE_FILES)
    assert _store_snapshot(directory, _STORE_FILES) == snapshot
    # Without the option, the result has no reissued field.
    assert cli.main(args) == 0
    assert "reissued" not in json.loads(capsys.readouterr().out)


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def test_a_reissue_leaves_a_certificate_that_is_not_due(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    directory = _tls_bundle(tmp_path, now - 300 * _DAY)
    before = _bundle_bytes(directory)
    assert pg_secrets.prepare_tls(directory, now=now, reissue=True) == []
    assert _bundle_bytes(directory) == before


def test_a_reissue_renews_an_expired_server_certificate(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    directory = _tls_bundle(tmp_path, now - 400 * _DAY)
    with pytest.raises(pg_secrets.ProvisionError, match="tls_certificate_expired"):
        pg_secrets.validate_tls(directory, now)
    ca_before = (directory / "ca.crt").read_bytes()
    assert pg_secrets.prepare_tls(directory, now=now, reissue=True) == list(
        pg_secrets.LEAF_FILES
    )
    assert (directory / "ca.crt").read_bytes() == ca_before
    pg_secrets.validate_tls(directory, now)


@pytest.mark.parametrize(
    ("age_days", "code"),
    [(826, "tls_certificate_expired"), (800, "tls_ca_expiring")],
)
def test_a_reissue_refuses_an_expired_or_ending_ca(
    tmp_path: Path, age_days: int, code: str
) -> None:
    now = datetime.now(UTC)
    directory = _tls_bundle(tmp_path, now - age_days * _DAY)
    before = _bundle_bytes(directory)
    with pytest.raises(pg_secrets.ProvisionError) as caught:
        pg_secrets.prepare_tls(directory, now=now, reissue=True)
    assert caught.value.code == code
    assert _bundle_bytes(directory) == before
    assert sorted(os.listdir(directory)) == sorted(pg_secrets.TLS_FILES)


@pytest.mark.parametrize(
    ("replaced", "code"),
    [
        (("ca.key",), "tls_ca_invalid"),
        (("ca.key", "ca.crt"), "tls_leaf_not_issued_by_ca"),
        (("server.key",), "tls_key_mismatch"),
    ],
)
def test_a_reissue_refuses_a_ca_or_server_key_that_does_not_match(
    tmp_path: Path, replaced: tuple[str, ...], code: str
) -> None:
    now = datetime.now(UTC)
    directory = _tls_bundle(tmp_path, now - 350 * _DAY)
    foreign = _tls_bundle(tmp_path, now - 350 * _DAY, "foreign")
    for name in replaced:
        (directory / name).unlink()
        (directory / name).write_bytes((foreign / name).read_bytes())
        (directory / name).chmod(0o600)
    before = _bundle_bytes(directory)
    with pytest.raises(pg_secrets.ProvisionError) as caught:
        pg_secrets.prepare_tls(directory, now=now, reissue=True)
    assert caught.value.code == code
    assert _bundle_bytes(directory) == before


def test_a_reissue_refuses_other_names(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    directory = _tls_bundle(tmp_path, now - 350 * _DAY)
    before = _bundle_bytes(directory)
    with pytest.raises(pg_secrets.ProvisionError, match="tls_leaf_invalid"):
        pg_secrets.prepare_tls(
            directory, now=now, reissue=True, tls_names=("db.example.org",)
        )
    assert _bundle_bytes(directory) == before


class _Interrupted(Exception):
    pass


@pytest.mark.parametrize("point", pg_secrets.REISSUE_KILL_POINTS)
def test_an_interrupted_reissue_is_discarded_or_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    now = datetime.now(UTC)
    directory = _tls_bundle(tmp_path, now - 350 * _DAY)
    before = _bundle_bytes(directory)

    def interrupt(name: str) -> None:
        if name == point:
            raise _Interrupted

    monkeypatch.setattr(pg_secrets, "_kill_point", interrupt)
    with pytest.raises(pg_secrets.ProvisionError, match="secrets_error"):
        pg_secrets.prepare_tls(directory, now=now, reissue=True)
    monkeypatch.undo()
    assert os.path.isdir(directory / ".tls-leaf.reissue")
    # An ordinary run settles it before it validates.
    assert pg_secrets.prepare_tls(directory, now=now) == []
    after = _bundle_bytes(directory)
    assert sorted(os.listdir(directory)) == sorted(pg_secrets.TLS_FILES)
    assert {n: after[n] for n in pg_secrets.CA_FILES} == {
        n: before[n] for n in pg_secrets.CA_FILES
    }
    if point == "reissue:written":
        assert after == before
    else:
        assert after["server.crt"] != before["server.crt"]
    pg_secrets.validate_tls(directory, now)
    for name in pg_secrets.TLS_FILES:
        assert _mode(directory / name) == 0o600


def test_a_reissue_staging_holding_another_file_is_refused(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    directory = _tls_bundle(tmp_path, now - 350 * _DAY)
    staging = directory / ".tls-leaf.reissue"
    staging.mkdir(mode=0o700)
    (staging / "other").write_bytes(b"x")
    (staging / "other").chmod(0o600)
    with pytest.raises(pg_secrets.ProvisionError, match="tls_bundle_inconsistent"):
        pg_secrets.prepare_tls(directory, now=now)


def test_tls_expiry_warns_inside_sixty_days_and_not_outside(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _tls_bundle(tmp_path, datetime.now(UTC))
    leaf_end = _cert(directory, "server.crt").not_valid_after_utc
    ca_end = _cert(directory, "ca.crt").not_valid_after_utc
    warning = pg_secrets.EXPIRY_WARNING
    assert warning == 60 * _DAY

    outside = pg_secrets.tls_expiry(directory, leaf_end - warning)
    assert outside["status"] == "ok"
    leaf = outside["certificates"]["server.crt"]  # type: ignore[index]
    assert leaf == {
        "not_after": leaf_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days_left": 60,
        "expiring": False,
        "reissue": False,
    }
    inside = pg_secrets.tls_expiry(directory, leaf_end - warning + timedelta(seconds=1))
    assert inside["status"] == "expiring"
    leaf = inside["certificates"]["server.crt"]  # type: ignore[index]
    assert (leaf["expiring"], leaf["reissue"], leaf["days_left"]) == (True, True, 59)
    assert inside["certificates"]["ca.crt"]["expiring"] is False  # type: ignore[index]

    # The CA warns 60 days before it can issue no more certificates.
    ca_limit = ca_end - warning - pg_secrets.MIN_LEAF_DAYS * _DAY
    assert pg_secrets.ca_expiring(_cert(directory, "ca.crt"), ca_limit) is False
    assert (
        pg_secrets.ca_expiring(
            _cert(directory, "ca.crt"), ca_limit + timedelta(seconds=1)
        )
        is True
    )

    cli = importlib.import_module("cairn.runtime.cli")
    assert cli.main(["store", "tls-expiry", "--dir", str(directory)]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert (shown["status"], shown["operation"], shown["warning_days"]) == (
        "ok",
        "tls-expiry",
        60,
    )
    assert set(shown["certificates"]) == {"ca.crt", "server.crt"}


def test_tls_expiry_exits_1_when_a_certificate_is_expiring(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    directory = _tls_bundle(tmp_path, datetime.now(UTC) - 350 * _DAY)
    before = _store_snapshot(directory, pg_secrets.TLS_FILES)
    assert cli.main(["store", "tls-expiry", "--dir", str(directory)]) == 1
    captured = capsys.readouterr()
    shown = json.loads(captured.out)
    assert shown["status"] == "expiring"
    assert shown["certificates"]["server.crt"]["reissue"] is True
    assert b"PRIVATE" not in captured.out.encode() + captured.err.encode()
    assert _store_snapshot(directory, pg_secrets.TLS_FILES) == before
    assert sorted(os.listdir(directory)) == sorted(pg_secrets.TLS_FILES)
    (directory / "server.crt").unlink()
    assert cli.main(["store", "tls-expiry", "--dir", str(directory)]) == 4
    assert json.loads(capsys.readouterr().err)["code"] == "secret_file_missing"


def test_a_leaf_at_its_ca_cap_is_expiring_but_not_due(tmp_path: Path) -> None:
    """Only a new CA renews it, and the CA warning is on by then."""
    now = datetime.now(UTC)
    directory = _tls_bundle(tmp_path, now - (825 - 70) * _DAY)
    for name in pg_secrets.LEAF_FILES:
        (directory / name).unlink()
    assert pg_secrets.prepare_tls(directory, now=now) == list(pg_secrets.LEAF_FILES)
    later = now + 15 * _DAY
    report = pg_secrets.tls_expiry(directory, later)
    certificates = report["certificates"]
    assert certificates["server.crt"]["expiring"] is True  # type: ignore[index]
    assert certificates["server.crt"]["reissue"] is False  # type: ignore[index]
    assert certificates["ca.crt"]["expiring"] is True  # type: ignore[index]
    before = _bundle_bytes(directory)
    assert pg_secrets.prepare_tls(directory, now=later, reissue=True) == []
    assert _bundle_bytes(directory) == before


def test_store_secrets_refuses_a_directory_below_a_host_checkout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "--quiet", "--template="], cwd=checkout, check=True)
    directory = checkout / "credentials" / "store"
    directory.mkdir(mode=0o700, parents=True)
    assert cli.main(["store", "secrets", "--dir", str(directory)]) == 4
    assert json.loads(capsys.readouterr().err)["code"] == "secrets_directory_in_git"
    assert not list(directory.iterdir())


@pytest.mark.parametrize("failure", ["password", "tls"])
def test_store_secrets_only_prestages_a_marker_after_the_bundle_passes(
    tmp_path: Path, failure: str
) -> None:
    instance = UUID(int=1)
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    pg_secrets.prepare_store_secrets(directory)
    password = directory / "cairn_app"
    if failure == "password":
        password.chmod(0o644)
    names = ("wrong.example",) if failure == "tls" else pg_secrets.DEFAULT_TLS_NAMES
    with pytest.raises(pg_secrets.ProvisionError) as caught:
        pg_secrets.prepare_store_secrets(
            directory, database="other", instance_id=instance, tls_names=names
        )
    assert caught.value.code == (
        "secret_file_mode" if failure == "password" else "tls_leaf_invalid"
    )
    assert not (directory / pg_secrets.MARKER_NAME).exists()
    password.chmod(0o600)
    report = pg_secrets.prepare_store_secrets(
        directory, database="cairn", instance_id=instance
    )
    assert report["created"] == [pg_secrets.MARKER_NAME]

    password.unlink()
    with pytest.raises(pg_secrets.ProvisionError, match="database_mismatch"):
        pg_secrets.prepare_store_secrets(
            directory, database="other", instance_id=instance
        )
    assert not password.exists()


def test_store_secrets_refuses_to_prestage_in_an_identified_rig(tmp_path: Path) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    identity = directory / "rig-id"
    identity.write_text("33333333-3333-4333-8333-333333333333\n")
    identity.chmod(0o600)
    with pytest.raises(pg_secrets.ProvisionError, match="marker_invalid"):
        pg_secrets.prepare_store_secrets(
            directory, database="cairn", instance_id=UUID(int=1)
        )
    assert {path.name for path in directory.iterdir()} == {
        "rig-id",
        pg_secrets.LOCK_NAME,
    }


_PASSWORD_REFUSAL_SENTINEL = "store-password-refusal-fixture-7b29"


@pytest.mark.parametrize("name", _STORE_FILES[:4])
@pytest.mark.parametrize(
    "invalid",
    [
        b"",
        b"\n",
        _PASSWORD_REFUSAL_SENTINEL.encode() + b"\x00",
        _PASSWORD_REFUSAL_SENTINEL.encode() + b"\xff",
    ],
)
def test_store_secrets_refuses_unusable_passwords_without_rewriting(
    tmp_path: Path, name: str, invalid: bytes
) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    path = directory / name
    path.write_bytes(invalid)
    path.chmod(0o600)
    before = _store_snapshot(directory, (name,))
    with pytest.raises(pg_secrets.ProvisionError) as caught:
        pg_secrets.prepare_store_secrets(directory)
    error = caught.value
    assert str(error) == "secret_file_invalid"
    assert error.__context__ is None and error.__cause__ is None
    held_in_frame = any(
        _PASSWORD_REFUSAL_SENTINEL in repr(value)
        for frame, _ in walk_tb(error.__traceback__)
        if frame.f_globals.get("__name__", "").startswith("cairn.")
        for value in frame.f_locals.values()
    )
    assert not held_in_frame
    assert _store_snapshot(directory, (name,)) == before


@pytest.mark.parametrize("content", ["déjà vu\n", "line one\nline two\n"])
def test_store_secrets_keeps_an_operator_password(tmp_path: Path, content: str) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    path = directory / "cairn_app"
    path.write_text(content)
    path.chmod(0o600)
    before = _store_snapshot(directory, (path.name,))
    assert pg_secrets.prepare_store_secrets(directory)["existing"] == [path.name]
    assert _store_snapshot(directory, (path.name,)) == before


def test_read_checked_reads_the_descriptor_it_validated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "checked"
    path.write_bytes(b"checked contents")
    path.chmod(0o600)
    other = tmp_path / "replacement"
    other.write_bytes(b"unchecked contents")
    other.chmod(0o644)
    replacement_inode = other.stat().st_ino
    fstat = os.fstat

    def replace_after_fstat(descriptor: int) -> os.stat_result:
        result = fstat(descriptor)
        if other.exists():
            other.replace(path)
        return result

    monkeypatch.setattr(os, "fstat", replace_after_fstat)
    assert pg_secrets.read_checked(path) == b"checked contents"
    assert path.stat().st_ino == replacement_inode
    assert not other.exists()


def test_store_secrets_recovery_leaves_unrelated_lookalikes(tmp_path: Path) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    files = (
        ".notes.0123456789abcdef.tmp",
        ".rig-id.0123456789abcdef.tmp",
        ".postgres.0123456789abcdef.tmp",
    )
    for name in files:
        path = directory / name
        path.write_bytes(b"operator notes")
        path.chmod(0o644 if name.startswith(".postgres.") else 0o600)
    before = _store_snapshot(directory, files)
    pg_secrets.prepare_store_secrets(
        directory, database="cairn", instance_id=UUID(int=1)
    )
    assert _store_snapshot(directory, files) == before


@pytest.mark.parametrize("name", ["postgres", pg_secrets.MARKER_NAME])
def test_store_secrets_preserves_nonempty_readonly_staged_files(
    tmp_path: Path, name: str
) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    staged = directory / f".{name}.0123456789abcdef.tmp"
    staged.write_bytes(b"staged contents")
    staged.chmod(0o400)
    before = _store_snapshot(directory, (staged.name,))
    with pytest.raises(pg_secrets.ProvisionError) as caught:
        pg_secrets.prepare_store_secrets(directory)
    assert str(caught.value) == "secret_file_mode"
    assert _store_snapshot(directory, (staged.name,)) == before
    assert staged.stat().st_mode & 0o777 == 0o400
    assert {path.name for path in directory.iterdir()} == {
        pg_secrets.LOCK_NAME,
        staged.name,
    }


@pytest.mark.parametrize(
    "staging_name, members",
    [
        (".tls-ca.staging", pg_secrets.CA_FILES),
        (".tls-leaf.staging", pg_secrets.LEAF_FILES),
    ],
)
@pytest.mark.parametrize(
    "problem, complete",
    [
        ("unexpected-name", False),
        ("unexpected-name", True),
        ("nonempty-marker", True),
        ("readonly-member", False),
        ("readonly-member", True),
    ],
)
def test_store_secrets_refuses_unexpected_tls_staging_contents(
    tmp_path: Path,
    staging_name: str,
    members: tuple[str, ...],
    problem: str,
    complete: bool,
) -> None:
    source = tmp_path / "source"
    source.mkdir(mode=0o700)
    pg_secrets.prepare_tls(source)
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    staging = directory / staging_name
    staging.mkdir(mode=0o700)
    if problem == "unexpected-name":
        notes = staging / "notes"
        notes.write_bytes(b"operator notes")
        notes.chmod(0o600)
    for name in members:
        (staging / name).write_bytes((source / name).read_bytes())
        (staging / name).chmod(0o600)
    if problem == "readonly-member":
        (staging / members[-1]).chmod(0o400)
    if complete:
        marker = staging / ".complete"
        marker.write_bytes(
            b"unexpected marker contents" if problem == "nonempty-marker" else b""
        )
        marker.chmod(0o600)
    files = tuple(path.name for path in staging.iterdir())
    before = _store_snapshot(staging, files)
    modes = {name: (staging / name).stat().st_mode for name in files}
    with pytest.raises(pg_secrets.ProvisionError) as caught:
        pg_secrets.prepare_store_secrets(directory)
    assert str(caught.value) == "tls_bundle_inconsistent"
    assert {path.name for path in staging.iterdir()} == set(files)
    assert _store_snapshot(staging, files) == before
    assert {name: (staging / name).stat().st_mode for name in files} == modes
    assert all(not (directory / name).exists() for name in members)


def _reissue_store_certificate(
    directory: Path,
    name: str,
    *,
    subject: x509.Name | None = None,
    key: ec.EllipticCurvePublicKey | None = None,
    expiry_shift: timedelta = timedelta(),
) -> None:
    path = directory / name
    original = x509.load_pem_x509_certificate(path.read_bytes())
    subject = original.subject if subject is None else subject
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject if name == pg_secrets.CA_CERT else original.issuer)
        .public_key(key if key is not None else original.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(original.not_valid_before_utc)
        .not_valid_after(original.not_valid_after_utc + expiry_shift)
    )
    for extension in original.extensions:
        builder = builder.add_extension(extension.value, extension.critical)
    ca_key = pg_secrets._load_key(directory / pg_secrets.CA_KEY)
    path.write_bytes(pg_secrets._pem(builder.sign(ca_key, hashes.SHA256())))


@pytest.mark.parametrize("name", [pg_secrets.CA_CERT, pg_secrets.SERVER_CERT])
@pytest.mark.parametrize("spelling", ["opening-whitespace", "legacy-label"])
def test_store_secrets_keeps_accepted_single_certificate_pem_spellings(
    tmp_path: Path, name: str, spelling: str
) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    pg_secrets.prepare_store_secrets(directory)
    path = directory / name
    original = path.read_bytes()
    if spelling == "opening-whitespace":
        pem = original.replace(
            b"-----BEGIN CERTIFICATE-----", b"-----BEGIN CERTIFICATE----- \t"
        )
    else:
        pem = original.replace(b" CERTIFICATE-----", b" X509 CERTIFICATE-----")
    assert pem != original
    path.write_bytes(pem)
    before = _store_snapshot(directory, _STORE_FILES)
    assert pg_secrets.prepare_store_secrets(directory)["created"] == []
    assert _store_snapshot(directory, _STORE_FILES) == before


@pytest.mark.parametrize("name", [pg_secrets.CA_CERT, pg_secrets.SERVER_CERT])
@pytest.mark.parametrize("payload", ["certificate", "key", "junk"])
def test_store_secrets_refuses_extra_certificate_payloads(
    tmp_path: Path, name: str, payload: str
) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    pg_secrets.prepare_tls(directory)
    path = directory / name
    with path.open("ab") as file:
        file.write(
            {
                "certificate": path.read_bytes(),
                "key": (directory / pg_secrets.CA_KEY).read_bytes(),
                "junk": b"unexpected text\n",
            }[payload]
        )
    with pytest.raises(pg_secrets.ProvisionError, match="tls_certificate_invalid"):
        pg_secrets.prepare_store_secrets(directory)


def test_store_secrets_refuses_a_leaf_using_the_ca_key(tmp_path: Path) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    pg_secrets.prepare_tls(directory)
    ca = x509.load_pem_x509_certificate((directory / pg_secrets.CA_CERT).read_bytes())
    key = ca.public_key()
    assert isinstance(key, ec.EllipticCurvePublicKey)
    _reissue_store_certificate(directory, pg_secrets.SERVER_CERT, key=key)
    (directory / pg_secrets.SERVER_KEY).write_bytes(
        (directory / pg_secrets.CA_KEY).read_bytes()
    )
    with pytest.raises(pg_secrets.ProvisionError, match="tls_leaf_invalid"):
        pg_secrets.prepare_store_secrets(directory)


def test_store_secrets_checks_the_common_name_of_an_ip_only_leaf(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    names = ("127.0.0.1", "2001:db8::1")
    pg_secrets.prepare_store_secrets(directory, tls_names=names)
    _reissue_store_certificate(directory, pg_secrets.SERVER_CERT, subject=x509.Name([]))
    pg_secrets.prepare_store_secrets(directory, tls_names=names)
    _reissue_store_certificate(
        directory,
        pg_secrets.SERVER_CERT,
        subject=x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, "not-requested.example")]
        ),
    )
    with pytest.raises(pg_secrets.ProvisionError, match="tls_leaf_invalid"):
        pg_secrets.prepare_store_secrets(directory, tls_names=names)


@pytest.mark.parametrize(
    "name, code",
    [
        (pg_secrets.CA_CERT, "tls_ca_invalid"),
        (pg_secrets.SERVER_CERT, "tls_leaf_invalid"),
    ],
)
def test_store_secrets_checks_the_lifetime_of_existing_certificates(
    tmp_path: Path, name: str, code: str
) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    pg_secrets.prepare_tls(directory)
    _reissue_store_certificate(directory, name, expiry_shift=timedelta(days=1))
    with pytest.raises(pg_secrets.ProvisionError, match=code):
        pg_secrets.prepare_store_secrets(directory)


def test_store_secrets_checks_the_leaf_expiry_margin(tmp_path: Path) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    # Cap the leaf at the CA expiry margin, where extending by one second
    # violates only the margin, leaving the leaf well under 397 days.
    pg_secrets.prepare_tls(directory)
    _reissue_store_certificate(
        directory, pg_secrets.CA_CERT, expiry_shift=timedelta(days=-725)
    )
    for name in pg_secrets.LEAF_FILES:
        (directory / name).unlink()
    pg_secrets.prepare_tls(directory)
    _reissue_store_certificate(
        directory, pg_secrets.SERVER_CERT, expiry_shift=timedelta(seconds=1)
    )
    with pytest.raises(pg_secrets.ProvisionError, match="tls_leaf_outlives_ca"):
        pg_secrets.prepare_store_secrets(directory)


def test_store_secrets_renews_from_a_legacy_named_ca(tmp_path: Path) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    pg_secrets.prepare_store_secrets(directory)
    ca = x509.load_pem_x509_certificate((directory / pg_secrets.CA_CERT).read_bytes())
    assert (
        ca.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
        == "Cairn PostgreSQL CA"
    )
    legacy = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Cairn rig CA")])
    _reissue_store_certificate(directory, pg_secrets.CA_CERT, subject=legacy)
    before = _store_snapshot(directory, pg_secrets.CA_FILES)
    for name in pg_secrets.LEAF_FILES:
        (directory / name).unlink()
    assert pg_secrets.prepare_store_secrets(directory)["created"] == list(
        pg_secrets.LEAF_FILES
    )
    assert _store_snapshot(directory, pg_secrets.CA_FILES) == before


@pytest.mark.parametrize(
    "extra",
    [
        ["--database", "cairn"],
        ["--instance-id", "33333333-3333-4333-8333-333333333333"],
        [
            "--database",
            "postgres",
            "--instance-id",
            "33333333-3333-4333-8333-333333333333",
        ],
        ["--tls-name", "*.example.org"],
        ["--tls-name", "fe80::1%eth0"],
        ["--tls-name", "010.0.0.1"],
        ["--tls-name", "127.1"],
        ["--tls-name", "2130706433"],
        ["--tls-name", "0x7f.0.0.1"],
    ],
)
def test_store_secrets_refuses_invalid_arguments_before_writing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    assert cli.main(["store", "secrets", "--dir", str(directory), *extra]) == 2
    assert json.loads(capsys.readouterr().err)["code"] == "invalid_arguments"
    assert list(directory.iterdir()) == []


@pytest.mark.parametrize("command", ["bootstrap", "migrate"])
def test_store_provisioning_requires_arguments(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    with pytest.raises(SystemExit) as caught:
        cli.main(["store", command])
    assert caught.value.code == 2
    assert json.loads(capsys.readouterr().err)["code"] == "invalid_arguments"


@pytest.mark.parametrize(
    ("error", "code", "status"),
    [
        (OSError("private file content"), "filesystem_error", 3),
        (KeyboardInterrupt(), "provisioning_interrupted", 3),
        (
            PgMigrationError("migration_failed", "private server message"),
            "migration_failed",
            4,
        ),
        (SystemExit("private exit text"), 1, None),
        (SystemExit(ValueError("private exit exception")), 1, None),
        (SystemExit(73), 73, None),
        (SystemExit(None), None, None),
        (SystemExit(True), 1, None),
        (GeneratorExit("private exit text"), None, None),
    ],
)
def test_store_provisioning_discards_failure_details_and_frames(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
    code: str | int | None,
    status: int | None,
) -> None:
    for name in pg_secrets.secret_names(pg_secrets.manifest_roles()):
        (tmp_path / name).write_text("fixture-password\n")

    def failed(*args: object) -> str:
        error.add_note("private note")
        raise error from ValueError("private connection details")

    monkeypatch.setattr(pg_provisioning, "probe_plain_tcp", failed)
    expected = type(error) if status is None else pg_provisioning.PgProvisionError
    with pytest.raises(expected) as caught:
        try:
            raise ValueError("private caller error")
        except ValueError:
            pg_provisioning.bootstrap_store(
                tmp_path,
                host="127.0.0.1",
                port=5432,
                database="private_database",
                instance_id=UUID(int=1),
                marker_file=tmp_path / "database.json",
            )
    failure = caught.value
    assert failure is not error and not hasattr(failure, "__notes__")
    if isinstance(failure, SystemExit):
        assert failure.code == code and type(failure.code) is type(code)
    elif isinstance(failure, GeneratorExit):
        assert failure.args == ()
    else:
        assert isinstance(failure, pg_provisioning.PgProvisionError)
        assert str(failure) == code
        assert failure.exit_code == status
    assert failure.__cause__ is None and failure.__context__ is None
    frames = list(walk_tb(failure.__traceback__))
    assert [frame.f_code.co_name for frame, _ in frames][-1] == "run"
    assert {frame.f_code.co_name for frame, _ in frames}.isdisjoint(
        {"failed", "_bootstrap", "bootstrap_store"}
    )
    assert {"args", "kwargs"}.isdisjoint(frames[-1][0].f_locals)
    for frame, _ in walk_tb(error.__traceback__):
        if frame.f_code.co_name in {"failed", "_bootstrap", "bootstrap_store"}:
            assert not frame.f_locals


@pytest.mark.parametrize(
    ("result", "printed"),
    [
        (
            "created",
            {"outcome": "created", "schema_version": 1},
        ),
        (
            "current",
            {"outcome": "current", "schema_version": 3},
        ),
        (
            "migrated",
            {
                "outcome": "migrated",
                "schema_version": 3,
                "previous_schema_version": 1,
                "applied": ["probe_create", "probe_drop"],
            },
        ),
    ],
)
def test_store_migrate_prints_the_outcome_and_the_schema_version(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    result: str,
    printed: dict[str, object],
) -> None:
    from cairn.catalogue.migration_common import Created, Current, Migrated

    cli = importlib.import_module("cairn.runtime.cli")
    answer = {
        "created": Created(1),
        "current": Current(3),
        "migrated": Migrated(1, 3, ("probe_create", "probe_drop")),
    }[result]
    monkeypatch.setattr(pg_provisioning, "_check_migration_target", Mock())
    monkeypatch.setattr(pg_provisioning, "migrate_catalogue", Mock(return_value=answer))
    monkeypatch.setattr(pg_provisioning, "apply_privileges", Mock())
    config = _password_file_config(tmp_path)
    status = cli.main(
        [
            "store",
            "migrate",
            "--config",
            str(config),
            "--owner-password-file",
            str(tmp_path / "absent-password"),
        ]
    )
    assert status == 0
    assert json.loads(capsys.readouterr().out) == {
        "status": "ok",
        "operation": "migrate",
        **printed,
    }


@pytest.mark.parametrize(
    ("code", "hint"),
    [
        ("catalogue_schema_ahead", "this database was migrated by a later release"),
        ("catalogue_definition_mismatch", None),
        ("catalogue_history_mismatch", None),
    ],
)
def test_store_migrate_prints_the_runners_remedy(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    hint: str | None,
) -> None:
    from cairn.catalogue.pg_migration import _RECREATE, _RECREATE_DEFINITION

    cli = importlib.import_module("cairn.runtime.cli")
    monkeypatch.setattr(
        pg_provisioning,
        "_check_migration_target",
        Mock(side_effect=PgMigrationError(code, hint or "private detail")),
    )
    config = _password_file_config(tmp_path)
    status = cli.main(
        [
            "store",
            "migrate",
            "--config",
            str(config),
            "--owner-password-file",
            str(tmp_path / "absent-password"),
        ]
    )
    expected = (
        hint
        or {
            "catalogue_definition_mismatch": _RECREATE_DEFINITION,
            "catalogue_history_mismatch": _RECREATE,
        }[code]
    )
    assert status == 4
    assert json.loads(capsys.readouterr().err) == {
        "status": "error",
        "code": code,
        "hint": expected,
    }


@pytest.mark.parametrize(
    ("detail", "again"),
    [
        ("owned object", True),
        ("shared state", True),
        ("outside schema", True),
        ("database", True),
        ("outside privilege", True),
        ("dependency", False),
        ("foreign key", False),
        ("trigger", False),
    ],
)
def test_store_migrate_says_when_running_again_is_the_remedy(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    detail: str,
    again: bool,
) -> None:
    """The first five compare before with after, so another session's change
    fails one run only. The others would refuse again whoever caused them."""
    from cairn.catalogue.pg_migration import _RUN_AGAIN

    cli = importlib.import_module("cairn.runtime.cli")
    monkeypatch.setattr(
        pg_provisioning,
        "_check_migration_target",
        Mock(side_effect=PgMigrationError("migration_leaves_schemas", detail)),
    )
    config = _password_file_config(tmp_path)
    arguments = ["store", "migrate", "--config", str(config)]
    arguments += ["--owner-password-file", str(tmp_path / "absent-password")]
    assert cli.main(arguments) == 4
    assert json.loads(capsys.readouterr().err) == {
        "status": "error",
        "code": "migration_leaves_schemas",
        **({"hint": _RUN_AGAIN} if again else {}),
    }


@pytest.mark.parametrize("command", ["bootstrap", "migrate"])
@pytest.mark.parametrize("overlap", [False, True], ids=["single", "overlapping"])
def test_store_provisioning_drops_driver_warning_after_rollback_failure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    overlap: bool,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    connection = MagicMock()
    connection.closed = False
    connection.__exit__.side_effect = lambda *error: psycopg.Connection.__exit__(
        connection, *error
    )
    connection.pgconn.status = psycopg.pq.ConnStatus.OK
    connection.wait.side_effect = lambda steps: next(steps, False)
    transaction = psycopg.Transaction(connection)
    monkeypatch.setattr(transaction, "_enter_gen", lambda: iter(()))
    first_entered, second_entered = threading.Event(), threading.Event()
    release_first, release_second = threading.Event(), threading.Event()
    steps = iter(((first_entered, release_first), (second_entered, release_second)))

    def broken_rollback(*args: object) -> None:
        raise psycopg.OperationalError("private target and rollback details")

    def fail_statement(*args: object) -> None:
        if overlap:
            entered, release = next(steps)
            entered.set()
            if not release.wait(timeout=10):
                pytest.fail("provisioning call did not receive its release signal")
        with connection, transaction:
            raise psycopg.OperationalError("private target and statement details")

    rollback = Mock(side_effect=broken_rollback)
    monkeypatch.setattr(transaction, "_rollback_gen", rollback)
    connection.rollback.side_effect = broken_rollback
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    if command == "bootstrap":
        monkeypatch.setattr(pg_provisioning, "_bootstrap", fail_statement)
        args = [
            "--dir", str(directory), "--host", "127.0.0.1", "--database", "cairn",
            "--instance-id", str(UUID(int=1)),
        ]  # fmt: skip
        if overlap:
            # The projected mode allows both callers to reach the driver at once.
            args += ["--marker", str(directory / "marker")]
    else:
        monkeypatch.setattr(pg_provisioning, "build_login", lambda _: None)
        monkeypatch.setattr(pg_provisioning, "_check_migration_target", fail_statement)
        config = tmp_path / "config.yaml"
        config.write_text(
            CONFIG
            + f"""store:
  host: 127.0.0.1
  port: 5432
  database: cairn
  user: cairn_app
  password_file: {directory / "app"}
  sslrootcert: {directory / "ca.crt"}
"""
        )
        args = [
            "--config",
            str(config),
            "--owner-password-file",
            str(directory / "owner"),
        ]
    loggers = [logging.getLogger(name) for name in ("psycopg", "psycopg.transaction")]
    existing_filter = logging.Filter()
    handler = logging.StreamHandler(sys.stderr)
    for logger in loggers:
        monkeypatch.setattr(logger, "handlers", [handler])
        monkeypatch.setattr(logger, "filters", [existing_filter])
        monkeypatch.setattr(logger, "propagate", False)
        monkeypatch.setattr(logger, "disabled", False)
        monkeypatch.setattr(logger, "level", logging.WARNING)
    previous = logging.root.manager.disable
    logging.disable(logging.INFO)
    command_args = ["store", command, *args]
    closed = '{"code": "provisioning_failed", "status": "error"}\n'
    try:
        if overlap:
            with ThreadPoolExecutor(max_workers=2) as workers:
                try:
                    first = workers.submit(cli.main, command_args)
                    assert first_entered.wait(timeout=10)
                    second = workers.submit(cli.main, command_args)
                    assert second_entered.wait(timeout=10)
                    active_threshold = logging.root.manager.disable
                    release_first.set()
                    assert first.result(timeout=10) == 3
                    loggers[0].warning("independent driver operation")
                    first_output = capsys.readouterr()
                    release_second.set()
                    assert second.result(timeout=10) == 3
                    assert first_output == (
                        "",
                        closed + "independent driver operation\n",
                    )
                    assert active_threshold == logging.INFO
                finally:
                    release_first.set()
                    release_second.set()
        else:
            assert cli.main(command_args) == 3
        assert logging.root.manager.disable == logging.INFO
    finally:
        logging.disable(previous)
    assert (
        rollback.call_count == connection.rollback.call_count == (2 if overlap else 1)
    )
    for logger in loggers:
        assert logger.filters == [existing_filter]
        assert logger.handlers == [handler]
        assert not logger.propagate and not logger.disabled
        assert logger.level == logging.WARNING
    assert capsys.readouterr() == ("", closed)


@pytest.mark.parametrize(
    ("kind", "body", "expected"),
    [
        (b"E", b"SFATAL\0C28000\0Maucune entree dans pg_hba.conf\0\0", None),
        (b"E", b"SFATAL\0C28000\0Mpg_hba.conf rejects connection\0\0", None),
        (b"E", b"SFATAL\0C57P03\0Mserver starting\0\0", "server_probe_failed"),
        (
            b"E",
            b"SFATAL\0Mno pg_hba.conf entry, no encryption\0\0",
            "server_probe_failed",
        ),
        (b"R", b"\0\0\0\x0a", "server_accepts_plain_tcp"),
    ],
)
def test_store_plain_tcp_probe_classifies_startup_response(
    monkeypatch: pytest.MonkeyPatch, kind: bytes, body: bytes, expected: str | None
) -> None:
    client = Mock()
    client.makefile.return_value = io.BytesIO(
        struct.pack("!cI", kind, 4 + len(body)) + body
    )
    connect = Mock(return_value=nullcontext(client))
    monkeypatch.setattr(socket, "create_connection", connect)
    login = PgLogin("example.invalid", 5432, "postgres", "postgres", Secret("private"))
    if expected is None:
        pg_provisioning.probe_plain_tcp(login)
    else:
        with pytest.raises(pg_secrets.ProvisionError, match=f"^{expected}$"):
            pg_provisioning.probe_plain_tcp(login)
    connect.assert_called_once_with(("example.invalid", 5432), timeout=5)
    packet = client.sendall.call_args.args[0]
    assert packet == struct.pack("!II", len(packet), 196608) + (
        b"user\0postgres\0database\0postgres\0\0"
    )


def test_store_migrate_requires_a_postgres_configuration(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    assert (
        cli.main(
            [
                "store",
                "migrate",
                "--config",
                str(config),
                "--owner-password-file",
                str(tmp_path / "owner-password"),
            ]
        )
        == 2
    )
    captured = capsys.readouterr()
    assert not captured.out
    assert json.loads(captured.err) == {
        "status": "error",
        "code": "store_required",
        "field": "store",
        "hint": STORE_REQUIRED_HINT,
    }


@pytest.mark.parametrize("projected", [False, True])
def test_store_bootstrap_preserves_an_identified_rig(
    tmp_path: Path, projected: bool
) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    (directory / pg_secrets.RIG_ID_NAME).touch(mode=0o600)
    with pytest.raises(pg_provisioning.PgProvisionError, match="^marker_invalid$"):
        pg_provisioning.bootstrap_store(
            directory,
            host="127.0.0.1",
            port=5432,
            database="cairn",
            instance_id=UUID(int=1),
            marker_file=tmp_path / "projection.json" if projected else None,
        )
    assert not (directory / pg_secrets.MARKER_NAME).exists()


def test_store_bootstrap_checks_superuser_before_publishing_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    for name in pg_secrets.secret_names(pg_secrets.manifest_roles()):
        path = directory / name
        path.write_text("fixture-password\n")
        path.chmod(0o600)
    admin = Mock()
    admin.execute.return_value.fetchone.return_value = (False,)
    monkeypatch.setattr(pg_provisioning, "probe_plain_tcp", lambda _: None)
    monkeypatch.setattr(pg_provisioning, "connect", lambda *args: nullcontext(admin))

    with pytest.raises(
        pg_provisioning.PgProvisionError, match="^maintenance_login_not_superuser$"
    ):
        pg_provisioning.bootstrap_store(
            directory,
            host="127.0.0.1",
            port=5432,
            database="cairn",
            instance_id=UUID(int=1),
        )
    admin.execute.assert_called_once_with(
        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles "
        "WHERE rolname = session_user AND rolname = current_user AND rolsuper)",
        None,
    )
    assert not (directory / pg_secrets.MARKER_NAME).exists()


@pytest.mark.parametrize("name", ["postgres", "ca.key", "server.key"])
def test_store_secrets_drops_secret_bearing_failure_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    write = pg_secrets._write_new

    def broken_write(path: Path, data: bytes) -> int:
        if path.name == name or path.name.startswith(f".{name}."):
            raise OSError(data)
        return write(path, data)

    monkeypatch.setattr(pg_secrets, "_write_new", broken_write)
    with pytest.raises(pg_secrets.ProvisionError) as caught:
        pg_secrets.prepare_store_secrets(directory)
    error = caught.value
    assert str(error) == "filesystem_error"
    assert error.__context__ is None and error.__cause__ is None
    frames = []
    trace = error.__traceback__
    while trace is not None:
        frames.append(trace.tb_frame.f_code.co_name)
        trace = trace.tb_next
    assert "broken_write" not in frames
    assert not {"_write_new", "publish_new", "_generate", "_prepare_tls"} & set(frames)


def test_store_secrets_drops_invalid_marker_contents(tmp_path: Path) -> None:
    directory = tmp_path / "store"
    directory.mkdir(mode=0o700)
    pg_secrets.prepare_store_secrets(directory)
    (directory / "server.key").rename(directory / pg_secrets.MARKER_NAME)
    with pytest.raises(pg_secrets.ProvisionError) as caught:
        pg_secrets.prepare_store_secrets(
            directory, database="cairn", instance_id=UUID(int=1)
        )
    error = caught.value
    assert str(error) == "marker_invalid"
    assert error.__context__ is None and error.__cause__ is None


def test_store_secrets_reports_an_interrupt_outside_publication(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(directory: Path) -> None:
        raise KeyboardInterrupt

    cli = importlib.import_module("cairn.runtime.cli")
    monkeypatch.setattr(pg_secrets, "check_directory", interrupted)
    assert cli.main(["store", "secrets", "--dir", str(tmp_path)]) == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.count("\n") == 1
    assert json.loads(captured.err)["code"] == "secrets_interrupted"


_KILL_STORE_SECRETS = """
import os, signal, sys
from cairn.catalogue import pg_secrets
from cairn.runtime.cli import main

remaining = int(sys.argv[2])
def kill(name):
    global remaining
    if name == sys.argv[1]:
        remaining -= 1
        if remaining == 0:
            os.kill(os.getpid(), signal.SIGKILL)

pg_secrets._kill_point = kill
raise SystemExit(main(sys.argv[3:]))
"""


_KILL_PREFIX = "cairn-store-kill-"


@contextmanager
def _locked_directory(path: Path, operation: int = fcntl.LOCK_EX) -> Iterator[None]:
    """``path`` under an ``flock``, which the kernel drops when this process
    ends, however it ends. A link is refused."""
    held = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(held, operation)
        yield
    finally:
        os.close(held)


def _remove_abandoned(cache: Path) -> None:
    """Remove the kill directories a killed run left in ``cache``, keys and
    all: this user's, and not one whose lock a running test holds."""
    for found in cache.glob(f"{_KILL_PREFIX}*"):
        with (
            suppress(OSError),
            _locked_directory(found, fcntl.LOCK_EX | fcntl.LOCK_NB),
        ):
            if found.lstat().st_uid == os.getuid():
                shutil.rmtree(found)


@contextmanager
def _kill_directory(cache: Path) -> Iterator[Path]:
    # The cache's own lock covers the moment between making a directory and
    # locking it, when another worker would take it for an abandoned one.
    with ExitStack() as stack:
        with _locked_directory(cache):
            _remove_abandoned(cache)
            made = Path(tempfile.mkdtemp(prefix=_KILL_PREFIX, dir=cache))
            stack.enter_context(_locked_directory(made))
            stack.callback(shutil.rmtree, made)
        yield made


@pytest.fixture
def store_kill_directory() -> Iterator[Path]:
    # Secrets are refused below a .git. A caller can set --basetemp below the
    # checkout, and another program can leave a .git in the shared temporary
    # directory at any moment, so the account's own cache is used where there
    # is one outside any checkout.
    cache = (Path.home() / ".cache").resolve()
    private = os.access(cache, os.W_OK | os.X_OK) and not any(
        os.path.lexists(above / ".git") for above in (cache, *cache.parents)
    )
    with (
        _kill_directory(cache)
        if private
        else tempfile.TemporaryDirectory(prefix=_KILL_PREFIX)
    ) as path:
        directory = Path(path)
        pg_secrets.check_directory(directory)
        yield directory


def test_the_kill_directory_is_clear_of_a_git_in_the_temporary_directory(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = Path.home().resolve()
    if not os.access(home / ".cache", os.W_OK | os.X_OK) or any(
        (above / ".git").exists() for above in (home / ".cache", home, *home.parents)
    ):
        pytest.skip("this account has no cache directory outside a checkout")
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    # The fixture itself asks the product whether secrets may go there.
    directory: Path = request.getfixturevalue("store_kill_directory")
    assert not directory.is_relative_to(tmp_path)


def test_only_abandoned_kill_directories_are_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = tmp_path / "elsewhere"
    cache = tmp_path / "cache"
    for directory in (elsewhere, cache / f"{_KILL_PREFIX}abandoned", cache / "other"):
        directory.mkdir(parents=True)
        (directory / "key").write_text("throwaway")
    link, file = cache / f"{_KILL_PREFIX}link", cache / f"{_KILL_PREFIX}file"
    link.symlink_to(elsewhere)
    file.write_text("not a directory")
    kept = {link, file, cache / "other"}
    with monkeypatch.context() as patch:
        user = os.getuid()
        patch.setattr(os, "getuid", lambda: user + 1)
        _remove_abandoned(cache)
    assert (cache / f"{_KILL_PREFIX}abandoned" / "key").exists()
    # A second worker's start, while the first one's directory is in use.
    with _kill_directory(cache) as used:
        assert set(cache.iterdir()) == {*kept, used}
        with _kill_directory(cache) as second:
            assert set(cache.iterdir()) == {*kept, used, second}
    assert set(cache.iterdir()) == kept
    assert (elsewhere / "key").exists()


@pytest.mark.parametrize(
    ("point", "occurrence"),
    [(point, count) for point in ("file:staged", "file:linked") for count in (1, 2, 5)]
    + [
        (f"tls:{step}", count)
        for step in (
            "key_written",
            "written",
            "marked",
            "key_linked",
            "linked",
            "key_name_removed",
            "names_removed",
            "marker_removed",
        )
        for count in (1, 2)
    ],
)
def test_store_secrets_recovers_each_interrupted_publication(
    store_kill_directory: Path,
    capsys: pytest.CaptureFixture[str],
    point: str,
    occurrence: int,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    directory = store_kill_directory
    args: Sequence[str] = [
        "store", "secrets", "--dir", str(directory), "--database", "cairn",
        "--instance-id", "33333333-3333-4333-8333-333333333333",
    ]  # fmt: skip
    child = subprocess.run(
        [sys.executable, "-c", _KILL_STORE_SECRETS, point, str(occurrence), *args],
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert child.returncode == -signal.SIGKILL
    if point.startswith("tls:"):
        key, certificate = (
            pg_secrets.CA_FILES if occurrence == 1 else pg_secrets.LEAF_FILES
        )
        staging = directory / (
            ".tls-ca.staging" if occurrence == 1 else ".tls-leaf.staging"
        )
        if point == "tls:key_written":
            assert {path.name for path in staging.iterdir()} == {key}
        elif point == "tls:key_linked":
            assert (directory / key).exists() and not (directory / certificate).exists()
        elif point == "tls:key_name_removed":
            assert {path.name for path in staging.iterdir()} == {
                certificate,
                ".complete",
            }
    elif occurrence == 5:
        assert (directory / pg_secrets.MARKER_NAME).exists() == (point == "file:linked")
        assert all((directory / name).exists() for name in _STORE_FILES)
    before = _store_snapshot(
        directory,
        tuple(
            path.name for path in directory.iterdir() if not path.name.startswith(".")
        ),
    )
    assert cli.main(args) == 0
    assert capsys.readouterr().err == ""
    assert _store_snapshot(directory, tuple(before)) == before
    assert {path.name for path in directory.iterdir()} == {
        *_STORE_FILES,
        pg_secrets.LOCK_NAME,
        pg_secrets.MARKER_NAME,
    }
    pg_secrets.validate_tls(directory)


@pytest.mark.parametrize(
    "arguments",
    [
        ["check-config"],
        ["serve"],
        ["verify"],
        ["rebuild-index"],
        ["repair-index"],
        ["bootstrap", "--realm", "acme", "--label", "operator"],
        ["recover", "--realm", "acme", "--label", "operator"],
        ["backup", "--output", "OUT"],
        ["restore", "--bundle", "BUNDLE"],
    ],
)
def test_a_configuration_without_a_store_is_refused_at_load(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], arguments: list[str]
) -> None:
    """Cairn v3 runs on PostgreSQL only: every command, backup and restore
    included, refuses a configuration without ``store:``, with its fixed
    hint, before it opens anything."""
    cli = importlib.import_module("cairn.runtime.cli")
    data = tmp_path / "data"
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        CONFIG.replace("/tmp/cairn-test/data", str(data)), encoding="utf-8"
    )

    output, bundle = tmp_path / "output", tmp_path / "bundle"
    argv = [
        {"OUT": str(output), "BUNDLE": str(bundle)}.get(argument, argument)
        for argument in arguments
    ]

    result = cli.main([argv[0], "--config", str(config_path), *argv[1:]])

    captured = capsys.readouterr()
    assert result == 2
    assert captured.out == ""
    assert json.loads(captured.err) == {
        "code": "store_required",
        "field": "store",
        "hint": STORE_REQUIRED_HINT,
        "status": "error",
    }
    assert not data.exists()
    assert not output.exists()
    assert not bundle.exists()


@pytest.mark.parametrize(
    "arguments",
    [
        ["store-move"],
        ["store", "move"],
        ["store-move", "--help"],
        ["store", "move", "--source-dir", "SOURCE", "--receipt", "RECEIPT"],
    ],
)
def test_the_removed_store_move_names_where_the_move_lives(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], arguments: list[str]
) -> None:
    """Cairn v3 reads no SQLite, so ``store move`` and ``store-move`` are
    gone: either spelling, with any arguments, is refused before anything
    is parsed or read, with a closed code and the fixed hint that points
    to Cairn v2.0.x."""
    cli = importlib.import_module("cairn.runtime.cli")
    source, receipt = tmp_path / "source", tmp_path / "receipt"
    argv = [
        {"SOURCE": str(source), "RECEIPT": str(receipt)}.get(argument, argument)
        for argument in arguments
    ]

    result = cli.main(argv)

    captured = capsys.readouterr()
    assert result == 2
    assert captured.out == ""
    assert json.loads(captured.err) == {
        "code": "store_move_removed",
        "hint": cli._STORE_MOVE_REMOVED_HINT,
        "status": "error",
    }
    assert "cairn store-move on Cairn v2.0.x" in cli._STORE_MOVE_REMOVED_HINT
    assert not source.exists()
    assert not receipt.exists()


_REMOVED_MOVE_PROCESS = """
import sys

from cairn.runtime import cli

stderr, *args = sys.argv[1:]
assert (sys.stderr is None) == (stderr == "absent")
status = cli.main(args)
assert isinstance(status, cli._ReportExit), status
assert status.diagnostic == {
    "status": "error",
    "code": "store_move_removed",
    "hint": cli._STORE_MOVE_REMOVED_HINT,
}, status.diagnostic
sys.exit(status)
"""


@pytest.mark.parametrize("spelling", [["store-move"], ["store", "move"]])
@pytest.mark.parametrize("stderr", ["broken_pipe", "absent"])
def test_the_removed_store_move_keeps_its_status_without_stderr(
    spelling: list[str], stderr: str
) -> None:
    """In a process of its own, with stderr a pipe nobody reads or with
    descriptor 2 closed, either spelling still exits 2, writes nothing to
    stdout and keeps its closed line with the exit status."""
    command = [sys.executable, "-c", _REMOVED_MOVE_PROCESS, stderr, *spelling]
    if stderr == "absent":
        result = subprocess.run(
            ["sh", "-c", 'exec "$@" 2>&-', "sh", *command],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    else:
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        try:
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=write_fd,
                text=True,
                timeout=60,
                check=False,
            )
        finally:
            os.close(write_fd)
    assert (result.returncode, result.stdout) == (2, "")


def test_check_config_returns_zero_and_safe_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(CONFIG + STORE, encoding="utf-8")

    result = cli.main(["check-config", "--config", str(config_path)])

    captured = capsys.readouterr()
    assert result == 0
    assert captured.out == (
        '{"instance_id": "11111111-1111-4111-8111-111111111111", '
        '"mode": "test", "schema_version": "cairn.config/v1", "status": "ok"}\n'
    )
    assert captured.err == ""


def test_check_config_returns_two_for_invalid_config_without_value_leak(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    sentinel = "configuration-secret-sentinel"
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        CONFIG.replace("mode: test", f"mode: {sentinel}") + STORE,
        encoding="utf-8",
    )

    result = cli.main(["check-config", "--config", str(config_path)])

    captured = capsys.readouterr()
    assert result == 2
    assert json.loads(captured.err) == {
        "code": "invalid_config",
        "field": "mode",
        "status": "error",
    }
    assert captured.out == ""
    assert sentinel not in captured.err


@pytest.mark.parametrize("command", ["check-config", "serve", "rebuild-index"])
def test_a_graphiti_block_is_refused_with_its_hint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """Cairn v3.0.0 removed Graphiti: a configuration that still has the
    block is refused at load by every command, with the fixed hint."""
    cli = importlib.import_module("cairn.runtime.cli")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(f"{CONFIG}graphiti:\n  enabled: false\n", encoding="utf-8")

    result = cli.main([command, "--config", str(config_path)])

    captured = capsys.readouterr()
    assert result == 2
    assert json.loads(captured.err) == {
        "code": "graphiti_removed",
        "field": "graphiti",
        "hint": GRAPHITI_REMOVED_HINT,
        "status": "error",
    }
    assert captured.out == ""


@pytest.mark.parametrize("duplicate", [False, True])
def test_check_config_rejects_secret_shaped_key_without_disclosure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    duplicate: bool,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    sentinel = "secretkey123"
    submitted = f"{sentinel}: first\n"
    if duplicate:
        submitted += f"{sentinel}: second\n"
    config_path = tmp_path / "config.yaml"
    config_path.write_text(f"{CONFIG}{STORE}{submitted}", encoding="utf-8")

    result = cli.main(["check-config", "--config", str(config_path)])

    captured = capsys.readouterr()
    assert result == 2
    assert json.loads(captured.err) == {
        "code": "duplicate_key" if duplicate else "unknown_field",
        "status": "error",
    }
    assert captured.out == ""
    assert sentinel not in captured.err


def test_cli_config_precedes_cairn_config_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    cli_path = tmp_path / "cli.yaml"
    environment_path = tmp_path / "environment.yaml"
    loader = Mock(return_value=make_config(tmp_path))
    monkeypatch.setattr(cli, "load_config", loader)
    monkeypatch.setenv("CAIRN_CONFIG", str(environment_path))

    result = cli.main(["check-config", "--config", str(cli_path)])

    assert result == 0
    loader.assert_called_once_with(cli_path)


def test_help_lists_only_supported_foundation_commands(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")

    with pytest.raises(SystemExit) as raised:
        cli.main(["--help"])

    captured = capsys.readouterr()
    assert raised.value.code == 0
    assert "check-config" in captured.out
    assert "migrate" not in captured.out
    assert "verify" in captured.out
    assert "serve" in captured.out
    assert "bootstrap" in captured.out
    assert "recover" in captured.out
    assert "store-move" not in captured.out
    assert captured.err == ""


def test_unknown_option_returns_safe_error_without_value_leak(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    sentinel = "unknown-option-secret-sentinel"

    with pytest.raises(SystemExit) as raised:
        cli.main(["check-config", f"--{sentinel}"])

    captured = capsys.readouterr()
    assert raised.value.code == 2
    assert captured.out == ""
    assert captured.err == '{"code": "invalid_arguments", "status": "error"}\n'
    assert sentinel not in captured.err


def test_unknown_command_returns_safe_error_without_value_leak(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    sentinel = "unknown-command-secret-sentinel"

    with pytest.raises(SystemExit) as raised:
        cli.main([sentinel])

    captured = capsys.readouterr()
    assert raised.value.code == 2
    assert captured.out == ""
    assert captured.err == '{"code": "invalid_arguments", "status": "error"}\n'
    assert sentinel not in captured.err


def test_config_option_abbreviation_is_rejected_safely(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    sentinel = "abbreviated-config-secret-sentinel"

    with pytest.raises(SystemExit) as raised:
        cli.main(["check-config", "--conf", sentinel])

    captured = capsys.readouterr()
    assert raised.value.code == 2
    assert captured.out == ""
    assert captured.err == '{"code": "invalid_arguments", "status": "error"}\n'
    assert sentinel not in captured.err


def test_serve_calls_uvicorn_once_with_one_worker_and_no_access_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The arguments ``uvicorn.run`` was given before, now to one
    ``uvicorn.Config`` for one ``uvicorn.Server``, run once; and the
    application's ``request_exit`` asks that server to exit."""
    cli = importlib.import_module("cairn.runtime.cli")
    config = make_config(tmp_path)
    application = SimpleNamespace(state=SimpleNamespace(begin_shutdown=Mock()))
    build = Mock(return_value=application)
    server = Mock(started=True)
    server_class = Mock(return_value=server)
    config_class = Mock(return_value="uvicorn-config")
    monkeypatch.setattr(cli, "load_config", Mock(return_value=config))
    monkeypatch.setattr(cli, "build_application", build)
    monkeypatch.setattr(cli.uvicorn, "Config", config_class)
    monkeypatch.setattr(cli, "_Server", server_class)
    monkeypatch.setattr(cli.uvicorn, "run", Mock(side_effect=AssertionError))

    result = cli.main(["serve", "--config", str(tmp_path / "config.yaml")])

    assert result == 0
    config_class.assert_called_once_with(
        application,
        host="127.0.0.1",
        port=8123,
        workers=1,
        access_log=False,
        lifespan="on",
        log_config=cli.UVICORN_LOGGING_CONFIG,
        proxy_headers=False,
    )
    server_class.assert_called_once_with(
        "uvicorn-config", application.state.begin_shutdown
    )
    server.run.assert_called_once_with()
    server.request_exit.assert_not_called()
    build.call_args.kwargs["request_exit"]()
    server.request_exit.assert_called_once_with()


def _serve_with_exit_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lease_lost_first: bool
) -> list[object]:
    cli = importlib.import_module("cairn.runtime.cli")
    seen: list[object] = []
    servers: list[Any] = []
    application = SimpleNamespace(
        state=SimpleNamespace(
            begin_shutdown=lambda: seen.append(("begin", servers[0].should_exit))
        )
    )
    build = Mock(return_value=application)

    def lease_lost(server: Any) -> None:
        build.call_args.kwargs["request_exit"]()
        seen.append(("asked", server.should_exit))

    def run(server: Any) -> None:
        servers.append(server)
        if lease_lost_first:
            lease_lost(server)
        for _ in range(2):
            server.handle_exit(signal.SIGINT, None)
            seen.append(("signal", server.should_exit, server.force_exit))
        if not lease_lost_first:
            server.should_exit = False
            lease_lost(server)
        server.started = True

    monkeypatch.setattr(cli, "load_config", Mock(return_value=make_config(tmp_path)))
    monkeypatch.setattr(cli, "build_application", build)
    monkeypatch.setattr(cli.uvicorn, "Config", Mock())
    monkeypatch.setattr(cli._Server, "run", run)

    assert cli.main(["serve", "--config", str(tmp_path / "config.yaml")]) == 3
    return seen


def test_exit_asked_for_tells_the_application_before_uvicorn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Design note 2b, decision 1: a signal reaching uvicorn's exit handling
    calls the application's ``begin_shutdown`` before uvicorn is told to
    exit, every time (the application's hook is what acts once); uvicorn's
    own handling is unchanged, a second SIGINT forcing the exit, and a
    later ``request_exit`` again calls the hook first."""
    assert _serve_with_exit_asked(tmp_path, monkeypatch, lease_lost_first=False) == [
        ("begin", False),
        ("signal", True, False),
        ("begin", True),
        ("signal", True, True),
        ("begin", False),
        ("asked", True),
    ]


def test_a_lost_lease_tells_the_application_before_uvicorn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same for a lost lease's ``request_exit``, which does not pass
    through uvicorn's exit handling: ``begin_shutdown`` before uvicorn is
    told, and before each signal's handling afterwards."""
    assert _serve_with_exit_asked(tmp_path, monkeypatch, lease_lost_first=True) == [
        ("begin", False),
        ("asked", True),
        ("begin", True),
        ("signal", True, True),
        ("begin", True),
        ("signal", True, True),
    ]


def test_serve_exits_with_a_failure_when_the_application_asked_to_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server stopped by ``request_exit`` lost its lease: the command
    exits 3, so that a supervisor restarting on failure starts another."""
    cli = importlib.import_module("cairn.runtime.cli")
    build = Mock(
        return_value=SimpleNamespace(state=SimpleNamespace(begin_shutdown=Mock()))
    )
    server = Mock(started=True)
    server.run.side_effect = lambda: build.call_args.kwargs["request_exit"]()
    monkeypatch.setattr(cli, "load_config", Mock(return_value=make_config(tmp_path)))
    monkeypatch.setattr(cli, "build_application", build)
    monkeypatch.setattr(cli.uvicorn, "Config", Mock())
    monkeypatch.setattr(cli, "_Server", Mock(return_value=server))

    assert cli.main(["serve", "--config", str(tmp_path / "config.yaml")]) == 3
    server.request_exit.assert_called_once_with()


def test_serve_exits_as_uvicorn_did_when_the_start_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    monkeypatch.setattr(cli, "load_config", Mock(return_value=make_config(tmp_path)))
    monkeypatch.setattr(
        cli,
        "build_application",
        Mock(
            return_value=SimpleNamespace(state=SimpleNamespace(begin_shutdown=Mock()))
        ),
    )
    monkeypatch.setattr(cli.uvicorn, "Config", Mock())
    monkeypatch.setattr(cli, "_Server", Mock(return_value=Mock(started=False)))
    with pytest.raises(SystemExit) as raised:
        cli.main(["serve", "--config", str(tmp_path / "config.yaml")])
    assert raised.value.code == 3


@pytest.mark.parametrize("lifespan_started", [True, False])
def test_serve_names_a_bind_failure_only_after_the_application_started(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    lifespan_started: bool,
) -> None:
    """uvicorn exits 3 for any failed start; only the application's own
    record that it had started makes that a failed bind."""
    cli = importlib.import_module("cairn.runtime.cli")
    state = SimpleNamespace(begin_shutdown=Mock())
    if lifespan_started:
        state.lifespan_started = True
    server = Mock(started=False)
    server.run.side_effect = SystemExit(3)
    monkeypatch.setattr(cli, "load_config", Mock(return_value=make_config(tmp_path)))
    monkeypatch.setattr(
        cli, "build_application", Mock(return_value=SimpleNamespace(state=state))
    )
    monkeypatch.setattr(cli.uvicorn, "Config", Mock())
    monkeypatch.setattr(cli, "_Server", Mock(return_value=server))
    with pytest.raises(SystemExit) as raised:
        cli.main(["serve", "--config", str(tmp_path / "config.yaml")])
    assert raised.value.code == 3
    printed = capsys.readouterr().err
    if lifespan_started:
        assert json.loads(printed) == {"status": "error", "code": "http_bind_failed"}
    else:
        assert printed == ""


def test_serve_prints_the_refusal_when_the_real_uvicorn_server_refuses_the_start(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """uvicorn leaves ``run`` by ``sys.exit(3)`` when the lifespan
    fails, so the refusal was never printed. This runs uvicorn's own server
    (no stand-in), on an ephemeral port, with the lease refused."""
    from cairn.runtime import ownership
    from cairn.runtime.lease import LeaseError

    cli = importlib.import_module("cairn.runtime.cli")
    _stub_collector(monkeypatch)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    config = make_config(tmp_path)
    config.paths.data.mkdir()
    config.store.password_file.write_text("fixture-password\n")
    config.store.password_file.chmod(0o600)
    config = config.model_copy(
        update={"http": config.http.model_copy(update={"port": port})}
    )
    monkeypatch.setattr(cli, "load_config", Mock(return_value=config))

    def refused(self: object) -> None:
        raise LeaseError("already_locked")

    monkeypatch.setattr(ownership.Owner, "acquire", refused)

    with pytest.raises(SystemExit) as raised:
        cli.main(["serve", "--config", str(tmp_path / "config.yaml")])

    assert raised.value.code == 3
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [line for line in lines if "event" not in line] == [
        {"status": "error", "code": "already_locked"}
    ]


@pytest.mark.postgres
def test_real_serve_emits_only_safe_json_without_bind_configuration(
    tmp_path: Path,
) -> None:
    data_path = tmp_path / "data"
    credentials_path = tmp_path / "credentials"
    data_path.mkdir()
    credentials_path.mkdir()
    store = store_for(
        data_path,
        UUID("11111111-1111-4111-8111-111111111111"),
        datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC),
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    sentinel = "uvicorn-config-sentinel"
    config_path = tmp_path / f"{sentinel}.yaml"
    config_path.write_text(
        CONFIG.replace("port: 8000", f"port: {port}")
        .replace("/tmp/cairn-test/data", str(data_path))
        .replace("/tmp/cairn-test/credentials", str(credentials_path))
        + yaml.safe_dump({"store": store.model_dump(mode="json")}),
        encoding="utf-8",
    )
    hand_over(data_path)
    # Entered, so that its pipes are closed however the test ends.
    with subprocess.Popen(
        [
            sys.executable,
            "-m",
            "cairn",
            "serve",
            "--config",
            str(config_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            deadline = time.monotonic() + 8
            while True:
                if process.poll() is not None:
                    pytest.fail(
                        f"serve exited before health check: {process.returncode}"
                    )
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/health/live",
                        timeout=0.25,
                    ) as response:
                        assert response.status == 200
                        break
                except (OSError, urllib.error.URLError):
                    if time.monotonic() >= deadline:
                        pytest.fail("serve did not become live within 8 seconds")
                    time.sleep(0.05)
            process.terminate()
            stdout, stderr = process.communicate(timeout=8)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=2)

    assert process.returncode in {0, -signal.SIGTERM}
    assert stdout == ""
    records = [json.loads(line) for line in stderr.splitlines()]
    events = [record["event"] for record in records]
    assert events[:2] == ["catalogue_verified", "runtime_started"]
    assert "request_completed" in events
    assert events[-1] == "runtime_stopped"
    assert str(port) not in stderr
    assert "127.0.0.1" not in stderr
    assert sentinel not in stderr


@pytest.mark.postgres
def test_serve_prints_a_bind_refusal_when_the_port_is_taken(tmp_path: Path) -> None:
    """The lifespan starts, uvicorn's own bind then fails and it exits 3:
    the runbook's row, printed last, the port not named."""
    config = _serving(tmp_path)
    hand_over(config.paths.data)
    status, printed = _runbook_row("Port not bound")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        config_path = tmp_path / "config.yaml"
        config_path.write_text(
            CONFIG.replace("port: 8000", f"port: {port}")
            .replace("/tmp/cairn-test/data", str(config.paths.data))
            .replace("/tmp/cairn-test/credentials", str(config.paths.credentials))
            + yaml.safe_dump({"store": config.store.model_dump(mode="json")}),
            encoding="utf-8",
        )
        served = subprocess.run(
            [sys.executable, "-m", "cairn", "serve", "--config", str(config_path)],
            capture_output=True,
            text=True,
            timeout=60,
        )
    assert served.returncode == status == 3
    assert served.stdout == ""
    lines = served.stderr.splitlines()
    assert lines[-1] == printed
    events = [json.loads(line)["event"] for line in lines[:-1]]
    assert events == ["catalogue_verified", "runtime_started", "runtime_stopped"]
    assert str(port) not in served.stderr


# --- With a PostgreSQL store (plan slice 4, PR D, Steps 1 and 5) --------------------


def _store_config_file(tmp_path: Path) -> tuple[Path, Path]:
    data = tmp_path / "data"
    data.mkdir()
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        CONFIG.replace("/tmp/cairn-test/data", str(data)) + "store:\n"
        "  host: 127.0.0.1\n"
        "  port: 5432\n"
        "  database: cairn\n"
        "  user: cairn_app\n"
        f"  password_file: {tmp_path / 'absent-password'}\n"
        "  sslmode: disable\n",
        encoding="utf-8",
    )
    return config_path, data


@pytest.mark.parametrize(
    "arguments",
    [
        ["backup", "--output", "OUT"],
        ["restore", "--bundle", "BUNDLE"],
        ["rebuild-index"],
        ["repair-index"],
        ["repair-index", "--dry-run"],
    ],
)
def test_commands_without_postgres_support_refuse_before_touching_anything(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
) -> None:
    """Index commands require semantic search. Backup and restore require
    their role's password file. Refuse before contacting the database."""
    connect = Mock(side_effect=AssertionError("unexpected database connection"))
    monkeypatch.setattr(psycopg.Connection, "connect", connect)
    cli = importlib.import_module("cairn.runtime.cli")
    config_path, data = _store_config_file(tmp_path)
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    output = tmp_path / "output"
    argv = [
        {"OUT": str(output), "BUNDLE": str(bundle)}.get(argument, argument)
        for argument in arguments
    ]
    result = cli.main([*argv, "--config", str(config_path)])
    code, exit_code = {
        "backup": ("invalid_arguments", 2),
        "restore": ("invalid_arguments", 2),
    }.get(arguments[0], ("retrieval_index_disabled", 4))
    assert result == exit_code
    assert json.loads(capsys.readouterr().err) == {"status": "error", "code": code}
    assert list(data.iterdir()) == []
    assert not output.exists()
    assert list(bundle.iterdir()) == []
    connect.assert_not_called()


@pytest.mark.parametrize(
    "store_block", ["", STORE], ids=["without-store", "with-store"]
)
def test_top_level_migrate_is_an_invalid_argument(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store_block: str
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(CONFIG + store_block, encoding="utf-8")

    with pytest.raises(SystemExit) as raised:
        cli.main(["migrate", "--config", str(config_path)])

    assert raised.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == '{"code": "invalid_arguments", "status": "error"}\n'


@pytest.mark.parametrize("password", [None, ""])
@pytest.mark.parametrize(
    "arguments", [["rebuild-index"], ["repair-index"], ["repair-index", "--dry-run"]]
)
def test_staging_refuses_an_unreadable_store_password_with_a_closed_code(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    password: str | None,
) -> None:
    """With ``semantic:``, the index commands reach the store's login: a
    missing or empty password file is a closed refusal, returned by
    ``main()`` with nothing under ``paths.data``, never a traceback."""
    cli = importlib.import_module("cairn.runtime.cli")
    config_path, data = _store_config_file(tmp_path)
    with config_path.open("a", encoding="utf-8") as text:
        text.write("semantic:\n  enabled: true\n")
    if password is not None:
        (tmp_path / "absent-password").write_text(password, encoding="utf-8")
    assert cli.main([*arguments, "--config", str(config_path)]) == 2
    assert json.loads(capsys.readouterr().err) == {
        "status": "error",
        "code": "credentials_unavailable",
        "field": "store.password_file",
    }
    assert list(data.iterdir()) == []


@pytest.mark.parametrize("command", ["verify", "bootstrap", "recover"])
def test_an_unreadable_store_password_is_credentials_unavailable(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    connect = Mock(side_effect=AssertionError("unexpected database connection"))
    monkeypatch.setattr(psycopg.Connection, "connect", connect)
    cli = importlib.import_module("cairn.runtime.cli")
    config_path, data = _store_config_file(tmp_path)
    extra = {
        "verify": [],
        "bootstrap": ["--realm", "cairn", "--label", "operator"],
        "recover": ["--realm", "cairn", "--label", "operator"],
    }[command]
    result = cli.main([command, *extra, "--config", str(config_path)])
    assert result == 2
    assert json.loads(capsys.readouterr().err) == {
        "status": "error",
        "code": "credentials_unavailable",
        "field": "store.password_file",
    }
    assert list(data.iterdir()) == []
    connect.assert_not_called()


# --- Refusals of the store, as the commands show them (PR D review round 1) -------


def _password_file_config(tmp_path: Path) -> Path:
    config_path, _ = _store_config_file(tmp_path)
    (tmp_path / "absent-password").write_text("store-password\n", encoding="utf-8")
    return config_path


_STORE_ARGUMENTS = {
    "verify": ["verify"],
    "bootstrap": ["bootstrap", "--realm", "cairn", "--label", "operator"],
    "recover": ["recover", "--realm", "cairn", "--label", "operator"],
    "serve": ["serve"],
}


@pytest.mark.parametrize("command", sorted(_STORE_ARGUMENTS))
def test_pgservice_refuses_each_store_command_naming_only_the_variable(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    config_path = _password_file_config(tmp_path)
    monkeypatch.setenv("PGSERVICE", "service-name-sentinel")
    arguments = [*_STORE_ARGUMENTS[command], "--config", str(config_path)]
    assert cli.main(arguments) == 2
    error = capsys.readouterr().err
    assert json.loads(error.splitlines()[-1]) == {
        "status": "error",
        "code": "store_environment_override",
        "variable": "PGSERVICE",
    }
    assert "sentinel" not in error


@pytest.mark.parametrize("command", ["verify", "bootstrap", "recover"])
@pytest.mark.parametrize(
    ("detail", "shown"),
    [("store_public_create", True), ("server said: something", False)],
)
def test_an_offline_command_shows_the_stores_closed_refusal_code(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    detail: str,
    shown: bool,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    from cairn.runtime import ownership
    from cairn.runtime.lease import LeaseError

    def refused(self: object) -> None:
        raise LeaseError("data_unavailable", detail=detail)

    monkeypatch.setattr(ownership.Owner, "acquire", refused)
    config_path = _password_file_config(tmp_path)
    arguments = [*_STORE_ARGUMENTS[command], "--config", str(config_path)]
    assert cli.main(arguments) == 3
    expected = {"status": "error", "code": "catalogue_unavailable"}
    if shown:
        expected["detail"] = detail
    printed = capsys.readouterr().err.splitlines()[-1]
    assert json.loads(printed) == expected
    if shown:
        assert printed in _runbook_json()


def test_serve_refuses_a_host_that_resolves_to_nothing_with_exit_3(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal of a build, not a traceback: the start failure logged,
    the closed refusal printed, exit 3."""
    cli = importlib.import_module("cairn.runtime.cli")
    config_path = _password_file_config(tmp_path)
    text = (
        config_path.read_text(encoding="utf-8")
        .replace(
            "  host: 127.0.0.1\n  port: 5432\n", "  host: db.invalid\n  port: 5432\n"
        )
        .replace(
            "  sslmode: disable\n", "  sslmode: verify-full\n  sslrootcert: /r.crt\n"
        )
    )
    config_path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(socket, "getaddrinfo", Mock(return_value=[]))
    monkeypatch.setattr(cli, "_Server", Mock(side_effect=AssertionError))
    assert cli.main(["serve", "--config", str(config_path)]) == 3
    logged, refusal = capsys.readouterr().err.splitlines()
    assert json.loads(logged)["failure_code"] == "data_unavailable"
    assert json.loads(refusal) == {"status": "error", "code": "data_unavailable"}


def test_serve_refuses_an_unreadable_packaged_set_with_exit_3(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    from cairn.catalogue import pg_migration

    def broken() -> object:
        raise pg_migration.PgMigrationError("invalid_manifest", "a detail of it")

    monkeypatch.setattr(pg_migration, "load_pg_migration_set", broken)
    monkeypatch.setattr(cli, "_Server", Mock(side_effect=AssertionError))
    config_path = _password_file_config(tmp_path)
    assert cli.main(["serve", "--config", str(config_path)]) == 3
    logged, refusal = capsys.readouterr().err.splitlines()
    assert json.loads(logged)["failure_code"] == "catalogue_invalid"
    assert json.loads(refusal) == {
        "status": "error",
        "code": "packaged_migrations_invalid",
    }


# --- The refusal classes of serve, as docs/operations/postgres-store.md tables
# them (review round 2): each row's exit status, printed refusal and log line.


class _LifespanServer:
    """uvicorn's server, standing in: runs the application's real lifespan
    start and stop, swallowing a start failure as uvicorn does (it logs it),
    and, for the lost lease, calls the application's request_exit once
    started."""

    exit_hook: list[Any] = []

    def __init__(self, config: Any, begin_shutdown: Any) -> None:
        self.app = config.app
        self.started = False
        self.should_exit = False

    def request_exit(self) -> None:
        self.should_exit = True

    def run(self) -> None:
        import asyncio

        from asgi_lifespan import LifespanManager

        async def go() -> None:
            async with LifespanManager(self.app):
                self.started = True
                for hook in _LifespanServer.exit_hook:
                    hook()

        try:
            asyncio.run(go())
        except Exception:
            pass


def _serving(tmp_path: Path) -> CairnConfig:
    """``make_config`` with a ``store:`` block for a PostgreSQL catalogue of
    the test's (``support.memory_catalogue.store_for``)."""
    from datetime import UTC, datetime

    config = make_config(tmp_path)
    config.paths.data.mkdir()
    return config.model_copy(
        update={
            "store": store_for(
                config.paths.data,
                config.instance_id,
                datetime(2026, 11, 28, tzinfo=UTC),
            )
        }
    )


def _stub_collector(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """``gc.collect``, ``gc.freeze`` and ``gc.unfreeze`` standing in, so that
    a serve run here never freezes this process: the calls, in order."""
    calls: list[str] = []

    def stub(name: str) -> Any:
        return lambda *arguments: calls.append(name)

    for name in ("collect", "freeze", "unfreeze"):
        monkeypatch.setattr(gc, name, stub(name))
    return calls


@pytest.mark.postgres
def test_serve_freezes_the_collector_once_started_and_before_serving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real serve path, its application built by ``_serve`` and its
    real lifespan run: one collection, then the freeze, before the
    stand-in serves (its hook runs where uvicorn would accept the first
    request), and nothing undone when it stops."""
    cli = importlib.import_module("cairn.runtime.cli")
    config = _serving(tmp_path)
    calls = _stub_collector(monkeypatch)
    monkeypatch.setattr(
        cli.uvicorn, "Config", lambda app, **options: SimpleNamespace(app=app)
    )
    monkeypatch.setattr(cli, "_Server", _LifespanServer)
    monkeypatch.setattr(_LifespanServer, "exit_hook", [lambda: calls.append("serving")])
    monkeypatch.setattr(cli, "load_config", Mock(return_value=config))
    assert cli.main(["serve", "--config", str(tmp_path / "config.yaml")]) == 0
    assert calls == ["collect", "freeze", "serving"]


_RUNBOOK = Path(__file__).resolve().parents[2] / "docs/operations/postgres-store.md"


def _runbook_row(label: str) -> tuple[int, str]:
    """The exit status and the printed line the runbook's refusal table
    gives the class ``label``, as written."""
    for line in _RUNBOOK.read_text(encoding="utf-8").splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 5 and cells[0] == label:
            return int(cells[2]), cells[3].strip("`")
    raise AssertionError(f"no runbook row {label}")


def _runbook_json() -> list[str]:
    return re.findall(r"`(\{\"[^`]*\})`", _RUNBOOK.read_text(encoding="utf-8"))


def test_every_json_example_of_the_runbook_is_as_the_cli_prints_it() -> None:
    """Each example parses, says status error, and is the exact text the
    CLI's refusal printer makes of it (sorted keys, its separators)."""
    examples = _runbook_json()
    assert len(examples) >= 14
    for example in examples:
        parsed = json.loads(example)
        assert parsed["status"] == "error", example
        assert json.dumps(parsed, sort_keys=True) == example


# Row: (the runbook's class, the runtime_start_failed fields or None). The
# exit status and the printed line are read from the runbook itself.
_REFUSAL_ROWS: dict[str, tuple[str, dict[str, str] | None]] = {
    "configuration": ("Configuration", None),
    "environment": ("Environment", None),
    "resolution": ("Resolution", {"failure_code": "data_unavailable"}),
    "connection": ("Connection", {"failure_code": "data_unavailable"}),
    "lease_held": ("Lease held", {"failure_code": "already_locked"}),
    "preflight": (
        "Store refusal",
        {"failure_code": "store_invalid", "detail": "store_public_create"},
    ),
    "verification": (
        "Verification finding",
        {"failure_code": "instance_mismatch", "dependency": "catalogue"},
    ),
    "store_lost": (
        "Store lost during start",
        {"failure_code": "data_unavailable", "dependency": "catalogue"},
    ),
    "unreadable_outbox": (
        "Unreadable outbox",
        {"failure_code": "catalogue_invalid", "dependency": "catalogue"},
    ),
    "unexpected": ("Unexpected failure", {"failure_code": "data_unavailable"}),
    "lost_lease": ("Lost lease", None),
}


# The rows refused before any catalogue exists: they build none, so they
# carry no ``postgres`` mark (measured: they never reach the test database).
_BEFORE_A_CATALOGUE = frozenset({"configuration", "environment", "resolution"})


@pytest.mark.parametrize(
    "row",
    [
        pytest.param(
            row, marks=() if row in _BEFORE_A_CATALOGUE else pytest.mark.postgres
        )
        for row in sorted(_REFUSAL_ROWS)
    ],
)
def test_each_refusal_class_of_serve_is_as_the_runbook_tables_it(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    row: str,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    from types import SimpleNamespace

    from cairn.catalogue.errors import CatalogueStorageError
    from cairn.catalogue.store import StoreFenced
    from cairn.catalogue.verification import VerificationError
    from cairn.runtime import composition, ownership
    from cairn.runtime.lease import LeaseError

    label, logged = _REFUSAL_ROWS[row]
    expected_exit, printed = _runbook_row(label)
    collector = _stub_collector(monkeypatch)
    monkeypatch.setattr(
        cli.uvicorn, "Config", lambda app, **options: SimpleNamespace(app=app)
    )
    monkeypatch.setattr(cli, "_Server", _LifespanServer)
    monkeypatch.setattr(_LifespanServer, "exit_hook", [])
    config_path = tmp_path / "config.yaml"
    if row in {"configuration", "environment", "resolution"}:
        config_path = _password_file_config(tmp_path)
        text = config_path.read_text(encoding="utf-8")
        if row == "configuration":
            text = text.replace("user: cairn_app", 'user: "cairn\\tapp"')
        elif row == "environment":
            monkeypatch.setenv("PGSERVICE", "any")
        else:
            text = text.replace(
                "  host: 127.0.0.1\n  port: 5432\n",
                "  host: db.invalid\n  port: 5432\n",
            ).replace(
                "  sslmode: disable\n",
                "  sslmode: verify-full\n  sslrootcert: /r.crt\n",
            )
            monkeypatch.setattr(socket, "getaddrinfo", Mock(return_value=[]))
        config_path.write_text(text, encoding="utf-8")
    else:
        monkeypatch.setattr(cli, "load_config", Mock(return_value=_serving(tmp_path)))
        refusal = {
            "connection": LeaseError("data_unavailable"),
            "lease_held": LeaseError("already_locked"),
            "preflight": LeaseError("data_unavailable", detail="store_public_create"),
        }.get(row)
        if refusal is not None:

            def refused(self: object) -> None:
                assert refusal is not None
                raise refusal

            monkeypatch.setattr(ownership.Owner, "acquire", refused)
        failing = {
            "verification": ("verify_store", VerificationError("instance_mismatch")),
            "unexpected": ("verify_store", RuntimeError("unexpected-text-sentinel")),
            "store_lost": ("_sample_outbox_state", StoreFenced("store_fenced")),
            "unreadable_outbox": (
                "_sample_outbox_state",
                CatalogueStorageError("unreadable"),
            ),
        }.get(row)
        if failing is not None:
            name, raised = failing

            def fail(*arguments: object, **options: object) -> None:
                raise raised

            monkeypatch.setattr(composition, name, fail)
        if row == "lost_lease":
            real_build = cli.build_application

            def build(config: CairnConfig, **options: Any) -> Any:
                _LifespanServer.exit_hook.append(options["request_exit"])
                return real_build(config, **options)

            monkeypatch.setattr(cli, "build_application", build)

    arguments = ["serve", "--config", str(config_path)]
    try:
        status = cli.main(arguments)
    except SystemExit as exited:
        status = exited.code
    assert status == expected_exit
    # Only the lost lease's start completed, so only it froze the collector.
    assert collector == (["collect", "freeze"] if row == "lost_lease" else [])
    err = capsys.readouterr().err
    assert "sentinel" not in err
    raw = err.splitlines()
    assert raw[-1] == printed
    lines = [json.loads(line) for line in raw]
    assert [line for line in lines if "event" not in line] == [json.loads(printed)]
    failures = [line for line in lines if line.get("event") == "runtime_start_failed"]
    if logged is None:
        assert failures == []
    else:
        (failure,) = failures
        assert {key: failure.get(key) for key in logged} == logged
        assert ("detail" in failure) == ("detail" in logged)


@pytest.mark.parametrize("command", ["verify", "bootstrap", "recover"])
@pytest.mark.parametrize("row", ["resolution", "connection", "lease_held"])
def test_the_offline_commands_refusal_rows_are_as_the_runbook_tables_them(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    row: str,
) -> None:
    """verify, bootstrap and recover: a host that resolves to nothing, a
    connection that fails and a lease held elsewhere are each
    catalogue_unavailable, exit 3, with no detail (the preflight's rows,
    with their detail, are pinned above)."""
    cli = importlib.import_module("cairn.runtime.cli")
    from cairn.runtime import ownership
    from cairn.runtime.lease import LeaseError

    config_path = _password_file_config(tmp_path)
    if row == "resolution":
        text = config_path.read_text(encoding="utf-8")
        text = text.replace(
            "  host: 127.0.0.1\n  port: 5432\n", "  host: db.invalid\n  port: 5432\n"
        ).replace(
            "  sslmode: disable\n", "  sslmode: verify-full\n  sslrootcert: /r.crt\n"
        )
        config_path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(socket, "getaddrinfo", Mock(return_value=[]))
    else:
        refusal = LeaseError(
            "already_locked" if row == "lease_held" else "data_unavailable"
        )

        def refused(self: object) -> None:
            raise refusal

        monkeypatch.setattr(ownership.Owner, "acquire", refused)
    arguments = [*_STORE_ARGUMENTS[command], "--config", str(config_path)]
    assert cli.main(arguments) == 3
    printed = capsys.readouterr().err.splitlines()[-1]
    assert printed == '{"code": "catalogue_unavailable", "status": "error"}'
    assert printed in _runbook_json()


def test_verify_losing_ownership_during_the_run_is_exit_3_as_the_runbook_says(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    from cairn.catalogue import verification
    from cairn.catalogue.verification import VerificationError
    from cairn.runtime import ownership

    def lost(*arguments: object, **options: object) -> None:
        # What verify_store raises when the closing ownership sample fails.
        raise VerificationError("catalogue_unavailable")

    monkeypatch.setattr(ownership.Owner, "acquire", lambda self: Mock(store=object()))
    monkeypatch.setattr(ownership.Owner, "release", lambda self: None)
    monkeypatch.setattr(verification, "verify_store", lost)
    config_path = _password_file_config(tmp_path)
    assert cli.main(["verify", "--config", str(config_path)]) == 3
    printed = capsys.readouterr().err.splitlines()[-1]
    assert printed == '{"code": "catalogue_unavailable", "status": "error"}'
    assert printed in _runbook_json()


# --- Every start step with every kind of failure (review round 3) -----------------

_START_STEPS = ("acquire", "bind", "verify", "outbox", "session_managers", "probe")


def _start_failures() -> dict[
    str, tuple[BaseException, dict[str, str], dict[str, str]]
]:
    """Each kind of exception that can leave a start step: the exception,
    what serve prints, and the runtime_start_failed fields (all of them:
    failure_code, and dependency and detail where present)."""
    from cairn.catalogue.errors import CatalogueStorageError
    from cairn.catalogue.store import (
        StoreCommitUnknown,
        StoreContention,
        StoreError,
        StoreFenced,
    )
    from cairn.catalogue.verification import VerificationError
    from cairn.runtime.lease import LeaseError

    lost = {"code": "data_unavailable"}
    lost_log = {"failure_code": "data_unavailable", "dependency": "catalogue"}
    return {
        "LeaseError": (
            LeaseError("data_unavailable", detail="store_public_create"),
            {"code": "data_unavailable", "detail": "store_public_create"},
            {"failure_code": "store_invalid", "detail": "store_public_create"},
        ),
        "VerificationError": (
            VerificationError("instance_mismatch"),
            {"code": "instance_mismatch"},
            {"failure_code": "instance_mismatch", "dependency": "catalogue"},
        ),
        "CatalogueStorageError": (
            CatalogueStorageError("sentinel text"),
            {"code": "catalogue_invalid"},
            {"failure_code": "catalogue_invalid", "dependency": "catalogue"},
        ),
        "StoreError": (StoreError("store_not_open sentinel"), lost, lost_log),
        "StoreFenced": (StoreFenced("sentinel"), lost, lost_log),
        "StoreContention": (StoreContention("sentinel"), lost, lost_log),
        "StoreCommitUnknown": (StoreCommitUnknown("sentinel"), lost, lost_log),
        "unexpected": (
            RuntimeError("sentinel text of an unexpected failure"),
            lost,
            {"failure_code": "data_unavailable"},
        ),
    }


@pytest.mark.parametrize("kind", sorted(_start_failures()))
@pytest.mark.parametrize("step", _START_STEPS)
@pytest.mark.postgres
def test_every_start_step_and_failure_is_one_log_line_and_one_refusal(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    kind: str,
) -> None:
    cli = importlib.import_module("cairn.runtime.cli")
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from cairn.runtime import composition, ownership

    raised, printed, logged = _start_failures()[kind]
    # Made before any step is replaced: migrating takes ownership too.
    config = _serving(tmp_path)

    def fail(*arguments: object, **options: object) -> Any:
        raise raised

    @asynccontextmanager
    async def failing_manager(*arguments: object) -> Any:
        raise raised
        yield

    target: tuple[Any, str, Any] = {
        "acquire": (ownership.Owner, "acquire", fail),
        "bind": (ownership.ServingStore, "bind", fail),
        "verify": (composition, "verify_store", fail),
        "outbox": (composition, "_sample_outbox_state", fail),
        "session_managers": (composition, "running_session_manager", failing_manager),
        "probe": (ownership.Owned, "check", fail),
    }[step]
    monkeypatch.setattr(*target)
    collector = _stub_collector(monkeypatch)
    monkeypatch.setattr(
        cli.uvicorn, "Config", lambda app, **options: SimpleNamespace(app=app)
    )
    monkeypatch.setattr(cli, "_Server", _LifespanServer)
    monkeypatch.setattr(_LifespanServer, "exit_hook", [])
    monkeypatch.setattr(cli, "load_config", Mock(return_value=config))
    with pytest.raises(SystemExit) as exited:
        cli.main(["serve", "--config", str(tmp_path / "config.yaml")])
    assert exited.value.code == 3
    assert collector == []
    err = capsys.readouterr().err
    assert "sentinel" not in err
    lines = [json.loads(line) for line in err.splitlines()]
    assert [line for line in lines if "event" not in line] == [
        {"status": "error", **printed}
    ]
    (failure,) = [line for line in lines if line.get("event") == "runtime_start_failed"]
    shown = {
        key: failure[key]
        for key in ("failure_code", "dependency", "detail")
        if key in failure
    }
    assert shown == logged
    assert [line["event"] for line in lines if "event" in line].count(
        "runtime_started"
    ) == 0
