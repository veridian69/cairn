"""Prepare PostgreSQL credentials without starting or contacting a database.

Under the persistent provision lock, link whole files into place and recover
interrupted publications. Passwords are published individually and each TLS
key and certificate are staged as a unit. Existing files are validated.

For a manual run in the image, the host source directory must be outside
any Git work tree. The command can only check paths visible in the image.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import secrets
import socket
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Final
from uuid import UUID

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from cairn.catalogue.pg_migration import PgMigrationError, Roles, load_pg_migration_set
from cairn.runtime.ownership import password_text

SUPERUSER: Final = "postgres"
LOCK_NAME: Final = ".provision.lock"
MARKER_NAME: Final = "database.json"
RIG_ID_NAME: Final = "rig-id"
LOCK_WAIT_S: Final = 60.0
# PostgreSQL's FirstNormalObjectId, the lowest OID CREATE DATABASE accepts.
FIRST_NORMAL_OID: Final = 16384
DATABASE_NAME: Final = re.compile(r"[a-z][a-z0-9_]{0,62}")
_RESERVED_DATABASES: Final = frozenset({"postgres", "template0", "template1"})
# Docker bind paths cannot contain these characters.
UNSAFE_MOUNT_PATH: Final = re.compile(r'[,"=\x00-\x1f\x7f]')
_STAGED: Final = re.compile(r"\.(?P<name>[A-Za-z0-9_.-]+)\.[0-9a-f]{16}\.tmp")
_DNS_LABEL: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_CERTIFICATE_PEM: Final = re.compile(
    rb"-----BEGIN (CERTIFICATE|X509 CERTIFICATE)-----[ \t]*\r?\n"
    rb"[A-Za-z0-9+/=\t \r\n]+\n-----END \1-----"
)

# Every point at which a multi-step publication can be interrupted, in the
# order a run passes them. ``_kill_point`` is called with each.
KILL_POINTS: Final = (
    "file:staged",
    "file:linked",
    "tls:key_written",
    "tls:written",
    "tls:marked",
    "tls:key_linked",
    "tls:linked",
    "tls:key_name_removed",
    "tls:names_removed",
    "tls:marker_removed",
)
# The same for a reissue of the server certificate, which replaces the pair
# in place (``--reissue-server-certificate``). See ``_settle_reissue``.
REISSUE_KILL_POINTS: Final = (
    "reissue:written",
    "reissue:marked",
    "reissue:key_replaced",
    "reissue:replaced",
)


class ProvisionError(Exception):
    """A closed refusal (exit 4) or unavailability (exit 3): the code alone
    is ever shown."""

    def __init__(
        self, code: str, exit_code: int = 4, *, variables: tuple[str, ...] = ()
    ) -> None:
        self.code = code
        self.exit_code = exit_code
        self.variables = variables
        super().__init__(code)


def run_secret_operation[T](operation: Callable[[], T]) -> T:
    """Raise a fresh error so unwound frames cannot retain password or key data."""
    try:
        return operation()
    except ProvisionError as error:
        failure = ProvisionError(error.code, error.exit_code)
    except OSError:
        failure = ProvisionError("filesystem_error", 3)
    except KeyboardInterrupt:
        failure = ProvisionError("secrets_interrupted", 3)
    except Exception:
        failure = ProvisionError("secrets_error", 3)
    raise failure


def _kill_point(name: str) -> None:
    """Runs at each point of ``KILL_POINTS``. A test seam."""


# --- Files -------------------------------------------------------------------------


def manifest_roles() -> Roles:
    try:
        return load_pg_migration_set().roles
    except PgMigrationError as error:
        failure = PgMigrationError(error.code)
    # The loader's unwound frames can hold the contents of a damaged resource.
    raise failure


def secret_names(roles: Roles) -> tuple[str, ...]:
    return (SUPERUSER, roles.owner, roles.app, roles.backup)


def check_directory(directory: Path) -> None:
    if not directory.is_absolute():
        raise ProvisionError("secrets_directory_not_absolute")
    if UNSAFE_MOUNT_PATH.search(str(directory)):
        raise ProvisionError("secrets_directory_name_unsafe")
    try:
        found = os.lstat(directory)
    except FileNotFoundError:
        raise ProvisionError("secrets_directory_missing") from None
    if not stat.S_ISDIR(found.st_mode):
        raise ProvisionError("secrets_directory_invalid")
    if found.st_uid != os.geteuid():
        raise ProvisionError("secrets_directory_not_owned")
    if stat.S_IMODE(found.st_mode) != 0o700:
        raise ProvisionError("secrets_directory_mode")
    resolved = directory.resolve()
    for candidate in (resolved, *resolved.parents):
        if os.path.lexists(candidate / ".git"):
            raise ProvisionError("secrets_directory_in_git")


@contextmanager
def _open_checked(path: Path) -> Iterator[int]:
    """Open a non-empty, caller-owned regular file at mode 0600 with one link."""
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        )
    except FileNotFoundError:
        raise ProvisionError("secret_file_missing") from None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ProvisionError("secret_file_symlink") from None
        raise ProvisionError("secret_file_invalid") from None
    try:
        found = os.fstat(descriptor)
        if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1:
            raise ProvisionError("secret_file_invalid")
        if found.st_uid != os.geteuid():
            raise ProvisionError("secret_file_not_owned")
        if stat.S_IMODE(found.st_mode) != 0o600:
            raise ProvisionError("secret_file_mode")
        if found.st_size < 2:
            raise ProvisionError("secret_file_invalid")
        yield descriptor
    finally:
        os.close(descriptor)


def check_secret(path: Path) -> None:
    with _open_checked(path):
        pass


def read_checked(path: Path) -> bytes:
    with (
        _open_checked(path) as descriptor,
        os.fdopen(descriptor, "rb", closefd=False) as handle,
    ):
        return handle.read()


def fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_new(path: Path, data: bytes) -> int:
    """``data`` in a new 0600 file at ``path`` (O_EXCL, no symbolic link),
    fsynced; the open descriptor is returned for the caller to close."""
    descriptor = os.open(
        path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    try:
        os.fchmod(descriptor, 0o600)
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view) :]
        os.fsync(descriptor)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def publish_new(directory: Path, name: str, data: bytes) -> None:
    """``data`` at ``directory/name``, which must not exist: staged, linked
    (failing rather than replacing), then the staged name removed. See
    ``recover_staged`` for an interruption at either point."""
    staged = directory / f".{name}.{secrets.token_hex(8)}.tmp"
    os.close(_write_new(staged, data))
    _kill_point("file:staged")
    try:
        os.link(staged, directory / name, follow_symlinks=False)
    except FileExistsError:
        os.unlink(staged)
        raise ProvisionError("secret_file_exists") from None
    _kill_point("file:linked")
    os.unlink(staged)
    fsync_directory(directory)


def _staged_stat(entry: os.DirEntry[str], mode_error: str) -> os.stat_result | None:
    found = entry.stat(follow_symlinks=False)
    mode = stat.S_IMODE(found.st_mode)
    if not stat.S_ISREG(found.st_mode) or found.st_uid != os.geteuid() or mode & ~0o600:
        return None
    # The creation mode can be masked until fchmod, which precedes any write.
    if found.st_size and mode != 0o600:
        raise ProvisionError(mode_error)
    return found


def recover_staged(directory: Path, names: tuple[str, ...]) -> None:
    """Remove temporary files for the caller's known publication targets.

    The caller holds the provision lock. Removing a staged name completes
    publication if the final link was made and discards the staging otherwise.
    """
    staged = []
    with os.scandir(directory) as entries:
        for entry in entries:
            match = _STAGED.fullmatch(entry.name)
            if (
                match
                and match["name"] in names
                and _staged_stat(entry, "secret_file_mode") is not None
            ):
                staged.append(entry.path)
    for path in staged:
        os.unlink(path)
    fsync_directory(directory)


def check_password(path: Path) -> None:
    if run_secret_operation(lambda: password_text(read_checked(path)) is None):
        raise ProvisionError("secret_file_invalid")


def prepare_secrets(directory: Path, roles: Roles) -> tuple[list[str], list[str]]:
    created: list[str] = []
    existing: list[str] = []
    for name in secret_names(roles):
        path = directory / name
        if os.path.lexists(path):
            check_password(path)
            existing.append(name)
            continue
        _publish_password(directory, name)
        check_password(path)
        created.append(name)
    return created, existing


def _publish_password(directory: Path, name: str) -> None:
    run_secret_operation(
        lambda: publish_new(
            directory, name, f"{secrets.token_urlsafe(32)}\n".encode("ascii")
        )
    )


# --- The TLS bundle ----------------------------------------------------------------

CA_KEY: Final = "ca.key"
CA_CERT: Final = "ca.crt"
SERVER_KEY: Final = "server.key"
SERVER_CERT: Final = "server.crt"
CA_FILES: Final = (CA_KEY, CA_CERT)
LEAF_FILES: Final = (SERVER_KEY, SERVER_CERT)
TLS_FILES: Final = CA_FILES + LEAF_FILES
CA_DAYS: Final = 825
LEAF_DAYS: Final = 397
# A leaf ends at least this long before its CA, and is not made from a CA
# with less than MIN_LEAF_DAYS left.
LEAF_MARGIN: Final = timedelta(days=1)
MIN_LEAF_DAYS: Final = 30
# The lead time of the expiry warning. The server certificate is
# expiring when it has less than this left; the CA when it has less than
# this left before MIN_LEAF_DAYS, after which no certificate can be issued
# from it (so 90 days before the CA's own end). Sixty days spans two monthly
# maintenance windows, and is about a sixth of the leaf's lifetime.
EXPIRY_WARNING: Final = timedelta(days=60)
DEFAULT_TLS_NAMES: Final = ("postgres", "127.0.0.1")
_COMPLETE: Final = ".complete"
_CA_STAGING: Final = ".tls-ca.staging"
_LEAF_STAGING: Final = ".tls-leaf.staging"
_REISSUE_STAGING: Final = ".tls-leaf.reissue"
_BACKDATE: Final = timedelta(minutes=5)


def _tls_names(names: tuple[str, ...]) -> tuple[x509.GeneralName, ...]:
    result: list[x509.GeneralName] = []
    for name in names:
        if "%" in name:
            raise ProvisionError("invalid_arguments", 2)
        try:
            address = ip_address(name)
        except ValueError:
            dns = name.lower()
            if (
                not name.isascii()
                or len(dns) > 253
                or not all(_DNS_LABEL.fullmatch(label) for label in dns.split("."))
            ):
                raise ProvisionError("invalid_arguments", 2) from None
            # The system resolver also recognises older IPv4 spellings.
            try:
                socket.inet_aton(dns)
            except OSError:
                pass
            else:
                raise ProvisionError("invalid_arguments", 2)
            result.append(x509.DNSName(dns))
        else:
            result.append(x509.IPAddress(address))
    if not result or len(set(result)) != len(result):
        raise ProvisionError("invalid_arguments", 2)
    return tuple(result)


def _key_usage(*, cert_sign: bool) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=not cert_sign,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=cert_sign,
        crl_sign=False,
        encipher_only=False,
        decipher_only=False,
    )


def _private_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _new_ca(now: datetime) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Cairn PostgreSQL CA")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _BACKDATE)
        .not_valid_after(now + timedelta(days=CA_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(_key_usage(cert_sign=True), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    return key, certificate


def leaf_expiry(ca: x509.Certificate, now: datetime) -> datetime:
    """``LEAF_DAYS`` from now, capped strictly before the CA's expiry;
    ``tls_ca_expiring`` when the CA has less than ``MIN_LEAF_DAYS`` left."""
    if ca.not_valid_after_utc - now < timedelta(days=MIN_LEAF_DAYS):
        raise ProvisionError("tls_ca_expiring")
    return min(now + timedelta(days=LEAF_DAYS), ca.not_valid_after_utc - LEAF_MARGIN)


def ca_expiring(ca: x509.Certificate, now: datetime) -> bool:
    """Less than ``EXPIRY_WARNING`` left before the CA can issue no more
    server certificates (``MIN_LEAF_DAYS`` before its end), or past it."""
    remaining = ca.not_valid_after_utc - now
    return remaining < EXPIRY_WARNING + timedelta(days=MIN_LEAF_DAYS)


def leaf_expiring(leaf: x509.Certificate, now: datetime) -> bool:
    """Less than ``EXPIRY_WARNING`` left, or expired."""
    return leaf.not_valid_after_utc - now < EXPIRY_WARNING


def leaf_due(ca: x509.Certificate, leaf: x509.Certificate, now: datetime) -> bool:
    """Whether a reissue would renew ``leaf``: it is expiring and does not
    already end where any leaf of ``ca`` must (``LEAF_MARGIN`` before it).
    A leaf at that cap is renewed only by a new CA, which ``ca_expiring``
    reports by then."""
    return (
        leaf_expiring(leaf, now)
        and leaf.not_valid_after_utc < ca.not_valid_after_utc - LEAF_MARGIN
    )


def _new_leaf(
    ca_key: ec.EllipticCurvePrivateKey,
    ca: x509.Certificate,
    now: datetime,
    names: tuple[x509.GeneralName, ...],
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = ec.generate_private_key(ec.SECP256R1())
    common_name = str(names[0].value)
    if len(common_name) > 64:
        common_name = "Cairn PostgreSQL"
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _BACKDATE)
        .not_valid_after(leaf_expiry(ca, now))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_key_usage(cert_sign=False), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    return key, certificate


def _load_key(path: Path) -> ec.EllipticCurvePrivateKey:
    try:
        key = serialization.load_pem_private_key(read_checked(path), password=None)
    except (ValueError, TypeError):
        raise ProvisionError("tls_key_invalid") from None
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(
        key.curve, ec.SECP256R1
    ):
        raise ProvisionError("tls_key_invalid")
    return key


def _load_certificate(path: Path) -> x509.Certificate:
    pem = read_checked(path).strip()
    if not _CERTIFICATE_PEM.fullmatch(pem):
        raise ProvisionError("tls_certificate_invalid")
    try:
        return x509.load_pem_x509_certificate(pem)
    except ValueError:
        raise ProvisionError("tls_certificate_invalid") from None


def _extension(certificate: x509.Certificate, kind: type[Any]) -> Any:
    try:
        return certificate.extensions.get_extension_for_class(kind)
    except x509.ExtensionNotFound:
        return None


def _same_public_key(
    key: ec.EllipticCurvePrivateKey, certificate: x509.Certificate
) -> bool:
    encoding = serialization.Encoding.DER
    form = serialization.PublicFormat.SubjectPublicKeyInfo
    return key.public_key().public_bytes(encoding, form) == (
        certificate.public_key().public_bytes(encoding, form)
    )


def _within(certificate: x509.Certificate, moment: datetime) -> None:
    if not (
        certificate.not_valid_before_utc <= moment < certificate.not_valid_after_utc
    ):
        raise ProvisionError("tls_certificate_expired")


def check_ca(
    ca_key: ec.EllipticCurvePrivateKey, ca: x509.Certificate, moment: datetime
) -> None:
    """Self-issued and self-signed, CA:TRUE pathlen 0 (critical), keyCertSign
    only (critical), its key matching, within validity."""
    try:
        ca.verify_directly_issued_by(ca)
    except (ValueError, TypeError, InvalidSignature):
        raise ProvisionError("tls_ca_invalid") from None
    constraints = _extension(ca, x509.BasicConstraints)
    usage = _extension(ca, x509.KeyUsage)
    if (
        constraints is None
        or not constraints.critical
        or constraints.value != x509.BasicConstraints(ca=True, path_length=0)
        or usage is None
        or not usage.critical
        or usage.value != _key_usage(cert_sign=True)
        or not _same_public_key(ca_key, ca)
    ):
        raise ProvisionError("tls_ca_invalid")
    _within(ca, moment)
    if (
        ca.not_valid_after_utc - ca.not_valid_before_utc
        > timedelta(days=CA_DAYS) + _BACKDATE
    ):
        raise ProvisionError("tls_ca_invalid")


def check_leaf(
    ca: x509.Certificate,
    leaf_key: ec.EllipticCurvePrivateKey,
    leaf: x509.Certificate,
    moment: datetime,
    expected_names: tuple[x509.GeneralName, ...],
) -> None:
    """Issued and signed by ``ca``, CA:FALSE, digitalSignature only,
    serverAuth only, exact SANs, its own key, within validity and the
    issuance lifetime, ending at least one day before the CA."""
    try:
        leaf.verify_directly_issued_by(ca)
    except (ValueError, TypeError, InvalidSignature):
        raise ProvisionError("tls_leaf_not_issued_by_ca") from None
    constraints = _extension(leaf, x509.BasicConstraints)
    usage = _extension(leaf, x509.KeyUsage)
    purposes = _extension(leaf, x509.ExtendedKeyUsage)
    names = _extension(leaf, x509.SubjectAlternativeName)
    if (
        constraints is None
        or constraints.value != x509.BasicConstraints(ca=False, path_length=None)
        or usage is None
        or usage.value != _key_usage(cert_sign=False)
        or purposes is None
        or list(purposes.value) != [ExtendedKeyUsageOID.SERVER_AUTH]
        or names is None
        or set(names.value) != set(expected_names)
        or len(names.value) != len(expected_names)
    ):
        raise ProvisionError("tls_leaf_invalid")
    if not _same_public_key(leaf_key, leaf):
        raise ProvisionError("tls_key_mismatch")
    if _same_public_key(leaf_key, ca):
        raise ProvisionError("tls_leaf_invalid")
    if all(isinstance(name, x509.IPAddress) for name in expected_names):
        # With no DNS SAN, libpq can fall back to the common name.
        for common_name in leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME):
            try:
                address = x509.IPAddress(ip_address(common_name.value))
            except ValueError:
                raise ProvisionError("tls_leaf_invalid") from None
            if address not in expected_names:
                raise ProvisionError("tls_leaf_invalid")
    _within(leaf, moment)
    if leaf.not_valid_after_utc > ca.not_valid_after_utc - LEAF_MARGIN:
        raise ProvisionError("tls_leaf_outlives_ca")
    if (
        leaf.not_valid_after_utc - leaf.not_valid_before_utc
        > timedelta(days=LEAF_DAYS) + _BACKDATE
    ):
        raise ProvisionError("tls_leaf_invalid")


def validate_tls(
    directory: Path,
    now: datetime | None = None,
    *,
    tls_names: tuple[str, ...] = DEFAULT_TLS_NAMES,
) -> None:
    """The bundle on disk, on every run: each file private
    (``read_checked``), the CA (``check_ca``) and the leaf (``check_leaf``).
    Each failure is a closed code."""
    names = _tls_names(tls_names)
    run_secret_operation(
        lambda: _validate_tls(directory, now or datetime.now(UTC), names)
    )


def _validate_tls(
    directory: Path, moment: datetime, names: tuple[x509.GeneralName, ...]
) -> None:
    ca_key = _load_key(directory / CA_KEY)
    ca = _load_certificate(directory / CA_CERT)
    leaf_key = _load_key(directory / SERVER_KEY)
    leaf = _load_certificate(directory / SERVER_CERT)
    check_ca(ca_key, ca, moment)
    check_leaf(ca, leaf_key, leaf, moment, names)


def _shown_time(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _expiry(certificate: x509.Certificate, moment: datetime) -> dict[str, object]:
    end = certificate.not_valid_after_utc
    return {"not_after": _shown_time(end), "days_left": (end - moment).days}


def tls_expiry(directory: Path, now: datetime | None = None) -> dict[str, object]:
    """When the CA and the server certificate end, and whether either is
    expiring (``ca_expiring``, ``leaf_expiring``), as ``cairn store
    tls-expiry`` reports them. Only the two certificates are read, never a
    key, and nothing is written, so no lock is taken. ``reissue`` says
    whether ``--reissue-server-certificate`` would replace the leaf now."""
    check_directory(directory)
    moment = now or datetime.now(UTC)
    return run_secret_operation(lambda: _tls_expiry(directory, moment))


def _tls_expiry(directory: Path, moment: datetime) -> dict[str, object]:
    ca = _load_certificate(directory / CA_CERT)
    leaf = _load_certificate(directory / SERVER_CERT)
    try:
        leaf.verify_directly_issued_by(ca)
    except (ValueError, TypeError, InvalidSignature):
        raise ProvisionError("tls_leaf_not_issued_by_ca") from None
    ca_report = {**_expiry(ca, moment), "expiring": ca_expiring(ca, moment)}
    leaf_report = {
        **_expiry(leaf, moment),
        "expiring": leaf_expiring(leaf, moment),
        "reissue": leaf_due(ca, leaf, moment),
    }
    expiring = bool(ca_report["expiring"] or leaf_report["expiring"])
    return {
        "status": "expiring" if expiring else "ok",
        "operation": "tls-expiry",
        "warning_days": EXPIRY_WARNING.days,
        "certificates": {CA_CERT: ca_report, SERVER_CERT: leaf_report},
    }


def _staging_directory(path: Path) -> None:
    found = os.lstat(path)
    if (
        not stat.S_ISDIR(found.st_mode)
        or found.st_uid != os.geteuid()
        or stat.S_IMODE(found.st_mode) != 0o700
    ):
        raise ProvisionError("tls_bundle_inconsistent")


def _settle(directory: Path, staging_name: str, names: tuple[str, ...]) -> None:
    """Recovery of one TLS unit's publication; finish complete staging and discard incomplete staging."""
    staging = directory / staging_name
    if not os.path.lexists(staging):
        return
    _staging_directory(staging)
    with os.scandir(staging) as entries:
        staged_names = set()
        for entry in entries:
            if entry.name not in (*names, _COMPLETE):
                raise ProvisionError("tls_bundle_inconsistent")
            found = _staged_stat(entry, "tls_bundle_inconsistent")
            if found is None or (entry.name == _COMPLETE and found.st_size):
                raise ProvisionError("tls_bundle_inconsistent")
            staged_names.add(entry.name)
    finals = [os.path.lexists(directory / name) for name in names]
    if _COMPLETE in staged_names:
        for name in names:
            final, staged = directory / name, staging / name
            if os.path.lexists(staged) and os.path.lexists(final):
                if not os.path.samestat(os.lstat(final), os.lstat(staged)):
                    raise ProvisionError("tls_bundle_inconsistent")
            elif os.path.lexists(staged):
                os.link(staged, final, follow_symlinks=False)
            elif not os.path.lexists(final):
                raise ProvisionError("tls_bundle_inconsistent")
        fsync_directory(directory)
        # The staged names first and the marker last, so an interruption
        # here leaves a complete staging directory to finish next time.
        for name in names:
            if os.path.lexists(staging / name):
                os.unlink(staging / name)
        os.unlink(staging / _COMPLETE)
    elif not staged_names and all(finals):
        # Interrupted after the marker was removed: published, and the
        # bundle's validation after this decides whether it is sound.
        pass
    else:
        if any(finals):
            raise ProvisionError("tls_bundle_inconsistent")
        for name in staged_names:
            os.unlink(staging / name)
    os.rmdir(staging)
    fsync_directory(directory)


def _generate(directory: Path, staging_name: str, files: dict[str, bytes]) -> None:
    key, certificate = files
    staging = directory / staging_name
    os.mkdir(staging, 0o700)
    os.chmod(staging, 0o700)
    os.close(_write_new(staging / key, files[key]))
    _kill_point("tls:key_written")
    os.close(_write_new(staging / certificate, files[certificate]))
    _kill_point("tls:written")
    os.close(_write_new(staging / _COMPLETE, b""))
    fsync_directory(staging)
    _kill_point("tls:marked")
    os.link(staging / key, directory / key, follow_symlinks=False)
    _kill_point("tls:key_linked")
    os.link(staging / certificate, directory / certificate, follow_symlinks=False)
    fsync_directory(directory)
    _kill_point("tls:linked")
    os.unlink(staging / key)
    _kill_point("tls:key_name_removed")
    os.unlink(staging / certificate)
    _kill_point("tls:names_removed")
    os.unlink(staging / _COMPLETE)
    _kill_point("tls:marker_removed")
    os.rmdir(staging)
    fsync_directory(directory)


def _settle_reissue(directory: Path) -> None:
    """Recovery of an interrupted reissue. With its marker, the staged pair
    is whole and replaces whatever of the old pair is left; without it, the
    old pair is untouched and the staging is discarded."""
    staging = directory / _REISSUE_STAGING
    if not os.path.lexists(staging):
        return
    _staging_directory(staging)
    staged: set[str] = set()
    with os.scandir(staging) as entries:
        for entry in entries:
            if entry.name not in (*LEAF_FILES, _COMPLETE):
                raise ProvisionError("tls_bundle_inconsistent")
            found = _staged_stat(entry, "tls_bundle_inconsistent")
            if found is None or (entry.name == _COMPLETE and found.st_size):
                raise ProvisionError("tls_bundle_inconsistent")
            staged.add(entry.name)
    if _COMPLETE in staged:
        for name in LEAF_FILES:
            if name in staged:
                os.replace(staging / name, directory / name)
        fsync_directory(directory)
        os.unlink(staging / _COMPLETE)
    else:
        for name in staged:
            os.unlink(staging / name)
    os.rmdir(staging)
    fsync_directory(directory)


def _replace_leaf(directory: Path, files: dict[str, bytes]) -> None:
    """The server's key and certificate, replaced in place: staged whole and
    marked complete, then each renamed over its old file. Between the two
    renames the pair does not match; ``_settle_reissue`` finishes it."""
    staging = directory / _REISSUE_STAGING
    os.mkdir(staging, 0o700)
    os.chmod(staging, 0o700)
    for name in LEAF_FILES:
        os.close(_write_new(staging / name, files[name]))
    _kill_point("reissue:written")
    os.close(_write_new(staging / _COMPLETE, b""))
    fsync_directory(staging)
    _kill_point("reissue:marked")
    os.replace(staging / SERVER_KEY, directory / SERVER_KEY)
    _kill_point("reissue:key_replaced")
    os.replace(staging / SERVER_CERT, directory / SERVER_CERT)
    fsync_directory(directory)
    _kill_point("reissue:replaced")
    os.unlink(staging / _COMPLETE)
    os.rmdir(staging)
    fsync_directory(directory)


def _reissue_leaf(
    directory: Path, moment: datetime, names: tuple[x509.GeneralName, ...]
) -> bool:
    """A new server key and certificate from the CA on disk, when the leaf is
    due (``leaf_due``); ``ca.key`` and ``ca.crt`` are only read. The CA must
    pass ``check_ca`` now, so an expired CA or one whose key does not match is
    refused, and the old leaf must pass ``check_leaf`` in all but its
    validity: issued by this CA, for exactly ``names``, with its own key."""
    ca_key = _load_key(directory / CA_KEY)
    ca = _load_certificate(directory / CA_CERT)
    check_ca(ca_key, ca, moment)
    old_key = _load_key(directory / SERVER_KEY)
    old = _load_certificate(directory / SERVER_CERT)
    # As at its own start, so that only its expiry is left unchecked.
    check_leaf(ca, old_key, old, old.not_valid_before_utc, names)
    del old_key
    if not leaf_due(ca, old, moment):
        del ca_key
        return False
    leaf_key, leaf = _new_leaf(ca_key, ca, moment, names)
    del ca_key
    check_leaf(ca, leaf_key, leaf, moment, names)
    _replace_leaf(
        directory, {SERVER_KEY: _private_pem(leaf_key), SERVER_CERT: _pem(leaf)}
    )
    del leaf_key
    return True


def _unit_state(directory: Path, names: tuple[str, ...]) -> str:
    present = [os.path.lexists(directory / name) for name in names]
    if all(present):
        return "present"
    if any(present):
        raise ProvisionError("tls_bundle_inconsistent")
    return "absent"


def _pem(certificate: x509.Certificate) -> bytes:
    return certificate.public_bytes(serialization.Encoding.PEM)


def prepare_tls(
    directory: Path,
    now: datetime | None = None,
    *,
    tls_names: tuple[str, ...] = DEFAULT_TLS_NAMES,
    reissue: bool = False,
) -> list[str]:
    """The CA, then the leaf: each unit made whole if wholly absent, checked
    in memory BEFORE it is published, never rewritten if present. A leaf
    without its CA, or half a unit, is ``tls_bundle_inconsistent``. With
    ``reissue``, a present leaf that is due is then replaced
    (``_reissue_leaf``). The bundle on disk is then validated. The files
    made or replaced are returned."""
    created, reissued = _prepare_tls_checked(
        directory, now or datetime.now(UTC), _tls_names(tls_names), reissue=reissue
    )
    return created + reissued


def _prepare_tls_checked(
    directory: Path,
    moment: datetime,
    names: tuple[x509.GeneralName, ...],
    *,
    reissue: bool = False,
) -> tuple[list[str], list[str]]:
    return run_secret_operation(
        lambda: _prepare_tls(directory, moment, names, reissue=reissue)
    )


def _prepare_tls(
    directory: Path,
    moment: datetime,
    names: tuple[x509.GeneralName, ...],
    *,
    reissue: bool = False,
) -> tuple[list[str], list[str]]:
    created: list[str] = []
    reissued: list[str] = []
    _settle(directory, _CA_STAGING, CA_FILES)
    _settle(directory, _LEAF_STAGING, LEAF_FILES)
    _settle_reissue(directory)
    if _unit_state(directory, CA_FILES) == "absent":
        if _unit_state(directory, LEAF_FILES) != "absent":
            raise ProvisionError("tls_bundle_inconsistent")
        ca_key, ca = _new_ca(moment)
        check_ca(ca_key, ca, moment)
        _generate(
            directory, _CA_STAGING, {CA_KEY: _private_pem(ca_key), CA_CERT: _pem(ca)}
        )
        del ca_key
        created += CA_FILES
    if _unit_state(directory, LEAF_FILES) == "absent":
        ca_key = _load_key(directory / CA_KEY)
        ca = _load_certificate(directory / CA_CERT)
        check_ca(ca_key, ca, moment)
        leaf_key, leaf = _new_leaf(ca_key, ca, moment, names)
        del ca_key
        check_leaf(ca, leaf_key, leaf, moment, names)
        _generate(
            directory,
            _LEAF_STAGING,
            {SERVER_KEY: _private_pem(leaf_key), SERVER_CERT: _pem(leaf)},
        )
        del leaf_key
        created += LEAF_FILES
    elif reissue and _reissue_leaf(directory, moment, names):
        reissued += LEAF_FILES
    _validate_tls(directory, moment, names)
    return created, reissued


# --- The lock ----------------------------------------------------------------------


@contextmanager
def provision_lock(directory: Path) -> Iterator[None]:
    """One persistent lock file, created once and never unlinked, held with
    an exclusive ``flock`` for the life of a subcommand. The kernel releases
    it when its holder exits, however it exits, so there is nothing stale to
    recover. A contender waits up to ``LOCK_WAIT_S`` and then refuses with
    ``provisioner_running``."""
    path = directory / LOCK_NAME
    try:
        descriptor = os.open(
            path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
        )
    except OSError:
        raise ProvisionError("lock_file_invalid") from None
    try:
        found = os.fstat(descriptor)
        if (
            not stat.S_ISREG(found.st_mode)
            or found.st_uid != os.geteuid()
            or found.st_nlink != 1
            or stat.S_IMODE(found.st_mode) & 0o077
        ):
            raise ProvisionError("lock_file_invalid")
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ProvisionError("provisioner_running") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(descriptor)


def valid_database_name(name: str) -> bool:
    return DATABASE_NAME.fullmatch(name) is not None and name not in _RESERVED_DATABASES


def new_database_oid() -> int:
    return FIRST_NORMAL_OID + secrets.randbelow(2**32 - FIRST_NORMAL_OID)


def parse_database_marker(
    raw: bytes, database: str, instance_id: UUID
) -> dict[str, Any]:
    try:
        marker = json.loads(raw)
    except ValueError:
        raise ProvisionError("marker_invalid") from None
    fields = {"database", "instance_id", "oid"}
    if (
        not isinstance(marker, dict)
        or set(marker) not in (fields, fields | {"system_identifier"})
        or type(marker["oid"]) is not int
        or not FIRST_NORMAL_OID <= marker["oid"] < 2**32
    ):
        raise ProvisionError("marker_invalid")
    if "system_identifier" in marker and (
        type(marker["system_identifier"]) is not str
        or re.fullmatch(r"[0-9]{1,20}", marker["system_identifier"]) is None
    ):
        raise ProvisionError("marker_invalid")
    if marker["database"] != database:
        raise ProvisionError("database_mismatch")
    if marker["instance_id"] != str(instance_id):
        raise ProvisionError("instance_mismatch")
    return marker


def _publish_database_marker(directory: Path, database: str, instance_id: UUID) -> None:
    """Publish ownership proof for a server that does not yet exist."""
    marker = {
        "database": database,
        "instance_id": str(instance_id),
        "oid": new_database_oid(),
    }
    publish_new(
        directory, MARKER_NAME, json.dumps(marker, sort_keys=True).encode("ascii")
    )


def prepare_store_secrets(
    directory: Path,
    *,
    tls_names: tuple[str, ...] = DEFAULT_TLS_NAMES,
    database: str | None = None,
    instance_id: UUID | None = None,
    reissue: bool = False,
) -> dict[str, object]:
    """Prepare credentials and optionally pre-stage an owned database marker.
    With ``reissue``, also replace a server certificate that is due, from
    the existing CA; the result then lists what was replaced as
    ``reissued``."""
    if (database is None) != (instance_id is None) or (
        database is not None and not valid_database_name(database)
    ):
        raise ProvisionError("invalid_arguments", 2)
    names = _tls_names(tls_names)
    check_directory(directory)
    with provision_lock(directory):
        check_directory(directory)
        rig = os.path.lexists(directory / RIG_ID_NAME)
        if rig and database is not None:
            raise ProvisionError("marker_invalid")
        roles = manifest_roles()
        targets = secret_names(roles)
        if not rig:
            targets += (MARKER_NAME,)
        recover_staged(directory, targets)
        marker = directory / MARKER_NAME
        marker_exists = os.path.lexists(marker)
        existing: list[str] = []
        if database is not None and instance_id is not None and marker_exists:
            # A misfiled key or password could otherwise survive in the
            # JSON decoder's error or in the marker validation frame.
            run_secret_operation(
                lambda: parse_database_marker(
                    read_checked(marker), database, instance_id
                )
            )
            existing.append(MARKER_NAME)
        passwords, kept = prepare_secrets(directory, roles)
        tls, reissued = _prepare_tls_checked(
            directory, datetime.now(UTC), names, reissue=reissue
        )
        created = passwords + tls
        if database is not None and instance_id is not None and not marker_exists:
            run_secret_operation(
                lambda: _publish_database_marker(directory, database, instance_id)
            )
            created.append(MARKER_NAME)
        result: dict[str, object] = {
            "status": "ok",
            "operation": "secrets",
            "created": created,
            "existing": existing
            + kept
            + [name for name in TLS_FILES if name not in tls + reissued],
        }
        if reissue:
            result["reissued"] = reissued
        return result
