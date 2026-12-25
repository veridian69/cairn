"""Garden producer archive validation; private extraction, stdlib only."""

import errno
import os
import re
import shutil
import stat
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from backup_common import Damaged, Unaccepted, check_tar_end, read_manifest, sha256

GARDEN = re.compile(r"^garden-backup-(?P<stamp>\d{8}T\d{6}Z)$")
# Snapshot IDs: creation time, a host label, then the export stamp.
LABELLED_SNAPSHOT = re.compile(
    r"^(?P<stamp>\d{8}T\d{6}Z)-(?P<label>[a-z0-9]{1,16})-(?P<export_stamp>\d{8}t\d{6}z)$"
)
REQUIRED = {
    "garden.json",
    "garden-daemon.service",
    "garden-mcp.service",
    "tls/garden-key.pem",
    "tls/garden-chain.pem",
    "tls/internal-ca.pem",
}
DAEMON_REQUIRED = REQUIRED
HOST_REQUIRED = {"host.json", "tls/server.crt", "tls/server.key"}
DEPLOYMENT_DIRECTORIES = {"tls", "garden-mcp.service.d", "unit"}
DEPLOYMENT_FILES = {
    "garden.json",
    "garden-daemon.service",
    "garden-mcp.service",
    "host.json",
    "compose.yaml",
}
HOST_UNIT = re.compile(r"^unit/cairn-install-[a-z0-9][a-z0-9-]*-garden\.service$")


def relative(name):
    path = PurePosixPath(name)
    if (
        name in ("", ".")
        or path.is_absolute()
        or ".." in path.parts
        or str(path) != name
    ):
        raise ValueError("unsafe Garden relative path")
    return path


def archive_name(snapshot_id):
    match = LABELLED_SNAPSHOT.fullmatch(snapshot_id)
    if not match:
        raise ValueError("unexpected Garden snapshot ID")
    return "garden-backup-" + match["export_stamp"].upper()


def extract_garden(directory, name, destination):
    """Extract only ordinary files/directories; verify the complete snapshot.

    Damaged: the content proves it. Unaccepted: verified in full, and then refused by a
    rule. Any other exception: this version cannot judge the archive.
    """
    if not GARDEN.fullmatch(name):
        raise ValueError("unexpected Garden archive name")
    tar_path = directory / f"{name}.tar"
    sidecar = directory / f"{name}.tar.sha256"
    for path in (tar_path, sidecar):  # a FIFO, opened, would hang
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f"not a regular file: {path.name}")
    digest, _, listed = sidecar.read_text().strip().partition("  ")
    if listed != f"{name}.tar" or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError(f"Garden export digest unreadable: {name}")
    if sha256(tar_path) != digest:
        raise Damaged(f"Garden export digest mismatch: {name}")
    seen = set()
    files = set()
    roots = set()
    with tarfile.open(tar_path, "r:") as archive:
        members = archive.getmembers()
        check_tar_end(archive)
        # Before anything is written. The writers store every file in full: a sparse one,
        # or sizes beyond the archive's own, would write more than was ever stored.
        sizes = [member.size for member in members if member.isfile()]
        if any(member.issparse() for member in members) or min(sizes, default=0) < 0:
            raise ValueError("unsafe Garden tar member")
        if sum(sizes) > tar_path.stat().st_size:
            raise ValueError("Garden archive declares more than it holds")
        if sum(sizes) > shutil.disk_usage(destination).free:
            raise OSError(errno.ENOSPC, "no space to unpack the Garden archive")
        for member in archive:
            raw = member.name.rstrip("/") if member.isdir() else member.name
            path = relative(raw)
            if raw in seen or not (member.isdir() or member.isfile()):
                raise ValueError("duplicate or unsafe Garden tar member")
            seen.add(raw)
            top = path.parts[0]
            if LABELLED_SNAPSHOT.fullmatch(top):
                roots.add(top)
            elif not (
                raw in DEPLOYMENT_DIRECTORIES
                if member.isdir()
                else raw in DEPLOYMENT_FILES
                or (top in DEPLOYMENT_DIRECTORIES and len(path.parts) == 2)
            ):
                raise ValueError("unexpected Garden tar member")
            target = destination / path
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            for parent in target.parents:
                if parent == destination:
                    break
                parent.chmod(0o700)
            if member.isdir():
                target.mkdir(mode=0o700, exist_ok=True)
                target.chmod(0o700)
            else:
                with archive.extractfile(member) as source, target.open("xb") as output:
                    os.chmod(target, 0o600)
                    shutil.copyfileobj(source, output, 1024 * 1024)
                files.add(raw)
    if len(roots) != 1:
        raise ValueError("Garden archive must contain one snapshot")
    snapshot_id = roots.pop()
    if archive_name(snapshot_id) != name:
        raise ValueError("Garden snapshot/export name mismatch")
    root = destination / snapshot_id
    doc = read_manifest(root / "manifest.json")
    if doc.get("format_version") != 1 or doc.get("id") != snapshot_id:
        raise ValueError("unsupported Garden snapshot manifest")
    entries = doc["files"]
    digests = {entry["path"]: entry["sha256"] for entry in entries}
    paths = [entry["path"] for entry in entries]
    sizes = [doc["total_bytes"], *(entry["size"] for entry in entries)]
    if any(type(size) is not int for size in sizes):  # True would pass for 1
        raise ValueError("unreadable Garden manifest inventory")
    deployment_files = {n for n in files if not n.startswith(snapshot_id + "/")}
    # Paths are compared before any is opened: an unsafe one is not among the files.
    if (
        sorted(f"{snapshot_id}/{path}" for path in [*paths, "manifest.json"])
        != sorted(files - deployment_files)
        or sum(sizes[1:]) != sizes[0]
    ):
        raise Damaged("Garden snapshot manifest coverage mismatch")
    for entry in entries:
        target = root / entry["path"]
        if target.stat().st_size != entry["size"] or sha256(target) != entry["sha256"]:
            raise Damaged("Garden manifest member mismatch")
    config_field = doc.get("config_file", "")
    config_file = "config.yaml" if config_field == "" else config_field
    supported = config_field in ("", "host.json")
    # Of an unknown config_file the digest must still be that of some file.
    configs = [d for path, d in digests.items() if path == config_file or not supported]
    if doc["config_sha256"] not in configs:
        raise Damaged("Garden config digest mismatch")
    if (
        config_file == "host.json"
        and "host.json" in files
        and sha256(destination / "host.json") != digests["host.json"]
    ):
        raise ValueError("Garden host config differs from deployment config")
    # Verified in full. From here on the rules of this version, and nothing else.
    if not supported:
        raise Unaccepted("unsupported Garden snapshot config_file")
    if not doc.get("binary_version"):
        raise Unaccepted("Garden snapshot manifest lacks binary_version")
    if "data/.garden-owned" not in digests:
        raise Unaccepted("Garden snapshot lacks data/.garden-owned")
    if config_file == "config.yaml":
        required = DAEMON_REQUIRED
        deployment_allowed = DAEMON_REQUIRED
    else:
        required = HOST_REQUIRED
        deployment_allowed = HOST_REQUIRED | {"tls/ca.crt", "compose.yaml"}
    if any(
        not (
            n in deployment_allowed
            or (
                config_file == "config.yaml"
                and re.fullmatch(r"garden-mcp\.service\.d/[^/]+\.conf", n)
            )
            or (config_file == "host.json" and HOST_UNIT.fullmatch(n))
        )
        for n in deployment_files
    ):
        raise Unaccepted("unexpected Garden deployment member")
    if not required <= deployment_files:
        raise Unaccepted("Garden archive lacks required deployment members")
    if config_file == "host.json":
        host_units = {n for n in deployment_files if HOST_UNIT.fullmatch(n)}
        if int("compose.yaml" in deployment_files) + len(host_units) != 1:
            raise Unaccepted(
                "Garden host archive requires exactly one backend deployment file"
            )
    # restore.go accepts schema version 1 for both stores, as JSON integers.
    for key in ("state_schema_version", "memory_schema_version"):
        if type(doc.get(key)) is not int or doc[key] != 1:
            raise Unaccepted("unsupported Garden snapshot schema versions")
    # files.go inventory sorts by path; restore.go sameFiles compares by index.
    if paths != sorted(paths):
        raise Unaccepted("Garden manifest inventory is not in path order")
    # Garden copyTree always writes 0600; retain that mode for CLI validation.
    if any(entry.get("mode") != 0o600 for entry in entries):
        raise Unaccepted("unexpected Garden snapshot file mode")
    return doc


def verify_garden(directory, name):
    with tempfile.TemporaryDirectory(prefix=".check-garden-", dir=directory) as temp:
        return extract_garden(directory, name, Path(temp))
