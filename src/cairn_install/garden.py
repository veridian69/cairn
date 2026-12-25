"""Optional Garden configuration, capture-once enrolment and TLS checks.

Only public administration APIs are used. State holds references and receipts;
private keys and credentials remain in owned protected files.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import stat
import sys
import time
import tomllib
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, urlsplit
from uuid import UUID, uuid4

from cairn_install.core import TOKEN, Context, InstallError, read_owned
from cairn_install.output import emit, paint
from cairn_install.verification import request as _request
from cairn_install.verification import validate_instance

FIELDS = {
    "endpoint",
    "port",
    "tls_cert_file",
    "tls_key_file",
    "tls_ca_file",
    "scope",
    "classification",
    "participants",
    "expires_at",
    "image",
    "listen_address",
    "stream",
}
NETWORK_OPTION_REMOVED = "garden_network_option_removed"
RESTRICT_ACCESS = (
    'See "Restrict access to Garden" in docs/operations/managed-garden.md.'
)
_RETIRED_NETWORK_OPTIONS = {
    "kubernetes_service_type": "Docker never enforced it.",
    "allowed_cidrs": f"Docker never enforced it. No restriction was applied. {RESTRICT_ACCESS}",
}
# garden-NAME must be a label Cairn accepts, which has at most 63 characters.
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,54}[a-z0-9])?")
KIND = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~:/@+%-]{0,254}")
# Units h, m and s only; fractions are deliberately refused, which is narrower
# than Go's time.ParseDuration.
GO_DURATION = re.compile(r"(?:(?P<h>[0-9]+)h)?(?:(?P<m>[0-9]+)m)?(?:(?P<s>[0-9]+)s)?")
MAX_INT64 = 2**63 - 1
ADD_RETENTION: dict[str, Any] = {"max_age": "168h", "max_bytes": 1073741824}
# What install gives Garden when its options name no stream: no limits.
INSTALL_RETENTION: dict[str, Any] = {"max_age": "0", "max_bytes": 0}
# NATS refuses a stream whose messages expire before its duplicate window, five
# minutes in Garden (garden/internal/transport/stream.go), has passed.
MIN_MAX_AGE_SECONDS = 300
REVOKE_REASON = "garden_remove"
FINGERPRINT_EXCLUDED = frozenset(
    {".cache", "__pycache__", ".codex", ".superpowers", ".worktrees"}
)
MAX_RESPONSE = 128 * 1024
READY_SECONDS = 120
# Named by both refusals of a Garden still bound to /memory/v1/diagnose.
CUTOVER = (
    "see 'Move Garden to the memory v2 surface' in docs/operations/managed-garden.md"
)


class _Unavailable(InstallError):
    """Garden answered, but its Cairn authority or store is still starting."""


def require_listener_available(
    port: int, *, wildcard: bool, address: str | None = None
) -> None:
    """Fail before enrolment if Garden cannot claim its documented host port."""
    if address is None:
        host = "0.0.0.0" if wildcard else "127.0.0.1"
        family = socket.AF_INET
    else:
        host = address
        family = (
            socket.AF_INET6
            if ipaddress.ip_address(address).version == 6
            else socket.AF_INET
        )
    try:
        with socket.socket(family, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((host, port))
    except OSError as error:
        raise InstallError(
            f"Garden listener port {port} is unavailable: {error}"
        ) from error


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _document(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw, object_pairs_hook=_pairs)
        if not isinstance(value, dict):
            raise ValueError("object required")
        return value
    except (ValueError, UnicodeError) as error:
        raise InstallError("Garden returned invalid or ambiguous JSON") from error


def _timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("UTC timestamp ending in Z required")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _uuid(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("UUID string required")
    parsed = UUID(value)
    if str(parsed) != value or parsed.version != 4:
        raise ValueError("canonical UUIDv4 required")
    return value


def garden_realm(ctx: Context) -> str:
    """Managed Garden binds the installation's own local realm."""
    return "local"


def request(
    ctx: Context,
    endpoint: str,
    token: str = "",
    *,
    data: bytes | None = None,
    key: str = "",
) -> dict[str, Any]:
    return _request(ctx, endpoint, token, data=data, key=key)


def split_endpoint(value: object) -> SplitResult:
    """The parts of a public endpoint, or ValueError.

    The one rule for what an endpoint looks like: load_options applies it to
    new options and records the text unchanged, and reading a record applies
    it again. A stricter rule here would refuse existing installations.
    """
    if not isinstance(value, str):
        raise ValueError("endpoint must be a string")
    endpoint = urlsplit(value)
    if (
        endpoint.scheme != "https"
        or not endpoint.hostname
        or endpoint.username is not None
        or endpoint.password is not None
        or endpoint.path != "/mcp"
        or endpoint.query
        or endpoint.fragment
        or endpoint.netloc.endswith(":")
        or "%" in endpoint.netloc
    ):
        raise ValueError("HTTPS public endpoint must end in /mcp")
    if endpoint.port is not None and endpoint.port < 1:
        raise ValueError("invalid public endpoint port")
    return endpoint


def load_options(
    path: Path | str, mode: str, *, retained: object = None
) -> dict[str, Any]:
    """Validate strict input and snapshot paths and PEM digests."""
    if mode != "docker":
        raise InstallError("Managed Garden requires docker mode")
    value = _document(read_owned(Path(path).absolute(), 128 * 1024))
    try:
        if set(value) - FIELDS - _RETIRED_NETWORK_OPTIONS.keys():
            raise ValueError("unknown option")
        port = value.setdefault("port", 8443)
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("Garden listener port must be between 1024 and 65535")
        host = split_endpoint(value["endpoint"]).hostname or ""
        if host.lower() == "localhost" or host.lower().endswith(".localhost"):
            raise ValueError("public endpoint must not be loopback")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            # Resolver-specific IPv4 shorthand (integer, octal, hex or fewer
            # octets) must not masquerade as DNS and bypass the address checks.
            if all(
                re.fullmatch(r"(?:[0-9]+|0[xX][0-9A-Fa-f]+)", part)
                for part in host.rstrip(".").split(".")
            ):
                raise ValueError(
                    "public endpoint requires a canonical IP address"
                ) from None
            if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host):
                raise ValueError("invalid endpoint hostname") from None
        else:
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                address = address.ipv4_mapped
            if address.is_loopback or address.is_unspecified or address.is_link_local:
                raise ValueError("public endpoint must be externally reachable")
        scope = value["scope"]
        if (
            not isinstance(scope, dict)
            or set(scope) != {"realm", "segments"}
            or scope["realm"] != "local"
            or not isinstance(scope["segments"], list)
            or len(scope["segments"]) > 16
        ):
            raise ValueError("explicit local scope required")
        for segment in scope["segments"]:
            if (
                not isinstance(segment, dict)
                or set(segment) != {"kind", "identifier"}
                or not isinstance(segment["kind"], str)
                or not KIND.fullmatch(segment["kind"])
                or not isinstance(segment["identifier"], str)
                or not IDENTIFIER.fullmatch(segment["identifier"])
            ):
                raise ValueError("invalid scope segment")
        classification = value.setdefault("classification", "internal")
        if classification not in ("public", "internal", "restricted"):
            raise ValueError("invalid classification")
        participants = value["participants"]
        if not isinstance(participants, dict) or not 1 <= len(participants) <= 1000:
            raise ValueError("participants must contain 1..1000 entries")
        for number, (name, adapter) in enumerate(participants.items(), 1):
            if not NAME.fullmatch(name):
                # Not quoted: a credential may have been pasted there.
                raise ValueError(
                    f"the name of participant {number} cannot be used; a name has 1 to "
                    "56 lower-case letters, digits and hyphens, and starts and ends "
                    "with a letter or digit"
                )
            if adapter not in ("claude", "codex", "opencode"):
                raise ValueError("invalid adapter")
        expiry = _timestamp(value["expires_at"])
        if expiry <= datetime.now(UTC):
            raise ValueError("expires_at must be in the future")
        value["expires_at"] = expiry.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        if value.get("image") is not None:
            raise ValueError(
                "Docker Garden uses the included source; image was for "
                "Kubernetes mode, removed in v3.0.0"
            )
        for field, explanation in _RETIRED_NETWORK_OPTIONS.items():
            if field in value and (
                not isinstance(retained, dict) or field not in retained
            ):
                raise InstallError(
                    f"Garden option {field} was removed with Kubernetes mode "
                    f"in v3.0.0. {explanation}",
                    NETWORK_OPTION_REMOVED,
                )
        if "kubernetes_service_type" in value and value[
            "kubernetes_service_type"
        ] not in (
            "ClusterIP",
            "LoadBalancer",
        ):
            raise ValueError("invalid Kubernetes Service type")
        if "allowed_cidrs" in value:
            cidrs = value["allowed_cidrs"]
            if not isinstance(cidrs, list) or any(
                not isinstance(cidr, str) for cidr in cidrs
            ):
                raise ValueError("allowed_cidrs must be a list")
            value["allowed_cidrs"] = [str(ipaddress.ip_network(cidr)) for cidr in cidrs]
        # Optional keys are normalised only when present, so existing option
        # files keep their stored bytes and digests.
        if "listen_address" in value:
            value["listen_address"] = _listen_address(value["listen_address"])
        if "stream" in value:
            _stream(value["stream"])
            # Not in _stream, which also reads recorded settings: resume must
            # still be able to replace a short one.
            if max_age_too_short(value["stream"]):
                raise ValueError(
                    "stream max_age must be 0 (no limit) or at least "
                    f"{MIN_MAX_AGE_SECONDS // 60}m; Garden cannot start with a "
                    "shorter one"
                )
        hashes = {}
        for field in ("tls_cert_file", "tls_key_file", "tls_ca_file"):
            if field == "tls_ca_file" and field not in value:
                continue
            filename = value[field]
            if not isinstance(filename, str) or not Path(filename).is_absolute():
                raise ValueError("TLS paths must be absolute")
            raw = read_owned(Path(filename), 128 * 1024)
            if field == "tls_key_file" and stat.S_IMODE(
                Path(filename).stat().st_mode
            ) not in (0o400, 0o600):
                raise ValueError("TLS private key must have mode 0400 or 0600")
            hashes[field] = hashlib.sha256(raw).hexdigest()
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(
            value["tls_cert_file"], value["tls_key_file"], password=lambda: ""
        )
        if "tls_ca_file" in value:
            client_tls(value["tls_ca_file"])
        value["tls_hashes"] = hashes
        return value
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise InstallError("Invalid Garden options: " + str(error)) from None


def options_match(retained: object, requested: dict[str, Any] | None) -> bool:
    """Allow omission of retired fields, after checking any supplied values."""
    if retained is None or requested is None:
        return retained is requested
    if not isinstance(retained, dict):
        return False
    return requested == {
        key: value
        for key, value in retained.items()
        if key not in _RETIRED_NETWORK_OPTIONS or key in requested
    }


def _listen_address(value: Any) -> str:
    """Canonical IP literal; IPv4-mapped IPv6 becomes IPv4, scopes are refused."""
    if not isinstance(value, str) or "%" in value:
        raise ValueError("listen_address must be an IP address literal")
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise ValueError("listen_address must be an IP address literal") from None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return str(address)


def _stream(value: Any) -> None:
    """Validate retention; max_age accepts Go duration units h, m and s only."""
    if not isinstance(value, dict) or set(value) != {"max_age", "max_bytes"}:
        raise ValueError("stream requires exactly max_age and max_bytes")
    age, size = value["max_age"], value["max_bytes"]
    if not isinstance(age, str):
        raise ValueError("stream max_age must be a duration string")
    if age != "0":
        if not age or GO_DURATION.fullmatch(age) is None:
            raise ValueError("stream max_age must be a duration such as 168h or 1h30m")
        if _seconds(age) * 10**9 > MAX_INT64:
            raise ValueError("stream max_age is too large")
    if type(size) is not int or not 0 <= size <= MAX_INT64:
        raise ValueError("stream max_bytes must be a nonnegative integer")


def _seconds(age: str) -> int:
    match = GO_DURATION.fullmatch(age)
    if match is None:  # "0", the one validated value without a unit
        return 0
    return (
        int(match["h"] or 0) * 3600 + int(match["m"] or 0) * 60 + int(match["s"] or 0)
    )


def recorded_cidrs_warning(state: Mapping[str, Any]) -> str | None:
    record = state.get("garden")
    options = record.get("options") if isinstance(record, dict) else None
    cidrs = options.get("allowed_cidrs") if isinstance(options, dict) else None
    # Any recorded value warns, a hand-edited one that is not a list too.
    if state.get("mode") == "docker" and cidrs:
        return (
            "Docker never enforced the recorded Garden allowed_cidrs option. "
            "No restriction was applied."
        )
    return None


def warn_recorded_cidrs(state: Mapping[str, Any]) -> None:
    if warning := recorded_cidrs_warning(state):
        emit(
            f"{paint('warning', 'warning', fd=2)}: {warning} {RESTRICT_ACCESS}",
            sys.stderr,
        )


def listen_address(options: dict[str, Any]) -> str:
    """Host Garden binds; options without the key keep the wildcard listener."""
    address: str = options.get("listen_address", "0.0.0.0")
    return address


def connect_address(options: dict[str, Any]) -> str:
    """Address the installer dials to verify Garden on this host.

    A wildcard listener is reachable on loopback; a specific listen address may
    be the only address the listener (or Docker's published port) accepts.
    """
    address = ipaddress.ip_address(listen_address(options))
    if address.is_unspecified:
        return "::1" if address.version == 6 else "127.0.0.1"
    return str(address)


def retention(
    options: dict[str, Any], legacy: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Stream retention from options, else the backend's legacy value (None omits)."""
    if "stream" in options:
        return dict(options["stream"])
    return None if legacy is None else dict(legacy)


def explain_crash(error: InstallError, crash: Callable[[], str | None]) -> None:
    """Put a stopping container's own reason before the failure it caused.

    A stopped Garden looks like a TLS or timeout failure from outside. The
    error itself is amended, so its code and other fields reach the operator.
    """
    if error.code == "interrupted":
        return
    try:
        reason = crash()
    except InstallError as failure:
        if failure.code == "interrupted":
            raise
        return
    if reason:
        error.args = (f"{reason}. The check that failed reported: {error}",)


def stored_retention(saved: str) -> dict[str, Any] | None:
    """Garden's kept stream settings, from docker.py's read of its metadata."""
    value = json.loads(saved)
    if value is None:
        return None
    seconds, fraction = divmod(value["max_age"], 10**9)
    if fraction:
        raise ValueError("stream max_age is not in whole seconds")
    age = "0"
    if seconds:
        unit, size = next(
            (unit, size)
            for unit, size in (("h", 3600), ("m", 60), ("s", 1))
            if seconds % size == 0
        )
        age = f"{seconds // size}{unit}"
    # NATS stores an unlimited size as -1.
    result = {"max_age": age, "max_bytes": max(value["max_bytes"], 0)}
    _stream(result)
    return result


def _same_retention(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return (_seconds(left["max_age"]), left["max_bytes"]) == (
        _seconds(right["max_age"]),
        right["max_bytes"],
    )


def with_add_defaults(
    options: dict[str, Any], kept: dict[str, Any] | None, operation: str = "garden-add"
) -> dict[str, Any]:
    """Options recorded by garden-add; never applied by load_options.

    Garden refuses to open a kept stream under other settings, so its own are
    the default and a different request is refused before Garden or its
    options change. resume may have rebuilt the Cairn image to read the settings.
    """
    use_kept = (
        "Remove stream from the Garden configuration"
        if operation == "garden-add"
        else "Leave out --garden-config"
    )
    result = dict(options)
    result.setdefault("stream", dict(kept or ADD_RETENTION))
    requested = result["stream"]
    if kept is not None and not _same_retention(requested, kept):
        raise InstallError(
            f"Garden's kept data uses stream max_age {kept['max_age']} and max_bytes "
            f"{kept['max_bytes']}; {operation} cannot change that to max_age "
            f"{requested['max_age']} and max_bytes {requested['max_bytes']}. Garden's "
            f"data and stream settings are unchanged. {use_kept} to use the kept "
            "settings",
            "invalid_arguments",
        )
    return result


def recorded_stream(options: dict[str, Any]) -> dict[str, Any]:
    """The stream settings of a record, validated."""
    stream: dict[str, Any] = options.get("stream", {})
    try:
        _stream(stream)
    except ValueError as error:
        raise InstallError(f"Recorded Garden options are invalid: {error}") from None
    return stream


def add_needs_kept_retention(
    options: dict[str, Any], kept: dict[str, Any] | None
) -> bool:
    """Whether an unfinished Garden records settings its kept stream refuses."""
    stream = recorded_stream(options)
    return kept is not None and not _same_retention(stream, kept)


def max_age_too_short(stream: dict[str, Any]) -> bool:
    """Whether NATS refuses to create a stream with this validated max_age."""
    return 0 < _seconds(stream["max_age"]) < MIN_MAX_AGE_SECONDS


def adopt_retention(ctx: Context, stream: dict[str, Any], reason: str) -> None:
    """Give an unfinished add or first install a stream Garden can start with.

    The file goes first: an interruption then repeats this.
    """
    garden = ctx.state["garden"]
    path = ctx.root / "garden/host.json"
    if path.exists():
        host = _document(read_owned(path)) | {"stream": stream}
        ctx.replace_file(
            path, json.dumps(host, indent=2, sort_keys=True) + "\n", mode=0o644
        )
    garden["options"]["stream"] = dict(stream)
    garden.pop("options_digest", None)
    ctx.save()
    ctx.note(
        f"{reason}: stream max_age {stream['max_age']}, "
        f"max_bytes {stream['max_bytes']}."
    )


def source_version(source: Path) -> str:
    """Release version from pyproject.toml; every built garden binary reports it."""
    pyproject = source / "pyproject.toml"
    try:
        project = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        version = project["project"]["version"]
    except (OSError, KeyError, TypeError, tomllib.TOMLDecodeError) as error:
        raise InstallError(
            f"Cannot read source release version from {pyproject}: {error}"
        ) from error
    if not isinstance(version, str) or not re.fullmatch(
        r"[0-9A-Za-z][0-9A-Za-z.+-]*", version
    ):
        raise InstallError(f"Source release version is invalid in {pyproject}")
    return version


def _state(ctx: Context) -> dict[str, Any]:
    garden: dict[str, Any] = ctx.state["garden"]
    digest = hashlib.sha256(_json(garden["options"]).encode()).hexdigest()
    if garden.get("options_digest", digest) != digest:
        raise InstallError(
            "Garden options changed; restore the retained deployment binding"
        )
    return garden


def prepare(ctx: Context) -> None:
    """Copy immutable TLS material into the instance's owned private directory."""
    garden = _state(ctx)
    options = garden["options"]
    garden.setdefault(
        "options_digest", hashlib.sha256(_json(options).encode()).hexdigest()
    )
    ctx.save()
    paths = {}
    for source, target, field in (
        ("tls_cert_file", "server.crt", "cert_file"),
        ("tls_key_file", "server.key", "key_file"),
        ("tls_ca_file", "ca.crt", "ca_file"),
    ):
        if source not in options:
            continue
        dest = ctx.root / "garden" / "tls" / target
        if dest.exists() or dest.is_symlink():
            ctx.check_file(dest)
            raw = read_owned(dest, 128 * 1024)
        else:
            raw = read_owned(Path(options[source]), 128 * 1024)
        if hashlib.sha256(raw).hexdigest() != options["tls_hashes"][source]:
            raise InstallError("Garden TLS material changed; restore the retained file")
        try:
            content = raw.decode("ascii")
        except UnicodeError:
            raise InstallError("TLS material must be PEM") from None
        ctx.write_file(dest, content, secret=source == "tls_key_file")
        paths[field] = str(dest)
    garden["tls"] = paths
    ctx.save()


def garden_fingerprint(source: Path) -> str:
    """Hash Garden's sources, skipping caches, local state and the built binary.

    Mirrors cli.source_fingerprint: a filesystem walk in sorted relative-path
    order, refusing symlinks, without invoking Git.
    """
    root = source / "garden"
    if not root.is_dir() or root.is_symlink():
        raise InstallError(f"Garden source directory is missing or a symlink: {root}")
    files: list[tuple[str, Path]] = []
    for directory, dirnames, filenames in os.walk(root):
        current = Path(directory)
        for name in dirnames + filenames:
            if (current / name).is_symlink():
                raise InstallError(
                    f"Garden source contains a symlink: {current / name}"
                )
        dirnames[:] = sorted(
            name for name in dirnames if name not in FINGERPRINT_EXCLUDED
        )
        for name in filenames:
            relative = (current / name).relative_to(root).as_posix()
            if relative != "garden":
                files.append((relative, current / name))
    digest = hashlib.sha256()
    for relative, path in sorted(files):
        if not stat.S_ISREG(path.lstat().st_mode):
            raise InstallError(f"Garden source is not a regular file: {path}")
        encoded = relative.encode()
        digest.update(len(encoded).to_bytes(4, "big"))
        digest.update(encoded)
        with path.open("rb") as stream:
            while block := stream.read(1024 * 1024):
                digest.update(block)
    return digest.hexdigest()


def _receipt(value: dict[str, Any]) -> dict[str, Any]:
    try:
        if value["outcome"] not in ("committed", "replayed"):
            raise ValueError("not committed")
        _uuid(value["mutation_receipt"]["mutation_id"])
        _uuid(value["audit_receipt"]["event_id"])
        result: dict[str, Any] = value["result"]
        if not isinstance(result, dict):
            raise ValueError("missing result")
        return result
    except (KeyError, TypeError, ValueError):
        raise InstallError(
            "Garden enrolment response did not prove a committed operation"
        ) from None


def _mutation(
    ctx: Context,
    agent: dict[str, Any],
    operation: str,
    body: dict[str, Any],
    admin: str,
    capture: Path | None = None,
) -> dict[str, Any]:
    operations = agent.setdefault("operations", {})
    if operation not in operations:
        operations[operation] = {"key": str(uuid4()), "body": body}
        ctx.save()
    saved = operations[operation]
    if saved["body"] != body:
        raise InstallError(
            "Garden administration request changed; retained key cannot be reused"
        )
    if "receipt" in saved:
        _receipt(saved["receipt"])
        if capture is None:
            retained: dict[str, Any] = saved["receipt"]
            return retained
    if capture is not None and (capture.exists() or capture.is_symlink()):
        ctx.check_file(capture)
        response = _document(ctx.read_secret(capture).encode())
    else:
        response = request(
            ctx, "/v1/" + operation, admin, data=_json(body).encode(), key=saved["key"]
        )
        result = _receipt(response)
        if capture is not None:
            token = result.get("plaintext")
            if (
                response["outcome"] != "committed"
                or not isinstance(token, str)
                or not TOKEN.fullmatch(token)
            ):
                raise InstallError(
                    "Credential plaintext was not captured; explicit credential recovery is required",
                    "needs_credential_recovery",
                )
            ctx.add_secret(token)
            ctx.write_file(capture, _json(response) + "\n", secret=True)
    _receipt(response)
    safe = json.loads(_json(response))
    safe["result"].pop("plaintext", None)
    saved["receipt"] = safe
    ctx.save()
    return response


def _diagnose(ctx: Context, name: str, agent: dict[str, Any], token: str) -> None:
    options = _state(ctx)["options"]
    response = request(
        ctx,
        "/memory/v2/diagnose",
        token,
        data=_json(
            {"scope": options["scope"], "classification": options["classification"]}
        ).encode(),
    )
    permissions = response.get("permissions", {})
    fields = {
        "instance_id",
        "product_version",
        "contract_identity",
        "contract_digest",
        "mcp_contract_digest",
        "principal_id",
        "principal_kind",
        "scope",
        "classification",
        "permissions",
        "evaluated_at",
        "permission_basis",
    }
    if (
        set(response) != fields
        or response.get("contract_identity") != "cairn.memory/v2"
        or response.get("instance_id") != ctx.instance_id
        or response.get("principal_id") != agent["principal_id"]
        or response.get("principal_kind") != "workload"
        or response.get("scope") != options["scope"]
        or response.get("classification") != options["classification"]
        or response.get("permission_basis") != "current_grants_only"
        or not isinstance(permissions, dict)
        or set(permissions) != {"retrieve", "ingest", "promote", "invalidate"}
        or permissions.get("retrieve") is not True
        or permissions.get("ingest") is not True
        or permissions.get("promote") is not False
        or permissions.get("invalidate") is not False
    ):
        raise InstallError(
            f"Garden authority differs for {name}; inspect grants or explicit recovery"
        )
    try:
        _timestamp(response["evaluated_at"])
        for field in ("contract_digest", "mcp_contract_digest"):
            if not isinstance(response[field], str) or not re.fullmatch(
                r"[0-9a-f]{64}", response[field]
            ):
                raise ValueError("invalid digest")
        if (
            not isinstance(response["product_version"], str)
            or not response["product_version"]
        ):
            raise ValueError("missing product version")
    except (TypeError, ValueError):
        raise InstallError("Garden diagnostic response metadata is invalid") from None
    identity = ctx.state.get("receipts", {}).get("instance", {})
    if (
        "product_version" in identity
        and response["product_version"] != identity["product_version"]
    ):
        raise InstallError(
            "Garden diagnostic product version differs from authenticated Cairn identity"
        )
    for field, filename in (
        ("contract_digest", "cairn-memory-openapi-v2.json"),
        ("mcp_contract_digest", "cairn-memory-mcp-tools-v2.json"),
    ):
        expected = hashlib.sha256(
            read_owned(ctx.source / "src" / "cairn" / "contracts" / filename)
        ).hexdigest()
        if response[field] != expected:
            raise InstallError(
                "Garden diagnostic contract differs from this source distribution"
            )
    agent["diagnostic"] = response
    ctx.save()


def require_unexpired(options: dict[str, Any]) -> None:
    """Refuse retained Garden options whose authority window has closed."""
    if _timestamp(options["expires_at"]) <= datetime.now(UTC):
        raise InstallError(
            "Garden authority has expired; explicit recovery is required"
        )


def enrol(ctx: Context, admin_token: str) -> None:
    """Give each agent a workload principal, fixed credential and exact grant.

    The principal is created, unless a Garden backup names the one Cairn holds.
    """
    garden = _state(ctx)
    options = garden["options"]
    require_unexpired(options)
    ctx.add_secret(admin_token)
    validate_instance(request(ctx, "/v1/instance", admin_token), ctx.instance_id)
    agents = garden.setdefault("agents", {})
    for name in sorted(options["participants"]):
        agent = agents.setdefault(name, {})
        try:
            if "adopted" in agent:
                # From a Garden backup, checked against Cairn before it was recorded.
                principal_id = _uuid(agent["adopted"])
            else:
                principal = _receipt(
                    _mutation(
                        ctx,
                        agent,
                        "create-principal",
                        {
                            "realm_id": garden_realm(ctx),
                            "kind": "workload",
                            "label": "garden-" + name,
                        },
                        admin_token,
                    )
                )
                principal_id = _uuid(principal["principal_id"])
                if (
                    principal["kind"] != "workload"
                    or principal["label"] != "garden-" + name
                ):
                    raise ValueError("principal mismatch")
        except (KeyError, TypeError, ValueError):
            raise InstallError(
                "Garden principal response differs from enrolment"
            ) from None
        agent["principal_id"] = principal_id
        directory = ctx.root / "credentials" / "garden" / name
        capture = directory / "issue.json"
        issued = _receipt(
            _mutation(
                ctx,
                agent,
                "issue-credential",
                {
                    "realm_id": garden_realm(ctx),
                    "principal_id": principal_id,
                    "expires_at": options["expires_at"],
                },
                admin_token,
                capture,
            )
        )
        try:
            credential_id = _uuid(issued["credential_id"])
            token = issued["plaintext"]
            if (
                issued["principal_id"] != principal_id
                or issued["expires_at"] != options["expires_at"]
                or not isinstance(token, str)
                or not TOKEN.fullmatch(token)
                or token.split(".")[1] != credential_id
            ):
                raise ValueError("credential mismatch")
        except (KeyError, TypeError, ValueError):
            raise InstallError(
                "Garden credential capture differs from enrolment",
                "needs_credential_recovery",
            ) from None
        token_file = directory / "agent.token"
        ctx.add_secret(token)
        ctx.write_file(token_file, token + "\n", secret=True)
        agent.update(credential_id=credential_id, token_file=str(token_file))
        granted = _receipt(
            _mutation(
                ctx,
                agent,
                "create-grant",
                {
                    "realm_id": garden_realm(ctx),
                    "grant": {
                        "principal_id": principal_id,
                        "realm_id": garden_realm(ctx),
                        "segments": options["scope"]["segments"],
                        "operations": ["retrieve", "ingest"],
                        "read_clearance": options["classification"],
                        "write_classifications": [options["classification"]],
                        "expires_at": options["expires_at"],
                    },
                },
                admin_token,
            )
        )
        try:
            agent["grant_id"] = _uuid(granted["grant_id"])
        except (KeyError, TypeError, ValueError):
            raise InstallError("Garden grant response is invalid") from None
        _diagnose(ctx, name, agent, token)
    ctx.save()


def revoke(ctx: Context, admin_token: str, held: Callable[[], list[list[str]]]) -> None:
    """Revoke what a removed Garden, or one being removed, was issued.

    The record only holds the requests. Cairn's catalogue decides: held lists what
    Garden's principals hold and nobody revoked, as the issuing request's key, the
    kind, the principal and the ID. So this needs no answer from an interrupted run,
    and can itself be interrupted. Expiry plays no part, as it would trust a clock;
    revoking an expired item is harmless.

    What is live at the end, because Cairn refuses, stays in garden_unrevoked.
    """
    garden = ctx.state.get("garden", {})
    issued = {entry["key"]: entry for entry in ctx.state.get("garden_unrevoked", [])}
    # A Garden that is not being removed keeps what it was issued.
    for name, agent in garden.get("agents", {}).items() if "remove" in garden else ():
        for operation in ("issue-credential", "create-grant"):
            if saved := agent.get("operations", {}).get(operation):
                asked = saved["body"].get("grant", saved["body"])
                issued[saved["key"]] = {
                    "participant": name,
                    "principal_id": asked["principal_id"],
                    "kind": operation.split("-")[1],
                    "valid_until": asked["expires_at"],
                    "key": saved["key"],
                }
    if not issued:
        return

    def live() -> list[dict[str, Any]]:
        return [
            entry | {"id": identifier}
            for key, kind, principal, identifier in held()
            if (entry := issued.get(key))
            and (kind, principal) == (entry["kind"], entry["principal_id"])
        ]

    for entry in live():
        body = {
            "realm_id": garden_realm(ctx),
            entry["kind"] + "_id": entry["id"],
            "reason_code": REVOKE_REASON,
        }
        try:
            request(
                ctx,
                "/v1/revoke-" + entry["kind"],
                admin_token,
                data=_json(body).encode(),
                key=str(uuid4()),
            )
        except InstallError as error:
            # Whether a refusal matters, the catalogue says below.
            if not re.search(r" returned HTTP 40[034]\b", str(error)):
                raise
    ctx.state["garden_unrevoked"] = live()
    if not ctx.state["garden_unrevoked"]:
        del ctx.state["garden_unrevoked"]
    ctx.save()


def require_revoked(state: Mapping[str, Any]) -> None:
    """Refuse to call an operation complete while a removed Garden's access is live."""
    if left := state.get("garden_unrevoked"):
        named = "; ".join(
            f"{entry['kind']} {entry['id']} for {entry['participant']} (principal "
            f"{entry['principal_id']}, valid until {entry['valid_until']})"
            for entry in left
        )
        raise InstallError(
            f"Cairn refused to revoke what it issued to a removed Garden: {named}. "
            'Revoke it as managed-garden.md describes under "Remove Garden only", '
            f"then run resume --name {state['name']}",
            "garden_revocation_incomplete",
        )


def write_json_config(
    ctx: Context, path: Path, value: dict[str, Any], *, mode: int = 0o600
) -> None:
    """Preserve owned equivalent JSON across state reloads and older formatting.

    Ownership remains byte-exact: existing contents are checked against the
    journal before comparing documents. Different configuration, altered files,
    ambiguous JSON and changed permissions still fail closed.
    """
    content = json.dumps(value, indent=2, sort_keys=True) + "\n"
    if path.exists() or path.is_symlink():
        ctx.check_file(path)
        raw = read_owned(path)
        if _json(_document(raw)) != _json(value):
            retired = raw.replace(b"/memory/v1/diagnose", b"/memory/v2/diagnose")
            if _json(_document(retired)) == _json(value):
                raise InstallError(
                    f"Garden configuration names Cairn's retired /memory/v1/diagnose: "
                    f"{path}; {CUTOVER}",
                    "memory_cutover_required",
                )
            raise InstallError(
                f"Garden configuration changed; preserve and inspect: {path}"
            )
        content = raw.decode("utf-8")
    ctx.write_file(path, content, mode=mode)


def gateway_config(
    ctx: Context,
    *,
    data_dir: str,
    cert_file: str,
    key_file: str,
    daemon_url_file: str,
    listen: str,
    cairn_url: str,
) -> dict[str, Any]:
    """Return the Go gateway schema; secrets are file references only."""
    garden = _state(ctx)
    options = garden["options"]
    endpoint = cairn_url.rstrip("/")
    if not endpoint.endswith("/memory/v2/diagnose"):
        endpoint += "/memory/v2/diagnose"
    return {
        "listen": listen,
        "public_endpoint": options["endpoint"],
        "data_dir": data_dir,
        "daemon_url_file": daemon_url_file,
        "tls_cert_file": cert_file,
        "tls_key_file": key_file,
        "auth": {
            "endpoint": endpoint,
            "instance_id": ctx.instance_id,
            "scope": options["scope"],
            "classification": options["classification"],
        },
        "principals": {
            garden["agents"][name]["principal_id"]: name
            for name in options["participants"]
        },
    }


def profiles(ctx: Context) -> None:
    """Write per-participant plugin bundles and legacy profile examples."""
    garden = _state(ctx)
    options = garden["options"]
    exports = {}
    for name, adapter in options["participants"].items():
        directory = ctx.root / "garden" / "profiles" / name
        home: dict[str, Any] = {
            "garden_endpoint": options["endpoint"],
            "instance_id": ctx.instance_id,
            "scope": options["scope"],
            "classification": options["classification"],
            "defaults": {adapter: name},
        }
        credential = Path(garden["agents"][name]["token_file"])
        ctx.check_file(credential)
        _publish_profile_file(
            ctx,
            directory / "agent.token",
            ctx.read_secret(credential) + "\n",
            secret=True,
        )
        profile: dict[str, Any] = {
            "garden_endpoint": options["endpoint"],
            "credential_file": "agent.token",
            "instance_id": ctx.instance_id,
            "scope": options["scope"],
            "classification": options["classification"],
            "participant": name,
            "adapter": adapter,
        }
        if garden["tls"].get("ca_file"):
            ca = Path(garden["tls"]["ca_file"])
            ctx.check_file(ca)
            _publish_profile_file(
                ctx, directory / "ca.crt", read_owned(ca).decode("ascii")
            )
            _publish_profile_file(
                ctx, directory / "tls" / "ca.crt", read_owned(ca).decode("ascii")
            )
            home["garden_tls_ca_file"] = "tls/ca.crt"
            profile["garden_tls_ca_file"] = "ca.crt"
        _publish_profile_json(ctx, directory / "garden.json", home)
        if adapter == "opencode":
            # OpenCode is supported only through its plugin, which reads garden.json. No attend
            # or connect profile is generated: the HTTP adapter was removed.
            _publish_profile_file(
                ctx, directory / "README.md", _plugin_readme(name, adapter)
            )
            exports[name] = str(directory)
            continue
        if adapter == "codex":
            profile.update(
                session_id="REPLACE_WITH_EXISTING_TASK_ID",
                codex_socket="/REPLACE/WITH/EXISTING/CODEX/CONTROL.sock",
            )
        _publish_profile_json(
            ctx, directory / (adapter + ".profile.example.json"), profile
        )
        command = "/REPLACE/WITH/INSTALLED/garden"
        arguments = ["connect", "--profile", "/REPLACE/WITH/BUNDLE/profile.json"]
        if adapter == "codex":
            _publish_profile_file(
                ctx,
                directory / "codex.mcp.example.toml",
                "[mcp_servers.garden]\ncommand = "
                + json.dumps(command)
                + "\nargs = "
                + json.dumps(arguments)
                + "\n",
            )
        else:
            mcp: dict[str, Any] = {
                "mcpServers": {"garden": {"command": command, "args": arguments}}
            }
            _publish_profile_json(ctx, directory / "claude.mcp.example.json", mcp)
        if adapter == "claude":
            setup = (
                "Copy claude.profile.example.json to profile.json; it needs no edits. "
                "In claude.mcp.example.json, replace the REPLACE paths with the installed "
                "garden binary and this bundle's profile.json. "
            )
        else:
            setup = (
                "Copy codex.profile.example.json to profile.json and replace its REPLACE "
                "task and control-socket values. In codex.mcp.example.toml, replace the "
                "REPLACE paths with the installed garden binary and this bundle's profile.json. "
            )
        _publish_profile_file(
            ctx,
            directory / "README.md",
            _plugin_readme(name, adapter)
            + "## Legacy MCP profiles\n\n"
            + "Copy only this participant's directory to its agent machine, using a secure channel.\n"
            "Keep agent.token mode 0600 and this directory mode 0700. Do not distribute installer "
            "administrator credentials, issuance captures or other participants' directories.\n\n"
            "Install the garden binary and helper scripts on this machine with "
            "`garden/scripts/install-user` from the Cairn source checkout. "
            + setup
            + "Then merge the completed profile into the host's MCP configuration with "
            f"`garden-config --host {adapter} --profile /absolute/path/profile.json "
            "--binary /absolute/path/garden --config /absolute/path/to/host-mcp-config`; "
            "the example files above show the resulting shape if you prefer to edit by hand. "
            "No host session is created.\n\n"
            "Run `garden doctor --profile /absolute/path/profile.json` to verify the Garden "
            "binding, then "
            "`garden connect --profile /absolute/path/profile.json` for the MCP stdio bridge. "
            "Configure the agent's MCP command to this garden connect invocation; no bearer belongs in argv.\n\n"
            "For Claude use garden connect as its MCP server. For Codex run "
            "`garden attend --profile /absolute/path/profile.json` alongside the MCP bridge. "
            "Only one attention consumer may own this participant. The profile pins the deployment "
            "identity and scope; tokens remain subject to Cairn revocation and expiry.\n\n"
            "For Claude's unlisted development channel, use the MCP server name garden and "
            "`claude --dangerously-load-development-channels server:garden` only after reviewing "
            "the adapter and completing host channel consent. Organisation policy still applies. "
            "Claude must call acknowledge_delivery on receipt of each channel message.\n\n"
            "Codex requires an existing app-server control socket, which Garden reaches "
            "directly over WebSocket (verified with Codex 0.163.0). An arbitrary desktop "
            "or CLI session without that endpoint cannot be attached.\n",
        )
        exports[name] = str(directory)
    garden["profiles"] = exports
    ctx.save()


def _publish_profile_file(
    ctx: Context, path: Path, content: str, *, secret: bool = False
) -> None:
    # replace_file requires an ownership record, even on first publication.
    if not path.exists() and not path.is_symlink():
        ctx.write_file(path, content, secret=secret)
    ctx.replace_file(path, content, secret=secret)


def _publish_profile_json(ctx: Context, path: Path, value: dict[str, Any]) -> None:
    content = json.dumps(value, indent=2, sort_keys=True) + "\n"
    if (path.exists() or path.is_symlink()) and str(
        path.absolute()
    ) not in ctx.pending_replacements():
        ctx.check_file(path)
        raw = read_owned(path)
        if _json(_document(raw)) == _json(value):
            content = raw.decode("utf-8")
    _publish_profile_file(ctx, path, content)


def _plugin_readme(name: str, adapter: str) -> str:
    plugin_dir = f"/absolute/path/to/garden/plugins/{adapter}"
    if adapter == "claude":
        install = f"`/plugin marketplace add {plugin_dir}` then `/plugin install garden@garden-local`. Launch with `claude --dangerously-load-development-channels plugin:garden@garden-local`."
    elif adapter == "codex":
        install = f"`codex plugin marketplace add {plugin_dir}` then `codex plugin add garden@garden-local`. Enable it with `alias codex='codex -c plugins.\"garden@garden-local\".enabled=true'`."
    else:
        install = f"Copy `{plugin_dir}/garden.ts` to `.opencode/plugins/` and launch `opencode --standalone`."
    return (
        f"# Garden participant {name}\n\n"
        "Copy only this participant's directory to its agent machine using a secure channel. Keep `agent.token` mode 0600 and the directory mode 0700.\n\n"
        "Install the Garden binary and put it on `PATH`, for example with "
        "`garden/scripts/install-user` from the Cairn source checkout.\n\n"
        "## Configure the Garden home\n\n"
        "Garden uses `$GARDEN_HOME`, else `~/.garden`. Initialise only a home directory "
        "that does not exist yet, so nothing in it is overwritten: run "
        "`install -d -m0700 ~/.garden ~/.garden/tls`, "
        "then `install -m0600 /absolute/path/to/garden.json ~/.garden/garden.json`; "
        "when this bundle has `tls/ca.crt`, also run "
        "`install -m0600 /absolute/path/to/tls/ca.crt ~/.garden/tls/ca.crt`. "
        "If `~/.garden` already exists, leave it unchanged: set `GARDEN_HOME` to a new "
        "absolute directory, initialise that the same way, and keep `GARDEN_HOME` set "
        "for this agent and its plugin.\n\n"
        f"Run `garden home add-identity {name} --token-file /absolute/path/to/agent.token --default {adapter}`.\n\n"
        "## Install the plugin\n\n" + install + "\n\n"
    )


def client_tls(ca_file: str | None) -> ssl.SSLContext:
    """A verifying client context: ca_file's trust alone, or the host's."""
    # Construct the context directly: create_default_context also reads
    # SSLKEYLOGFILE and would write the connection's secrets there.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = max(context.minimum_version, ssl.TLSVersion.TLSv1_2)
    if sys.version_info >= (3, 13):
        # As create_default_context sets since Python 3.13.
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN | ssl.VERIFY_X509_STRICT
    if ca_file is None:
        context.load_default_certs(ssl.Purpose.SERVER_AUTH)
    else:
        context.load_verify_locations(cafile=ca_file)
    return context


class _LocalTLS(http.client.HTTPSConnection):
    def __init__(
        self,
        hostname: str,
        public_port: int,
        connect_host: str,
        connect_port: int,
        context: ssl.SSLContext,
        timeout: float,
    ) -> None:
        super().__init__(hostname, public_port, context=context, timeout=timeout)
        self.connect_host = connect_host
        self.connect_port = connect_port
        self.tls_context = context

    def connect(self) -> None:
        sock = socket.create_connection(
            (self.connect_host, self.connect_port), self.timeout
        )
        try:
            self.sock = self.tls_context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def _rpc(
    connection: _LocalTLS, token: str, ident: int, method: str, params: dict[str, Any]
) -> dict[str, Any]:
    # HTTP authority and TLS SNI both use the public endpoint. Only the socket
    # destination changes for local/port-forward checks. Let HTTPSConnection
    # format Host, including IPv6 brackets and the default HTTPS port.
    connection.request(
        "POST",
        "/mcp",
        body=_json({"jsonrpc": "2.0", "id": ident, "method": method, "params": params}),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Accept-Encoding": "identity",
            "MCP-Protocol-Version": "2025-11-25",
        },
    )
    response = connection.getresponse()
    if response.status == 503:
        # Garden answers 503 while its Cairn diagnose call fails during start-up.
        raise _Unavailable("Garden authentication is not yet available (HTTP 503)")
    if (
        response.status != 200
        or response.getheader("Content-Encoding", "identity") != "identity"
        or response.getheader("Content-Type", "").split(";")[0] != "application/json"
    ):
        raise InstallError(
            f"Garden authenticated TLS check returned HTTP {response.status}, "
            f"content type {response.getheader('Content-Type', '')[:100]!r}"
        )
    raw = response.read(MAX_RESPONSE + 1)
    if len(raw) > MAX_RESPONSE:
        raise InstallError("Garden returned an oversized MCP response")
    value = _document(raw)
    if (
        value.get("jsonrpc") != "2.0"
        or value.get("id") != ident
        or "error" in value
        or not isinstance(value.get("result"), dict)
    ):
        raise InstallError("Garden returned an invalid MCP response")
    result: dict[str, Any] = value["result"]
    return result


def verify(ctx: Context, connect_port: int | None = None) -> None:
    """Bounded TLS readiness and per-agent MCP status; validate public-name SNI."""
    garden = _state(ctx)
    options = garden["options"]
    connect_host = connect_address(options)
    endpoint = urlsplit(options["endpoint"])
    agents = garden.get("agents", {})
    if "tls" not in garden or any(
        not isinstance(agents.get(name, {}).get("token_file"), str)
        for name in options["participants"]
    ):
        raise InstallError("Recorded Garden enrolment is incomplete; run resume")
    if garden["tls"].get("ca_file"):
        ctx.check_file(Path(garden["tls"]["ca_file"]))
    tls = client_tls(garden["tls"].get("ca_file"))
    deadline = time.monotonic() + READY_SECONDS
    verified = {}
    ctx.note(
        f"Waiting up to {READY_SECONDS}s for Garden to accept authenticated MCP "
        "requests from each participant."
    )
    for name in sorted(options["participants"]):
        token_file = Path(garden["agents"][name]["token_file"])
        ctx.check_file(token_file)
        token = ctx.read_secret(token_file)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise InstallError("Garden authenticated readiness deadline exceeded")
            connection = _LocalTLS(
                endpoint.hostname or "",
                endpoint.port or 443,
                connect_host,
                connect_port or options["port"],
                tls,
                min(10, remaining),
            )
            try:
                initialized = _rpc(
                    connection,
                    token,
                    1,
                    "initialize",
                    {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "cairn-install", "version": "1"},
                    },
                )
                if initialized.get("protocolVersion") != "2025-11-25":
                    raise InstallError("Garden MCP protocol version differs")
                result = _rpc(
                    connection,
                    token,
                    2,
                    "tools/call",
                    {"name": "status", "arguments": {}},
                )
                status = result.get("structuredContent", {})
                if (
                    result.get("isError", False) is not False
                    and isinstance(status, dict)
                    and status.get("code") == "unavailable"
                ):
                    # The daemon accepted the token but its stream or store
                    # is still coming up; the binding itself is not disputed.
                    raise _Unavailable("Garden status is not yet available")
                if (
                    result.get("isError", False) is not False
                    or not isinstance(status, dict)
                    or status.get("binding")
                    != {
                        "instance_id": ctx.instance_id,
                        "scope": options["scope"],
                        "classification": options["classification"],
                    }
                    or status.get("participant") != name
                    or not isinstance(status.get("generation"), str)
                    or not status["generation"]
                    or status.get("participants") != sorted(options["participants"])
                ):
                    raise InstallError(
                        "Garden MCP status differs from the retained deployment binding"
                    )
                verified[name] = status
                break
            except ssl.SSLError as error:
                reason = " ".join(str(error).split())[:500]
                raise InstallError(
                    "Garden TLS certificate validation failed for "
                    + (endpoint.hostname or "configured endpoint")
                    + ": "
                    + (reason or error.__class__.__name__)
                ) from None
            except (OSError, http.client.HTTPException, _Unavailable):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise InstallError(
                        "Garden authenticated readiness deadline exceeded"
                    ) from None
                time.sleep(min(2, remaining))
            finally:
                connection.close()
    garden["verification"] = verified
    ctx.save()
