"""Checks that refuse an install from a backup before anything is created."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from .core import REALM_NAME, InstallError, read_owned
from .listing import list_instances

# The runtime's manifest checks (cairn.operations.pg_restore._read_manifest),
# copied because the installer does not import cairn, and held to them by
# tests/installer/test_docker_restore.py. The runtime admits manifests up to
# 256 MiB; a guided installation's is about 1 KB and grows by about 260 bytes
# a realm, so 2 MiB is ample and nothing larger is read into memory.
_FIELDS = {
    "schema_version",
    "store",
    "instance_id",
    "created_at",
    "server_version_num",
    "pgvector_version",
    "pgvector_schema",
    "definition_digest",
    "migration_history",
    "audit_boundary",
    "members",
}
ARCHIVE = "catalogue.pgdump"
# No file is at the path: nothing, a directory, or a symlink, which no bundle has.
GONE = frozenset({errno.ENOENT, errno.ENOTDIR, errno.EISDIR, errno.ELOOP})
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TIMESTAMP = "%Y-%m-%dT%H:%M:%S.%fZ"
_INSTANCE_LABEL = "io.cairn.install.instance"
_GUIDE = "docs/operations/guided-installation.md"


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def _text(value: object) -> bool:
    return type(value) is str and bool(value)


def _digest(value: object) -> bool:
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def _entry(value: object, fields: set[str]) -> bool:
    return isinstance(value, dict) and value.keys() == fields


def _canonical_uuid(value: object) -> bool:
    try:
        return type(value) is str and str(UUID(value)) == value
    except ValueError:
        return False


def _canonical_time(value: object) -> bool:
    try:
        return type(value) is str and (
            datetime.strptime(value, _TIMESTAMP).strftime(_TIMESTAMP) == value
        )
    except ValueError:
        return False


def _valid(manifest: dict[str, Any]) -> bool:
    history = manifest["migration_history"]
    boundary = manifest["audit_boundary"]
    members = manifest["members"]
    return (
        manifest["schema_version"] == "cairn.backup/v2"
        and manifest["store"] == "postgres"
        and _canonical_uuid(manifest["instance_id"])
        and _canonical_time(manifest["created_at"])
        and type(manifest["server_version_num"]) is int
        and manifest["server_version_num"] > 0
        and _text(manifest["pgvector_version"])
        and _text(manifest["pgvector_schema"])
        and _digest(manifest["definition_digest"])
        and isinstance(history, list)
        and bool(history)
        and all(
            _entry(entry, {"version", "name", "sql_sha256"})
            and type(entry["version"]) is int
            and entry["version"] >= 1
            and _text(entry["name"])
            and _digest(entry["sql_sha256"])
            for entry in history
        )
        and isinstance(boundary, list)
        and all(
            _entry(head, {"chain_kind", "chain_identity", "sequence", "head_digest"})
            and type(head["chain_kind"]) is str
            and type(head["chain_identity"]) is str
            and type(head["sequence"]) is int
            and head["sequence"] >= 0
            and _digest(head["head_digest"])
            for head in boundary
        )
        and isinstance(members, list)
        and len(members) == 1
        and _entry(members[0], {"name", "bytes", "sha256"})
        and members[0]["name"] == ARCHIVE
        and type(members[0]["bytes"]) is int
        and members[0]["bytes"] >= 0
        and _digest(members[0]["sha256"])
    )


def installer_command(
    verb: str, name: str, state_root: Path, *, program: str = "cairn-install"
) -> str:
    """A printed installer command, always naming its state root: the same
    name can be recorded under two state roots."""
    return shlex.join([program, verb, "--name", name, "--state-root", str(state_root)])


def refuse_bundle_in_state_root(bundle: Path, state_roots: list[Path]) -> None:
    """Refuse a bundle that a blitz under an installer state root can delete.

    Both paths are resolved, so neither a symlink nor `..` hides it.
    """
    resolved = bundle.resolve()
    for root in state_roots:
        if resolved.is_relative_to(root.resolve()):
            raise InstallError(
                f"The bundle {bundle} is under the installer state root {root}, "
                "where a blitz can delete it. Copy it outside every installer "
                "state root, check the copy, and restore from that. Nothing was "
                "changed.",
                "bundle_in_state_root",
            )


def read_bundle(bundle: Path) -> tuple[dict[str, Any], list[str]]:
    """The restored_from record and realm candidates, from manifest.json alone.

    Restore checks the archive and matches the audit boundary to the verified
    catalogue before activation. The digest pins this manifest for that stage.
    """
    from .docker import _UNSAFE_MOUNT_PATH

    path = bundle / "manifest.json"
    if _UNSAFE_MOUNT_PATH.search(str(bundle)) or not str(bundle).isprintable():
        raise InstallError(
            "The bundle path holds a character that cannot be shown or that "
            f"Docker bind mounts cannot carry; move the bundle: {str(bundle)!r}"
        )
    if not path.is_file():
        raise InstallError(f"Backup bundle has no manifest.json: {bundle}")
    raw = read_owned(path)
    try:
        manifest = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        manifest = None
    if isinstance(manifest, dict) and (
        manifest.get("schema_version") == "cairn.backup/v1"
        or manifest.get("store", "postgres") != "postgres"
    ):
        raise InstallError(
            "This is a SQLite backup bundle, which cannot be restored into a "
            "PostgreSQL installation. Move a SQLite instance to PostgreSQL with "
            "cairn store-move while on Cairn 2.0.x, back it up there, and restore "
            "that bundle.",
            "bundle_unsupported",
        )
    if (
        not isinstance(manifest, dict)
        or manifest.keys() != _FIELDS
        or not _valid(manifest)
    ):
        raise InstallError(
            f"Backup manifest is not a valid cairn.backup/v2 manifest: {path}",
            "manifest_invalid",
        )
    record = {
        "bundle": str(bundle),
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "created_at": manifest["created_at"],
        "instance_id": manifest["instance_id"],
        "restore_run_id": None,
    }
    realms = sorted(
        {
            head["chain_identity"]
            for head in manifest["audit_boundary"]
            if head["chain_kind"] == "realm"
        }
    )
    return record, realms


def archive_matches(bundle: Path, manifest: bytes) -> bool:
    """Whether the bundle's archive has the size and digest of a valid manifest.

    Restore asks the same of the copy it loads (pg_restore._copy_member); the
    installer runs without the runtime, so it cannot call that. An OSError means
    that it cannot be read, which says nothing about the bundle."""
    member = json.loads(manifest)["members"][0]
    try:
        descriptor = os.open(
            bundle / member["name"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
        with os.fdopen(descriptor, "rb") as archive:
            info = os.fstat(archive.fileno())
            return (
                stat.S_ISREG(info.st_mode)
                and info.st_size == member["bytes"]
                and hashlib.file_digest(archive, "sha256").hexdigest()
                == member["sha256"]
            )
    except OSError as error:
        if error.errno in GONE:
            return False
        raise


def select_realm(realms: list[str], requested: str | None) -> str:
    if any(not REALM_NAME.fullmatch(realm) for realm in realms):
        raise InstallError(
            "Backup manifest contains an invalid realm name.", "manifest_invalid"
        )
    if not realms:
        raise InstallError(
            "The bundle has no realms. An administrator cannot be recovered.",
            "restore_realm_empty",
        )
    available = f"Bundle realms: {', '.join(realms[:10])}"
    if len(realms) > 10:
        available += f" (and {len(realms) - 10} more)"
    available += "."
    if requested is not None:
        if requested not in realms:
            raise InstallError(
                f"The requested recovery realm is absent from the bundle. {available}",
                "restore_realm_unknown",
            )
        return requested
    if len(realms) > 1:
        raise InstallError(
            f"Choose a recovery realm with --restore-realm NAME. {available}",
            "restore_realm_required",
        )
    return realms[0]


def refuse_held_instance(state_root: Path, name: str, instance_id: str) -> None:
    """Refuse a name or instance ID that a record, a blitz journal or Docker holds.

    Each case has its own message, and none advises removing anything the
    operator has not identified. It sees this state root and this Docker
    daemon only. The caller holds the state-root lock exclusively for the
    check that decides.
    """
    rows = list_instances(state_root, lock=False)
    for row in rows:
        if row.get("instance_id") != instance_id:
            continue
        if row["status"] == "blitzing":
            raise InstallError(
                f"An unfinished blitz of {row['name']} under {state_root} still "
                f"holds instance {instance_id}; finish it with "
                f"{installer_command('blitz', str(row['name']), state_root)} before "
                "restoring, once its confirmation shows that instance ID. Nothing "
                "was changed.",
                "instance_exists",
            )
        raise InstallError(
            f"Instance {instance_id} is already installed as {row['name']} under "
            f"{state_root}. Nothing was changed. If that installation is damaged, replace it as "
            f'"Replace a damaged installation on the same host" in {_GUIDE} '
            "describes, starting with a checked bundle.",
            "instance_exists",
        )
    for row in rows:
        if row["name"] == name:
            raise InstallError(
                f"An installation named {name} is already recorded under "
                f"{state_root} for another instance, or cannot be read; choose "
                "another --name. Nothing was changed.",
                "instance_exists",
            )
    for row in rows:
        if "instance_id" not in row:
            raise InstallError(
                f"Cannot read the record {row['name']} under {state_root} to check "
                "its instance ID; inspect it with "
                f"{shlex.join(['cairn-install', 'ls', '--verbose', '--state-root', str(state_root)])} "
                "before restoring. Nothing was changed.",
                "instance_exists",
            )
    label = f"label={_INSTANCE_LABEL}={instance_id}"
    for kind, listing in (
        ("container", ["container", "ls", "--all", "--format", "{{.Names}}"]),
        ("volume", ["volume", "ls", "--format", "{{.Name}}"]),
    ):
        try:
            found = subprocess.run(
                ["docker", *listing, "--filter", label],
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            ).stdout.split()
        except (OSError, subprocess.SubprocessError) as error:
            raise InstallError(
                "Cannot list Docker resources to check the instance ID"
            ) from error
        if found:
            raise InstallError(
                f"No record under this state root holds instance {instance_id}, but "
                f"Docker {kind}s labelled with it exist: {', '.join(found)}. They "
                "belong to an installation under another state root, a deployment "
                "made by hand or a leftover; find out which before you remove "
                "anything. Nothing was changed.",
                "instance_exists",
            )
